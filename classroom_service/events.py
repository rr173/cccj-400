"""不可变领域事件与设备证据。

事件只追加、不修改；服务的全部状态都由事件重放得到。
每条 DisplayFact 携带设备在现场保存的 Proof（证据），
服务据此把迟到材料放回它实际发生的区间/课堂钟位置。
"""

from __future__ import annotations

from dataclasses import dataclass, fields, is_dataclass
from typing import get_origin, get_type_hints

from .content import Content


@dataclass(frozen=True)
class Proof:
    """设备在「现场保存那一刻」写下的证据。"""

    device_id: str
    epoch: int            # 保存时设备所处的授权代次
    interval_seq: int     # 保存时所属 running 区间
    clock: int            # 保存时的课堂钟读数（由现场课堂钟见证）
    beat: int             # 该屏幕该区间内的单调拍号
    wall_saved_at: int    # 设备本地保存的墙上时间
    save_seq: int         # 设备本地保存序列号，防重放/防伪造乱序
    digest: str           # 对内容与上述字段的指纹，见 content_digest

    def to_dict(self) -> dict:
        return {
            "device_id": self.device_id,
            "epoch": self.epoch,
            "interval_seq": self.interval_seq,
            "clock": self.clock,
            "beat": self.beat,
            "wall_saved_at": self.wall_saved_at,
            "save_seq": self.save_seq,
            "digest": self.digest,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Proof":
        return cls(**data)


# ---------------------------------------------------------------------------
# 事件类型
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Event:
    event_id: int
    wall_at: int


@dataclass(frozen=True)
class ClassStarted(Event):
    classroom_id: str
    screens: dict          # screen_id -> {"device_id": str, "epoch": int}


@dataclass(frozen=True)
class ClockPaused(Event):
    frozen_clock: int


@dataclass(frozen=True)
class ClockResumed(Event):
    interval_seq: int
    resumed_clock: int


@dataclass(frozen=True)
class DeviceSwitched(Event):
    screen_id: str
    old_device_id: str
    new_device_id: str
    old_epoch: int
    new_epoch: int
    clock: int
    reason: str


@dataclass(frozen=True)
class DisplayFact(Event):
    """一次「某屏幕在某课堂钟位置显示了某内容」的既成事实。

    delivered_wall_at 是服务实际收到的时间；晚于暂停/锁定都可能发生，
    但定位一律以 proof 中的现场位置为准。
    """

    screen_id: str
    content: Content
    proof: Proof
    delivered_wall_at: int
    late: bool            # 送达时其所在区间是否已经闭合
    post_lock: bool       # 锁定之后才送达（进入补充记录而非原索引）


@dataclass(frozen=True)
class RecordingLocked(Event):
    clock: int
    index_digest: str


# ---------------------------------------------------------------------------
# 复习剪辑单 / 班级可见 / 复习版发布
#
# 这些事件都只描述「剪辑」「权限」「发布」，绝不改写原录制事实；
# 原索引由 DisplayFact 事件投影得到，剪辑操作不会产生新的 DisplayFact。
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class EditListCommitted(Event):
    """一次成功提交后的剪辑单版本。

    version   剪辑单版本号（从 1 递增）
    edit_id   稳定的编辑版本标识（内容摘要，供客户端作为下次的出发版本）
    editor_id 提交者
    base_edit_id   提交时使用的出发版本；None 表示首次提交（无出发版本）
    segments  有序片段列表的 JSON：{"segment_id", "selection": {...}}
    merged    True 表示本次提交相对出发版本做了自动合并（出发版本已落后）
    """

    version: int
    edit_id: str
    editor_id: str
    base_edit_id: str | None
    segments: tuple
    merged: bool


@dataclass(frozen=True)
class RecordAccessSet(Event):
    """教务给一条原录制记录设置可看的班级名单。

    screen_id + interval_seq + beat 指向锁定索引中的一条记录。
    classroom_ids 为空表示「仅供编辑使用」；未设置过名单的记录对所有班级可用。
    granted=False 表示收回权限（保留空名单的语义由 service 解释）。
    """

    screen_id: str
    interval_seq: int
    beat: int
    classroom_ids: tuple
    granted: bool


@dataclass(frozen=True)
class ReviewPublished(Event):
    """把当前剪辑单发布给某个班级。

    裁剪后的片段列表与发布时快照在此固定；领取只按当前权限重新校验，
    不改动本事件。
    """

    publish_id: int
    classroom_id: str
    edit_id: str
    segments: tuple


# ---------------------------------------------------------------------------
# 补课流程
#
# 一门课 = 一个原课堂 + 若干补课课堂（用现有课堂服务各开一场）。
# 以下事件只描述「门槛/名额/凭证/申请/订位/开场」，不改写原录制事实。
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class MakeupPlanConfigured(Event):
    """课程级补课设置：原课堂 + 补课场次 + 各场门槛/名额。

    sessions 为有序的场次规格：{"session_id", "classroom_id", "capacity"}
    另记 original_threshold；每场的补课门槛用 MakeupThresholdSet 记。
    """

    course_id: str
    original_classroom_id: str
    original_threshold: int
    sessions: tuple


@dataclass(frozen=True)
class MakeupThresholdSet(Event):
    """给某次课堂（原课或某场补课）设出勤门槛（秒）。"""

    course_id: str
    classroom_id: str
    threshold: int


@dataclass(frozen=True)
class AttendanceCredentialPut(Event):
    """教务录入/更正一条学员在课堂的在线凭证。

    凭证编号 credential_id 在课程内唯一；学员与课次固定，只有区间可更正。
    interval 为左闭右开墙钟秒 [start, end)。
    """

    course_id: str
    credential_id: str
    student_id: str
    classroom_id: str
    start: int
    end: int


@dataclass(frozen=True)
class AttendanceCredentialRevoked(Event):
    """撤销一条凭证。"""

    course_id: str
    credential_id: str


@dataclass(frozen=True)
class MakeupApplicationSubmitted(Event):
    """学员提交补课申请：有序场次名单（按偏好）。

    seq 为课程内的提交序号，全局递增；候补排队只看这个序号。
    """

    course_id: str
    application_id: str
    student_id: str
    seq: int
    session_ids: tuple


@dataclass(frozen=True)
class MakeupApplicationCancelled(Event):
    """学员取消候补申请（同时释放其尚未开场的订位）。

    reason 区分本人取消与「原课已达标」的服务端自动取消。
    """

    course_id: str
    application_id: str
    reason: str


@dataclass(frozen=True)
class MakeupSeatBooked(Event):
    """把某学员订到某场补课（同一申请的延续，或空位补递）。"""

    course_id: str
    application_id: str
    session_id: str
    student_id: str


@dataclass(frozen=True)
class MakeupSeatCancelled(Event):
    """学员取消尚未开场的订位（该场对该申请不再受理）。"""

    course_id: str
    application_id: str
    session_id: str
    student_id: str


@dataclass(frozen=True)
class MakeupSessionStarted(Event):
    """补课开场：当时的订位名单固定为该场实际占席名单。

    seat_applications 记录每个占席学员来自哪份申请（重放时无需再推断）；
    screens/controllers 供恢复时补开对应的课堂服务（课程日志是提交点）。
    """

    course_id: str
    session_id: str
    classroom_id: str
    seats: tuple
    capacity: int
    seat_applications: tuple
    screens: dict
    controllers: tuple


@dataclass(frozen=True)
class CourseTransaction(Event):
    """一条教务命令的全部效果，作为一个原子批次落盘。

    事件日志中每条命令只写一行；进程中断时该行要么完整存在（命令完整生效），
    要么不存在/被截断（命令尚未生效），重放不会看到半条命令的效果。
    """

    command: str
    effects: tuple      # 内部效果的 event_to_dict()，按发生顺序


# ---------------------------------------------------------------------------
# 作业双评 / 分歧仲裁 / 成绩公布
#
# 一条评阅流程的事实链：
#   GradingBatchRegistered（作业、作者、评分项满分/允许分差）
#   -> GradingBatchStarted（开始评阅，规则固定）
#   -> RecusalChanged（回避关系，可随时登记/撤销）
#   -> ReviewAppointmentMade（两名不同评阅人，各占一个槽位）
#   -> ReviewScoreSubmitted（每份有效指派一份完整整数分项评分）
#   -> AppointmentInvalidated（新增回避等导致指派立即失效，连带仲裁作废）
#   -> ArbitrationAppointmentMade（按一对评分的 pair_token 指派仲裁人）
#   -> ArbitrationSubmitted（凭同一个 pair_token 只为超差项定分）
#   -> GradePublished（全部定分后公布，编号每次新递增）
#
# 这些事件只描述评阅流程，绝不改写课堂录制事实。
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class GradingBatchRegistered(Event):
    """教务为已锁定课堂登记的一批作业与评分规则。

    works 为有序作业：{"work_id", "anon_code", "authors": (作者id...), "body"}；
    items 为有序评分项：{"item_id", "label", "max_score", "tolerance"}。
    登记即落盘；GradingBatchStarted 之后作业/作者/规则不再改变。
    """

    batch_id: str
    classroom_id: str
    registrar_id: str
    works: tuple
    items: tuple


@dataclass(frozen=True)
class GradingBatchStarted(Event):
    """批次开始评阅：规则摘要固定，此后可指派评阅人。"""

    batch_id: str
    registrar_id: str
    rule_digest: str


@dataclass(frozen=True)
class RecusalChanged(Event):
    """登记（active=True）或撤销（active=False）某人与某位作者的回避关系。

    登记的级联失效效果由同一条原子批次里的 AppointmentInvalidated 记录。
    """

    person_id: str
    author_id: str
    active: bool


@dataclass(frozen=True)
class ReviewAppointmentMade(Event):
    """给一份作业指派一名评阅人，占据槽位 slot（1/2）。

    appointment_id 全局递增（RA-n）；同一槽位旧指派失效后可派替补，
    产生新的 appointment_id，旧编号的迟到提交仍被拒绝。
    """

    appointment_id: str
    batch_id: str
    work_id: str
    reviewer_id: str
    slot: int
    seq: int


@dataclass(frozen=True)
class ReviewScoreSubmitted(Event):
    """某条有效评阅指派提交的一份完整整数分项评分。

    scores 为按评分项顺序的 ({"item_id", "score"}, ...)；
    score_digest 是对指派编号与分项分数的规范化指纹。
    """

    appointment_id: str
    work_id: str
    reviewer_id: str
    scores: tuple
    score_digest: str


@dataclass(frozen=True)
class ArbitrationAppointmentMade(Event):
    """教务针对当前一对有效评分指派仲裁人。

    pair_token 标识仲裁所依据的那一对评分（含两条指派编号与全部分项分数）；
    pair_appointment_ids 为这对评分的两条评阅指派；disputed_items 为超差项。
    仲裁人视图只给匿名正文与两份匿名评分，不含任何人身份。
    """

    arbitration_id: str
    work_id: str
    arbitrator_id: str
    pair_token: str
    pair_appointment_ids: tuple
    pair_sheets: tuple
    disputed_items: tuple
    seq: int


@dataclass(frozen=True)
class ArbitrationSubmitted(Event):
    """仲裁人提交裁决：只覆盖超出允许分差的评分项。

    必须原样回传指派时看到的 pair_token；服务端确认它仍是当前那一对评分。
    """

    arbitration_id: str
    work_id: str
    arbitrator_id: str
    pair_token: str
    scores: tuple
    score_digest: str


@dataclass(frozen=True)
class AppointmentInvalidated(Event):
    """一条评阅/仲裁指派失效（不可继续采用其已交评分或裁决）。

    reason_code:
      RECUSAL_ADDED     新增回避命中该指派人（或仲裁人本人）与作业任一作者；
      BASE_PAIR_BROKEN  仲裁所依据的评分对中有评阅指派失效，原仲裁连带作废。
    detail 记录命中的回避关系或被打破的评分对，供教务审计失效原因。
    """

    appointment_id: str
    work_id: str
    kind: str
    reason_code: str
    detail: dict


@dataclass(frozen=True)
class GradePublished(Event):
    """全部评分项定分后教务公布一次成绩（分项 + 总分）。

    publication_id 全局递增（PG-n）；重新定分后另行公布使用新编号。
    basis 为每个评分项的直接依据：一致项指向两条评阅指派，
    仲裁项指向一条仲裁指派；领取时沿依据链实时校验是否仍有效。
    成绩报告本身不含评阅人/仲裁人身份。
    """

    publication_id: str
    work_id: str
    batch_id: str
    registrar_id: str
    item_scores: tuple
    total: int
    basis: tuple
    basis_refs: tuple
    report_digest: str


_REGISTRY: dict[str, type] = {}


def event_type(name: str):
    def wrap(cls: type):
        _REGISTRY[name] = cls
        cls.event_type = name  # type: ignore[attr-defined]
        return cls
    return wrap


for _name, _cls in list(globals().items()):
    if is_dataclass(_cls) and issubclass(_cls, Event) and _cls is not Event:
        _REGISTRY[_name] = _cls
        _cls.event_type = _name  # type: ignore[attr-defined]


def _to_jsonable(value):
    if is_dataclass(value):
        return {f.name: _to_jsonable(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, dict):
        return {k: _to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_to_jsonable(v) for v in value]
    return value


def event_to_dict(event: Event) -> dict:
    data = _to_jsonable(event)
    data["type"] = type(event).__name__
    return data


def event_from_dict(data: dict) -> Event:
    name = data["type"]
    cls = _REGISTRY[name]
    hints = get_type_hints(cls)
    kwargs: dict = {}
    for f in fields(cls):
        raw = data[f.name]
        hint = hints[f.name]
        if hint is Content:
            kwargs[f.name] = Content.from_dict(raw)
        elif hint is Proof:
            kwargs[f.name] = Proof.from_dict(raw)
        elif get_origin(hint) is dict:
            kwargs[f.name] = dict(raw)
        elif get_origin(hint) is tuple:
            # JSON 没有元组：重放时恢复为不可变 tuple，保证事件不可变。
            kwargs[f.name] = tuple(raw)
        else:
            kwargs[f.name] = raw
    return cls(**kwargs)


def expand_event(event: Event) -> list[Event]:
    """把原子批次（CourseTransaction）展开成内部事件序列。

    日志里的每条命令仍是一行，但重放时按效果逐条应用；
    单条事件原样返回。内部事件即使单独成行也保持同样的语义。
    """
    if isinstance(event, CourseTransaction):
        return [event_from_dict(e) for e in event.effects]
    return [event]
