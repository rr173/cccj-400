"""不可变领域事件与设备证据。

事件只追加、不修改；服务的全部状态都由事件重放得到。
每条 DisplayFact 携带设备在现场保存的 Proof（证据），
服务据此把迟到材料放回它实际发生的区间/课堂钟位置。
"""

from __future__ import annotations

from dataclasses import dataclass, fields, is_dataclass
from typing import get_args, get_origin, get_type_hints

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
