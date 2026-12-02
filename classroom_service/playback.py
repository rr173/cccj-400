"""确定性回放：把事件日志渲染成统一文本与摘要。

回放不依赖墙上时间，只依赖事件日志本身，因此服务重启后逐字节一致。
暂停周期、设备切换、迟到标记、补充记录都在时间线上显式呈现；
同课堂钟读数的两条事实通过「上一片段尾部 / 下一片段开头」的
区间角色区分。
"""

from __future__ import annotations

import hashlib

from .clock import ClassroomClock
from .events import (
    ClockPaused,
    ClockResumed,
    DeviceSwitched,
    DisplayFact,
    Event,
    RecordingLocked,
)
from .index import canonical_json, index_digest, build_recording_index


def segment_role(facts_in_interval: list[DisplayFact], beat: int) -> str:
    """判断一拍在其所属区间里的位置：尾部/开头/中间/独占。"""
    if not facts_in_interval:
        return "only"
    beats = sorted(f.proof.beat for f in facts_in_interval)
    if len(beats) == 1:
        return "only"
    if beat == beats[0]:
        return "head"
    if beat == beats[-1]:
        return "tail"
    return "middle"


def _fact_line(
    fact: DisplayFact,
    role: str,
    *,
    post_lock: bool,
) -> str:
    p = fact.proof
    tags = []
    if fact.late:
        tags.append("late-delivery")
    if post_lock:
        tags.append("post-lock-supplement")
    tag_str = f" [{' '.join(tags)}]" if tags else ""
    c = fact.content
    return (
        f"    beat={p.beat:<2d} clock={p.clock:<3d} wall_saved={p.wall_saved_at:<4d} "
        f"delivered={fact.delivered_wall_at:<4d} role={role:<6s} "
        f"device={p.device_id} epoch={p.epoch} "
        f"{c.kind}={c.content_id} \"{c.text}\"{tag_str}"
    )


def build_timeline(events: list[Event]) -> list[tuple[int, int, Event]]:
    """混合控制事件与事实的统一时间线。

    排序键：(墙上时间, 类别序, 事件号)。类别序保证同墙上时刻
    pause/resume 等控制事件与事实的相对顺序确定。
    """
    rank = {
        "ClassStarted": 0,
        "ClockPaused": 1,
        "ClockResumed": 1,
        "DeviceSwitched": 2,
        "DisplayFact": 3,
        "RecordingLocked": 9,
    }
    return sorted(
        ((e.wall_at, rank[type(e).__name__], e) for e in events),
        key=lambda x: (x[0], x[1], x[2].event_id),
    )


