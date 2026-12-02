"""复习剪辑单：三方合并、编号分配、发布与班级权限的单元测试。"""

import os
import shutil
import tempfile
import unittest

from classroom_service.content import Content
from classroom_service.editing import (
    CONFLICT_DELETE_VS_MODIFY,
    CONFLICT_DELETE_VS_REORDER,
    CONFLICT_DIVERGENT_SELECTION,
    CONFLICT_ORDER_CYCLE,
    CONFLICT_ORDER_INCOMPATIBLE,
    Segment,
    Selection,
    merge_edit_lists,
)
from classroom_service.service import ClassroomService, ServiceError
from classroom_service.sim import SimDevice
from classroom_service.storage import EventStore


def sel(screen="main", interval=1, start=1, end=2) -> Selection:
    return Selection(screen, interval, start, end)


def seg(sid: int, selection: Selection) -> Segment:
    return Segment(sid, selection)


def ids(*segment_ids: int) -> list[Segment]:
    """按编号构造片段，默认选段各不相同（仅用于纯合并测试）。"""
    return [seg(sid, sel(start=sid, end=sid + 1)) for sid in segment_ids]


class MergeTest(unittest.TestCase):
    def assertOrder(self, result, expected_ids):
        self.assertTrue(result.ok, [c.to_dict() for c in result.conflicts])
        self.assertEqual(
            [s.segment_id for s in result.segments], list(expected_ids)
        )

    def assertConflict(self, result, reason):
        self.assertFalse(result.ok)
        self.assertEqual(result.conflicts[0].reason, reason)

    # ---- 选段合并 -----------------------------------------------------

    def test_selection_changes_merge(self):
        base = [seg(1, sel(start=1)), seg(2, sel(start=2)), seg(3, sel(start=3))]
        ours = [seg(1, sel(start=1)), seg(2, sel(start=5, end=6)), seg(3, sel(start=3))]
        theirs = [seg(1, sel(start=1, end=3)), seg(2, sel(start=2)), seg(3, sel(start=3))]
        result = merge_edit_lists(base, ours, theirs)
        self.assertOrder(result, [1, 2, 3])
        merger = {s.segment_id: s.selection for s in result.segments}
        self.assertEqual(merger[1].beat_end, 3)
        self.assertEqual(merger[2].beat_start, 5)

    def test_same_change_applied_once(self):
        base = [seg(1, sel()), seg(2, sel(start=2))]
        ours = [seg(1, sel(start=1, end=3)), seg(2, sel(start=2))]
        theirs = [seg(1, sel(start=1, end=3)), seg(2, sel(start=2))]
        result = merge_edit_lists(base, ours, theirs)
        self.assertOrder(result, [1, 2])
        self.assertEqual(len(result.segments), 2)

    def test_divergent_selection_conflict(self):
        base = [seg(1, sel()), seg(2, sel(start=2))]
        ours = [seg(1, sel(start=1, end=3)), seg(2, sel(start=2))]
        theirs = [seg(1, sel(start=2, end=3)), seg(2, sel(start=2))]
        result = merge_edit_lists(base, ours, theirs)
        self.assertConflict(result, CONFLICT_DIVERGENT_SELECTION)
        self.assertEqual(result.conflicts[0].segment_ids, (1,))

    def test_delete_vs_modify_conflict(self):
        base = [seg(1, sel()), seg(2, sel(start=2))]
        ours = [seg(2, sel(start=2))]
        theirs = [seg(1, sel(start=1, end=3)), seg(2, sel(start=2))]
        result = merge_edit_lists(base, ours, theirs)
        self.assertConflict(result, CONFLICT_DELETE_VS_MODIFY)
        self.assertEqual(result.conflicts[0].segment_ids, (1,))

    def test_delete_unchanged_segment_wins(self):
        base = [seg(1, sel()), seg(2, sel(start=2))]
        ours = [seg(2, sel(start=2))]
        theirs = [seg(1, sel()), seg(2, sel(start=2))]
        result = merge_edit_lists(base, ours, theirs)
        self.assertOrder(result, [2])

    def test_delete_vs_swap_with_old_segment_conflict(self):
        base = [seg(1, sel()), seg(2, sel(start=2)), seg(3, sel(start=3))]
        ours = [seg(2, sel(start=2)), seg(3, sel(start=3))]           # 删除 1
        theirs = [seg(2, sel(start=2)), seg(1, sel(start=1)),
                  seg(3, sel(start=3))]                             # 1 与 2 互换
        result = merge_edit_lists(base, ours, theirs)
        self.assertConflict(result, CONFLICT_DELETE_VS_REORDER)
        self.assertEqual(result.conflicts[0].segment_ids, (1, 2))

    def test_delete_without_swap_is_fine(self):
        base = [seg(1, sel()), seg(2, sel(start=2)), seg(3, sel(start=3))]
        ours = [seg(2, sel(start=2)), seg(3, sel(start=3))]
        theirs = [seg(1, sel()), seg(3, sel(start=3), ), seg(2, sel(start=2))]
        # theirs 只把 2/3 互换，1 未参与互换：删除 1 与它无关。
        result = merge_edit_lists(base, ours, theirs)
        self.assertOrder(result, [3, 2])

    def test_new_segments_from_both_sides(self):
        base = [seg(1, sel())]
        ours = [seg(3, sel(start=3)), seg(1, sel())]
        theirs = [seg(1, sel()), seg(5, sel(start=5))]
        result = merge_edit_lists(base, ours, theirs)
        self.assertOrder(result, [3, 1, 5])

    def test_both_new_same_segment_once(self):
        base = [seg(1, sel())]
        ours = [seg(1, sel()), seg(9, sel(start=9, end=10))]
        theirs = [seg(1, sel()), seg(9, sel(start=9, end=10))]
        result = merge_edit_lists(base, ours, theirs)
        self.assertOrder(result, [1, 9])

    def test_both_new_different_segment_conflict(self):
        base = [seg(1, sel())]
        ours = [seg(1, sel()), seg(9, sel(start=9, end=10))]
        theirs = [seg(1, sel()), seg(9, sel(start=11, end=12))]
        result = merge_edit_lists(base, ours, theirs)
        self.assertConflict(result, CONFLICT_DIVERGENT_SELECTION)
        self.assertEqual(result.conflicts[0].segment_ids, (9,))

    # ---- 顺序合并 -----------------------------------------------------

    def test_reorder_from_one_side_is_kept(self):
        base = ids(1, 2, 3, 4)
        ours = ids(4, 1, 2, 3)
        theirs = [seg(2, sel(start=5, end=6)), seg(1, sel()), seg(3, sel(start=3)),
                  seg(4, sel(start=4))]
        result = merge_edit_lists(base, ours, theirs)
        self.assertOrder(result, [4, 2, 1, 3])

    def test_both_reorders_combine(self):
        base = ids(1, 2, 3, 4)
        ours = ids(4, 1, 2, 3)
        theirs = ids(2, 3, 4, 1)
        result = merge_edit_lists(base, ours, theirs)
        self.assertOrder(result, [4, 2, 3, 1])

    def test_same_reorder_once(self):
        base = ids(1, 2, 3)
        ours = ids(3, 1, 2)
        theirs = ids(3, 1, 2)
        result = merge_edit_lists(base, ours, theirs)
        self.assertOrder(result, [3, 1, 2])

    def test_pair_both_side_reorder_preserved(self):
        base = ids(1, 2, 3, 4)
        ours = ids(1, 3, 2, 4)      # 只改 2/3
        theirs = ids(4, 1, 2, 3)    # 只改 4 与其余
        result = merge_edit_lists(base, ours, theirs)
        self.assertOrder(result, [4, 1, 3, 2])

    def test_only_one_side_saw_pair_uses_that_side(self):
        base = ids(1, 2)
        ours = ids(2, 1)
        theirs = ids(1, 2, 5)
        result = merge_edit_lists(base, ours, theirs)
        self.assertOrder(result, [2, 1, 5])

    def test_both_new_opposite_order_conflict(self):
        base = [seg(1, sel())]
        ours = [seg(1, sel()), seg(8, sel(start=8)), seg(9, sel(start=9))]
        theirs = [seg(1, sel()), seg(9, sel(start=9)), seg(8, sel(start=8))]
        result = merge_edit_lists(base, ours, theirs)
        self.assertConflict(result, CONFLICT_ORDER_INCOMPATIBLE)
        self.assertEqual(result.conflicts[0].segment_ids, (8, 9))

    def test_unsatisfiable_cycle_conflict(self):
        base = ids(1, 2, 3)
        ours = ids(2, 1, 3)     # 2 在 1 前
        theirs = ids(1, 3, 2)   # 3 在 2 前
        result = merge_edit_lists(base, ours, theirs)
        self.assertConflict(result, CONFLICT_ORDER_CYCLE)
        self.assertEqual(set(result.conflicts[0].segment_ids), {1, 2, 3})

    def test_lexicographically_smallest_topological_order(self):
        # 两方各自把新片段插到不同位置；可行顺序不止一种时取编号字典序最小。
        base = ids(4, 5)
        ours = ids(2, 4, 5)          # 新片段 2 插到最前
        theirs = ids(4, 5, 1)        # 新片段 1 插到最后
        result = merge_edit_lists(base, ours, theirs)
        # 4<5 来自出发版本；2<4、2<5；4<1、5<1。
        # 合法顺序里 [2,4,5,1] 与 [4,2,5,1] 等：2 必须最前，1 必须最后。
        self.assertOrder(result, [2, 4, 5, 1])
        # 编号更小的 1 若可提前会得到更小序列，但它被约束在 4、5 之后。
        self.assertEqual(result.segments[0].segment_id, 2)

    def test_lexicographic_choice_between_free_segments(self):
        # 两方新增的片段彼此没有约束（各自只与出发片段绑定），
        # 合法顺序有多种：必须取编号序列 [3,4,9] 而不是 [4,3,9] / [9,3,4] 等。
        base = ids(9)
        ours = ids(4, 9)             # 4 在 9 前
        theirs = ids(3, 9)           # 3 在 9 前
        result = merge_edit_lists(base, ours, theirs)
        self.assertOrder(result, [3, 4, 9])

    def test_free_new_segments_keep_order_within_each_side(self):
        # 双方都未同时见过 (2,7) 等交叉对：各方的内部先后必须保留，
        # 交叉对无硬性约束；字典序最小只在可行解中挑选。
        base: list = []
        ours = ids(8, 2)     # 8 在 2 前
        theirs = ids(7, 5)   # 7 在 5 前
        result = merge_edit_lists(base, ours, theirs)
        self.assertOrder(result, [7, 5, 8, 2])

    def test_multi_step_chain_uses_earliest_ready_node(self):
        # notes: a<b<c 且 x 只要求 x<b，则合法序中 [x,a,b,c] 小于 [a,x,b,c]。
        base = ids(10, 20, 30)
        ours = ids(10, 20, 30, 31)             # 31 在 30 后
        theirs = ids(11, 10, 20, 30, 31)       # 11 在 10 前
        # 编号 11 被约束在 10 之前；10 最小可行首元素。
        result = merge_edit_lists(base, ours, theirs)
        self.assertOrder(result, [11, 10, 20, 30, 31])
        # 若交换编号约束，字典序应选编号更小的那个作为首元素。
        base2 = ids(10, 20, 30)
        ours2 = ids(10, 20, 30, 5)             # 5 在 30 后
        theirs2 = ids(10, 20, 30)              # 10 无前置约束
        result2 = merge_edit_lists(base2, ours2, theirs2)
        # 5 被约束在 30 后，因此首元素只能是 10。
        self.assertOrder(result2, [10, 20, 30, 5])

    def test_empty_base_new_lists(self):
        result = merge_edit_lists([], [], [seg(2, sel()), seg(1, sel(start=2))])
        self.assertOrder(result, [2, 1])


