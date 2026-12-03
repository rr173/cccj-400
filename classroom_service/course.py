"""补课课程协调器：在原课堂后端之上组织「申请 → 候补 → 订位 → 到课 → 达标」。

位置与课堂服务的关系：

    课程日志 (course events)  = 提交点（权威）
        每条教务命令以**一行**原子批次落盘（CourseTransaction）。
    课堂日志 (ClassroomService) = 补课场次的真实开场/暂停/锁定/显示。

教务为原课与每场补课各设门槛、为每场补课登记名额，并按凭证编号录入、
更正或撤销学员的在线区间。服务在课堂锁定后结算出勤秒数；学员在原课
锁定且未达标时可提交有序补课申请，候补按提交先后自动订位。

课程协调器自身不读墙上时间；判定只看事件日志里的顺序与快照，
因此重启后重放得到的状态与运行时完全一致；所有命令在锁内串行化，
并发结果对应一套完整的操作先后关系。
"""

from __future__ import annotations

import functools
import os
import threading

from .events import (
    AttendanceCredentialPut,
    AttendanceCredentialRevoked,
    CourseTransaction,
    Event,
    MakeupApplicationCancelled,
    MakeupApplicationSubmitted,
    MakeupPlanConfigured,
    MakeupSeatBooked,
    MakeupSeatCancelled,
    MakeupSessionStarted,
    MakeupThresholdSet,
    event_from_dict,
    event_to_dict,
)
from .makeup import (
    APP_ACTIVE,
    APP_CANCELLED,
    APP_EXHAUSTED,
    APP_PASSED,
    APP_SEATED,
    CANCEL_BY_STUDENT,
    CANCEL_ON_PASS,
    CourseState,
    Credential,
    SessionSpec,
    course_passed,
    plan_bookings,
    scored_seconds,
)
from .service import ClassroomService, ServiceError
from .storage import EventStore


# 拒绝原因码
ERR_COURSE_EXISTS = "COURSE_ALREADY_CONFIGURED"
ERR_COURSE_UNKNOWN = "COURSE_UNKNOWN"
ERR_COURSE_LOG = "COURSE_LOG_CORRUPT"
ERR_SESSION_UNKNOWN = "MAKEUP_SESSION_UNKNOWN"
ERR_SESSION_DUPLICATE = "MAKEUP_SESSION_DUPLICATE"
ERR_CLASSROOM_UNKNOWN = "CLASSROOM_NOT_IN_COURSE"
ERR_CREDENTIAL_RANGE = "CREDENTIAL_INTERVAL_INVALID"
ERR_CREDENTIAL_CONFLICT = "CREDENTIAL_STUDENT_CONFLICT"
ERR_NOT_LOCKED = "CLASSROOM_NOT_LOCKED"
ERR_ALREADY_STARTED = "MAKEUP_SESSION_ALREADY_STARTED"
ERR_SEAT_FROZEN = "SEAT_FROZEN_AT_START"
ERR_APPLICATION_EXISTS = "APPLICATION_ALREADY_ACTIVE"
ERR_APPLICATION_UNKNOWN = "APPLICATION_UNKNOWN"
ERR_APPLICATION_EMPTY = "APPLICATION_EMPTY_SESSION_LIST"
ERR_APPLICATION_SESSION = "APPLICATION_SESSION_REJECTED"
ERR_NOT_ELIGIBLE = "STUDENT_ALREADY_PASSED"
ERR_SEAT_UNKNOWN = "SEAT_NOT_BOOKED"


def _serialized(method):
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapper


