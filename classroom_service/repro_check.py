"""可复现性校验：两次独立落盘运行 + 隔离模式重放，逐字节比对摘要。

退出码非 0 表示回放不可复现或不变式被破坏。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEMO = os.path.join(ROOT, "classroom_service", "demo.py")


def _run(args: list[str]) -> dict:
    proc = subprocess.run(
        [sys.executable, "-I", DEMO, *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        sys.stderr.write(proc.stdout)
        sys.stderr.write(proc.stderr)
        raise SystemExit(f"命令失败: {args}")
    return json.loads(proc.stdout)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="classroom-repro-a-") as dir_a, \
         tempfile.TemporaryDirectory(prefix="classroom-repro-b-") as dir_b:
        # 第一次运行（普通进程，写入 dir_a）
        subprocess.run(
            [sys.executable, "-m", "classroom_service.demo", "run", dir_a],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        # 第二次独立运行（全新目录 dir_b）
        subprocess.run(
            [sys.executable, "-m", "classroom_service.demo", "run", dir_b],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        # 两个目录分别在隔离模式新进程中重放
        replay_a = _run(["replay-only", dir_a])
        replay_b = _run(["replay-only", dir_b])

        checks = [
            ("event_count", replay_a["event_count"], replay_b["event_count"]),
            ("index_digest", replay_a["index_digest"], replay_b["index_digest"]),
            ("transcript_digest", replay_a["transcript_digest"], replay_b["transcript_digest"]),
            ("supplement_count", replay_a["supplement_count"], replay_b["supplement_count"]),
        ]
        ok = True
        print("跨进程可复现性比对：")
        for name, va, vb in checks:
            same = va == vb
            ok &= same
            print(f"  {'OK ' if same else 'DIFF'} {name:<20s} {va}")
        print(f"拒绝审计条数: {len(replay_a['rejections'])}")
        if not ok:
            return 1

        # 同一目录重放必须与运行时摘要一致（读 demo-result.json）
        with open(os.path.join(dir_a, "demo-result.json"), encoding="utf-8") as fh:
            original = json.load(fh)
        same_index = (
            original["bundle"]["index_digest"] == replay_a["index_digest"]
        )
        same_transcript = (
            original["bundle"]["transcript_digest"] == replay_a["transcript_digest"]
        )
        print(f"  {'OK ' if same_index else 'DIFF'} 重启后索引摘要与运行时一致")
        print(f"  {'OK ' if same_transcript else 'DIFF'} 重启后转录摘要与运行时一致")
        return 0 if (ok and same_index and same_transcript) else 1


if __name__ == "__main__":
    raise SystemExit(main())