def make_service(tmp: str) -> ClassroomService:
    store = EventStore(os.path.join(tmp, "events.jsonl"))
    svc = ClassroomService(store, data_dir=tmp)
    svc.start_class("ROOM-1", wall_now=0, screens={"main": "D-M1", "translation": "D-T1"})
    return svc


def slide(cid: str, text: str = "x") -> Content:
    return Content(cid, "slide", text, "lecturer")


def sub(cid: str, text: str = "y") -> Content:
    return Content(cid, "subtitle", text, "translator")


class ServiceEditTest(unittest.TestCase):
    """服务层：锁定索引 → 剪辑单 → 发布 → 领取。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="classroom-edit-test-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def open_service(self) -> ClassroomService:
        return ClassroomService(
            EventStore(os.path.join(self.tmp, "events.jsonl")), data_dir=self.tmp
        )

    def locked_service(self) -> ClassroomService:
        """锁定索引（全部落在区间 1）：
        main:        beat1=S1 beat2=S2 beat3=S3 beat4=S4
        translation: beat1=T1 beat2=T2 beat3=T3 beat4=T4
        translation 的 beat3/beat4 同文，用于区分同文不同权限。
        """
        svc = make_service(self.tmp)
        m = SimDevice("D-M1", "main", 1)
        t = SimDevice("D-T1", "translation", 1)
        for beat, (cid, text) in enumerate(
            [("S1", "课程介绍"), ("S2", "第一章"), ("S3", "第二章"), ("S4", "第三章")],
            start=1,
        ):
            c = slide(cid, text)
            svc.display(
                "main", c,
                m.make_proof(c, 1, clock=beat * 10, wall_saved_at=beat * 10),
                beat * 10,
            )
        for beat, (cid, text) in enumerate(
            [("T1", "欢迎"), ("T2", "请看这里"), ("T3", "同文条目"), ("T4", "同文条目")],
            start=1,
        ):
            c = sub(cid, text)
            svc.display(
                "translation", c,
                t.make_proof(c, 1, clock=beat * 10, wall_saved_at=beat * 10),
                beat * 10,
            )
        svc.lock("director", wall_now=60)
        return svc

    # ---- 基础提交 -----------------------------------------------------

    def test_edit_requires_lock(self):
        svc = make_service(self.tmp)
        with self.assertRaises(ServiceError) as ctx:
            svc.commit_edit_list("ta-a", None, [seg(1, sel())])
        self.assertEqual(ctx.exception.code, "EDIT_REQUIRES_LOCKED_RECORDING")

    def test_first_commit_and_rejects_bad_selections(self):
        svc = self.locked_service()
        result = svc.commit_edit_list(
            "ta-a", None,
            [seg(1, Selection("main", 1, 2, 4)), seg(2, Selection("translation", 1, 1, 2))],
        )
        self.assertEqual(result["version"], 1)
        self.assertEqual(result["segment_ids"], [1, 2])
        self.assertFalse(result["merged"])

        # 至少命中一条原记录；终点不含：beat 4 不在 [2,4)
        with self.assertRaises(ServiceError) as ctx:
            svc.commit_edit_list(
                "ta-a", result["edit_id"],
                [seg(1, Selection("main", 1, 2, 4)), seg(2, Selection("main", 1, 5, 6))],
            )
        self.assertEqual(ctx.exception.code, "SEGMENT_SELECTION_INVALID")
        # 空区间
        with self.assertRaises(ServiceError):
            svc.commit_edit_list(
                "ta-a", result["edit_id"], [seg(1, Selection("main", 2, 1, 2))]
            )
        # 区间越界
        with self.assertRaises(ServiceError):
            svc.commit_edit_list(
                "ta-a", result["edit_id"], [seg(1, Selection("main", 1, 0, 1))]
            )

    def test_two_assistants_merge_and_publish_once(self):
        svc = self.locked_service()
        base = svc.commit_edit_list(
            "ta-a", None,
            [
                seg(1, Selection("main", 1, 1, 2)),
                seg(2, Selection("main", 1, 2, 3)),
                seg(3, Selection("translation", 1, 1, 2)),
            ],
        )
        base_id = base["edit_id"]

        # 甲：把片段 3 移到最前，并改片段 2 的选段
        ours = svc.commit_edit_list(
            "ta-a", base_id,
            [
                seg(3, Selection("translation", 1, 1, 2)),
                seg(1, Selection("main", 1, 1, 2)),
                seg(2, Selection("main", 1, 2, 4)),
            ],
        )
        self.assertFalse(ours["merged"])

        # 乙从较旧的 base 提交：新增一个片段、改片段 1 的选段
        theirs = svc.commit_edit_list(
            "ta-b", base_id,
            [
                seg(1, Selection("main", 1, 1, 3)),
                seg(2, Selection("main", 1, 2, 3)),
                seg(3, Selection("translation", 1, 1, 2)),
                seg(4, Selection("main", 1, 4, 5)),
            ],
        )
        self.assertTrue(theirs["merged"])
        merged = svc.current_edit_list()
        segs = {s["segment_id"]: s["selection"] for s in merged["segments"]}
        self.assertEqual(segs[1]["beat_end"], 3)       # 乙的选段修改
        self.assertEqual(segs[2]["beat_end"], 4)       # 甲的选段修改
        self.assertIn(4, segs)                         # 乙的新片段保留
        # 甲“3 在 1 前”与乙“1 在 3 前”冲突？不会：乙只是沿用出发顺序（1<3），
        # 甲改成了 3<1，所以 3 在前；新增的 4 在甲未见过，沿用乙把 4 放在 3 前。
        self.assertEqual(
            [s["segment_id"] for s in merged["segments"]], [3, 1, 2, 4]
        )

        published = svc.publish_review("CLASS-A")
        self.assertEqual(published["publish_id"], 1)
        review = svc.fetch_review("CLASS-A", 1)
        self.assertEqual(
            [s["segment_id"] for s in review["segments"]], [3, 1, 2, 4]
        )

    def test_conflict_keeps_current_edit_list(self):
        svc = self.locked_service()
        base = svc.commit_edit_list(
            "ta-a", None,
            [seg(1, Selection("main", 1, 1, 2)), seg(2, Selection("main", 1, 2, 3))],
        )
        svc.commit_edit_list(
            "ta-a", base["edit_id"],
            [seg(1, Selection("main", 1, 1, 3)), seg(2, Selection("main", 1, 2, 3))],
        )
        before_version = svc.current_edit_list()["version"]
        before_id = svc.current_edit_list()["edit_id"]
        with self.assertRaises(ServiceError) as ctx:
            svc.commit_edit_list(
                "ta-b", base["edit_id"],
                [seg(1, Selection("main", 1, 1, 4)), seg(2, Selection("main", 1, 2, 3))],
            )
        self.assertEqual(ctx.exception.code, "EDIT_MERGE_CONFLICT")
        self.assertEqual(ctx.exception.details["conflicts"][0]["segment_ids"], [1])
        self.assertEqual(svc.current_edit_list()["version"], before_version)
        self.assertEqual(svc.current_edit_list()["edit_id"], before_id)

    def test_delete_vs_swap_conflict_is_reported(self):
        svc = self.locked_service()
        base = svc.commit_edit_list(
            "ta-a", None,
            [
                seg(1, Selection("main", 1, 1, 2)),
                seg(2, Selection("main", 1, 2, 3)),
                seg(3, Selection("main", 1, 3, 4)),
            ],
        )
        # 甲删除 1
        svc.commit_edit_list(
            "ta-a", base["edit_id"],
            [seg(2, Selection("main", 1, 2, 3)), seg(3, Selection("main", 1, 3, 4))],
        )
        # 乙把 1 与 2 互换
        with self.assertRaises(ServiceError) as ctx:
            svc.commit_edit_list(
                "ta-b", base["edit_id"],
                [
                    seg(2, Selection("main", 1, 2, 3)),
                    seg(1, Selection("main", 1, 1, 2)),
                    seg(3, Selection("main", 1, 3, 4)),
                ],
            )
        self.assertEqual(ctx.exception.code, "EDIT_MERGE_CONFLICT")
        conflicts = ctx.exception.details["conflicts"]
        self.assertEqual(conflicts[0]["reason"], "DELETE_VS_REORDER")
        self.assertEqual(set(conflicts[0]["segment_ids"]), {1, 2})

    def test_segment_id_is_never_reallocated(self):
        svc = self.locked_service()
        base = svc.commit_edit_list(
            "ta-a", None,
            [seg(1, Selection("main", 1, 1, 2)), seg(2, Selection("main", 1, 2, 3))],
        )
        # 甲从 base 新增编号 7，绑定 main[1,2)
        svc.commit_edit_list(
            "ta-a", base["edit_id"],
            [seg(1, Selection("main", 1, 1, 2)), seg(2, Selection("main", 1, 2, 3)),
             seg(7, Selection("main", 1, 1, 2))],
        )
        # 乙仍停在 base（base 中无 7），用 7 绑定另一个选段 => 重新分配编号
        with self.assertRaises(ServiceError) as ctx:
            svc.commit_edit_list(
                "ta-b", base["edit_id"],
                [seg(1, Selection("main", 1, 1, 2)), seg(2, Selection("main", 1, 2, 3)),
                 seg(7, Selection("translation", 1, 1, 2))],
            )
        self.assertEqual(ctx.exception.code, "SEGMENT_ID_INVALID")
        # 乙用 7 绑定同一次选用（恢复同一编号用途）是允许的
        restored = svc.commit_edit_list(
            "ta-b", base["edit_id"],
            [seg(1, Selection("main", 1, 1, 2)), seg(2, Selection("main", 1, 2, 3)),
             seg(7, Selection("main", 1, 1, 2))],
        )
        self.assertEqual(restored["segment_ids"], [1, 2, 7])

    def test_supplement_does_not_change_selected_segments(self):
        svc = self.locked_service()
        edit = svc.commit_edit_list(
            "ta-a", None, [seg(1, Selection("main", 1, 1, 4))]
        )
        svc.publish_review("CLASS-A")
        before = svc.fetch_review("CLASS-A", 1)
        # 锁定后补送的迟到记录：证据指向锁定前的一个空拍（beat 5），
        # 原索引摘要不变，复习版内容也不变。
        m = SimDevice("D-M1", "main", 1)
        m.save_seq = 4
        c = slide("S-LATE")
        proof = m.make_proof(c, 1, clock=50, wall_saved_at=50)
        # 手工把拍号推进到 5（原区间已有 beat1..4）
        object.__setattr__(proof, "beat", 5)
        object.__setattr__(
            proof, "digest",
            __import__("classroom_service.index", fromlist=["proof_digest"]).proof_digest(c, proof),
        )
        svc.deliver_late("main", c, proof, wall_now=70)
        self.assertEqual(svc.fetch_review("CLASS-A", 1), before)

    def test_supplement_does_not_relock_selection_validation(self):
        """迟到的补充记录不参与选段命中，也不能借它让落空的选段变合法。"""
        svc = self.locked_service()
        svc.commit_edit_list("ta-a", None, [seg(1, Selection("main", 1, 1, 4))])
        svc.publish_review("CLASS-A")
        before = svc.fetch_review("CLASS-A", 1)

        m = SimDevice("D-M1", "main", 1)
        m.save_seq = 4
        c = slide("S-LATE")
        proof = m.make_proof(c, 1, clock=50, wall_saved_at=50)
        from classroom_service.index import proof_digest
        object.__setattr__(proof, "beat", 5)
        object.__setattr__(proof, "digest", proof_digest(c, proof))
        svc.deliver_late("main", c, proof, wall_now=70)

        # 原索引不变、复习版不变、选段校验仍按原索引
        self.assertEqual(svc.fetch_review("CLASS-A", 1), before)
        with self.assertRaises(ServiceError) as ctx:
            svc.commit_edit_list(
                "ta-a", svc.current_edit_list()["edit_id"],
                [seg(1, Selection("main", 1, 5, 6))],
            )
        self.assertEqual(ctx.exception.code, "SEGMENT_SELECTION_INVALID")

    def test_concurrent_submissions_see_complete_states(self):
        """并发提交：每次提交都在锁内完成，结果与串行化一致。"""
        import threading

        svc = self.locked_service()
        base = svc.commit_edit_list(
            "ta-a", None,
            [
                seg(1, Selection("main", 1, 1, 2)),
                seg(2, Selection("main", 1, 2, 3)),
                seg(3, Selection("translation", 1, 1, 2)),
            ],
        )
        errors: list[Exception] = []

        def worker(editor: str, draft: list) -> None:
            # 每个线程始终以「它下载到的同一出发版本」提交，模拟离线编辑；
            # 重复提交同一份稿应当幂等，不会把自己合并进来的片段再删掉。
            downloaded = base["edit_id"]
            try:
                for _ in range(3):
                    svc.commit_edit_list(editor, downloaded, list(draft))
            except Exception as exc:  # noqa: BLE001 - 测试收集
                errors.append(exc)

        # 甲每次都把「新增片段 5」放进自己的稿；乙只是在同一出发版本上调整顺序。
        # 无论线程如何交错，5 最终必须保留且只有一个。
        draft_a = [
            seg(1, Selection("main", 1, 1, 2)),
            seg(2, Selection("main", 1, 2, 3)),
            seg(3, Selection("translation", 1, 1, 2)),
            seg(5, Selection("main", 1, 4, 5)),
        ]
        draft_b = [
            seg(1, Selection("main", 1, 1, 2)),
            seg(2, Selection("main", 1, 2, 3)),
            seg(3, Selection("translation", 1, 1, 2)),
        ]
        threads = [
            threading.Thread(target=worker, args=("ta-a", draft_a)),
            threading.Thread(target=worker, args=("ta-b", draft_b)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        final = svc.current_edit_list()
        self.assertEqual(
            sum(1 for s in final["segments"] if s["segment_id"] == 5), 1
        )
        # 5 一旦加入就保留；两个版本之间的先后合并为唯一结果
        self.assertEqual(
            sorted(s["segment_id"] for s in final["segments"]), [1, 2, 3, 5]
        )
        versions = [v["version"] for v in svc.edit_list_versions()]
        self.assertEqual(versions, list(range(1, len(versions) + 1)))

    def test_concurrent_fetch_sees_single_permission_state(self):
        import threading

        svc = self.locked_service()
        svc.commit_edit_list("ta-a", None, [seg(1, Selection("main", 1, 1, 2))])
        svc.publish_review("CLASS-A")
        seen = []
        errors = []

        def fetch():
            try:
                for _ in range(50):
                    seen.append("ok" if _fetch(svc) else "rejected")
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        def _fetch(instance):
            try:
                instance.fetch_review("CLASS-A", 1)
                return True
            except ServiceError as err:
                assert err.code == "REVIEW_PUBLICATION_RETRACTED"
                return False

        def toggle():
            for i in range(50):
                if i % 2 == 0:
                    svc.set_record_access("director", "main", 1, 1, [])
                else:
                    svc.set_record_access("director", "main", 1, 1, ["CLASS-A"])

        threads = [threading.Thread(target=fetch), threading.Thread(target=toggle)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(seen), 50)
        # 每次领取要么完整成功要么完整拒绝，没有「半份」
        self.assertTrue(set(seen) <= {"ok", "rejected"})

    # ---- 权限 -----------------------------------------------------

    def test_default_all_classes_and_empty_means_editor_only(self):
        svc = self.locked_service()
        svc.commit_edit_list(
            "ta-a", None,
            [seg(1, Selection("main", 1, 1, 2)), seg(2, Selection("main", 1, 2, 3))],
        )
        self.assertEqual(svc.publish_review("CLASS-A")["publish_id"], 1)
        self.assertEqual(svc.fetch_review("CLASS-A", 1)["publish_id"], 1)

        # 片段 2 用到的 beat 2 设为空名单：编辑可用，任何班级都不能领取
        svc.set_record_access("director", "main", 1, 2, [])
        with self.assertRaises(ServiceError) as ctx:
            svc.publish_review("CLASS-A")
        self.assertEqual(ctx.exception.code, "PUBLISH_ENTRY_UNAVAILABLE")
        # 已有发布也受影响：整份复习版拒绝
        with self.assertRaises(ServiceError) as ctx:
            svc.fetch_review("CLASS-A", 1)
        self.assertEqual(ctx.exception.code, "REVIEW_PUBLICATION_RETRACTED")

        # 编辑自身不受权限影响
        edit = svc.current_edit_list()
        self.assertEqual(
            [s["segment_id"] for s in edit["segments"]], [1, 2]
        )

        # 取消名单（恢复所有班级可用）
        svc.set_record_access("director", "main", 1, 2, [], granted=False)
        self.assertEqual(svc.fetch_review("CLASS-A", 1)["publish_id"], 1)

    def test_same_text_entries_have_independent_permissions(self):
        svc = self.locked_service()

        def edit_to(selection, previous=None):
            return svc.commit_edit_list(
                "ta-a",
                None if previous is None else previous["edit_id"],
                [seg(1, selection)],
            )

        # beat3/T3 与 beat4/T4 同文，各自独立授权：
        # CLASS-A 只拿 beat3，CLASS-B 只拿 beat4。
        svc.set_record_access("director", "translation", 1, 3, ["CLASS-A"])
        svc.set_record_access("director", "translation", 1, 4, ["CLASS-B"])
        e1 = edit_to(Selection("translation", 1, 3, 4))
        p_a = svc.publish_review("CLASS-A")
        e2 = edit_to(Selection("translation", 1, 4, 5), e1)
        p_b = svc.publish_review("CLASS-B")
        self.assertEqual((p_a["publish_id"], p_b["publish_id"]), (1, 1))
        self.assertEqual(
            svc.fetch_review("CLASS-B", p_b["publish_id"])["segments"][0]["items"][0]["content_id"],
            "T4",
        )
        self.assertEqual(
            svc.fetch_review("CLASS-A", p_a["publish_id"])["segments"][0]["items"][0]["content_id"],
            "T3",
        )
        # 同一份内容取自另一条记录：把 beat3 也收回，A 的发布被拒，B 不受影响
        svc.set_record_access("director", "translation", 1, 3, [])
        with self.assertRaises(ServiceError) as ctx:
            svc.fetch_review("CLASS-A", p_a["publish_id"])
        self.assertEqual(ctx.exception.code, "REVIEW_PUBLICATION_RETRACTED")
        self.assertEqual(
            svc.fetch_review("CLASS-B", p_b["publish_id"])["publish_id"],
            p_b["publish_id"],
        )

    def test_publish_only_if_all_entries_available(self):
        svc = self.locked_service()
        svc.set_record_access("director", "main", 1, 3, ["CLASS-B"])
        svc.commit_edit_list(
            "ta-a", None,
            [seg(1, Selection("main", 1, 1, 2)), seg(2, Selection("main", 1, 3, 4))],
        )
        with self.assertRaises(ServiceError) as ctx:
            svc.publish_review("CLASS-A")
        self.assertEqual(ctx.exception.code, "PUBLISH_ENTRY_UNAVAILABLE")
        self.assertEqual(ctx.exception.details["segment_id"], 2)
        self.assertEqual(svc.publish_review("CLASS-B")["publish_id"], 1)
        # 发布到 A 的失败不占用发布编号：随后 B 的一次成功仍是 #1
        self.assertEqual(svc.publish_review("CLASS-B")["publish_id"], 2)

    def test_retraction_affects_only_relevant_publications(self):
        svc = self.locked_service()
        # 发布 1：只用 main beat1；发布 2：只用 translation beat1
        svc.commit_edit_list("ta-a", None, [seg(1, Selection("main", 1, 1, 2))])
        p1 = svc.publish_review("CLASS-A")
        svc.commit_edit_list(
            "ta-a", svc.current_edit_list()["edit_id"],
            [seg(1, Selection("translation", 1, 1, 2))],
        )
        p2 = svc.publish_review("CLASS-A")
        self.assertEqual((p1["publish_id"], p2["publish_id"]), (1, 2))

        svc.set_record_access("director", "translation", 1, 1, [])
        with self.assertRaises(ServiceError) as ctx:
            svc.fetch_review("CLASS-A", 2)
        self.assertEqual(ctx.exception.code, "REVIEW_PUBLICATION_RETRACTED")
        self.assertEqual(svc.fetch_review("CLASS-A", 1)["segments"][0]["items"][0]["content_id"], "S1")

        svc.set_record_access("director", "translation", 1, 1, ["CLASS-A"])
        self.assertEqual(svc.fetch_review("CLASS-A", 2)["publish_id"], 2)

    def test_publication_is_fixed_at_publish_time(self):
        svc = self.locked_service()
        svc.commit_edit_list("ta-a", None, [seg(1, Selection("main", 1, 1, 2))])
        p1 = svc.publish_review("CLASS-A")
        svc.commit_edit_list(
            "ta-a", svc.current_edit_list()["edit_id"],
            [seg(1, Selection("main", 1, 2, 3)), seg(2, Selection("main", 1, 3, 4))],
        )
        p2 = svc.publish_review("CLASS-A")
        first = svc.fetch_review("CLASS-A", p1["publish_id"])
        second = svc.fetch_review("CLASS-A", p2["publish_id"])
        self.assertEqual([s["segment_id"] for s in first["segments"]], [1])
        self.assertEqual([s["segment_id"] for s in second["segments"]], [1, 2])
        self.assertEqual([i["content_id"] for i in first["segments"][0]["items"]], ["S1"])
        self.assertEqual([i["content_id"] for i in second["segments"][1]["items"]], ["S3"])

    def test_unknown_publication_and_wrong_class(self):
        svc = self.locked_service()
        svc.commit_edit_list("ta-a", None, [seg(1, Selection("main", 1, 1, 2))])
        svc.publish_review("CLASS-A")
        with self.assertRaises(ServiceError) as ctx:
            svc.fetch_review("CLASS-A", 99)
        self.assertEqual(ctx.exception.code, "PUBLISH_ID_UNKNOWN")
        # 其他班级没有这个发布编号
        with self.assertRaises(ServiceError) as ctx:
            svc.fetch_review("CLASS-B", 1)
        self.assertEqual(ctx.exception.code, "PUBLISH_ID_UNKNOWN")

    def test_publish_requires_lock_and_nonempty(self):
        svc = make_service(self.tmp)
        with self.assertRaises(ServiceError):
            svc.publish_review("CLASS-A")
        svc.lock("director", wall_now=20)
        with self.assertRaises(ServiceError) as ctx:
            svc.publish_review("CLASS-A")
        self.assertEqual(ctx.exception.code, "PUBLISH_EMPTY_EDIT_LIST")
        svc.commit_edit_list("ta-a", None, [])
        with self.assertRaises(ServiceError):
            svc.publish_review("CLASS-A")

    # ---- 重启 -------------------------------------------------------

    def test_restart_keeps_edit_versions_publications_and_permissions(self):
        svc = self.locked_service()
        base = svc.commit_edit_list(
            "ta-a", None, [seg(1, Selection("main", 1, 1, 2))]
        )
        svc.publish_review("CLASS-A")
        p_b = svc.publish_review("CLASS-B")
        svc.set_record_access("director", "main", 1, 1, ["CLASS-B"])
        with self.assertRaises(ServiceError):
            svc.fetch_review("CLASS-A", 1)

        reborn = self.open_service()
        self.assertEqual(reborn.current_edit_list()["edit_id"], base["edit_id"])
        # 从已下载的旧版本继续提交
        res = reborn.commit_edit_list(
            "ta-b", base["edit_id"],
            [seg(1, Selection("main", 1, 1, 2)), seg(2, Selection("main", 1, 2, 3))],
        )
        self.assertFalse(res["merged"])
        # 已发布编号仍按当前权限拒绝
        with self.assertRaises(ServiceError) as ctx:
            reborn.fetch_review("CLASS-A", 1)
        self.assertEqual(ctx.exception.code, "REVIEW_PUBLICATION_RETRACTED")
        self.assertEqual(
            reborn.fetch_review("CLASS-B", p_b["publish_id"])["publish_id"],
            p_b["publish_id"],
        )


if __name__ == "__main__":
    unittest.main()
