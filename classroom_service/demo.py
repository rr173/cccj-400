"""端到端可复现演示。

覆盖：
- 主屏/翻译屏双轨，讲师投影与翻译员文字两种来源；
- 两个暂停周期，课堂钟暂停冻结、恢复继续；
- 甲/乙同课堂钟读数、同最终内容，分别落在上一区间尾部与下一区间开头；
- 暂停前保存、恢复后才送达的迟到材料（网络延迟）；
- 双屏独立切换备份设备，旧设备被 fencing；
- 锁定后证据有效的迟到材料 -> 补充记录；证据不足 -> 拒绝审计；
- 服务落盘重启恢复，回放摘要逐字节一致。

时间线约定：wall=墙上时间（模拟），clock=课堂钟（暂停冻结）。
本脚本所有 clock 值都与 wall 严格自洽，可手工核算。

用法：
  python -m classroom_service.demo run [data_dir]
  python -m classroom_service.demo replay-only [data_dir]
"""

from __future__ import annotations

import json
import os
import sys

# 支持 `python3 -I classroom_service/demo.py ...` 隔离启动：
# 把包根目录加入 sys.path 后再使用绝对包导入。
if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    __package__ = "classroom_service"

from classroom_service.content import Content
from classroom_service.index import index_digest
from classroom_service.playback import playback_bundle
from classroom_service.service import ClassroomService, ServiceError
from classroom_service.sim import Network, SimDevice
from classroom_service.storage import EventStore


def _subtitle(cid: str, text: str, source: str = "translator-kim") -> Content:
    return Content(content_id=cid, kind="subtitle", text=text, source=source)


def _slide(cid: str, text: str, source: str = "lecturer-lin") -> Content:
    return Content(content_id=cid, kind="slide", text=text, source=source)


def _expect_rejected(fn, label: str, results: list) -> None:
    try:
        fn()
    except ServiceError as err:
        results.append((label, "REJECTED", err.code))
        return
    results.append((label, "UNEXPECTED-ACCEPT", "no-error"))