class MakeupCoordinator:
    """在一个课程日志上串行化所有补课命令，并协调各场课堂服务。"""

    def __init__(self, store: EventStore, classroom_factory):
        """classroom_factory(classroom_id) -> ClassroomService（可延迟创建）。"""
        self.store = store
        self._classroom_factory = classroom_factory
        self._lock = threading.RLock()
        self._log: list[Event] = []
        self._effects: list[Event] = []      # 展开后的内部事件（重放用）
        self._course: CourseState | None = None
        self._classrooms: dict[str, ClassroomService] = {}
        self._classroom_stamps: dict[str, object] = {}
        self._reload()

    # ------------------------------------------------------------------
    # 重放
    # ------------------------------------------------------------------

    def _reload(self) -> None:
        for event in self.store.load():
            self._apply(event)
        self._restore_classrooms()

    def _apply(self, event: Event) -> None:
        if isinstance(event, CourseTransaction):
            self._log.append(event)
            for inner in event.effects:
                self._apply(event_from_dict(inner))
            return
        self._effects.append(event)
        self._apply_effect(event)

    def _apply_effect(self, event: Event) -> None:
        """把一条内部事件应用到内存状态（重放与命令执行共用同一段逻辑）。"""
        name = type(event).__name__
        if name == "MakeupPlanConfigured":
            self._apply_plan(event)
            return
        if self._course is None or self._course.course_id != event.course_id:
            raise ServiceError(ERR_COURSE_LOG, f"课程 {event.course_id} 的设置事件缺失")
        state = self._course
        if name == "MakeupThresholdSet":
            state.thresholds[event.classroom_id] = event.threshold
        elif name == "AttendanceCredentialPut":
            state.credentials[event.credential_id] = Credential(
                credential_id=event.credential_id,
                student_id=event.student_id,
                classroom_id=event.classroom_id,
                start=event.start,
                end=event.end,
            )
        elif name == "AttendanceCredentialRevoked":
            state.credentials.pop(event.credential_id, None)
        elif name == "MakeupApplicationSubmitted":
            state.applications[event.application_id] = {
                "application_id": event.application_id,
                "student_id": event.student_id,
                "seq": event.seq,
                "session_ids": list(event.session_ids),
                "status": APP_ACTIVE,
                "reason": None,
            }
            state.next_application_seq = max(state.next_application_seq, event.seq + 1)
        elif name == "MakeupApplicationCancelled":
            app = state.applications.get(event.application_id)
            if app is not None and app["status"] == APP_ACTIVE:
                app["status"] = (
                    APP_PASSED if event.reason == CANCEL_ON_PASS else APP_CANCELLED
                )
                app["reason"] = event.reason
                student_id = app["student_id"]
                for holders in state.bookings.values():
                    if holders.get(student_id) == event.application_id:
                        holders.pop(student_id, None)
        elif name == "MakeupSeatBooked":
            state.bookings.setdefault(event.session_id, {})[
                event.student_id
            ] = event.application_id
        elif name == "MakeupSeatCancelled":
            holders = state.bookings.get(event.session_id, {})
            if holders.get(event.student_id) == event.application_id:
                holders.pop(event.student_id, None)
                # 同一份申请不会再被分配回这一场；换新申请可重新参与。
                state.declined.add((event.application_id, event.session_id))
        elif name == "MakeupSessionStarted":
            seat_apps = dict(event.seat_applications)
            state.started[event.session_id] = {
                "classroom_id": event.classroom_id,
                "seats": tuple(event.seats),
                "seat_applications": seat_apps,
                "capacity": event.capacity,
                "screens": dict(event.screens),
                "controllers": tuple(event.controllers),
            }
            state.bookings.pop(event.session_id, None)
            for student_id in event.seats:
                app_id = seat_apps.get(student_id)
                if app_id and app_id in state.applications:
                    state.applications[app_id]["status"] = APP_SEATED
        else:
            raise ServiceError(ERR_COURSE_LOG, f"课程日志中出现未知事件 {name}")
        self._refresh_endings(state)

    def _apply_plan(self, event: MakeupPlanConfigured) -> None:
        state = self._course
        if state is None:
            state = CourseState(
                course_id=event.course_id,
                original_classroom_id=event.original_classroom_id,
                original_threshold=event.original_threshold,
            )
        elif state.course_id != event.course_id:
            raise ServiceError(ERR_COURSE_LOG, "同一日志中出现两门课程")
        else:
            state.original_classroom_id = event.original_classroom_id
            state.original_threshold = event.original_threshold
        # 场次顺序按计划固定；新增场次追加，已有场次按新规格更新。
        state.sessions = {
            spec.session_id: spec
            for spec in (SessionSpec.from_any(s) for s in event.sessions)
        }
        self._course = state

    @staticmethod
    def _refresh_endings(state: CourseState) -> None:
        for app in state.applications.values():
            if app["status"] != APP_ACTIVE:
                continue
            if all(state.is_started(sid) for sid in app["session_ids"]):
                app["status"] = APP_EXHAUSTED
                app["reason"] = "all-sessions-started"

    def _restore_classrooms(self) -> None:
        """课程日志是提交点：已开场的补课场次若课堂日志缺失，按快照重新开课。"""
        if self._course is None:
            return
        for session_id, info in self._course.started.items():
            spec = self._course.sessions.get(session_id)
            if spec is None:
                continue
            room = self._classroom(spec.classroom_id)
            if room.started:
                continue
            room.start_class(
                spec.classroom_id,
                wall_now=0,
                screens={
                    sid: v["device_id"] for sid, v in info["screens"].items()
                } or {"main": spec.classroom_id + "-D1"},
                controllers=info["controllers"] or ("director",),
            )

    # ------------------------------------------------------------------
    # 基础工具
    # ------------------------------------------------------------------

    @property
    def course(self) -> CourseState:
        if self._course is None:
            raise ServiceError(ERR_COURSE_UNKNOWN, "课程尚未配置")
        return self._course

    def _classroom_store_path(self, classroom_id: str) -> str:
        return os.path.join(
            os.path.dirname(os.path.abspath(self.store.path)),
            f"{classroom_id}.events.jsonl",
        )

    def _classroom(self, classroom_id: str) -> ClassroomService:
        """返回课堂服务的当前视图。

        别的进程（或调用方直接使用课堂服务）可能已追加课堂日志；按日志文件
        的 (size, mtime_ns) 判断是否需要重放，未变化时复用实例，避免每次
        读取都重写索引产物。
        """
        svc = self._classrooms.get(classroom_id)
        path = self._classroom_store_path(classroom_id)
        try:
            stat = os.stat(path)
            stamp = (stat.st_size, stat.st_mtime_ns)
        except OSError:
            stamp = None
        if svc is not None and self._classroom_stamps.get(classroom_id) == stamp:
            return svc
        svc = self._classroom_factory(classroom_id)
        self._classrooms[classroom_id] = svc
        self._classroom_stamps[classroom_id] = stamp
        return svc

    def _existing_classroom(self, classroom_id: str) -> ClassroomService | None:
        """返回课堂服务的当前视图；课堂存在（日志已落盘）即返回，不隐式开场。"""
        if classroom_id in self._classrooms:
            return self._classroom(classroom_id)
        if os.path.exists(self._classroom_store_path(classroom_id)):
            return self._classroom(classroom_id)
        return None

    def _session(self, session_id: str) -> SessionSpec:
        spec = self.course.sessions.get(session_id)
        if spec is None:
            raise ServiceError(
                ERR_SESSION_UNKNOWN,
                f"未知补课场次 {session_id}",
                {"session_id": session_id},
            )
        return spec

    def _next_id(self, offset: int = 0) -> int:
        return len(self._effects) + offset + 1

    def _record(self, command: str, effects: list[Event], wall_at: int = 0) -> None:
        """把一批效果作为一行原子批次落盘，成功后按顺序应用到内存。"""
        with self._lock:
            if not effects:
                return
            if len(effects) == 1:
                event = effects[0]
            else:
                event = CourseTransaction(
                    event_id=effects[0].event_id,
                    wall_at=effects[-1].wall_at,
                    command=command,
                    effects=tuple(event_to_dict(e) for e in effects),
                )
            self.store.append(event)
            self._apply(event)

    def _reject(self, command: str, err: ServiceError, wall_at: int = 0) -> None:
        self.store.append_rejection(
            {
                "wall_at": wall_at,
                "command": command,
                "error_code": err.code,
                "message": err.message,
                "details": err.details,
            }
        )

    def status(self) -> dict:
        """教务查看课程全貌：门槛/名额/各场订位与占席/达标人数。"""
        with self._lock:
            state = self.course
            rooms = {
                cid: self._existing_classroom(cid)
                for cid in self._all_classrooms()
            }
            sessions = []
            for spec in state.sessions.values():
                room = rooms.get(spec.classroom_id)
                sessions.append(
                    {
                        **spec.to_dict(),
                        "threshold": state.thresholds.get(spec.classroom_id, 0),
                        "started": state.is_started(spec.session_id),
                        "locked": bool(room.locked) if room else False,
                        "booked": sorted(state.bookings.get(spec.session_id, {})),
                        "seats": list(state.seats_at_start(spec.session_id)),
                    }
                )
            original_room = rooms.get(state.original_classroom_id)
            return {
                "course_id": state.course_id,
                "original_classroom_id": state.original_classroom_id,
                "original": {
                    "threshold": state.original_threshold,
                    "locked": bool(original_room.locked) if original_room else False,
                },
                "sessions": sessions,
                "applications": [
                    {
                        "application_id": a["application_id"],
                        "student_id": a["student_id"],
                        "seq": a["seq"],
                        "status": a["status"],
                        "reason": a["reason"],
                        "session_ids": list(a["session_ids"]),
                    }
                    for a in sorted(
                        state.applications.values(),
                        key=lambda a: (a["seq"], a["application_id"]),
                    )
                ],
                "queued": self.queued_students(),
            }

        self.store.append_rejection(
            {
                "wall_at": wall_at,
                "command": command,
                "error_code": err.code,
                "message": err.message,
                "details": err.details,
            }
        )

    def _all_classrooms(self) -> set[str]:
        state = self.course
        return {state.original_classroom_id} | {
            spec.classroom_id for spec in state.sessions.values()
        }

    # ------------------------------------------------------------------
    # 教务：课程设置
    # ------------------------------------------------------------------

    @_serialized
    def configure_course(
        self,
        course_id: str,
        original_classroom_id: str,
        sessions: list,
        *,
        original_threshold: int,
        session_thresholds: dict[str, int] | None = None,
        wall_now: int = 0,
    ) -> dict:
        """登记一门课：原课堂、各补课场次、原课门槛与各场门槛/名额。"""
        with self._lock:
            if self._course is not None:
                err = ServiceError(ERR_COURSE_EXISTS, f"课程 {course_id} 已配置")
                self._reject("configure_course", err, wall_now)
                raise err
            specs = [SessionSpec.from_any(s) for s in sessions]
            seen: set[str] = set()
            for spec in specs:
                if spec.session_id in seen:
                    err = ServiceError(
                        ERR_SESSION_DUPLICATE,
                        "同一课程内补课场次编号重复",
                        {"session_id": spec.session_id},
                    )
                    self._reject("configure_course", err, wall_now)
                    raise err
                seen.add(spec.session_id)
                if spec.capacity < 0:
                    err = ServiceError(
                        ERR_CREDENTIAL_RANGE,
                        "场次名额不能为负数",
                        {"session_id": spec.session_id},
                    )
                    self._reject("configure_course", err, wall_now)
                    raise err
            if original_threshold < 0:
                err = ServiceError(ERR_CREDENTIAL_RANGE, "出勤门槛不能为负数")
                self._reject("configure_course", err, wall_now)
                raise err
            for classroom_id, threshold in (session_thresholds or {}).items():
                if threshold < 0:
                    err = ServiceError(
                        ERR_CREDENTIAL_RANGE,
                        "出勤门槛不能为负数",
                        {"classroom_id": classroom_id},
                    )
                    self._reject("configure_course", err, wall_now)
                    raise err
            plan = MakeupPlanConfigured(
                event_id=self._next_id(),
                wall_at=wall_now,
                course_id=course_id,
                original_classroom_id=original_classroom_id,
                original_threshold=original_threshold,
                sessions=tuple(spec.to_dict() for spec in specs),
            )
            effects: list[Event] = [plan]
            for classroom_id, threshold in sorted((session_thresholds or {}).items()):
                effects.append(
                    MakeupThresholdSet(
                        event_id=self._next_id(len(effects)),
                        wall_at=wall_now,
                        course_id=course_id,
                        classroom_id=classroom_id,
                        threshold=threshold,
                    )
                )
            # 课程设置与各场门槛同一条原子批次：不会出现「有计划无门槛」的半状态。
            self._record("configure_course", effects, wall_now)
            return self.plan()

    @_serialized
    def set_threshold(
        self, classroom_id: str, threshold: int, *, wall_now: int = 0
    ) -> dict:
        """给原课或某场补课设出勤门槛（秒）。"""
        with self._lock:
            if classroom_id not in self._all_classrooms():
                err = ServiceError(
                    ERR_CLASSROOM_UNKNOWN,
                    f"{classroom_id} 不属于本课程",
                    {"classroom_id": classroom_id},
                )
                self._reject("set_threshold", err, wall_now)
                raise err
            if threshold < 0:
                err = ServiceError(ERR_CREDENTIAL_RANGE, "出勤门槛不能为负数")
                self._reject("set_threshold", err, wall_now)
                raise err
            event = MakeupThresholdSet(
                event_id=self._next_id(),
                wall_at=wall_now,
                course_id=self.course.course_id,
                classroom_id=classroom_id,
                threshold=threshold,
            )
            self._record("set_threshold", [event], wall_now)
            return {"classroom_id": classroom_id, "threshold": threshold}

    @_serialized
    def set_capacity(
        self, session_id: str, capacity: int, *, wall_now: int = 0
    ) -> dict:
        """登记/调整一场补课开场前可预订的名额上限（仅开场前可改）。"""
        with self._lock:
            state = self.course
            spec = self._session(session_id)
            if state.is_started(session_id):
                err = ServiceError(
                    ERR_SEAT_FROZEN,
                    "该场已开场，开场名单已冻结，名额不再变更",
                    {"session_id": session_id},
                )
                self._reject("set_capacity", err, wall_now)
                raise err
            if capacity < 0 or capacity < state.occupied(session_id):
                err = ServiceError(
                    ERR_CREDENTIAL_RANGE,
                    "名额不能为负，也不能小于已订位人数",
                    {"session_id": session_id, "booked": state.occupied(session_id)},
                )
                self._reject("set_capacity", err, wall_now)
                raise err
            sessions = [
                SessionSpec(
                    session_id=s.session_id,
                    classroom_id=s.classroom_id,
                    capacity=capacity if s.session_id == session_id else s.capacity,
                ).to_dict()
                for s in state.sessions.values()
            ]
            plan = MakeupPlanConfigured(
                event_id=self._next_id(),
                wall_at=wall_now,
                course_id=state.course_id,
                original_classroom_id=state.original_classroom_id,
                original_threshold=state.original_threshold,
                sessions=tuple(sessions),
            )
            effects = [plan] + self._settle_effects(
                wall_at=wall_now, leading=[plan]
            )
            self._record("set_capacity", effects, wall_now)
            return self.plan()

    # ------------------------------------------------------------------
    # 教务：凭证
    # ------------------------------------------------------------------

    def _validate_credential(
        self,
        command: str,
        credential_id: str,
        student_id: str,
        classroom_id: str,
        start: int,
        end: int,
        wall_now: int,
    ) -> None:
        state = self.course
        if classroom_id not in self._all_classrooms():
            err = ServiceError(
                "CREDENTIAL_CLASSROOM_MISMATCH",
                "凭证只能指向本课程的原课或补课课堂",
                {"classroom_id": classroom_id},
            )
            self._reject(command, err, wall_now)
            raise err
        if not isinstance(start, int) or not isinstance(end, int) or isinstance(start, bool) or isinstance(end, bool):
            err = ServiceError(ERR_CREDENTIAL_RANGE, "凭证区间必须是整数秒")
            self._reject(command, err, wall_now)
            raise err
        if end <= start:
            err = ServiceError(
                ERR_CREDENTIAL_RANGE,
                "凭证区间必须左闭右开且长度为正",
                {"start": start, "end": end},
            )
            self._reject(command, err, wall_now)
            raise err
        existing = state.credentials.get(credential_id)
        if existing is not None and (
            existing.student_id != student_id
            or existing.classroom_id != classroom_id
        ):
            err = ServiceError(
                ERR_CREDENTIAL_CONFLICT,
                "更正凭证时学员与课次固定，只能改区间",
                {
                    "credential_id": credential_id,
                    "existing_student_id": existing.student_id,
                    "existing_classroom_id": existing.classroom_id,
                },
            )
            self._reject(command, err, wall_now)
            raise err

    @_serialized
    def put_credential(
        self,
        credential_id: str,
        student_id: str,
        classroom_id: str,
        start: int,
        end: int,
        *,
        wall_now: int = 0,
    ) -> dict:
        """录入或更正一条凭证（学员与课次固定，整条区间替换）。"""
        with self._lock:
            self._validate_credential(
                "put_credential", credential_id, student_id, classroom_id,
                start, end, wall_now,
            )
            event = AttendanceCredentialPut(
                event_id=self._next_id(),
                wall_at=wall_now,
                course_id=self.course.course_id,
                credential_id=credential_id,
                student_id=student_id,
                classroom_id=classroom_id,
                start=start,
                end=end,
            )
            # 凭证更正与随后的自动取消/递补在同一条原子批次里。
            effects = [event] + self._settle_effects(
                wall_at=wall_now, leading=[event]
            )
            self._record("put_credential", effects, wall_now)
            return self.student_status(student_id)

    @_serialized
    def revoke_credential(self, credential_id: str, *, wall_now: int = 0) -> dict:
        """撤销一条凭证（不存在时视为已撤销，幂等）。"""
        with self._lock:
            event = AttendanceCredentialRevoked(
                event_id=self._next_id(),
                wall_at=wall_now,
                course_id=self.course.course_id,
                credential_id=credential_id,
            )
            effects = [event] + self._settle_effects(
                wall_at=wall_now, leading=[event]
            )
            self._record("revoke_credential", effects, wall_now)
            return {"credential_id": credential_id, "revoked": True}

    # ------------------------------------------------------------------
    # 学员：补课申请 / 取消
    # ------------------------------------------------------------------

    def _original_seconds(
        self, student_id: str, *, state: CourseState | None = None
    ) -> int | None:
        """原课已锁定才有出勤结算；未开场/未锁定返回 None。

        state 可传入结算效果计算期间的模拟视图（含尚未落盘的凭证更正）。
        """
        state = state or self.course
        room = self._existing_classroom(state.original_classroom_id)
        if room is None or not room.locked:
            return None
        return scored_seconds(
            state,
            student_id,
            state.original_classroom_id,
            room.running_spans(),
            room.start_wall,
            room.lock_wall,
        )

    @_serialized
    def submit_application(
        self, student_id: str, session_ids: list[str], *, wall_now: int = 0
    ) -> dict:
        """原课已锁定且未达标的学员提交有序补课申请。"""
        with self._lock:
            state = self.course
            original = self._original_seconds(student_id)
            if original is None:
                err = ServiceError(ERR_NOT_LOCKED, "原课尚未锁定，不能提交补课申请")
                self._reject("submit_application", err, wall_now)
                raise err
            if original >= state.original_threshold:
                err = ServiceError(
                    ERR_NOT_ELIGIBLE,
                    "原课出勤已达标，无需补课",
                    {"seconds": original, "threshold": state.original_threshold},
                )
                self._reject("submit_application", err, wall_now)
                raise err
            if state.active_application(student_id) is not None:
                err = ServiceError(ERR_APPLICATION_EXISTS, "已有生效中的补课申请")
                self._reject("submit_application", err, wall_now)
                raise err
            if not session_ids:
                err = ServiceError(ERR_APPLICATION_EMPTY, "申请必须列出至少一场补课")
                self._reject("submit_application", err, wall_now)
                raise err
            for session_id in session_ids:
                self._session(session_id)
                if not state.accepts(session_id, student_id):
                    err = ServiceError(
                        ERR_APPLICATION_SESSION,
                        "该场次不再受理此学员的申请",
                        {"session_id": session_id},
                    )
                    self._reject("submit_application", err, wall_now)
                    raise err
            seq = state.next_application_seq
            app = MakeupApplicationSubmitted(
                event_id=self._next_id(),
                wall_at=wall_now,
                course_id=state.course_id,
                application_id=f"AP-{seq}",
                student_id=student_id,
                seq=seq,
                session_ids=tuple(session_ids),
            )
            effects = [app] + self._settle_effects(wall_at=wall_now, leading=[app])
            self._record("submit_application", effects, wall_now)
            return self.application_status(app.application_id)

    @_serialized
    def cancel_application(self, student_id: str, *, wall_now: int = 0) -> dict:
        """学员取消候补；同时释放仍未开场的订位。"""
        with self._lock:
            state = self.course
            app = state.active_application(student_id)
            if app is None:
                err = ServiceError(ERR_APPLICATION_UNKNOWN, "该学员没有生效中的申请")
                self._reject("cancel_application", err, wall_now)
                raise err
            event = MakeupApplicationCancelled(
                event_id=self._next_id(),
                wall_at=wall_now,
                course_id=state.course_id,
                application_id=app["application_id"],
                reason=CANCEL_BY_STUDENT,
            )
            effects = [event] + self._settle_effects(wall_at=wall_now, leading=[event])
            self._record("cancel_application", effects, wall_now)
            return {
                "application_id": app["application_id"],
                "status": APP_CANCELLED,
            }

    @_serialized
    def cancel_seat(self, student_id: str, session_id: str, *, wall_now: int = 0) -> dict:
        """取消尚未开场的订位；本申请不再匹配这一场。"""
        with self._lock:
            state = self.course
            self._session(session_id)
            if state.is_started(session_id):
                err = ServiceError(
                    ERR_SEAT_FROZEN,
                    "该场已开场，实际占席名单不能释放",
                    {"session_id": session_id},
                )
                self._reject("cancel_seat", err, wall_now)
                raise err
            app_id = state.bookings.get(session_id, {}).get(student_id)
            if app_id is None:
                err = ServiceError(
                    ERR_SEAT_UNKNOWN,
                    "该学员在此场次没有未开场的订位",
                    {"session_id": session_id, "student_id": student_id},
                )
                self._reject("cancel_seat", err, wall_now)
                raise err
            event = MakeupSeatCancelled(
                event_id=self._next_id(),
                wall_at=wall_now,
                course_id=state.course_id,
                application_id=app_id,
                session_id=session_id,
                student_id=student_id,
            )
            effects = [event] + self._settle_effects(wall_at=wall_now, leading=[event])
            self._record("cancel_seat", effects, wall_now)
            return {
                "session_id": session_id,
                "student_id": student_id,
                "cancelled": True,
            }

    # ------------------------------------------------------------------
    # 开场
    # ------------------------------------------------------------------

    @_serialized
    def start_session(
        self,
        session_id: str,
        wall_now: int,
        screens: dict[str, str],
        *,
        controllers: tuple[str, ...] = ("director",),
    ) -> dict:
        """用现有课堂服务开场，并冻结当时的订位名单为实际占席名单。"""
        with self._lock:
            state = self.course
            spec = self._session(session_id)
            if state.is_started(session_id):
                err = ServiceError(
                    ERR_ALREADY_STARTED,
                    "该补课场次已开场",
                    {"session_id": session_id},
                )
                self._reject("start_session", err, wall_now)
                raise err

            room = self._classroom(spec.classroom_id)
            if room.started:
                err = ServiceError(
                    ERR_ALREADY_STARTED,
                    f"课堂 {spec.classroom_id} 已存在，不能重新开场",
                    {"classroom_id": spec.classroom_id},
                )
                self._reject("start_session", err, wall_now)
                raise err

            # 先冻结名单并落课程日志（提交点），再调用课堂服务开场：
            # 即使进程在两步之间中断，重启时也会按快照补开课堂。
            bookings = state.bookings.get(session_id, {})
            seats = tuple(sorted(bookings))
            seat_apps = tuple((sid, bookings[sid]) for sid in seats)
            event = MakeupSessionStarted(
                event_id=self._next_id(),
                wall_at=wall_now,
                course_id=state.course_id,
                session_id=session_id,
                classroom_id=spec.classroom_id,
                seats=seats,
                capacity=spec.capacity,
                seat_applications=seat_apps,
                screens={
                    sid: {"device_id": dev, "epoch": 1}
                    for sid, dev in sorted(screens.items())
                },
                controllers=tuple(controllers),
            )
            effects = [event] + self._settle_effects(
                wall_at=wall_now, leading=[event]
            )
            self._record("start_session", effects, wall_now)
            try:
                room.start_class(
                    spec.classroom_id,
                    wall_now=wall_now,
                    screens=screens,
                    controllers=controllers,
                )
            except ServiceError:
                # 课程日志（提交点）已确认；课堂日志若写失败，下次重放会按
                # 快照补开（_restore_classrooms）。此处不吞掉原始错误。
                raise
            return self.status()

    # ------------------------------------------------------------------
    # 结算与递补
    # ------------------------------------------------------------------

    def _session_seconds(self, student_id: str, session_id: str) -> int:
        state = self.course
        if not state.is_started(session_id):
            return 0
        info = state.started[session_id]
        if student_id not in info["seats"]:
            return 0
        room = self._existing_classroom(info["classroom_id"])
        if room is None or not room.locked:
            return 0
        return scored_seconds(
            state,
            student_id,
            info["classroom_id"],
            room.running_spans(),
            room.start_wall,
            room.lock_wall,
        )

    def _settle_effects(
        self,
        *,
        wall_at: int = 0,
        leading: list[Event] | None = None,
        suppress_cancels: bool = False,
    ) -> list[Event]:
        """计算结算效果；leading 是已算好但尚未落盘的前序效果。"""
        state = self.course
        effects: list[Event] = []

        # 1) 原课（含更正后）达标的学员：取消候补与尚未开场的订位。
        #    先把 leading 应用到模拟视图，才能看到本次更正后的达标结果。
        sim = _simulated(state, leading or [])
        for app in (() if suppress_cancels else sim.active_applications_in_order()):
            student_id = app["student_id"]
            original = self._original_seconds(student_id, state=sim)
            if original is None or original < state.original_threshold:
                continue
            effects.append(
                MakeupApplicationCancelled(
                    event_id=self._next_id(len(effects)),
                    wall_at=wall_at,
                    course_id=state.course_id,
                    application_id=app["application_id"],
                    reason=CANCEL_ON_PASS,
                )
            )
            for session_id, holders in list(state.bookings.items()):
                if holders.get(student_id) == app["application_id"]:
                    effects.append(
                        MakeupSeatCancelled(
                            event_id=self._next_id(len(effects)),
                            wall_at=wall_at,
                            course_id=state.course_id,
                            application_id=app["application_id"],
                            session_id=session_id,
                            student_id=student_id,
                        )
                    )

        # 2) 在「已应用的取消」视图上规划递补，避免把刚释放的座位算成还占着。
        sim2 = _simulated(state, (leading or []) + effects)
        _sim_refresh_endings(sim2)
        for app_id, session_id, student_id in plan_bookings(sim2):
            effects.append(
                MakeupSeatBooked(
                    event_id=self._next_id(len(effects)),
                    wall_at=wall_at,
                    course_id=state.course_id,
                    application_id=app_id,
                    session_id=session_id,
                    student_id=student_id,
                )
            )
        return effects

    def _settle(self, *, wall_at: int = 0) -> None:
        effects = self._settle_effects(wall_at=wall_at)
        if effects:
            self._record("settle", effects, wall_at)

    def _settle_uncancelled(self, *, wall_at: int = 0) -> None:
        """只做递补与结束标记，不再触发取消（refresh 用，避免重复写）。"""
        effects = self._settle_effects(wall_at=wall_at, suppress_cancels=True)
        if effects:
            self._record("settle", effects, wall_at)

    @_serialized
    def refresh(self) -> dict:
        """课堂锁定或凭证变化后重算（幂等）：取消已达标者的补课安排并递补空位。

        出勤结算在课堂锁定时才成立；协调器可能在课堂锁定之后才被通知，
        因此提供一个可重复调用的收敛入口，读侧永不触发写入。
        """
        with self._lock:
            self._settle_uncancelled()
            return self.status()

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    def plan(self) -> dict:
        with self._lock:
            state = self.course
            return {
                "course_id": state.course_id,
                "original_classroom_id": state.original_classroom_id,
                "original_threshold": state.original_threshold,
                "sessions": [
                    {
                        **spec.to_dict(),
                        "threshold": state.thresholds.get(spec.classroom_id, 0),
                        "started": state.is_started(spec.session_id),
                    }
                    for spec in state.sessions.values()
                ],
            }

    def application_status(self, application_id: str) -> dict:
        with self._lock:
            state = self.course
            app = state.application(application_id)
            if app is None:
                raise ServiceError(
                    ERR_APPLICATION_UNKNOWN,
                    f"未知申请 {application_id}",
                    {"application_id": application_id},
                )
            booked = [
                sid
                for sid, holders in state.bookings.items()
                if app["student_id"] in holders
            ]
            seated = state.seated_session(app["student_id"])
            return {
                "application_id": application_id,
                "student_id": app["student_id"],
                "seq": app["seq"],
                "session_ids": list(app["session_ids"]),
                "status": app["status"],
                "reason": app["reason"],
                "booked_session": booked[0] if booked else None,
                "seated_session": seated,
            }

    def student_status(self, student_id: str) -> dict:
        """学员的出勤秒数、补课安排与达标结果（教务查询入口）。"""
        with self._lock:
            state = self.course
            original = self._original_seconds(student_id)
            original_room = self._existing_classroom(state.original_classroom_id)
            sessions = []
            session_seconds = {}
            for spec in state.sessions.values():
                seconds = self._session_seconds(student_id, spec.session_id)
                session_seconds[spec.session_id] = seconds
                room = self._existing_classroom(spec.classroom_id)
                seated = student_id in state.seats_at_start(spec.session_id)
                threshold = state.thresholds.get(spec.classroom_id, 0)
                sessions.append(
                    {
                        "session_id": spec.session_id,
                        "classroom_id": spec.classroom_id,
                        "capacity": spec.capacity,
                        "threshold": threshold,
                        "started": state.is_started(spec.session_id),
                        "locked": bool(room.locked) if room else False,
                        "booked": student_id
                        in state.bookings.get(spec.session_id, {}),
                        "seated": seated,
                        "seconds": seconds,
                        "passed": seated and seconds >= threshold,
                    }
                )
            passed = (
                course_passed(state, student_id, original, session_seconds)
                if original is not None
                else False
            )
            app = state.active_application(student_id)
            return {
                "course_id": state.course_id,
                "student_id": student_id,
                "original": {
                    "classroom_id": state.original_classroom_id,
                    "threshold": state.original_threshold,
                    "locked": bool(original_room.locked) if original_room else False,
                    "seconds": original,
                    "passed": (
                        original >= state.original_threshold
                        if original is not None
                        else False
                    ),
                },
                "application": (
                    self.application_status(app["application_id"]) if app else None
                ),
                "latest_application": (
                    self.application_status(
                        _latest_application_id(state, student_id)
                    )
                    if _latest_application_id(state, student_id)
                    else None
                ),
                "sessions": sessions,
                "seated_session": state.seated_session(student_id),
                "passed": passed,
            }

    def queued_students(self) -> list[str]:
        with self._lock:
            return [
                app["student_id"]
                for app in self.course.active_applications_in_order()
            ]


