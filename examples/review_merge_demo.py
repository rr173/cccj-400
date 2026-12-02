"""复习剪辑单可复跑示例。

演示：
1. 两名助教从同一份出发版本离线编辑，各自的改动合入一次发布；
2. 教务调整某条原记录的班级名单后，学生领取的结果随之变化；
3. 服务重启后，助教仍能从已下载的旧版本提交，已发布编号仍按当前权限生效。

运行：
  python3 examples/review_merge_demo.py            # 临时目录，跑完即清理
  python3 examples/review_merge_demo.py ./review-data   # 落到指定目录（重复运行会先清空）
  python3 examples/review_merge_demo.py ./review-data --replay  # 新进程仅从事件日志重建并领取
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from classroom_service.content import Content
from classroom_service.editing import Segment, Selection
from classroom_service.service import ClassroomService, ServiceError
from classroom_service.sim import SimDevice
from classroom_service.storage import EventStore


def _record_and_lock(data_dir: str) -> EventStore:
    """录制一节双屏课并锁定；索引内容如下（全部在区间 1）：

    主屏 main:        beat1 S1  beat2 S2  beat3 S3  beat4 S4  beat5 S5  beat6 S6
    翻译屏 translation: beat1 T1  beat2 T2  beat3 T3  beat4 T4（T3/T4 同文）
    """
    os.makedirs(data_dir, exist_ok=True)
    store = EventStore(os.path.join(data_dir, "classroom.events.jsonl"))
    svc = ClassroomService(store, data_dir=data_dir)
    svc.start_class(
        "C-204",
        wall_now=0,
        screens={"main": "DEV-MAIN-A", "translation": "DEV-TRANS-A"},
        controllers=("director", "registrar"),
    )
    main = SimDevice("DEV-MAIN-A", "main", 1)
    trans = SimDevice("DEV-TRANS-A", "translation", 1)
    main_items = [
        ("S1", "课程结构"),
        ("S2", "第一节：概念"),
        ("S3", "第二节：方法"),
        ("S4", "第三节：实验"),
        ("S5", "第四节：结论"),
        ("S6", "课后练习"),
    ]
    trans_items = [
        ("T1", "欢迎来到课堂"),
        ("T2", "这里是关键定义"),
        ("T3", "同文条目"),
        ("T4", "同文条目"),
    ]
    for beat, (cid, text) in enumerate(main_items, start=1):
        c = Content(cid, "slide", text, "lecturer-lin")
        svc.display(
            "main", c,
            main.make_proof(c, 1, clock=beat * 10, wall_saved_at=beat * 10),
            beat * 10,
        )
    for beat, (cid, text) in enumerate(trans_items, start=1):
        c = Content(cid, "subtitle", text, "translator-kim")
        svc.display(
            "translation", c,
            trans.make_proof(c, 1, clock=beat * 10, wall_saved_at=beat * 10),
            beat * 10,
        )
    svc.lock("director", wall_now=80)
    return store


def _seg(segment_id: int, screen: str, start: int, end: int) -> Segment:
    """选定某屏幕区间 1 中 [start, end) 的一段拍号。"""
    return Segment(segment_id, Selection(screen, 1, start, end))


def _ids(segments) -> list[int]:
    """接受 Segment 或剪辑单 JSON 片段。"""
    return [
        s.segment_id if hasattr(s, "segment_id") else s["segment_id"]
        for s in segments
    ]


def _show(title: str, payload) -> None:
    print(f"\n=== {title} ===")
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def run(data_dir: str) -> dict:
    from classroom_service.service import ERR_REVIEW_RETRACTED


    _record_and_lock(data_dir)
    svc = ClassroomService(
        EventStore(os.path.join(data_dir, "classroom.events.jsonl")), data_dir=data_dir
    )

    # ---- 出发版本 v1 -------------------------------------------------
    v1 = svc.commit_edit_list("ta-a", None, [
        _seg(1, "main", 1, 2),
        _seg(2, "main", 2, 3),
        _seg(3, "main", 4, 5),
        _seg(4, "translation", 1, 2),
    ])
    print(f"出发版本 v1: {_ids(v1['segments'])}  edit_id={v1['edit_id']}")
    downloaded = v1["edit_id"]

    # ---- 甲离线编辑 ---------------------------------------------------
    ours = svc.commit_edit_list("ta-a", downloaded, [
        _seg(4, "translation", 1, 2),      # 把翻译屏片段提前
        _seg(1, "main", 1, 3),             # 片段 1 扩到两拍
        _seg(2, "main", 2, 3),
        _seg(3, "main", 4, 5),
        _seg(5, "translation", 2, 3),      # 新增片段 5
    ])
    print(f"甲提交: {_ids(ours['segments'])}")

    # ---- 乙仍停在 v1，晚提交 ------------------------------------------
    reconciled = svc.commit_edit_list("ta-b", downloaded, [
        _seg(1, "main", 1, 2),
        _seg(2, "main", 2, 4),             # 片段 2 扩到两拍
        _seg(3, "main", 4, 5),
        _seg(4, "translation", 1, 2),
        _seg(6, "main", 6, 7),             # 新增片段 6
    ])
    merged = svc.current_edit_list()
    print(
        f"乙提交（出发版本已落后，自动合并）: {_ids(merged['segments'])} "
        f"merged={reconciled['merged']}"
    )
    merged_selections = {
        str(s["segment_id"]): s["selection"] for s in merged["segments"]
    }
    assert merged_selections["1"]["beat_end"] == 3      # 甲的修改
    assert merged_selections["2"]["beat_end"] == 4      # 乙的修改
    assert "5" in merged_selections and "6" in merged_selections

    # ---- 发布与领取 ---------------------------------------------------
    pub_a = svc.publish_review("CLASS-A")
    print(f"发布给 CLASS-A: publish_id={pub_a['publish_id']}")
    review_a = svc.fetch_review("CLASS-A", pub_a["publish_id"])
    _show("CLASS-A 的复习版", review_a)

    # 教务只把「翻译屏 beat4」授权给 CLASS-B（beat3 同文，仍对所有班级开放）
    svc.set_record_access("registrar", "translation", 1, 4, ["CLASS-B"])
    # 教务把「主屏 beat2」限定给 CLASS-B（片段 2 用到 beat2/beat3）
    svc.set_record_access("registrar", "main", 1, 2, ["CLASS-B"])

    try:
        svc.publish_review("CLASS-A")
    except ServiceError as err:
        print(f"发布给 CLASS-A 被拒: {err.code}")
        assert err.code == "PUBLISH_ENTRY_UNAVAILABLE"
    pub_b = svc.publish_review("CLASS-B")
    print(f"发布给 CLASS-B: publish_id={pub_b['publish_id']}")

    # 权限收窄后，CLASS-A 连此前拿到的编号也领不到
    try:
        svc.fetch_review("CLASS-A", pub_a["publish_id"])
    except ServiceError as err:
        print(f"CLASS-A 再次领取被拒: {err.code}")
        assert err.code == ERR_REVIEW_RETRACTED
    review_b = svc.fetch_review("CLASS-B", pub_b["publish_id"])
    _show("CLASS-B 的复习版", review_b)

    # 教务把主屏 beat2 收回（空名单 = 仅供编辑）
    svc.set_record_access("registrar", "main", 1, 2, [])
    try:
        svc.fetch_review("CLASS-B", pub_b["publish_id"])
    except ServiceError as err:
        print(f"收回主屏 beat2 后 CLASS-B 领取被拒: {err.code}")
        assert err.code == ERR_REVIEW_RETRACTED
    # 恢复原名单，原编号继续可用
    svc.set_record_access("registrar", "main", 1, 2, ["CLASS-B"])
    again = svc.fetch_review("CLASS-B", pub_b["publish_id"])
    print(
        "恢复权限后 CLASS-B 原编号可继续领取: "
        f"{_ids(again['segments'])} "
        f"（顺序与内容取自发布 #{pub_b['publish_id']}，不随剪辑单更新）"
    )

    # ---- 记下「已下载的版本」与发布编号，供重启后的新进程使用 -----------
    download_state = {
        "v1_edit_id": downloaded,
        "current_before_restart": svc.current_edit_list()["edit_id"],
        "publish_a": pub_a["publish_id"],
        "publish_b": pub_b["publish_id"],
    }
    with open(os.path.join(data_dir, "demo-state.json"), "w", encoding="utf-8") as fh:
        json.dump(download_state, fh, ensure_ascii=False, indent=2, sort_keys=True)

    return {
        "v1": {"edit_id": downloaded, "segment_ids": _ids(v1["segments"])},
        "merged": {
            "edit_id": merged["edit_id"],
            "segment_ids": _ids(merged["segments"]),
            "selections": merged_selections,
        },
        "publications": {"CLASS-A": pub_a["publish_id"], "CLASS-B": pub_b["publish_id"]},
    }


def replay(data_dir: str) -> dict:
    """新进程：只从事件日志重建；用已下载的旧版本继续提交，并按当前权限领取。"""
    svc = ClassroomService(
        EventStore(os.path.join(data_dir, "classroom.events.jsonl")), data_dir=data_dir
    )
    with open(os.path.join(data_dir, "demo-state.json"), encoding="utf-8") as fh:
        state = json.load(fh)

    current = svc.current_edit_list()
    result = {
        "restored_current_edit_id": current["edit_id"],
        "restored_segment_ids": _ids(current["segments"]),
        "fetches": {},
    }

    # 甲手里还留着最初下载的 v1（那时还没有片段 5、6）。新进程重建后，
    # 它用这份旧出发版本再加一个新片段 7 提交：当前稿里的 5、6 必须保留，
    # 已被别处绑定过的编号 5、6 也不能再分配给别的选段。
    stale_draft = [
        _seg(4, "translation", 1, 2),
        _seg(1, "main", 1, 2),
        _seg(2, "main", 2, 3),
        _seg(3, "main", 4, 5),
        _seg(7, "main", 5, 6),
    ]
    stale_result = svc.commit_edit_list("ta-a", state["v1_edit_id"], stale_draft)
    stale_selections = {
        str(s["segment_id"]): s["selection"] for s in stale_result["segments"]
    }
    result["stale_base_commit"] = {
        "version": stale_result["version"],
        "merged": stale_result["merged"],
        "segment_ids": _ids(stale_result["segments"]),
        "selections": stale_selections,
    }
    # 旧出发版本里没有 5、6：它们来自别人的版本，必须保留在合并结果里。
    assert stale_result["merged"] is True
    assert set(stale_selections) == {"1", "2", "3", "4", "5", "6", "7"}
    assert stale_selections["2"]["beat_end"] == 4              # 乙对片段 2 的修改

    for classroom, publish_id in (
        ("CLASS-A", state["publish_a"]),
        ("CLASS-B", state["publish_b"]),
    ):
        key = f"{classroom}#{publish_id}"
        try:
            review = svc.fetch_review(classroom, publish_id)
            result["fetches"][key] = {
                "ok": True,
                "edit_id": review["edit_id"],
                "items": [
                    [item["content_id"] for item in seg["items"]]
                    for seg in review["segments"]
                ],
            }
        except ServiceError as err:
            result["fetches"][key] = {"ok": False, "error": err.code}
    return result


def main(argv: list[str]) -> int:
    replay_mode = "--replay" in argv
    args = [a for a in argv[1:] if a != "--replay"]
    owned = not args
    data_dir = args[0] if args else tempfile.mkdtemp(prefix="classroom-review-demo-")
    try:
        if replay_mode:
            _show("重启后（新进程，仅重放事件日志）", replay(data_dir))
            return 0
        if os.path.isdir(data_dir):
            shutil.rmtree(data_dir)
        result = run(data_dir)
        _show("演示结果摘要", {k: result[k] for k in ("v1", "merged", "publications")})
        print(f"\n数据目录: {data_dir}")
        return 0
    finally:
        if owned and not replay_mode:
            shutil.rmtree(data_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