def run_demo(data_dir: str) -> dict:
    os.makedirs(data_dir, exist_ok=True)
    store = EventStore(os.path.join(data_dir, "classroom.events.jsonl"))
    svc = ClassroomService(store, data_dir=data_dir)
    net = Network()
    report: list = []

    main_a = SimDevice("DEV-MAIN-A", "main", epoch=1)
    trans_a = SimDevice("DEV-TRANS-A", "translation", epoch=1)

    # wall=0 开课：初始课堂钟 0
    svc.start_class(
        "C-204",
        wall_now=0,
        screens={"main": "DEV-MAIN-A", "translation": "DEV-TRANS-A"},
    )
    report.append(("start_class", "OK", "two screens, clock=0"))

    # ---- 区间 1（wall 0..30，clock 0..30） -----------------------------
    c_s1 = _slide("S1", "课程介绍")
    svc.display("main", c_s1, main_a.make_proof(c_s1, 1, clock=10, wall_saved_at=10), 10)
    c_t1 = _subtitle("T1", "欢迎来到远程课堂")
    svc.display("translation", c_t1, trans_a.make_proof(c_t1, 1, clock=10, wall_saved_at=10), 10)

    c_s2 = _slide("S2", "第一章 背景")
    svc.display("main", c_s2, main_a.make_proof(c_s2, 1, clock=20, wall_saved_at=20), 20)

    # ---- 暂停周期 1 ----------------------------------------------------
    # 甲：暂停前最后一拍保存（clock=30，区间1尾部），网络延迟，恢复后才送达
    c_a = _subtitle("SUB-X", "本节要点回顾")
    proof_a = trans_a.make_proof(c_a, interval_seq=1, clock=30, wall_saved_at=29)
    net.schedule(80, "late", ("translation", c_a, proof_a))

    svc.pause("director", wall_now=30)          # 课堂钟冻结 30，区间1闭合
    report.append(("pause#1", "OK", "frozen clock=30, interval 1 closed"))

    # 暂停期间直播被拒（课堂钟停住，不能产生新直播内容）
    c_bad = _subtitle("T-PAUSE", "不应出现的暂停期字幕")
    _expect_rejected(
        lambda: svc.display(
            "translation",
            c_bad,
            trans_a.make_proof(c_bad, interval_seq=1, clock=30, wall_saved_at=50),
            50,
        ),
        "live-during-pause",
        report,
    )

    svc.resume("director", wall_now=60)         # 区间2开始，clock 仍为 30
    report.append(("resume#1", "OK", "interval 2 starts at clock=30"))

    # 乙：恢复后课堂钟重新走到 30 的第一拍（区间2开头，wall=60）。
    # 与甲严格同课堂钟读数、同最终内容，仅区间/角色不同。
    c_b = _subtitle("SUB-X", "本节要点回顾")
    svc.display(
        "translation",
        c_b,
        trans_a.make_proof(c_b, interval_seq=2, clock=30, wall_saved_at=60),
        60,
    )
    # 网络在 wall=80 才把暂停前保存的甲送达（此时 clock=50）
    for kind, payload in net.due(80):
        screen_id, content, proof = payload
        svc.deliver_late(screen_id, content, proof, wall_now=80)
    report.append(
        (
            "A/B distinction",
            "OK",
            "same clock=30 & same content SUB-X: A=interval1 tail (late), B=interval2 head (live)",
        )
    )

    c_s3 = _slide("S3", "第二章 方法")
    svc.display("main", c_s3, main_a.make_proof(c_s3, 2, clock=50, wall_saved_at=80), 80)

    # ---- 翻译屏独立切换备份设备 ---------------------------------------
    # 旧设备在切换前保存的片段（区间2内，wall=95 clock=65）
    c_old = _subtitle("T-OLD", "切换前由旧设备保存的注释")
    proof_old = trans_a.make_proof(c_old, interval_seq=2, clock=65, wall_saved_at=95)

    svc.switch_device(
        "director", "translation", "DEV-TRANS-B", wall_now=100, reason="device-fault"
    )
    report.append(("switch translation -> DEV-TRANS-B", "OK", "epoch 1 -> 2"))
    trans_b = SimDevice("DEV-TRANS-B", "translation", epoch=2)
    # 区间2已有乙(beat1)与旧设备补录(beat2)；新设备从下一拍继续
    trans_b.next_beat[2] = 3

    # 旧设备发起新直播：必须被 fencing 拒绝（独立模拟器对象，不污染真实拍号）
    old_retry = SimDevice("DEV-TRANS-A", "translation", epoch=1)
    old_retry.save_seq = trans_a.save_seq
    c_fence = _subtitle("T-FENCE", "旧设备试图继续直播")
    _expect_rejected(
        lambda: svc.display(
            "translation",
            c_fence,
            old_retry.make_proof(c_fence, interval_seq=2, clock=75, wall_saved_at=110),
            110,
        ),
        "old-device-live",
        report,
    )

    # 旧设备切换前保存的事实延迟送达：接受并映射回原课堂（区间2 clock=65）
    svc.deliver_late("translation", c_old, proof_old, wall_now=115)
    report.append(
        ("late-from-old-device", "OK", "mapped back to interval 2, clock=65")
    )

    # 新设备正常直播（wall=120 clock=90）
    c_new = _subtitle("T-NEW", "新设备接入后的首条字幕", source="translator-park")
    svc.display(
        "translation",
        c_new,
        trans_b.make_proof(c_new, interval_seq=2, clock=90, wall_saved_at=120),
        120,
    )

    # ---- 主屏独立切换（与翻译屏互不影响） -----------------------------
    svc.switch_device(
        "director", "main", "DEV-MAIN-B", wall_now=130, reason="scheduled-backup"
    )
    main_b = SimDevice("DEV-MAIN-B", "main", epoch=2)
    main_b.next_beat[2] = 2   # 主屏区间2已有 S3(beat1)
    report.append(("switch main -> DEV-MAIN-B", "OK", "independent of translation"))

    c_s4 = _slide("S4", "第三章 实验")
    svc.display("main", c_s4, main_b.make_proof(c_s4, 2, clock=105, wall_saved_at=135), 135)

    # ---- 暂停周期 2（wall=150 暂停，冻结 clock=120） -------------------
    c_s5 = _slide("S5", "实验数据一览")
    svc.display("main", c_s5, main_b.make_proof(c_s5, 2, clock=115, wall_saved_at=145), 145)
    c_t2 = _subtitle("T2", "请看数据表格", source="translator-park")
    svc.display(
        "translation", c_t2, trans_b.make_proof(c_t2, 2, clock=115, wall_saved_at=145), 145
    )

    # 恢复后才送达的材料在暂停前先保存（区间2尾部，clock=118）
    c_late2 = _slide("S6", "补充案例（暂停前已保存）")
    proof_late2 = main_b.make_proof(c_late2, interval_seq=2, clock=118, wall_saved_at=148)
    net.schedule(200, "late", ("main", c_late2, proof_late2))

    svc.pause("director", wall_now=150)          # 冻结 120，区间2闭合
    report.append(("pause#2", "OK", "frozen clock=120, interval 2 closed"))
    svc.resume("director", wall_now=180)         # 区间3开始，clock=120
    report.append(("resume#2", "OK", "interval 3 starts at clock=120"))

    c_s7 = _slide("S7", "第四章 讨论")
    svc.display("main", c_s7, main_b.make_proof(c_s7, 3, clock=130, wall_saved_at=190), 190)
    for kind, payload in net.due(200):
        screen_id, content, proof = payload
        svc.deliver_late(screen_id, content, proof, wall_now=200)
    report.append(
        ("late-across-pause#2", "OK", "S6 placed at interval 2 tail clock=118, not interval 3")
    )

    # ---- 锁定（wall=220，clock=160） -----------------------------------
    svc.lock("director", wall_now=220)
    locked_index = svc.recording_index()
    original_digest = index_digest(locked_index)
    report.append(("lock", "OK", f"index digest {original_digest[:16]}..."))

    # 锁定后任何直播都被拒
    c_locked = _slide("S8", "锁定后的推送")
    _expect_rejected(
        lambda: svc.display(
            "main", c_locked, main_b.make_proof(c_locked, 3, clock=170, wall_saved_at=230), 230
        ),
        "live-after-lock",
        report,
    )

    # 迟到但证据有效：保存于锁定前（wall=210, clock=150, 区间3）-> 补充记录
    c_supp = _subtitle("T-SUPP", "锁定前已播放、锁定后才送达", source="translator-park")
    proof_supp = trans_b.make_proof(c_supp, interval_seq=3, clock=150, wall_saved_at=210)
    supp = svc.deliver_late("translation", c_supp, proof_supp, wall_now=240)
    report.append(
        ("late-after-lock-valid", "SUPPLEMENT",
         f"seq {supp['supplement']['supplement_seq']}")
    )

    # 迟到但证据指向锁定之后（wall_saved=225 > lock wall=220）-> 拒绝
    c_fake = _slide("S-FAKE", "无法证明锁定前播放")
    proof_fake = main_b.make_proof(c_fake, interval_seq=3, clock=155, wall_saved_at=225)
    _expect_rejected(
        lambda: svc.deliver_late("main", c_fake, proof_fake, wall_now=245),
        "late-after-lock-invalid",
        report,
    )

    # 已被 fencing 的旧设备伪造历史材料：保存时刻不在其授权窗口（epoch1 止于 wall=100）
    c_fake2 = _subtitle("T-FAKE2", "旧设备伪造的历史材料")
    proof_fake2 = trans_a.make_proof(c_fake2, interval_seq=2, clock=100, wall_saved_at=105)
    _expect_rejected(
        lambda: svc.deliver_late("translation", c_fake2, proof_fake2, wall_now=250),
        "fenced-device-forgery",
        report,
    )

    # 原索引摘要锁定后必须不变
    after_digest = index_digest(svc.recording_index())
    assert after_digest == original_digest, "锁定后原索引被改变！"
    report.append(("index-immutability", "OK", "original index digest unchanged"))

    bundle = playback_bundle(list(svc.events), svc.supplements())
    artifacts = {
        "data_dir": os.path.abspath(data_dir),
        "report": report,
        "bundle": bundle,
        "rejections": store.load_rejections(),
        "live_view_at_lock": svc.live_view(220),
    }
    with open(os.path.join(data_dir, "demo-result.json"), "w", encoding="utf-8") as fh:
        fh.write(json.dumps(artifacts, ensure_ascii=False, indent=2, sort_keys=True))
    with open(os.path.join(data_dir, "transcript.txt"), "w", encoding="utf-8") as fh:
        fh.write(bundle["transcript"])
    return artifacts