def render_transcript(events: list[Event], supplements: list[dict] | None = None) -> str:
    clock = None
    for e in events:
        if type(e).__name__ == "ClassStarted":
            clock = ClassroomClock.restore(
                {
                    "running": True,
                    "accumulated": 0,
                    "interval_start_clock": 0,
                    "interval_start_wall": e.wall_at,
                    "intervals": [
                        {
                            "seq": 1,
                            "start": 0,
                            "end": None,
                            "wall_start": e.wall_at,
                            "wall_end": None,
                        }
                    ],
                }
            )
            break

    facts_by_key: dict[tuple[str, int], list[DisplayFact]] = {}
    locked = False
    lock_digest = None
    for e in events:
        name = type(e).__name__
        if name == "DisplayFact":
            facts_by_key.setdefault(
                (e.screen_id, e.proof.interval_seq), []
            ).append(e)
        elif name == "RecordingLocked":
            locked = True
            lock_digest = e.index_digest

    lines: list[str] = []
    first = next(
        e for e in events if type(e).__name__ == "ClassStarted"
    )
    lines.append(f"# 课堂回放转录 {first.classroom_id}")
    lines.append(
        "# 说明：clock=课堂钟（暂停冻结）；wall_saved=现场保存时刻；"
        "delivered=送达时刻"
    )
    lines.append("#       role 标注该拍在所属 running 区间中的位置")
    lines.append("")

    for wall_at, _rank, event in build_timeline(events):
        name = type(event).__name__
        if name == "ClassStarted":
            lines.append(
                f"wall={wall_at} CLASS_STARTED {event.classroom_id} "
                f"屏幕与初始设备: "
                + ", ".join(
                    f"{sid}<-{spec['device_id']}(e{spec['epoch']})"
                    for sid, spec in sorted(event.screens.items())
                    if sid != "_controllers"
                )
            )
        elif name == "ClockPaused":
            lines.append(
                f"wall={wall_at} >>> PAUSE  课堂钟冻结于 clock={event.frozen_clock} "
                f"（区间 {clock.current_interval_seq()} 闭合）"
            )
            clock.pause(wall_at)
        elif name == "ClockResumed":
            lines.append(
                f"wall={wall_at} <<< RESUME 课堂钟从 clock={event.resumed_clock} 继续，"
                f"开启新区间 {event.interval_seq}"
            )
            clock.resume(wall_at)
        elif name == "DeviceSwitched":
            lines.append(
                f"wall={wall_at} *** SWITCH 屏幕[{event.screen_id}] "
                f"{event.old_device_id}(e{event.old_epoch}) -> "
                f"{event.new_device_id}(e{event.new_epoch}) "
                f"clock={event.clock} reason={event.reason}"
            )
        elif name == "DisplayFact":
            key = (event.screen_id, event.proof.interval_seq)
            role = segment_role(facts_by_key[key], event.proof.beat)
            lines.append(
                f"wall={wall_at} FACT 屏幕[{event.screen_id}] "
                f"区间{event.proof.interval_seq}"
            )
            lines.append(_fact_line(event, role, post_lock=event.post_lock))
        elif name == "RecordingLocked":
            lines.append(
                f"wall={wall_at} ### LOCK 录制锁定 clock={event.clock} "
                f"index_digest={event.index_digest[:16]}..."
            )

    if locked:
        lines.append("")
        lines.append(
            f"## 锁定后的补充记录（原索引 digest={lock_digest[:16]}... 保持不变）"
        )
        post_lock_facts = [
            e for e in events
            if type(e).__name__ == "DisplayFact" and e.post_lock
        ]
        if not post_lock_facts and not supplements:
            lines.append("（无）")
        for fact in post_lock_facts:
            key = (fact.screen_id, fact.proof.interval_seq)
            role = segment_role(facts_by_key[key], fact.proof.beat)
            lines.append(
                f"SUPPLEMENT 屏幕[{fact.screen_id}] 区间{fact.proof.interval_seq}"
            )
            lines.append(_fact_line(fact, role, post_lock=True))
        if supplements:
            lines.append("补充记录文件：")
            for rec in supplements:
                f = rec["fact"]
                lines.append(
                    f"  - supplement#{rec['supplement_seq']:03d} "
                    f"屏幕[{f['screen_id']}] 区间{f['interval_seq']} beat={f['beat']} "
                    f"clock={f['classroom_clock']} {f['content']['content_id']}"
                )

    lines.append("")
    lines.append("## 双屏区间索引摘要")
    index = build_recording_index(events)
    for screen_id in sorted(index["screens"]):
        intervals = index["screens"][screen_id]["intervals"]
        lines.append(f"屏幕[{screen_id}]")
        for interval_seq, entries in sorted(intervals.items(), key=lambda kv: int(kv[0])):
            lines.append(f"  区间 {interval_seq}: {len(entries)} 拍")
            for entry in entries:
                lines.append(
                    f"    beat={entry['beat']} clock={entry['classroom_clock']} "
                    f"{entry['content']['content_id']} "
                    f"late={entry['late_delivery']}"
                )
    return "\n".join(lines) + "\n"


def transcript_digest(transcript: str) -> str:
    return hashlib.sha256(transcript.encode("utf-8")).hexdigest()


def playback_bundle(events: list[Event], supplements: list[dict] | None = None) -> dict:
    """供跨进程比对的完整回放包。"""
    transcript = render_transcript(events, supplements)
    index = build_recording_index(events)
    return {
        "transcript": transcript,
        "transcript_digest": transcript_digest(transcript),
        "index_digest": index_digest(index),
        "event_count": len(events),
        "supplement_count": len(supplements or []),
        "index": index,
    }
