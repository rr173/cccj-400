"""派生录制索引：由事件日志投影得到，本身不引入任何新事实。

索引按 屏幕 -> 区间 -> 拍号 组织。锁定时对规范化 JSON 取 SHA-256，
锁定后该摘要不再改变；迟到且证据有效的材料只能进入补充记录。
"""

from __future__ import annotations

import hashlib
import json

from .events import Content, DisplayFact, Event, Proof


def canonical_json(obj) -> str:
    """键排序、无多余空白的规范化 JSON，用于稳定摘要。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def proof_digest(content: Content, proof: Proof) -> str:
    """设备保存时对内容与现场定位字段计算的指纹。"""
    payload = canonical_json(
        {
            "content": content.to_dict(),
            "location": {
                "device_id": proof.device_id,
                "epoch": proof.epoch,
                "interval_seq": proof.interval_seq,
                "clock": proof.clock,
                "beat": proof.beat,
                "wall_saved_at": proof.wall_saved_at,
                "save_seq": proof.save_seq,
            },
        }
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _fact_entry(fact: DisplayFact) -> dict:
    return {
        "screen_id": fact.screen_id,
        "interval_seq": fact.proof.interval_seq,
        "beat": fact.proof.beat,
        "classroom_clock": fact.proof.clock,
        "wall_saved_at": fact.proof.wall_saved_at,
        "delivered_wall_at": fact.delivered_wall_at,
        "late_delivery": fact.late,
        "device_id": fact.proof.device_id,
        "epoch": fact.proof.epoch,
        "content": fact.content.to_dict(),
        "proof_digest": fact.proof.digest,
    }


def build_recording_index(
    events: list[Event],
    *,
    include_post_lock: bool = False,
) -> dict:
    """把 DisplayFact 投影成稳定结构的录制索引。

    默认只收录锁定前已成立的事实（post_lock=False），
    补充记录生成时可传 include_post_lock=True 做对照视图。
    """
    screens: dict[str, dict[int, list[DisplayFact]]] = {}
    for event in events:
        if not isinstance(event, DisplayFact):
            continue
        if event.post_lock and not include_post_lock:
            continue
        screens.setdefault(event.screen_id, {}).setdefault(
            event.proof.interval_seq, []
        ).append(event)

    index_screens: dict = {}
    for screen_id in sorted(screens):
        intervals_out: dict = {}
        for interval_seq in sorted(screens[screen_id]):
            facts = sorted(
                screens[screen_id][interval_seq],
                key=lambda f: (f.proof.beat, f.event_id),
            )
            intervals_out[str(interval_seq)] = [_fact_entry(f) for f in facts]
        index_screens[screen_id] = {"intervals": intervals_out}

    lock_event = next(
        (e for e in reversed(events) if type(e).__name__ == "RecordingLocked"),
        None,
    )
    return {
        "schema": "classroom-recording-index/1",
        # locked 只是派生视图标志，不参与摘要（摘要只覆盖稳定事实结构）
        "locked": lock_event is not None,
        "screens": index_screens,
    }


def _digestable(index: dict) -> dict:
    return {"schema": index["schema"], "screens": index["screens"]}


def index_digest(index: dict) -> str:
    return hashlib.sha256(
        canonical_json(_digestable(index)).encode("utf-8")
    ).hexdigest()
