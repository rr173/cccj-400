"""补课流程的值对象、课程状态与调度规则。

一门课 = 一个原课堂 + 若干补课课堂（每场补课都用现有课堂服务真实开场）。
本模块不落盘、不读服务：所有状态都由服务从事件重放得到。

关键判定：
- 出勤秒数：凭证墙钟区间 ∩ running 墙钟区间 ∩ [开场, 锁定]，按学员取并集，
  重叠秒数只计一次（attendance.py）。
- 课程达标：原课自己达标，或**占席的那场**补课单独达标；两堂课秒数不相加。
- 候补调度：按申请提交序号，为尚无订位的候补学员选择其名单上第一个
  仍未开场且有空位的场次；已订到的座位保留。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

from .attendance import IntervalSec, attendance_seconds


# ---------------------------------------------------------------------------
# 值对象
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SessionSpec:
    """一场补课：用现有课堂服务开场的课堂 + 开场前可预订名额。"""

    session_id: str
    classroom_id: str
    capacity: int

    def to_dict(self) -> dict:
        return {
            "session_id": self.session_id,
            "classroom_id": self.classroom_id,
            "capacity": self.capacity,
        }

    @classmethod
    def from_any(cls, obj) -> "SessionSpec":
        if isinstance(obj, cls):
            return obj
        return cls(
            session_id=obj["session_id"],
            classroom_id=obj["classroom_id"],
            capacity=int(obj["capacity"]),
        )


@dataclass(frozen=True)
class Credential:
    """一条在线凭证：学员在某次课堂的墙钟区间 [start, end)。"""

    credential_id: str
    student_id: str
    classroom_id: str
    start: int
    end: int


# 申请状态
APP_ACTIVE = "active"        # 生效中：候补或已订到未开场的座位
APP_CANCELLED = "cancelled"  # 学员本人取消候补
APP_PASSED = "passed"        # 原课（更正后）达标，服务端自动取消
APP_SEATED = "seated"        # 已进入某场实际占席名单
APP_EXHAUSTED = "exhausted"  # 名单上的场次全部开场，申请结束

# 取消原因
CANCEL_BY_STUDENT = "student"
CANCEL_ON_PASS = "original-passed"


@dataclass
class CourseState:
    """由事件重放得到的课程状态（服务内部使用，不落盘）。"""

    course_id: str
    original_classroom_id: str
    original_threshold: int = 0
    sessions: dict[str, SessionSpec] = field(default_factory=dict)
    thresholds: dict[str, int] = field(default_factory=dict)
    credentials: dict[str, Credential] = field(default_factory=dict)
    # application_id -> dict(application_id, student_id, seq, session_ids, status, reason)
    applications: dict[str, dict] = field(default_factory=dict)
    # session_id -> {student_id: application_id}（仅未开场的订位）
    bookings: dict[str, dict[str, str]] = field(default_factory=dict)
    # session_id -> {"classroom_id","seats","seat_applications","capacity",
    #                "screens","controllers"}
    started: dict[str, dict] = field(default_factory=dict)
    # 学员主动取消过的 (application_id, session_id)：该申请不再匹配这一场
    # （换一份新申请仍可重新选择该场）。
    declined: set[tuple[str, str]] = field(default_factory=set)
    next_application_seq: int = 1

    # ---- 场次与座位 -----------------------------------------------------
    def session_ids(self) -> list[str]:
        return list(self.sessions)

    def is_started(self, session_id: str) -> bool:
        return session_id in self.started

    def seats_at_start(self, session_id: str) -> tuple[str, ...]:
        info = self.started.get(session_id)
        return tuple(info["seats"]) if info else ()

    def seated_session(self, student_id: str) -> str | None:
        """学员进入实际占席名单的那一场（至多一场）。"""
        for session_id in self.sessions:
            if student_id in self.seats_at_start(session_id):
                return session_id
        return None

    def occupied(self, session_id: str) -> int:
        if self.is_started(session_id):
            return len(self.started[session_id]["seats"])
        return len(self.bookings.get(session_id, {}))

    def has_capacity(self, session_id: str) -> bool:
        spec = self.sessions.get(session_id)
        return spec is not None and self.occupied(session_id) < spec.capacity

    def booked_session(self, student_id: str) -> str | None:
        """学员当前占用的场次：未开场的订位或已开场的实际占席。"""
        seated = self.seated_session(student_id)
        if seated is not None:
            return seated
        for session_id, holders in self.bookings.items():
            if student_id in holders:
                return session_id
        return None

    def accepts(self, session_id: str, student_id: str) -> bool:
        """该场是否还受理该学员的申请。

        - 已开场 -> 不再受理（开场名单已冻结）；
        - 学员已进入任一实际占席名单 -> 其他场次都不再受理；
        - 该申请主动退掉过这一场的订位 -> 本申请不再匹配这一场。
        """
        if self.is_started(session_id):
            return False
        if self.seated_session(student_id) is not None:
            return False
        app = self.active_application(student_id)
        if app is not None and (app["application_id"], session_id) in self.declined:
            return False
        return True

    # ---- 申请 -----------------------------------------------------------
    def active_application(self, student_id: str) -> dict | None:
        for app in self.applications.values():
            if app["student_id"] == student_id and app["status"] == APP_ACTIVE:
                return app
        return None

    def application(self, application_id: str) -> dict | None:
        return self.applications.get(application_id)

    def active_applications_in_order(self) -> list[dict]:
        return sorted(
            (a for a in self.applications.values() if a["status"] == APP_ACTIVE),
            key=lambda a: (a["seq"], a["application_id"]),
        )


# ---------------------------------------------------------------------------
# 出勤结算
# ---------------------------------------------------------------------------

def credential_intervals(
    state: CourseState, student_id: str, classroom_id: str
) -> list[IntervalSec]:
    return [
        (c.start, c.end)
        for c in state.credentials.values()
        if c.student_id == student_id and c.classroom_id == classroom_id
    ]


def scored_seconds(
    state: CourseState,
    student_id: str,
    classroom_id: str,
    running_spans: Iterable[IntervalSec],
    window_start: int | None,
    window_end: int | None,
) -> int:
    """课堂锁定后才结算；未开场/未锁定返回 0。"""
    if window_start is None or window_end is None:
        return 0
    return attendance_seconds(
        credential_intervals(state, student_id, classroom_id),
        list(running_spans),
        window_start,
        window_end,
    )


def course_passed(
    state: CourseState,
    student_id: str,
    original_seconds: int,
    session_seconds: dict[str, int],
) -> bool:
    """原课达标，或占席的那场补课单独达标（不相加）。"""
    if original_seconds >= state.original_threshold:
        return True
    seated = state.seated_session(student_id)
    if seated is None:
        return False
    classroom_id = state.started[seated]["classroom_id"]
    return session_seconds.get(seated, 0) >= state.thresholds.get(classroom_id, 0)


# ---------------------------------------------------------------------------
# 候补调度（纯函数：不改动 state）
# ---------------------------------------------------------------------------

def plan_bookings(
    state: CourseState,
) -> list[tuple[str, str, str]]:
    """按申请先后，为尚无订位的候补学员选第一个未开场且有空位的场次。

    返回按顺序应新增的 (application_id, session_id, student_id)。规划过程中
    用临时占用来记账，避免把同一空位分给两人；已订到座位的学员跳过
    （座位保留，不因后来出现更偏好的空位而改订）。
    """
    booked = {
        student_id
        for holders in state.bookings.values()
        for student_id in holders
    }
    occupancy: dict[str, set[str]] = {
        sid: set(holders) for sid, holders in state.bookings.items()
    }
    planned: list[tuple[str, str, str]] = []
    for app in state.active_applications_in_order():
        student_id = app["student_id"]
        if state.booked_session(student_id) is not None or student_id in booked:
            continue
        for session_id in app["session_ids"]:
            if not _accepts(state, app, session_id, student_id):
                continue
            spec = state.sessions.get(session_id)
            if spec is None:
                continue
            if len(occupancy.get(session_id, ())) >= spec.capacity:
                continue
            occupancy.setdefault(session_id, set()).add(student_id)
            planned.append((app["application_id"], session_id, student_id))
            break
    return planned


def _accepts(
    state: CourseState, app: dict, session_id: str, student_id: str
) -> bool:
    if state.is_started(session_id):
        return False
    if state.seated_session(student_id) is not None:
        return False
    if (app["application_id"], session_id) in state.declined:
        return False
    return session_id in app["session_ids"]