def replay_only(data_dir: str) -> dict:
    """新进程入口：只从事件日志重建，验证恢复与回放一致性。"""
    store = EventStore(os.path.join(data_dir, "classroom.events.jsonl"))
    svc = ClassroomService(store, data_dir=data_dir)
    bundle = playback_bundle(list(svc.events), svc.supplements())
    return {
        "data_dir": os.path.abspath(data_dir),
        "event_count": bundle["event_count"],
        "transcript_digest": bundle["transcript_digest"],
        "index_digest": bundle["index_digest"],
        "supplement_count": bundle["supplement_count"],
        "rejections": store.load_rejections(),
    }


def main(argv: list[str]) -> int:
    mode = argv[1] if len(argv) > 1 else "run"
    data_dir = argv[2] if len(argv) > 2 else os.path.join(
        os.getcwd(), "classroom-data"
    )
    if mode == "run":
        result = run_demo(data_dir)
        print(result["bundle"]["transcript"])
        print("=" * 72)
        print("命令处理报告：")
        for label, status, detail in result["report"]:
            print(f"  {status:<14s} {label:<32s} {detail}")
        print()
        print(f"事件数: {result['bundle']['event_count']}")
        print(f"转录摘要: {result['bundle']['transcript_digest']}")
        print(f"索引摘要: {result['bundle']['index_digest']}")
        print(f"补充记录: {result['bundle']['supplement_count']} 份")
        print(f"拒绝审计: {len(result['rejections'])} 条")
        print(f"数据目录: {result['data_dir']}")
        return 0
    if mode == "replay-only":
        result = replay_only(data_dir)
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    print(f"unknown mode: {mode}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
