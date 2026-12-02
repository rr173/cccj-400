"""屏幕上被显示的内容（字幕 / 投影片段）。不含真实音视频数据。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Content:
    content_id: str
    kind: str          # "subtitle"（翻译员文字）或 "slide"（讲师投影）
    text: str
    source: str        # 提交者标识，例如翻译员/讲师账号

    def to_dict(self) -> dict:
        return {
            "content_id": self.content_id,
            "kind": self.kind,
            "text": self.text,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Content":
        return cls(
            content_id=data["content_id"],
            kind=data["kind"],
            text=data["text"],
            source=data["source"],
        )
