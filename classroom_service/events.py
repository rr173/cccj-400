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
        else:
            kwargs[f.name] = raw
    return cls(**kwargs)
