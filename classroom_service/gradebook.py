"""作业评阅协调器：在已锁定课堂后端之上组织「登记批次 → 双评 → 仲裁 → 公布领取」。

与 ``MakeupCoordinator`` 同一套后端风格：

    评阅日志 (grading events) = 权威提交点
        每条教务/评阅命令以**一行**原子批次落盘（CourseTransaction）。
    课堂日志 (ClassroomService) = 仅用于确认课堂已锁定（登记前置条件）。

身份全部由可信调用方作为参数提供（registrar_id / reviewer_id /
arbitrator_id / author_id）；本服务只按这些身份执行领域内的回避与
匿名规则，不做认证。所有命令在进程内锁内串行，每条命令读到一次完整状态；
重启后从事件日志重放，已确认的指派、评分、裁决与发布编号全部保留。

关键流程不变量见 ``grading.py`` 模块说明与 README 对应章节。
"""

from __future__ import annotations

import functools
import os
import threading

from .events import (
    AppointmentInvalidated,
    ArbitrationAppointmentMade,
    ArbitrationSubmitted,
    CourseTransaction,
    Event,
    GradePublished,
    GradingBatchRegistered,
    GradingBatchStarted,
    RecusalChanged,
    ReviewAppointmentMade,
    ReviewScoreSubmitted,
    event_from_dict,
    event_to_dict,
)
from .grading import (
    APPT_ACTIVE,
    APPT_INVALIDATED,
    BATCH_GRADING,
    BATCH_REGISTERED,
    KIND_ARBITRATION,
    KIND_REVIEW,
    REASON_BASE_PAIR_BROKEN,
    REASON_RECUSAL_ADDED,
    GradingSpecError,
    GradingState,
    ItemRule,
    check_publication_basis,
    digest_payload,
    grade_report,
    normalize_scores,
    rules_digest,
    strict_int_score,
    work_projection,
)
from .service import ClassroomService, ServiceError
from .storage import EventStore

# ---------------------------------------------------------------------------
# 拒绝原因码（同时写入 *.rejected.jsonl 审计日志）
# ---------------------------------------------------------------------------

ERR_BATCH_EXISTS = "GRADING_BATCH_ALREADY_REGISTERED"
ERR_BATCH_UNKNOWN = "GRADING_BATCH_UNKNOWN"
ERR_BATCH_NOT_GRADING = "GRADING_BATCH_NOT_STARTED"
ERR_BATCH_STARTED = "GRADING_BATCH_ALREADY_STARTED"
ERR_CLASSROOM_NOT_LOCKED = "CLASSROOM_NOT_LOCKED"
ERR_WORK_UNKNOWN = "GRADING_WORK_UNKNOWN"
ERR_WORK_DUPLICATE = "GRADING_WORK_DUPLICATE"
ERR_WORK_SPEC_INVALID = "GRADING_WORK_SPEC_INVALID"
ERR_ITEM_RULE_INVALID = "GRADING_ITEM_RULE_INVALID"
ERR_RECUSAL_INVALID = "GRADING_RECUSAL_INVALID"
ERR_REVIEWERS_SAME = "GRADING_REVIEWERS_MUST_DIFFER"
ERR_AUTHOR_CONFLICT = "GRADING_AUTHOR_CANNOT_PARTICIPATE"
ERR_RECUSAL_CONFLICT = "GRADING_RECUSAL_CONFLICT"
ERR_REVIEW_ALREADY_ASSIGNED = "GRADING_REVIEWERS_ALREADY_ASSIGNED"
ERR_SLOT_FILLED = "GRADING_REVIEW_SLOT_ALREADY_FILLED"
ERR_NO_SUBSTITUTE_NEEDED = "GRADING_NO_SUBSTITUTE_NEEDED"
ERR_APPOINTMENT_UNKNOWN = "GRADING_APPOINTMENT_UNKNOWN"
ERR_APPOINTMENT_KIND = "GRADING_APPOINTMENT_KIND_MISMATCH"
ERR_ACTOR_MISMATCH = "GRADING_ACTOR_MISMATCH"
ERR_APPOINTMENT_INVALID = "GRADING_APPOINTMENT_INVALIDATED"
ERR_REVIEW_DUPLICATE = "GRADING_REVIEW_ALREADY_SUBMITTED"
ERR_SCORE_INVALID = "GRADING_SCORE_INVALID"
ERR_PAIR_INCOMPLETE = "GRADING_SCORE_PAIR_INCOMPLETE"
ERR_NO_DISPUTE = "GRADING_NO_DISPUTED_ITEM"
ERR_ARB_ALREADY_ASSIGNED = "GRADING_ARBITRATION_ALREADY_ASSIGNED"
ERR_ARB_CONFLICT = "GRADING_ARBITRATOR_CONFLICT"
ERR_ARB_DUPLICATE = "GRADING_ARBITRATION_ALREADY_SUBMITTED"
ERR_ARB_BASE_STALE = "GRADING_ARBITRATION_BASE_STALE"
ERR_NOT_FINAL = "GRADING_SCORES_NOT_FINAL"
ERR_PUB_UNKNOWN = "GRADING_PUBLICATION_UNKNOWN"
ERR_NOT_AUTHOR = "GRADING_AUTHOR_ONLY"
ERR_PUB_STOPPED = "GRADING_PUBLICATION_STOPPED"


def _serialized(method):
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapper


def _nonempty_str(value, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise GradingSpecError(f"{name} 必须是非空字符串", {"field": name})
    return value


class GradebookCoordinator:
    """评阅流程协调器：事件日志是唯一权威状态，所有命令串行原子落盘。"""

    def __init__(self, store: EventStore, classroom_factory):
        """classroom_factory(classroom_id) -> ClassroomService（登记时核对锁定）。"""
        self.store = store
        self._classroom_factory = classroom_factory
        self._lock = threading.RLock()
        self._log: list[Event] = []
        self._effects: list[Event] = []      # 展开后的内部事件（重放/编号用）
        self._state = GradingState()
        self._classrooms: dict[str, ClassroomService] = {}
        self._classroom_stamps: dict[str, object] = {}
        self._reload()

    # ------------------------------------------------------------------
    # 重放与原子落盘（与 MakeupCoordinator 同一机制）
    # ------------------------------------------------------------------

    def _reload(self) -> None:
        for event in self.store.load():
            self._apply(event)

    def _apply(self, event: Event) -> None:
        if isinstance(event, CourseTransaction):
            self._log.append(event)
            for inner in event.effects:
                self._apply(event_from_dict(inner))
            return
        self._effects.append(event)
        self._apply_effect(event)

    def _apply_effect(self, event: Event) -> None:
        """把一条内部事件应用到内存状态；重放与命令执行共用同一段逻辑。"""
        state = self._state
        name = type(event).__name__

        if name == "GradingBatchRegistered":
            items = [dict(it) for it in event.items]
            batch = {
                "batch_id": event.batch_id,
                "classroom_id": event.classroom_id,
                "registrar_id": event.registrar_id,
                "status": BATCH_REGISTERED,
                "items": items,
                "works": [],
                "rule_digest": None,
                "registered_wall": event.wall_at,
                "started_wall": None,
            }
            state.batches[event.batch_id] = batch
            for raw_work in event.works:
                work = dict(raw_work)
                work["batch_id"] = event.batch_id
                state.works[work["work_id"]] = work
                batch["works"].append(work["work_id"])
            return

        if name == "GradingBatchStarted":
            batch = state.batches[event.batch_id]
            batch["status"] = BATCH_GRADING
            batch["rule_digest"] = event.rule_digest
            batch["started_wall"] = event.wall_at
            return

        if name == "RecusalChanged":
            state.recusals[(event.person_id, event.author_id)] = bool(event.active)
            state.recusal_history.append(
                {
                    "event_id": event.event_id,
                    "wall_at": event.wall_at,
                    "person_id": event.person_id,
                    "author_id": event.author_id,
                    "active": bool(event.active),
                }
            )
            return

        if name == "ReviewAppointmentMade":
            state.next_review_seq = max(state.next_review_seq, event.seq)
            state.appointments[event.appointment_id] = {
                "id": event.appointment_id,
                "kind": KIND_REVIEW,
                "work_id": event.work_id,
                "person_id": event.reviewer_id,
                "slot": event.slot,
                "seq": event.seq,
                "status": APPT_ACTIVE,
                "reason_code": None,
                "reason_detail": None,
                "wall_at": event.wall_at,
                "event_id": event.event_id,
            }
            return

        if name == "ReviewScoreSubmitted":
            state.review_scores[event.appointment_id] = {
                "scores": {s["item_id"]: int(s["score"]) for s in event.scores},
                "digest": event.score_digest,
                "event_id": event.event_id,
                "wall_at": event.wall_at,
            }
            return

        if name == "ArbitrationAppointmentMade":
            state.next_arb_seq = max(state.next_arb_seq, event.seq)
            state.appointments[event.arbitration_id] = {
                "id": event.arbitration_id,
                "kind": KIND_ARBITRATION,
                "work_id": event.work_id,
                "person_id": event.arbitrator_id,
                "slot": None,
                "seq": event.seq,
                "status": APPT_ACTIVE,
                "reason_code": None,
                "reason_detail": None,
                "wall_at": event.wall_at,
                "event_id": event.event_id,
            }
            state.arbitrations[event.arbitration_id] = {
                "arbitration_id": event.arbitration_id,
                "work_id": event.work_id,
                "arbitrator_id": event.arbitrator_id,
                "pair_token": event.pair_token,
                "pair_appointment_ids": list(event.pair_appointment_ids),
                "pair_sheets": [dict(s) for s in event.pair_sheets],
                "disputed_items": list(event.disputed_items),
                "submission": None,
            }
            return

        if name == "ArbitrationSubmitted":
            arb = state.arbitrations[event.arbitration_id]
            arb["submission"] = {
                "scores": {s["item_id"]: int(s["score"]) for s in event.scores},
                "pair_token": event.pair_token,
                "digest": event.score_digest,
                "event_id": event.event_id,
                "wall_at": event.wall_at,
            }
            return

        if name == "AppointmentInvalidated":
            appt = state.appointments[event.appointment_id]
            appt["status"] = APPT_INVALIDATED
            appt["reason_code"] = event.reason_code
            appt["reason_detail"] = dict(event.detail)
            appt["invalid_wall"] = event.wall_at
            return

        if name == "GradePublished":
            state.next_publication_seq = max(
                state.next_publication_seq,
                int(event.publication_id.split("-", 1)[1]),
            )
            state.publications[event.publication_id] = {
                "publication_id": event.publication_id,
                "work_id": event.work_id,
                "batch_id": event.batch_id,
                "registrar_id": event.registrar_id,
                "item_scores": [dict(s) for s in event.item_scores],
                "total": int(event.total),
                "basis": [dict(b) for b in event.basis],
                "basis_refs": [dict(r) for r in event.basis_refs],
                "report_digest": event.report_digest,
                "event_id": event.event_id,
                "wall_at": event.wall_at,
            }
            return

        raise ServiceError(
            "GRADING_LOG_CORRUPT",
            f"评阅日志中出现未知事件 {name}",
        )

    def _next_id(self, offset: int = 0) -> int:
        return len(self._effects) + offset + 1

    def _next_review_seq(self) -> int:
        return self._state.next_review_seq + 1

    def _next_arb_seq(self) -> int:
        return self._state.next_arb_seq + 1

    def _next_publication_seq(self) -> int:
        return self._state.next_publication_seq + 1

    def _record(self, command: str, effects: list[Event], wall_at: int = 0) -> None:
        """把一批效果作为一行原子批次落盘，成功后应用到内存。"""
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

    def _error(
        self,
        command: str,
        code: str,
        message: str,
        details: dict | None = None,
        wall_now: int = 0,
    ) -> None:
        err = ServiceError(code, message, details)
        self._reject(command, err, wall_now)
        raise err

    # ------------------------------------------------------------------
    # 课堂定位（登记前置：课堂必须已锁定）
    # ------------------------------------------------------------------

    def _classroom_store_path(self, classroom_id: str) -> str:
        return os.path.join(
            os.path.dirname(os.path.abspath(self.store.path)),
            f"{classroom_id}.events.jsonl",
        )

    def _classroom(self, classroom_id: str) -> ClassroomService:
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
        if classroom_id in self._classrooms:
            return self._classroom(classroom_id)
        if os.path.exists(self._classroom_store_path(classroom_id)):
            return self._classroom(classroom_id)
        return None

    def _require_locked_classroom(self, classroom_id: str, wall_now: int) -> None:
        room = self._existing_classroom(classroom_id)
        if room is None or not room.locked:
            self._error(
                "register_batch",
                ERR_CLASSROOM_NOT_LOCKED,
                f"课堂 {classroom_id} 尚未锁定，不能登记评阅批次",
                {"classroom_id": classroom_id},
                wall_now,
            )

    # ------------------------------------------------------------------
    # 基础查询辅助
    # ------------------------------------------------------------------

    def _batch(self, batch_id: str) -> dict:
        batch = self._state.batches.get(batch_id)
        if batch is None:
            raise ServiceError(
                ERR_BATCH_UNKNOWN,
                f"未知评阅批次 {batch_id}",
                {"batch_id": batch_id},
            )
        return batch

    def _work(self, work_id: str) -> dict:
        work = self._state.works.get(work_id)
        if work is None:
            raise ServiceError(
                ERR_WORK_UNKNOWN,
                f"未知作业 {work_id}",
                {"work_id": work_id},
            )
        return work

    def _appointment(self, appointment_id: str) -> dict:
        appt = self._state.appointments.get(appointment_id)
        if appt is None:
            raise ServiceError(
                ERR_APPOINTMENT_UNKNOWN,
                f"未知指派 {appointment_id}",
                {"appointment_id": appointment_id},
            )
        return appt

    def _check_person_vs_authors(
        self, person_id: str, work: dict, *, command: str, wall_now: int
    ) -> None:
        """作者本人与有效回避关系都不得参与该作业（评阅/仲裁共用）。"""
        if person_id in work["authors"]:
            self._error(
                command,
                ERR_AUTHOR_CONFLICT,
                "作者不能评阅或仲裁自己（含多作者之一）的作业",
                {"person_id": person_id, "work_id": work["work_id"],
                 "authors": list(work["authors"])},
                wall_now,
            )
        blocked = [
            author_id
            for author_id in work["authors"]
            if self._state.active_recusal(person_id, author_id)
        ]
        if blocked:
            self._error(
                command,
                ERR_RECUSAL_CONFLICT,
                "该人与作业某位作者存在有效回避关系，不能指派",
                {"person_id": person_id, "work_id": work["work_id"],
                 "blocked_authors": blocked},
                wall_now,
            )

    # ------------------------------------------------------------------
    # 教务：登记批次 / 开始评阅
    # ------------------------------------------------------------------

    @_serialized
    def register_batch(
        self,
        registrar_id: str,
        classroom_id: str,
        batch_id: str,
        assignments: list[dict],
        items: list[dict],
        *,
        wall_now: int = 0,
    ) -> dict:
        """为已锁定课堂登记一批作业与评分规则（整数满分 + 允许分差）。"""
        with self._lock:
            registrar_id = _nonempty_str(registrar_id, "registrar_id")
            batch_id = _nonempty_str(batch_id, "batch_id")
            classroom_id = _nonempty_str(classroom_id, "classroom_id")
            if batch_id in self._state.batches:
                self._error(
                    "register_batch", ERR_BATCH_EXISTS,
                    f"评阅批次 {batch_id} 已登记",
                    {"batch_id": batch_id}, wall_now,
                )
            self._require_locked_classroom(classroom_id, wall_now)

            try:
                rules = [ItemRule.from_any(it) for it in items]
            except GradingSpecError as exc:
                self._error(
                    "register_batch", ERR_ITEM_RULE_INVALID, exc.message,
                    exc.details, wall_now,
                )
            item_ids = [r.item_id for r in rules]
            if len(set(item_ids)) != len(item_ids):
                self._error(
                    "register_batch", ERR_ITEM_RULE_INVALID,
                    "同一批次内评分项编号重复",
                    {"item_ids": item_ids}, wall_now,
                )
            if not rules:
                self._error(
                    "register_batch", ERR_ITEM_RULE_INVALID,
                    "每批至少配置一个评分项", wall_now=wall_now,
                )

            if not isinstance(assignments, (list, tuple)) or not assignments:
                self._error(
                    "register_batch", ERR_WORK_SPEC_INVALID,
                    "批次必须包含至少一份作业", wall_now=wall_now,
                )

            works: list[dict] = []
            seen_work_ids: set[str] = set()
            work_seq = len(self._state.works)
            for index, raw in enumerate(assignments, start=1):
                try:
                    work_id = _nonempty_str(raw["work_id"], "work_id")
                    body = raw["body"]
                    authors = raw["authors"]
                except (KeyError, TypeError, GradingSpecError) as exc:
                    self._error(
                        "register_batch", ERR_WORK_SPEC_INVALID,
                        "作业条目必须包含 work_id、authors、body",
                        {"index": index, "error": str(exc)}, wall_now,
                    )
                if work_id in seen_work_ids or work_id in self._state.works:
                    self._error(
                        "register_batch", ERR_WORK_DUPLICATE,
                        "作业编号在评阅日志中重复",
                        {"work_id": work_id}, wall_now,
                    )
                seen_work_ids.add(work_id)
                if not isinstance(authors, (list, tuple)) or not authors:
                    self._error(
                        "register_batch", ERR_WORK_SPEC_INVALID,
                        "每份作业必须有至少一位作者",
                        {"work_id": work_id}, wall_now,
                    )
                author_ids: list[str] = []
                for author in authors:
                    aid = _nonempty_str(author, "author")
                    if aid in author_ids:
                        self._error(
                            "register_batch", ERR_WORK_SPEC_INVALID,
                            "同一作业的作者编号重复",
                            {"work_id": work_id, "author_id": aid}, wall_now,
                        )
                    author_ids.append(aid)
                if not isinstance(body, str) or not body.strip():
                    self._error(
                        "register_batch", ERR_WORK_SPEC_INVALID,
                        "作业正文必须是已去身份的非空文本",
                        {"work_id": work_id}, wall_now,
                    )
                work_seq += 1
                works.append(
                    {
                        "work_id": work_id,
                        "anon_code": f"ANON-{work_seq:04d}",
                        "authors": tuple(author_ids),
                        "body": body,
                    }
                )

            event = GradingBatchRegistered(
                event_id=self._next_id(),
                wall_at=wall_now,
                batch_id=batch_id,
                classroom_id=classroom_id,
                registrar_id=registrar_id,
                works=tuple(works),
                items=tuple(r.to_dict() for r in rules),
            )
            self._record("register_batch", [event], wall_now)
            return self.batch_status(batch_id)

    @_serialized
    def start_batch(self, registrar_id: str, batch_id: str, *, wall_now: int = 0) -> dict:
        """批次开始评阅：此后作业、作者与评分规则固定，可指派评阅人。"""
        with self._lock:
            _nonempty_str(registrar_id, "registrar_id")
            batch = self._batch(batch_id)
            if batch["status"] == BATCH_GRADING:
                self._error(
                    "start_batch", ERR_BATCH_STARTED,
                    f"批次 {batch_id} 已经开始评阅",
                    {"batch_id": batch_id}, wall_now,
                )
            digest = rules_digest(batch["items"])
            event = GradingBatchStarted(
                event_id=self._next_id(),
                wall_at=wall_now,
                batch_id=batch_id,
                registrar_id=registrar_id,
                rule_digest=digest,
            )
            self._record("start_batch", [event], wall_now)
            return self.batch_status(batch_id)

    # ------------------------------------------------------------------
    # 教务：回避关系登记/撤销 + 级联失效
    # ------------------------------------------------------------------

    def _cascade_invalidation_events(
        self, person_id: str, author_id: str, wall_now: int
    ) -> list[AppointmentInvalidated]:
        """计算新增回避导致的全部指派失效（含仲裁评分对断裂的连带作废）。"""
        state = self._state
        affected_works = {
            wid for wid, work in state.works.items() if author_id in work["authors"]
        }
        invalidated: dict[str, tuple[str, dict]] = {}

        # 1) 该人在涉及作者的作业上持有的全部生效指派（评阅或仲裁）。
        for appt in state.appointments.values():
            if appt["status"] != APPT_ACTIVE:
                continue
            if appt["person_id"] != person_id:
                continue
            if appt["work_id"] not in affected_works:
                continue
            invalidated[appt["id"]] = (
                REASON_RECUSAL_ADDED,
                {"person_id": person_id, "author_id": author_id},
            )

        # 2) 仲裁的依据评分对中任一评阅指派失效 -> 该仲裁连带作废。
        for arb in state.arbitrations.values():
            arb_id = arb["arbitration_id"]
            appt = state.appointments.get(arb_id)
            if appt is None or appt["status"] != APPT_ACTIVE or arb_id in invalidated:
                continue
            broken = [
                pid
                for pid in arb["pair_appointment_ids"]
                if pid in invalidated
                or state.appointments.get(pid) is None
                or state.appointments[pid]["status"] != APPT_ACTIVE
            ]
            if broken:
                invalidated[arb_id] = (
                    REASON_BASE_PAIR_BROKEN,
                    {
                        "pair_token": arb["pair_token"],
                        "broken_appointment_ids": broken,
                        "trigger_person_id": person_id,
                        "author_id": author_id,
                    },
                )

        events: list[AppointmentInvalidated] = []
        for appt_id in sorted(invalidated):
            reason, detail = invalidated[appt_id]
            appt = state.appointments[appt_id]
            events.append(
                AppointmentInvalidated(
                    event_id=self._next_id(len(events) + 1),
                    wall_at=wall_now,
                    appointment_id=appt_id,
                    work_id=appt["work_id"],
                    kind=appt["kind"],
                    reason_code=reason,
                    detail=detail,
                )
            )
        return events

    @_serialized
    def set_recusal(
        self,
        registrar_id: str,
        person_id: str,
        author_id: str,
        active: bool,
        *,
        wall_now: int = 0,
    ) -> dict:
        """登记/撤销某人与某位作者的回避关系（随时可操作）。

        登记为有效时，同一条原子批次内立即失效所有涉及指派及其连带仲裁；
        撤销只改变未来指派资格，不恢复任何已失效指派/评分/裁决。
        """
        with self._lock:
            _nonempty_str(registrar_id, "registrar_id")
            try:
                person_id = _nonempty_str(person_id, "person_id")
                author_id = _nonempty_str(author_id, "author_id")
                if not isinstance(active, bool):
                    raise GradingSpecError("active 必须是布尔值")
            except GradingSpecError as exc:
                self._error(
                    "set_recusal", ERR_RECUSAL_INVALID, exc.message,
                    exc.details, wall_now,
                )
            # 作者尚未登记作业时也允许先登记回避：关系留在状态中，
            # 后续登记/指派涉及该作者时由指派校验与级联失效自然生效。

            change = RecusalChanged(
                event_id=self._next_id(),
                wall_at=wall_now,
                person_id=person_id,
                author_id=author_id,
                active=active,
            )
            effects: list[Event] = [change]
            if active:
                effects.extend(
                    self._cascade_invalidation_events(person_id, author_id, wall_now)
                )
            self._record("set_recusal", effects, wall_now)

            newly_invalidated = [
                {
                    "appointment_id": ev.appointment_id,
                    "kind": ev.kind,
                    "work_id": ev.work_id,
                    "reason_code": ev.reason_code,
                    "detail": dict(ev.detail),
                }
                for ev in effects[1:]
            ]
            return {
                "recusal": {
                    "person_id": person_id,
                    "author_id": author_id,
                    "active": active,
                },
                "invalidated_appointments": newly_invalidated,
                "recusals": self.recusals(),
            }

    def recusals(self) -> list[dict]:
        """当前有效回避关系（教务视图）。"""
        with self._lock:
            return [
                {"person_id": pid, "author_id": aid}
                for (pid, aid), active in sorted(self._state.recusals.items())
                if active
            ]

    # ------------------------------------------------------------------
    # 教务：指派两名评阅人 / 指派替补 / 指派仲裁人
    # ------------------------------------------------------------------

    @_serialized
    def assign_reviewers(
        self,
        registrar_id: str,
        work_id: str,
        reviewer_a: str,
        reviewer_b: str,
        *,
        wall_now: int = 0,
    ) -> dict:
        """为一份作业一次指派两名不同评阅人（各占槽位 1/2）。"""
        with self._lock:
            _nonempty_str(registrar_id, "registrar_id")
            work = self._work(work_id)
            batch = self._batch(work["batch_id"])
            if batch["status"] != BATCH_GRADING:
                self._error(
                    "assign_reviewers", ERR_BATCH_NOT_GRADING,
                    "批次尚未开始评阅，不能指派评阅人",
                    {"batch_id": batch["batch_id"], "status": batch["status"]},
                    wall_now,
                )
            reviewer_a = _nonempty_str(reviewer_a, "reviewer_a")
            reviewer_b = _nonempty_str(reviewer_b, "reviewer_b")
            if reviewer_a == reviewer_b:
                self._error(
                    "assign_reviewers", ERR_REVIEWERS_SAME,
                    "一份作业的两名评阅人必须是不同的人",
                    {"work_id": work_id, "reviewer_id": reviewer_a}, wall_now,
                )
            if self._state.review_appointments_of(work_id):
                self._error(
                    "assign_reviewers", ERR_REVIEW_ALREADY_ASSIGNED,
                    "该作业已有评阅指派；失效槽位请用 assign_substitute_reviewer 派替补",
                    {"work_id": work_id}, wall_now,
                )
            self._check_person_vs_authors(
                reviewer_a, work, command="assign_reviewers", wall_now=wall_now
            )
            self._check_person_vs_authors(
                reviewer_b, work, command="assign_reviewers", wall_now=wall_now
            )

            seq_a = self._next_review_seq()
            seq_b = seq_a + 1
            id_a, id_b = f"RA-{seq_a}", f"RA-{seq_b}"
            event_a = ReviewAppointmentMade(
                event_id=self._next_id(),
                wall_at=wall_now,
                appointment_id=id_a,
                batch_id=work["batch_id"],
                work_id=work_id,
                reviewer_id=reviewer_a,
                slot=1,
                seq=seq_a,
            )
            event_b = ReviewAppointmentMade(
                event_id=self._next_id(1),
                wall_at=wall_now,
                appointment_id=id_b,
                batch_id=work["batch_id"],
                work_id=work_id,
                reviewer_id=reviewer_b,
                slot=2,
                seq=seq_b,
            )
            self._record("assign_reviewers", [event_a, event_b], wall_now)
            return self.work_status(work_id)

    @_serialized
    def assign_substitute_reviewer(
        self,
        registrar_id: str,
        work_id: str,
        reviewer_id: str,
        slot: int | None = None,
        *,
        wall_now: int = 0,
    ) -> dict:
        """为失效（或空缺）的评阅槽位指派替补，产生全新指派编号。"""
        with self._lock:
            _nonempty_str(registrar_id, "registrar_id")
            work = self._work(work_id)
            batch = self._batch(work["batch_id"])
            if batch["status"] != BATCH_GRADING:
                self._error(
                    "assign_substitute_reviewer", ERR_BATCH_NOT_GRADING,
                    "批次尚未开始评阅",
                    {"batch_id": batch["batch_id"]}, wall_now,
                )
            reviewer_id = _nonempty_str(reviewer_id, "reviewer_id")

            target_slot: int | None = None
            if slot is not None:
                if slot not in (1, 2) or not isinstance(slot, int) or isinstance(slot, bool):
                    self._error(
                        "assign_substitute_reviewer", ERR_SCORE_INVALID,
                        "评阅槽位只能是 1 或 2",
                        {"slot": slot}, wall_now,
                    )
                current = self._state.slot_current(work_id, slot)
                if current is not None and current["status"] == APPT_ACTIVE:
                    self._error(
                        "assign_substitute_reviewer", ERR_SLOT_FILLED,
                        f"槽位 {slot} 的指派仍有效，无需替补",
                        {"work_id": work_id, "slot": slot,
                         "appointment_id": current["id"]}, wall_now,
                    )
                target_slot = slot
            else:
                for candidate_slot in (1, 2):
                    current = self._state.slot_current(work_id, candidate_slot)
                    if current is None or current["status"] == APPT_INVALIDATED:
                        target_slot = candidate_slot
                        break
                if target_slot is None:
                    self._error(
                        "assign_substitute_reviewer", ERR_NO_SUBSTITUTE_NEEDED,
                        "两个评阅槽位都有有效指派，无需替补",
                        {"work_id": work_id}, wall_now,
                    )

            # 另一个槽位当前有效的评阅人必须与替补不同。
            other_slot = 2 if target_slot == 1 else 1
            other = self._state.slot_current(work_id, other_slot)
            if (
                other is not None
                and other["status"] == APPT_ACTIVE
                and other["person_id"] == reviewer_id
            ):
                self._error(
                    "assign_substitute_reviewer", ERR_REVIEWERS_SAME,
                    "替补不能与另一名在任评阅人相同",
                    {"work_id": work_id, "slot": other_slot,
                     "reviewer_id": reviewer_id}, wall_now,
                )
            self._check_person_vs_authors(
                reviewer_id, work,
                command="assign_substitute_reviewer", wall_now=wall_now,
            )

            seq = self._next_review_seq()
            appointment_id = f"RA-{seq}"
            event = ReviewAppointmentMade(
                event_id=self._next_id(),
                wall_at=wall_now,
                appointment_id=appointment_id,
                batch_id=work["batch_id"],
                work_id=work_id,
                reviewer_id=reviewer_id,
                slot=target_slot,
                seq=seq,
            )
            self._record("assign_substitute_reviewer", [event], wall_now)
            return {
                "appointment_id": appointment_id,
                "work_id": work_id,
                "slot": target_slot,
                "reviewer_id": reviewer_id,
                "work": self.work_status(work_id),
            }

    @_serialized
    def assign_arbitrator(
        self,
        registrar_id: str,
        work_id: str,
        arbitrator_id: str,
        *,
        wall_now: int = 0,
    ) -> dict:
        """在两份有效评分齐备且存在超差项时，为当前评分对指派一名仲裁人。"""
        with self._lock:
            _nonempty_str(registrar_id, "registrar_id")
            arbitrator_id = _nonempty_str(arbitrator_id, "arbitrator_id")
            work = self._work(work_id)
            proj = work_projection(self._state, work_id)
            if proj["pair_token"] is None:
                self._error(
                    "assign_arbitrator", ERR_PAIR_INCOMPLETE,
                    "两名评阅人的有效评分齐备后才能指派仲裁",
                    {"work_id": work_id, "pending_slots": [
                        s["slot"] for s in proj["slots"].values()
                        if not s["score_adopted"]
                    ]},
                    wall_now,
                )
            disputed = proj["disputed_items"]
            if not disputed:
                self._error(
                    "assign_arbitrator", ERR_NO_DISPUTE,
                    "所有评分项分差均不超过允许值，按平均分取整即可，无需仲裁",
                    {"work_id": work_id}, wall_now,
                )
            token = proj["pair_token"]
            for arb in self._state.arbitrations.values():
                appt = self._state.appointments.get(arb["arbitration_id"])
                if (
                    arb["work_id"] == work_id
                    and arb["pair_token"] == token
                    and appt is not None
                    and appt["status"] == APPT_ACTIVE
                ):
                    self._error(
                        "assign_arbitrator", ERR_ARB_ALREADY_ASSIGNED,
                        "该评分对已有生效中的仲裁指派",
                        {"work_id": work_id, "pair_token": token,
                         "arbitration_id": arb["arbitration_id"]},
                        wall_now,
                    )

            self._check_person_vs_authors(
                arbitrator_id, work, command="assign_arbitrator", wall_now=wall_now
            )
            ever_reviewers = self._state.reviewers_ever(work_id)
            if arbitrator_id in ever_reviewers:
                self._error(
                    "assign_arbitrator", ERR_ARB_CONFLICT,
                    "该作业的评阅人（含被替换者）不能仲裁同一份作业",
                    {"work_id": work_id, "arbitrator_id": arbitrator_id,
                     "reviewers": sorted(ever_reviewers)},
                    wall_now,
                )

            sheets = proj["pair"]["sheets"]
            pair_appointment_ids = tuple(s["appointment_id"] for s in sheets)
            pair_sheets = tuple(
                {"appointment_id": s["appointment_id"], "scores": dict(s["scores"])}
                for s in sheets
            )
            seq = self._next_arb_seq()
            arbitration_id = f"AR-{seq}"
            event = ArbitrationAppointmentMade(
                event_id=self._next_id(),
                wall_at=wall_now,
                arbitration_id=arbitration_id,
                work_id=work_id,
                arbitrator_id=arbitrator_id,
                pair_token=token,
                pair_appointment_ids=pair_appointment_ids,
                pair_sheets=pair_sheets,
                disputed_items=tuple(disputed),
                seq=seq,
            )
            self._record("assign_arbitrator", [event], wall_now)
            return {
                "arbitration_id": arbitration_id,
                "work_id": work_id,
                "arbitrator_id": arbitrator_id,
                "pair_token": token,
                "disputed_items": list(disputed),
                "arbitration_view": self.arbitration_view(arbitrator_id, arbitration_id),
            }

    # ------------------------------------------------------------------
    # 评阅人：匿名任务视图与提交
    # ------------------------------------------------------------------

    def review_view(self, reviewer_id: str, appointment_id: str) -> dict:
        """评阅人查看分给自己的匿名作业与评分规则（不含作者/他人信息）。"""
        with self._lock:
            reviewer_id = _nonempty_str(reviewer_id, "reviewer_id")
            appt = self._appointment(appointment_id)
            if appt["kind"] != KIND_REVIEW:
                raise ServiceError(
                    ERR_APPOINTMENT_KIND,
                    "该指派不是评阅指派",
                    {"appointment_id": appointment_id},
                )
            if appt["person_id"] != reviewer_id:
                raise ServiceError(
                    ERR_ACTOR_MISMATCH,
                    "该评阅指派不属于当前调用身份",
                    {"appointment_id": appointment_id},
                )
            work = self._work(appt["work_id"])
            batch = self._batch(work["batch_id"])
            submission = self._state.review_scores.get(appointment_id)
            return {
                "schema": "grading-review-task/1",
                "appointment_id": appointment_id,
                "slot": appt["slot"],
                "status": appt["status"],
                "anon_code": work["anon_code"],
                "body": work["body"],
                "items": [dict(it) for it in batch["items"]],
                "submitted": submission is not None,
                "submitted_scores": (
                    dict(submission["scores"]) if submission else None
                ),
            }

    def reviewer_tasks(self, reviewer_id: str) -> list[dict]:
        """评阅人名下全部指派（含已失效状态与是否已交），按指派序号排列。"""
        with self._lock:
            reviewer_id = _nonempty_str(reviewer_id, "reviewer_id")
            appt_ids = [
                appt["id"]
                for appt in self._state.appointments.values()
                if appt["kind"] == KIND_REVIEW and appt["person_id"] == reviewer_id
            ]
            return [self.review_view(reviewer_id, aid) for aid in sorted(appt_ids,
                                                                         key=lambda x: self._state.appointments[x]["seq"])]

    @_serialized
    def submit_review(
        self,
        reviewer_id: str,
        appointment_id: str,
        scores: dict | list,
        *,
        wall_now: int = 0,
    ) -> dict:
        """对一条有效评阅指派提交一份完整的整数分项评分（每指派至多一次）。"""
        with self._lock:
            reviewer_id = _nonempty_str(reviewer_id, "reviewer_id")
            appt = self._appointment(appointment_id)
            command = "submit_review"
            if appt["kind"] != KIND_REVIEW:
                self._error(
                    command, ERR_APPOINTMENT_KIND,
                    "该指派不是评阅指派", {"appointment_id": appointment_id}, wall_now,
                )
            if appt["person_id"] != reviewer_id:
                self._error(
                    command, ERR_ACTOR_MISMATCH,
                    "不能替其他评阅人提交评分",
                    {"appointment_id": appointment_id}, wall_now,
                )
            if appt["status"] != APPT_ACTIVE:
                # 关键：指派一旦失效（如新增回避），即使教务已派替补、
                # 即使这是同一评阅人对新指派，旧编号的迟到提交也一律拒绝。
                self._error(
                    command, ERR_APPOINTMENT_INVALID,
                    "该评阅指派已失效，其评分不能再提交或继续采用",
                    {"appointment_id": appointment_id, "work_id": appt["work_id"],
                     "reason_code": appt.get("reason_code"),
                     "detail": appt.get("reason_detail")},
                    wall_now,
                )
            if appointment_id in self._state.review_scores:
                self._error(
                    command, ERR_REVIEW_DUPLICATE,
                    "每条有效评阅指派只能提交一份评分",
                    {"appointment_id": appointment_id}, wall_now,
                )
            work = self._work(appt["work_id"])
            # 提交时刻再守一次回避（正常情况下级联已使指派失效）。
            self._check_person_vs_authors(
                reviewer_id, work, command=command, wall_now=wall_now
            )
            rules = {it["item_id"]: ItemRule.from_any(it)
                     for it in self._batch(work["batch_id"])["items"]}
            try:
                raw_scores = normalize_scores(scores)
            except GradingSpecError as exc:
                self._error(command, ERR_SCORE_INVALID, exc.message, exc.details, wall_now)
            if set(raw_scores) != set(rules):
                self._error(
                    command, ERR_SCORE_INVALID,
                    "评分必须完整覆盖全部评分项，且不能包含未知项",
                    {"expected_item_ids": sorted(rules),
                     "got_item_ids": sorted(raw_scores)},
                    wall_now,
                )
            ordered: list[dict] = []
            for item_id in rules:  # 按批次规则顺序
                rule = rules[item_id]
                try:
                    value = strict_int_score(
                        raw_scores[item_id], item_id=item_id, max_score=rule.max_score
                    )
                except GradingSpecError as exc:
                    self._error(command, ERR_SCORE_INVALID, exc.message,
                                exc.details, wall_now)
                ordered.append({"item_id": item_id, "score": value})

            digest = self._score_digest(appointment_id, ordered)
            event = ReviewScoreSubmitted(
                event_id=self._next_id(),
                wall_at=wall_now,
                appointment_id=appointment_id,
                work_id=work["work_id"],
                reviewer_id=reviewer_id,
                scores=tuple(ordered),
                score_digest=digest,
            )
            self._record(command, [event], wall_now)
            proj = work_projection(self._state, work["work_id"])
            return {
                "appointment_id": appointment_id,
                "work_id": work["work_id"],
                "anon_code": work["anon_code"],
                "submitted": True,
                "score_digest": digest,
                "pair_ready": proj["pair_token"] is not None,
                "disputed_items": proj["disputed_items"],
            }

    @staticmethod
    def _score_digest(appointment_id: str, ordered_scores: list[dict]) -> str:
        return digest_payload(
            {
                "schema": "grading-score/1",
                "appointment_id": appointment_id,
                "scores": ordered_scores,
            }
        )

    # ------------------------------------------------------------------
    # 仲裁人：匿名两份评分视图与裁决提交（令牌绑定那一对）
    # ------------------------------------------------------------------

    def arbitration_view(self, arbitrator_id: str, arbitration_id: str) -> dict:
        """仲裁人查看匿名正文 + 当时那一对匿名评分 + 超差项与令牌。"""
        with self._lock:
            arbitrator_id = _nonempty_str(arbitrator_id, "arbitrator_id")
            appt = self._appointment(arbitration_id)
            if appt["kind"] != KIND_ARBITRATION:
                raise ServiceError(
                    ERR_APPOINTMENT_KIND,
                    "该指派不是仲裁指派",
                    {"arbitration_id": arbitration_id},
                )
            if appt["person_id"] != arbitrator_id:
                raise ServiceError(
                    ERR_ACTOR_MISMATCH,
                    "该仲裁指派不属于当前调用身份",
                    {"arbitration_id": arbitration_id},
                )
            if appt["status"] != APPT_ACTIVE:
                raise ServiceError(
                    ERR_APPOINTMENT_INVALID,
                    "该仲裁指派已失效（所依据的评分对可能已变化）",
                    {"arbitration_id": arbitration_id,
                     "reason_code": appt.get("reason_code"),
                     "detail": appt.get("reason_detail")},
                )
            arb = self._state.arbitrations[arbitration_id]
            work = self._work(arb["work_id"])
            batch = self._batch(work["batch_id"])
            rules_by_id = {it["item_id"]: it for it in batch["items"]}
            # 两份评分只以「评分单 1/2」出现，绝不带评阅人身份或指派编号。
            sheets = [
                {
                    "sheet": index + 1,
                    "scores": {
                        item_id: sheet["scores"][item_id]
                        for item_id in rules_by_id
                    },
                }
                for index, sheet in enumerate(arb["pair_sheets"])
            ]
            submission = arb.get("submission")
            return {
                "schema": "grading-arbitration-task/1",
                "arbitration_id": arbitration_id,
                "anon_code": work["anon_code"],
                "body": work["body"],
                "items": [dict(it) for it in batch["items"]],
                "pair_token": arb["pair_token"],
                "score_sheets": sheets,
                "disputed_items": list(arb["disputed_items"]),
                "submitted": submission is not None,
                "submitted_scores": (
                    dict(submission["scores"]) if submission else None
                ),
            }

    @_serialized
    def submit_arbitration(
        self,
        arbitrator_id: str,
        arbitration_id: str,
        pair_token: str,
        scores: dict | list,
        *,
        wall_now: int = 0,
    ) -> dict:
        """提交仲裁裁决：凭所见 pair_token 确认仍是那一对评分，只为超差项定分。"""
        with self._lock:
            arbitrator_id = _nonempty_str(arbitrator_id, "arbitrator_id")
            pair_token = _nonempty_str(pair_token, "pair_token")
            appt = self._appointment(arbitration_id)
            command = "submit_arbitration"
            if appt["kind"] != KIND_ARBITRATION:
                self._error(
                    command, ERR_APPOINTMENT_KIND, "该指派不是仲裁指派",
                    {"arbitration_id": arbitration_id}, wall_now,
                )
            if appt["person_id"] != arbitrator_id:
                self._error(
                    command, ERR_ACTOR_MISMATCH, "不能替其他仲裁人提交裁决",
                    {"arbitration_id": arbitration_id}, wall_now,
                )
            if appt["status"] != APPT_ACTIVE:
                self._error(
                    command, ERR_APPOINTMENT_INVALID,
                    "该仲裁指派已失效，裁决不能提交或继续采用",
                    {"arbitration_id": arbitration_id,
                     "reason_code": appt.get("reason_code"),
                     "detail": appt.get("reason_detail")},
                    wall_now,
                )
            arb = self._state.arbitrations[arbitration_id]
            if arb.get("submission") is not None:
                self._error(
                    command, ERR_ARB_DUPLICATE,
                    "每条仲裁指派只能提交一次裁决",
                    {"arbitration_id": arbitration_id}, wall_now,
                )
            if pair_token != arb["pair_token"]:
                self._error(
                    command, ERR_ARB_BASE_STALE,
                    "提交的 pair_token 不是该仲裁指派当时看到的评分对",
                    {"arbitration_id": arbitration_id,
                     "sent_token": pair_token,
                     "expected_token": arb["pair_token"]},
                    wall_now,
                )
            work = self._work(arb["work_id"])
            proj = work_projection(self._state, work["work_id"])
            if proj["pair_token"] != arb["pair_token"]:
                # 评分对已被替补替换等：旧令牌对应的那一对不再是当前状态。
                self._error(
                    command, ERR_ARB_BASE_STALE,
                    "所依据的评分对已变化（有评阅指派失效并替补），须由新仲裁人重新裁决",
                    {"arbitration_id": arbitration_id,
                     "base_token": arb["pair_token"],
                     "current_token": proj["pair_token"]},
                    wall_now,
                )

            disputed = list(arb["disputed_items"])
            rules = {it["item_id"]: ItemRule.from_any(it)
                     for it in self._batch(work["batch_id"])["items"]}
            try:
                raw_scores = normalize_scores(scores)
            except GradingSpecError as exc:
                self._error(command, ERR_SCORE_INVALID, exc.message, exc.details, wall_now)
            if set(raw_scores) != set(disputed):
                self._error(
                    command, ERR_SCORE_INVALID,
                    "仲裁只能且必须为全部超出允许分差的评分项定分",
                    {"disputed_items": disputed,
                     "got_item_ids": sorted(raw_scores)},
                    wall_now,
                )
            ordered: list[dict] = []
            for item_id in disputed:  # 按规则顺序
                rule = rules[item_id]
                try:
                    value = strict_int_score(
                        raw_scores[item_id], item_id=item_id, max_score=rule.max_score
                    )
                except GradingSpecError as exc:
                    self._error(command, ERR_SCORE_INVALID, exc.message,
                                exc.details, wall_now)
                ordered.append({"item_id": item_id, "score": value})

            digest = digest_payload(
                {
                    "schema": "grading-arbitration/1",
                    "arbitration_id": arbitration_id,
                    "pair_token": pair_token,
                    "scores": ordered,
                }
            )
            event = ArbitrationSubmitted(
                event_id=self._next_id(),
                wall_at=wall_now,
                arbitration_id=arbitration_id,
                work_id=work["work_id"],
                arbitrator_id=arbitrator_id,
                pair_token=pair_token,
                scores=tuple(ordered),
                score_digest=digest,
            )
            self._record(command, [event], wall_now)
            proj = work_projection(self._state, work["work_id"])
            return {
                "arbitration_id": arbitration_id,
                "work_id": work["work_id"],
                "pair_token": pair_token,
                "submitted": True,
                "score_digest": digest,
                "finals": dict(proj["finals"]),
                "complete": proj["complete"],
            }

    # ------------------------------------------------------------------
    # 教务：公布成绩；作者：凭编号领取
    # ------------------------------------------------------------------

    @_serialized
    def publish_grades(
        self, registrar_id: str, work_id: str, *, wall_now: int = 0
    ) -> dict:
        """全部评分项定分后公布分项与总分；每次公布使用新编号。"""
        with self._lock:
            _nonempty_str(registrar_id, "registrar_id")
            work = self._work(work_id)
            proj = work_projection(self._state, work_id)
            if not proj["complete"]:
                self._error(
                    "publish_grades", ERR_NOT_FINAL,
                    "尚有评分项未定分，不能公布",
                    {"work_id": work_id, "pending_items": proj["pending_items"],
                     "disputed_items": proj["disputed_items"]},
                    wall_now,
                )

            item_scores: list[dict] = []
            basis: list[dict] = []
            basis_refs: list[dict] = []
            seen_refs: set[tuple[str, str]] = set()

            def add_ref(kind: str, appt_id: str) -> dict:
                ref = {"kind": kind, "appointment_id": appt_id}
                key = (kind, appt_id)
                if key not in seen_refs:
                    seen_refs.add(key)
                    basis_refs.append(ref)
                return ref

            for item in proj["items"]:
                iid = item["item_id"]
                score = proj["finals"][iid]
                item_scores.append(
                    {
                        "item_id": iid,
                        "label": item.get("label", ""),
                        "score": score,
                        "max_score": item["max_score"],
                    }
                )
                resolution = proj["resolutions"][iid]
                if resolution["state"] == "agreed":
                    sources = [
                        add_ref(KIND_REVIEW, aid)
                        for aid in resolution["basis_appointment_ids"]
                    ]
                else:
                    arb = proj["arbitration"]
                    sources = [add_ref(KIND_ARBITRATION, arb["arbitration_id"])]
                basis.append({"item_id": iid, "sources": sources})

            total = sum(entry["score"] for entry in item_scores)
            pub_seq = self._next_publication_seq()
            publication_id = f"PG-{pub_seq}"
            report_digest = digest_payload(
                {
                    "schema": "grading-publication/1",
                    "publication_id": publication_id,
                    "work_id": work_id,
                    "batch_id": work["batch_id"],
                    "item_scores": item_scores,
                    "total": total,
                    "basis": basis,
                }
            )
            event = GradePublished(
                event_id=self._next_id(),
                wall_at=wall_now,
                publication_id=publication_id,
                work_id=work_id,
                batch_id=work["batch_id"],
                registrar_id=registrar_id,
                item_scores=tuple(item_scores),
                total=total,
                basis=tuple(basis),
                basis_refs=tuple(basis_refs),
                report_digest=report_digest,
            )
            self._record("publish_grades", [event], wall_now)
            return self.publication_record(publication_id)

    def publication_record(self, publication_id: str) -> dict:
        """教务核对某次发布的快照与依据链当前有效性。"""
        with self._lock:
            pub = self._state.publications.get(publication_id)
            if pub is None:
                raise ServiceError(
                    ERR_PUB_UNKNOWN,
                    f"未知发布编号 {publication_id}",
                    {"publication_id": publication_id},
                )
            invalid = check_publication_basis(self._state, pub)
            work = self._state.works[pub["work_id"]]
            return {
                **pub,
                "item_scores": list(pub["item_scores"]),
                "basis": list(pub["basis"]),
                "basis_refs": list(pub["basis_refs"]),
                "authors": list(work["authors"]),
                "anon_code": work["anon_code"],
                "claimable": not invalid,
                "invalid_basis": invalid,
            }

    @_serialized
    def claim_grades(
        self, author_id: str, publication_id: str, *, wall_now: int = 0
    ) -> dict:
        """作者凭发布编号领取成绩；依据失效的原编号立即停止领取。"""
        with self._lock:
            author_id = _nonempty_str(author_id, "author_id")
            pub = self._state.publications.get(publication_id)
            if pub is None:
                self._error(
                    "claim_grades", ERR_PUB_UNKNOWN,
                    f"未知发布编号 {publication_id}",
                    {"publication_id": publication_id}, wall_now,
                )
            work = self._state.works[pub["work_id"]]
            if author_id not in work["authors"]:
                self._error(
                    "claim_grades", ERR_NOT_AUTHOR,
                    "只有该作业的作者能领取成绩",
                    {"publication_id": publication_id, "author_id": author_id},
                    wall_now,
                )
            invalid = check_publication_basis(self._state, pub)
            if invalid:
                self._error(
                    "claim_grades", ERR_PUB_STOPPED,
                    "该发布所依据的评分或裁决已失效，原发布编号停止领取；"
                    "请使用教务重新定分后公布的新编号",
                    {"publication_id": publication_id,
                     "work_id": pub["work_id"], "invalid_basis": invalid},
                    wall_now,
                )
            return grade_report(pub, work)

    def author_publications(self, author_id: str) -> list[dict]:
        """作者可见的历次发布编号及其当前可领取状态（不含他人身份）。"""
        with self._lock:
            author_id = _nonempty_str(author_id, "author_id")
            result = []
            for pub in sorted(
                self._state.publications.values(),
                key=lambda p: int(p["publication_id"].split("-", 1)[1]),
            ):
                work = self._state.works[pub["work_id"]]
                if author_id not in work["authors"]:
                    continue
                invalid = check_publication_basis(self._state, pub)
                result.append(
                    {
                        "publication_id": pub["publication_id"],
                        "work_id": pub["work_id"],
                        "anon_code": work["anon_code"],
                        "total": pub["total"],
                        "published_at": pub["wall_at"],
                        "claimable": not invalid,
                        "stopped_reasons": invalid,
                    }
                )
            return result

    # ------------------------------------------------------------------
    # 教务查询：批次总览 / 作业完整审计 / 发布历史
    # ------------------------------------------------------------------

    def batch_status(self, batch_id: str) -> dict:
        with self._lock:
            batch = self._batch(batch_id)
            works = []
            for work_id in batch["works"]:
                proj = work_projection(self._state, work_id)
                pubs = self._state.publications_of(work_id)
                works.append(
                    {
                        "work_id": work_id,
                        "anon_code": proj["anon_code"],
                        "authors": list(self._state.works[work_id]["authors"]),
                        "pair_ready": proj["pair_token"] is not None,
                        "disputed_items": proj["disputed_items"],
                        "complete": proj["complete"],
                        "pending_items": proj["pending_items"],
                        "publications": [p["publication_id"] for p in pubs],
                        "latest_publication": (
                            pubs[-1]["publication_id"] if pubs else None
                        ),
                    }
                )
            return {
                "batch_id": batch["batch_id"],
                "classroom_id": batch["classroom_id"],
                "registrar_id": batch["registrar_id"],
                "status": batch["status"],
                "rule_digest": batch["rule_digest"],
                "registered_wall": batch["registered_wall"],
                "started_wall": batch["started_wall"],
                "items": list(batch["items"]),
                "works": works,
                "recusals": [
                    {"person_id": pid, "author_id": aid}
                    for (pid, aid), active in sorted(self._state.recusals.items())
                    if active
                    and any(aid in w["authors"] for w in self._state.works.values())
                ],
            }

    def status(self) -> dict:
        """教务总览：全部批次、作业进度与当前有效回避。"""
        with self._lock:
            return {
                "schema": "grading-book-status/1",
                "batches": [
                    self.batch_status(bid)
                    for bid in sorted(self._state.batches)
                ],
                "recusals": self.recusals(),
                "appointment_count": len(self._state.appointments),
                "publication_count": len(self._state.publications),
            }

    def work_status(self, work_id: str) -> dict:
        """教务核对一份作业的完整状态（含身份与失效原因，作者视图不含这些）。"""
        with self._lock:
            work = self._work(work_id)
            proj = work_projection(self._state, work_id)
            appointments = []
            for appt in sorted(
                self._state.appointments.values(), key=lambda a: a.get("event_id", 0)
            ):
                if appt["work_id"] != work_id:
                    continue
                entry = {
                    "appointment_id": appt["id"],
                    "kind": appt["kind"],
                    "person_id": appt["person_id"],
                    "slot": appt["slot"],
                    "seq": appt["seq"],
                    "status": appt["status"],
                    "reason_code": appt["reason_code"],
                    "reason_detail": appt["reason_detail"],
                    "wall_at": appt["wall_at"],
                }
                if appt["kind"] == KIND_REVIEW:
                    submission = self._state.review_scores.get(appt["id"])
                    entry["score"] = (
                        {k: submission["scores"][k] for k in proj["item_ids"]}
                        if submission else None
                    )
                    entry["score_digest"] = (
                        submission["digest"] if submission else None
                    )
                else:
                    arb = self._state.arbitrations.get(appt["id"])
                    entry["pair_token"] = arb["pair_token"] if arb else None
                    entry["disputed_items"] = (
                        list(arb["disputed_items"]) if arb else None
                    )
                    entry["submission"] = (
                        dict(arb["submission"]) if arb and arb["submission"] else None
                    )
                appointments.append(entry)

            recusal_history = [
                h for h in self._state.recusal_history
                if h["author_id"] in work["authors"]
            ]
            return {
                "schema": "grading-work-status/1",
                "work": {
                    "work_id": work["work_id"],
                    "batch_id": work["batch_id"],
                    "anon_code": work["anon_code"],
                    "authors": list(work["authors"]),
                    "body": work["body"],
                },
                "items": list(proj["items"]),
                "projection": {
                    "pair_token": proj["pair_token"],
                    "slots": {str(k): v for k, v in proj["slots"].items()},
                    "resolutions": proj["resolutions"],
                    "disputed_items": proj["disputed_items"],
                    "finals": proj["finals"],
                    "complete": proj["complete"],
                    "pending_items": proj["pending_items"],
                },
                "appointments": appointments,
                "recusal_history": recusal_history,
                "publications": self.publication_history(work_id),
            }

    def publication_history(self, work_id: str) -> list[dict]:
        """教务核对历次发布所依据的评分/裁决及其当前失效原因。"""
        with self._lock:
            self._work(work_id)
            history = []
            for pub in sorted(
                self._state.publications_of(work_id),
                key=lambda p: int(p["publication_id"].split("-", 1)[1]),
            ):
                invalid = check_publication_basis(self._state, pub)
                history.append(
                    {
                        "publication_id": pub["publication_id"],
                        "wall_at": pub["wall_at"],
                        "registrar_id": pub["registrar_id"],
                        "item_scores": list(pub["item_scores"]),
                        "total": pub["total"],
                        "basis": list(pub["basis"]),
                        "basis_refs": list(pub["basis_refs"]),
                        "claimable": not invalid,
                        "invalid_basis": invalid,
                    }
                )
            return history

    def rejected_records(self) -> list[dict]:
        """被拒命令审计日志（原因码与细节）。"""
        return self.store.load_rejections()
