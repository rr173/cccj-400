"""课堂钟：可暂停的单调逻辑时钟。

课堂钟读数 = 所有 running 区间累计的虚拟拍数。暂停时读数冻结；
恢复后从冻结值继续，*不*与墙上时间挂钩。因此暂停前最后一拍与恢复后
第一拍可以拥有相同的课堂钟读数，但分属不同的区间（interval）。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Interval:
    """一个 running 区间。

    seq     区间序号，从 1 开始；每经历一次 pause+resume 递增。
    start   区间起点的课堂钟读数。
    end     区间结束的课堂钟读数；开放区间（仍在 running）时为 None。
    wall_start / wall_end  该 running 区间对应的墙上时间范围，
                            用于校验设备证据「保存时刻」的合理性。
    """

    seq: int
    start: int
    end: int | None
    wall_start: int
    wall_end: int | None

    def is_open(self) -> bool:
        return self.end is None

    def contains_clock(self, clock: int) -> bool:
        if clock < self.start:
            return False
        return self.end is None or clock <= self.end


class ClassroomClock:
    """状态机：running <-> paused；读数仅由 running 区间累计。"""

    def __init__(self, wall_now: int):
        self._running = True
        self._accumulated = 0
        self._interval_start_clock = 0
        self._interval_start_wall = wall_now
        self._intervals: list[Interval] = [
            Interval(
                seq=1,
                start=0,
                end=None,
                wall_start=wall_now,
                wall_end=None,
            )
        ]

    # ---- 读侧 ----------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._running

    def reading(self, wall_now: int) -> int:
        """当前课堂钟读数。paused 时冻结，wall_now 不影响结果。"""
        if self._running:
            return self._accumulated + (wall_now - self._interval_start_wall)
        return self._accumulated

    @property
    def intervals(self) -> tuple[Interval, ...]:
        return tuple(self._intervals)

    def current_interval_seq(self) -> int:
        return self._intervals[-1].seq

    def get_interval(self, seq: int) -> Interval:
        return self._intervals[seq - 1]

    # ---- 状态迁移 ------------------------------------------------------

    def pause(self, wall_now: int) -> int:
        """暂停：冻结读数并闭合当前区间，返回冻结的课堂钟读数。"""
        if not self._running:
            raise ValueError("clock already paused")
        frozen = self._accumulated + (wall_now - self._interval_start_wall)
        self._accumulated = frozen
        current = self._intervals[-1]
        self._intervals[-1] = Interval(
            seq=current.seq,
            start=current.start,
            end=frozen,
            wall_start=current.wall_start,
            wall_end=wall_now,
        )
        self._running = False
        return frozen

    def resume(self, wall_now: int) -> int:
        """恢复：开启新区间，课堂钟从冻结值继续（不跳变、不清零）。"""
        if self._running:
            raise ValueError("clock already running")
        frozen = self._accumulated
        self._intervals.append(
            Interval(
                seq=len(self._intervals) + 1,
                start=frozen,
                end=None,
                wall_start=wall_now,
                wall_end=None,
            )
        )
        self._interval_start_clock = frozen
        self._interval_start_wall = wall_now
        self._running = True
        return frozen

    # ---- 快照（事件重放用） --------------------------------------------

    def snapshot(self) -> dict:
        return {
            "running": self._running,
            "accumulated": self._accumulated,
            "interval_start_clock": self._interval_start_clock,
            "interval_start_wall": self._interval_start_wall,
            "intervals": [vars(i) for i in self._intervals],
        }

    @classmethod
    def restore(cls, snap: dict) -> "ClassroomClock":
        clock = object.__new__(cls)
        clock._running = snap["running"]
        clock._accumulated = snap["accumulated"]
        clock._interval_start_clock = snap["interval_start_clock"]
        clock._interval_start_wall = snap["interval_start_wall"]
        clock._intervals = [Interval(**i) for i in snap["intervals"]]
        return clock