def _latest_application_id(state: CourseState, student_id: str) -> str | None:
    """该学员最近一份申请（按提交序号）。"""
    mine = [
        app for app in state.applications.values()
        if app["student_id"] == student_id
    ]
    if not mine:
        return None
    return max(mine, key=lambda a: (a["seq"], a["application_id"]))["application_id"]


def _sim_refresh_endings(state: CourseState) -> None:
    for app in state.applications.values():
        if app["status"] != APP_ACTIVE:
            continue
        if all(state.is_started(sid) for sid in app["session_ids"]):
            app["status"] = APP_EXHAUSTED
            app["reason"] = "all-sessions-started"


def _simulated(state: CourseState, effects: list[Event]) -> CourseState:
    """在状态副本上预演一批尚未落盘的效果，供结算与递补规划使用。

    支持凭证写入/撤销（用于看到本次更正后的达标结果）与取消/订位。
    """
    import copy

    sim = copy.deepcopy(state)
    for event in effects:
        name = type(event).__name__
        if name == "AttendanceCredentialPut":
            sim.credentials[event.credential_id] = Credential(
                credential_id=event.credential_id,
                student_id=event.student_id,
                classroom_id=event.classroom_id,
                start=event.start,
                end=event.end,
            )
        elif name == "AttendanceCredentialRevoked":
            sim.credentials.pop(event.credential_id, None)
        elif name == "MakeupPlanConfigured":
            sim.original_classroom_id = event.original_classroom_id
            sim.original_threshold = event.original_threshold
            sim.sessions = {
                spec.session_id: spec
                for spec in (SessionSpec.from_any(s) for s in event.sessions)
            }
        elif name == "MakeupThresholdSet":
            sim.thresholds[event.classroom_id] = event.threshold
        elif name == "MakeupApplicationSubmitted":
            sim.applications[event.application_id] = {
                "application_id": event.application_id,
                "student_id": event.student_id,
                "seq": event.seq,
                "session_ids": list(event.session_ids),
                "status": APP_ACTIVE,
                "reason": None,
            }
            sim.next_application_seq = max(sim.next_application_seq, event.seq + 1)
        elif name == "MakeupApplicationCancelled":
            app = sim.applications.get(event.application_id)
            if app is not None and app["status"] == APP_ACTIVE:
                app["status"] = APP_CANCELLED
                for holders in sim.bookings.values():
                    holders.pop(app["student_id"], None)
        elif name == "MakeupSeatBooked":
            sim.bookings.setdefault(event.session_id, {})[
                event.student_id
            ] = event.application_id
        elif name == "MakeupSeatCancelled":
            holders = sim.bookings.get(event.session_id, {})
            if holders.get(event.student_id) == event.application_id:
                holders.pop(event.student_id, None)
                sim.declined.add((event.application_id, event.session_id))
        elif name == "MakeupSessionStarted":
            seat_apps = dict(event.seat_applications)
            sim.started[event.session_id] = {
                "classroom_id": event.classroom_id,
                "seats": tuple(event.seats),
                "seat_applications": seat_apps,
                "capacity": event.capacity,
                "screens": dict(event.screens),
                "controllers": tuple(event.controllers),
            }
            sim.bookings.pop(event.session_id, None)
            for student_id in event.seats:
                app_id = seat_apps.get(student_id)
                if app_id and app_id in sim.applications:
                    sim.applications[app_id]["status"] = APP_SEATED
    return sim


