"""追加写事件日志与拒绝审计日志（JSON Lines，落盘即持久化）。"""

from __future__ import annotations

import json
import os

from .events import Event, event_from_dict, event_to_dict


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
                if line:
                    events.append(event_from_dict(json.loads(line)))
        return events

    def append(self, event: Event) -> None:
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(event_to_dict(event), ensure_ascii=False))
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())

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
