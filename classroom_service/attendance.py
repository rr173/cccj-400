"""出勤秒数结算（纯函数）。

凭证里登记的是**墙钟**区间（整数秒，左闭右开），课堂钟只在与课堂事件
相同的整数墙钟秒上运行。结算规则：

1. 只统计「开场（ClassStarted）到锁定（RecordingLocked）」之间的时间；
2. 只统计课堂钟 running 的墙钟区间（暂停期的秒数不计）；
3. 同一学员的多条凭证（换设备、同时在线）按区间并集去重，
   重叠的秒数只计一次。

running 区间的墙钟长度与课堂钟读数一一对应（`ClassroomClock` 在 running
时按墙钟秒推进），所以并集长度就是出勤秒数。
"""

from __future__ import annotations

from typing import Iterable, Sequence

IntervalSec = tuple[int, int]


def merge_intervals(intervals: Iterable[IntervalSec]) -> list[IntervalSec]:
    """把若干左闭右开区间合并成互不重叠的有序区间。"""
    ordered = sorted((s, e) for s, e in intervals if e > s)
    if not ordered:
        return []
    merged = [list(ordered[0])]
    for start, end in ordered[1:]:
        if start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1][1] = end
        else:
            merged.append([start, end])
    return [(s, e) for s, e in merged]


def union_seconds(intervals: Iterable[IntervalSec]) -> int:
    return sum(e - s for s, e in merge_intervals(intervals))


def attendance_seconds(
    credential_intervals: Sequence[IntervalSec],
    running_spans: Sequence[IntervalSec],
    window_start: int,
    window_end: int,
) -> int:
    """凭证区间 ∩ running 墙钟区间 ∩ [开场, 锁定]，取并集长度。"""
    if window_end <= window_start:
        return 0
    pieces: list[IntervalSec] = []
    for start, end in credential_intervals:
        # 先夹到课堂有效窗口，再与每个 running 区间求交
        clipped_start = max(start, window_start)
        clipped_end = min(end, window_end)
        if clipped_end <= clipped_start:
            continue
        for span_start, span_end in running_spans:
            span_end = min(span_end, window_end)
            span_start = max(span_start, window_start)
            lo = max(clipped_start, span_start)
            hi = min(clipped_end, span_end)
            if hi > lo:
                pieces.append((lo, hi))
    return union_seconds(pieces)
