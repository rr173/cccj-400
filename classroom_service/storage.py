"""追加写事件日志与拒绝审计日志（JSON Lines，落盘即持久化）。"""

from __future__ import annotations

import json
import os

from .events import Event, event_from_dict, event_to_dict


class _InterruptedRead:
    """读日志时遇到写到一半的行：视为该命令尚未生效。"""


class EventStore:
    def __init__(self, path: str, audit_path: str | None = None):
        self.path = path
        self.audit_path = audit_path or path + ".rejected.jsonl"
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)

    def load(self) -> list[Event]:
        if not os.path.exists(self.path):
            return []
        events: list[Event] = []
        with open(self.path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    events.append(event_from_dict(json.loads(line)))
                except (json.JSONDecodeError, ValueError, TypeError):
                    # 进程在写这一行的中途中断：该命令从未被完整确认，
                    # 按「尚未生效」处理，其后不应再有内容。
                    break
        return events

    def _append_line(self, line: str) -> None:
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(line)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())

    def append(self, event: Event) -> None:
        self._append_line(json.dumps(event_to_dict(event), ensure_ascii=False))

    def append_batch(self, events: list[Event]) -> None:
        """把一批互相依赖的事件作为**一行**原子写入。

        单次 write + fsync：重启后该行要么完整可见（整批生效），
        要么缺失/截断（整批尚未生效），不会出现半批状态。
        """
        if not events:
            return
        if len(events) == 1:
            self.append(events[0])
            return
        from .events import CourseTransaction

        tx = CourseTransaction(
            event_id=events[0].event_id,
            wall_at=events[-1].wall_at,
            command="batch",
            effects=tuple(event_to_dict(e) for e in events),
        )
        self._append_line(json.dumps(event_to_dict(tx), ensure_ascii=False))

    def append_rejection(self, record: dict) -> None:
        with open(self.audit_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True))
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())

    def load_rejections(self) -> list[dict]:
        if not os.path.exists(self.audit_path):
            return []
        with open(self.audit_path, "r", encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

