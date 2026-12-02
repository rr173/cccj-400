"""可模拟的课堂环境：模拟设备、可延迟送达的网络、证据生成。

不涉及真实音视频；设备在「现场」保存带课堂钟定位的证据，
网络可把证据扣住，在暂停后、恢复后甚至锁定后再送达。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .content import Content
from .events import Proof
from .index import proof_digest


@dataclass
class SimDevice:
    """一块屏幕当前授权的设备，维护本地拍号与保存序列号。"""

    device_id: str
    screen_id: str
    epoch: int
    save_seq: int = 0
    next_beat: dict[int, int] = field(default_factory=dict)

    def make_proof(
        self,
        content: Content,
        interval_seq: int,
        clock: int,
        wall_saved_at: int,
    ) -> Proof:
        self.save_seq += 1
        beat = self.next_beat.get(interval_seq, 1)
        self.next_beat[interval_seq] = beat + 1
        proof = Proof(
            device_id=self.device_id,
            epoch=self.epoch,
            interval_seq=interval_seq,
            clock=clock,
            beat=beat,
            wall_saved_at=wall_saved_at,
            save_seq=self.save_seq,
            digest="",
        )
        object.__setattr__(proof, "digest", proof_digest(content, proof))
        return proof

    def bump_epoch(self, new_epoch: int) -> None:
        """切换后旧设备对象不会调用它；新设备从 epoch 2 起步。"""
        self.epoch = new_epoch


class Network:
    """把送达动作排队到指定墙上时刻，模拟延迟/断网恢复。"""

    def __init__(self) -> None:
        self._pending: dict[int, list[tuple[str, tuple]]] = {}

    def schedule(self, deliver_wall: int, kind: str, payload: tuple) -> None:
        self._pending.setdefault(deliver_wall, []).append((kind, payload))

    def due(self, wall: int):
        if wall not in self._pending:
            return []
        jobs = self._pending.pop(wall)
        return jobs
