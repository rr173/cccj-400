"""作业双评 / 仲裁 / 回避级联 / 公布领取流程测试。

覆盖：批次登记前置与校验、双评取整与超差仲裁、令牌绑定那一对评分、
回避关系的即时级联失效与替补、相同分数不复活旧仲裁、发布编号停止领取
与审计链、重启重放续跑、截断行原子性与并发串行。
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

from classroom_service.gradebook import GradebookCoordinator
from classroom_service.grading import work_projection
from classroom_service.service import ClassroomService, ServiceError
from classroom_service.storage import EventStore


RULES = [
    {"item_id": "theory", "label": "理论题", "max_score": 40, "tolerance": 4},
    {"item_id": "practice", "label": "实践题", "max_score": 60, "tolerance": 6},
]

WORKS = [
    {"work_id": "HW1", "authors": ["stu1"], "body": "HW1 匿名正文：……（不含姓名）"},
    {"work_id": "HW2", "authors": ["stu2", "stu3"], "body": "HW2 匿名正文：……（两位作者）"},
    {"work_id": "HW3", "authors": ["stu4"], "body": "HW3 匿名正文：……（尚未评完）"},
]


def make_env(tmp):
    """返回 (gradebook, factory)；课堂日志与评阅日志同目录、分文件。"""

    def factory(classroom_id):
        return ClassroomService(
            EventStore(os.path.join(tmp, f"{classroom_id}.events.jsonl")),
            data_dir=tmp,
        )

    gb = GradebookCoordinator(
        EventStore(os.path.join(tmp, "grading.events.jsonl")), factory
    )
    return gb, factory


def reopen(tmp):
    return make_env(tmp)


def lock_room(factory, classroom_id="C-301", wall_now=100):
    room = factory(classroom_id)
    room.start_class(classroom_id, wall_now=0, screens={"main": "DEV-MAIN-1"})
    room.lock("director", wall_now=wall_now)
    return room


def setup_batch(gb, batch_id="B1", works=None, rules=None, classroom="C-301",
                start=True):
    gb.register_batch(
        "registrar", classroom, batch_id,
        works if works is not None else WORKS,
        rules if rules is not None else RULES,
        wall_now=1,
    )
    if start:
        gb.start_batch("registrar", batch_id, wall_now=2)


def setup_hw1_pair(gb, *, rev_a="revA", rev_b="revB", arb="arb1",
                   scores_a=None, scores_b=None):
    """HW1 双评齐备并已指派仲裁（尚未提交裁决/公布）。

    全新日志中编号固定为 RA-1/RA-2、AR-1；返回视图与令牌。
    """
    scores_a = scores_a or {"theory": 30, "practice": 50}
    scores_b = scores_b or {"theory": 32, "practice": 58}
    gb.assign_reviewers("registrar", "HW1", rev_a, rev_b, wall_now=3)
    gb.submit_review(rev_a, "RA-1", scores_a, wall_now=5)
    gb.submit_review(rev_b, "RA-2", scores_b, wall_now=6)
    assigned = gb.assign_arbitrator("registrar", "HW1", arb, wall_now=8)
    view = gb.arbitration_view(arb, assigned["arbitration_id"])
    return {
        "arb_id": assigned["arbitration_id"],
        "pair_token": assigned["pair_token"],
        "view": view,
    }


def complete_hw1(gb, *, arb="arb1", **kwargs):
    """HW1 走完全程并发布 PG-1（theory 一致取 31；practice 仲裁 55；总分 86）。"""
    pair = setup_hw1_pair(gb, arb=arb, **kwargs)
    gb.submit_arbitration(arb, pair["arb_id"], pair["pair_token"],
                          {"practice": 55}, wall_now=10)
    pub = gb.publish_grades("registrar", "HW1", wall_now=11)
    return {"pair": pair, "publication": pub}


class BatchRegistrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="grading-test-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_register_requires_locked_classroom(self):
        gb, factory = make_env(self.tmp)
        # 课堂日志不存在
        with self.assertRaises(ServiceError) as ctx:
            gb.register_batch("reg", "C-NOPE", "B1", WORKS, RULES)
        self.assertEqual(ctx.exception.code, "CLASSROOM_NOT_LOCKED")
        # 课堂已开场但未锁定
        room = factory("C-OPEN")
        room.start_class("C-OPEN", wall_now=0, screens={"main": "D"})
        with self.assertRaises(ServiceError) as ctx:
            gb.register_batch("reg", "C-OPEN", "B1", WORKS, RULES)
        self.assertEqual(ctx.exception.code, "CLASSROOM_NOT_LOCKED")
        # 锁定后可以登记
        lock_room(factory)
        gb.register_batch("reg", "C-301", "B1", WORKS, RULES)
        self.assertEqual(gb.batch_status("B1")["status"], "registered")

    def test_register_validates_rules(self):
        gb, factory = make_env(self.tmp)
        lock_room(factory)
        bad_rules = [
            [{"item_id": "i", "max_score": 0, "tolerance": 1}],
            [{"item_id": "i", "max_score": -5, "tolerance": 1}],
            [{"item_id": "i", "max_score": True, "tolerance": 1}],
            [{"item_id": "i", "max_score": 10, "tolerance": -1}],
            [{"item_id": "i", "max_score": 10, "tolerance": 1},
             {"item_id": "i", "max_score": 20, "tolerance": 0}],
            [],
        ]
        for index, rules in enumerate(bad_rules):
            with self.subTest(rules=rules):
                with self.assertRaises(ServiceError) as ctx:
                    gb.register_batch("reg", "C-301", f"B-bad-{index}",
                                       WORKS, rules)
                self.assertEqual(ctx.exception.code, "GRADING_ITEM_RULE_INVALID")

    def test_register_validates_works_and_duplicate_ids(self):
        gb, factory = make_env(self.tmp)
        lock_room(factory)
        bad_works = [
            [],
            [{"work_id": "W", "authors": [], "body": "x"}],
            [{"work_id": "W", "authors": ["a", "a"], "body": "x"}],
            [{"work_id": "W", "authors": ["a"], "body": "   "}],
            [{"work_id": "W", "authors": ["a"]}],
        ]
        for index, works in enumerate(bad_works):
            with self.subTest(works=works):
                with self.assertRaises(ServiceError) as ctx:
                    gb.register_batch("reg", "C-301", f"B-w{index}", works, RULES)
                self.assertIn(ctx.exception.code,
                              ("GRADING_WORK_SPEC_INVALID", "GRADING_WORK_DUPLICATE"))
        setup_batch(gb)
        # 作业编号全局唯一（同一评阅日志内不能重复登记）
        with self.assertRaises(ServiceError) as ctx:
            gb.register_batch("reg", "C-301", "B2",
                              [{"work_id": "HW1", "authors": ["x"], "body": "y"}], RULES)
        self.assertEqual(ctx.exception.code, "GRADING_WORK_DUPLICATE")
        # 批次编号也唯一
        with self.assertRaises(ServiceError) as ctx:
            gb.register_batch("reg", "C-301", "B1",
                              [{"work_id": "HW9", "authors": ["x"], "body": "y"}], RULES)
        self.assertEqual(ctx.exception.code, "GRADING_BATCH_ALREADY_REGISTERED")

    def test_start_batch_lifecycle_and_assignment_gate(self):
        gb, factory = make_env(self.tmp)
        lock_room(factory)
        gb.register_batch("reg", "C-301", "B1", WORKS, RULES)
        with self.assertRaises(ServiceError) as ctx:
            gb.assign_reviewers("reg", "HW1", "r1", "r2")
        self.assertEqual(ctx.exception.code, "GRADING_BATCH_NOT_STARTED")
        gb.start_batch("reg", "B1")
        with self.assertRaises(ServiceError) as ctx:
            gb.start_batch("reg", "B1")
        self.assertEqual(ctx.exception.code, "GRADING_BATCH_ALREADY_STARTED")
        with self.assertRaises(ServiceError) as ctx:
            gb.start_batch("reg", "NOPE")
        self.assertEqual(ctx.exception.code, "GRADING_BATCH_UNKNOWN")


class ReviewAssignmentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="grading-review-")
        self.gb, self.factory = make_env(self.tmp)
        lock_room(self.factory)
        setup_batch(self.gb)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_assign_two_different_reviewers_with_conflict_rules(self):
        gb = self.gb
        with self.assertRaises(ServiceError) as ctx:
            gb.assign_reviewers("reg", "HW1", "revA", "revA")
        self.assertEqual(ctx.exception.code, "GRADING_REVIEWERS_MUST_DIFFER")
        # 作者本人不能评自己的作业
        with self.assertRaises(ServiceError) as ctx:
            gb.assign_reviewers("reg", "HW1", "stu1", "revB")
        self.assertEqual(ctx.exception.code, "GRADING_AUTHOR_CANNOT_PARTICIPATE")
        # 多作者作业：与任一作者有回避关系即拒绝
        gb.set_recusal("reg", "revX", "stu3", True)
        with self.assertRaises(ServiceError) as ctx:
            gb.assign_reviewers("reg", "HW2", "revX", "revD")
        self.assertEqual(ctx.exception.code, "GRADING_RECUSAL_CONFLICT")
        # 无冲突的两人可以指派；一次指派后不能再对该作业初次指派
        gb.assign_reviewers("reg", "HW1", "revA", "revB")
        self.assertEqual(gb._state.appointments["RA-1"]["slot"], 1)
        self.assertEqual(gb._state.appointments["RA-2"]["slot"], 2)
        with self.assertRaises(ServiceError) as ctx:
            gb.assign_reviewers("reg", "HW1", "revC", "revD")
        self.assertEqual(ctx.exception.code, "GRADING_REVIEWERS_ALREADY_ASSIGNED")

    def test_reviewer_view_is_anonymous_and_scoped(self):
        gb = self.gb
        gb.assign_reviewers("reg", "HW1", "revA", "revB")
        view = gb.review_view("revA", "RA-1")
        self.assertEqual(view["anon_code"], "ANON-0001")
        self.assertEqual([i["item_id"] for i in view["items"]],
                         ["theory", "practice"])
        blob = json.dumps(view, ensure_ascii=False)
        self.assertNotIn("stu1", blob)          # 看不到作者
        self.assertNotIn("revB", blob)          # 看不到另一评阅人
        self.assertNotIn("RA-2", blob)
        # 只能看自己的指派
        with self.assertRaises(ServiceError) as ctx:
            gb.review_view("revB", "RA-1")
        self.assertEqual(ctx.exception.code, "GRADING_ACTOR_MISMATCH")
        tasks = gb.reviewer_tasks("revA")
        self.assertEqual([t["appointment_id"] for t in tasks], ["RA-1"])
        self.assertFalse(tasks[0]["submitted"])

    def test_submit_review_validation(self):
        gb = self.gb
        gb.assign_reviewers("reg", "HW1", "revA", "revB")
        # 身份不符
        with self.assertRaises(ServiceError) as ctx:
            gb.submit_review("revB", "RA-1", {"theory": 30, "practice": 50})
        self.assertEqual(ctx.exception.code, "GRADING_ACTOR_MISMATCH")
        # 未知指派
        with self.assertRaises(ServiceError) as ctx:
            gb.submit_review("revA", "RA-99", {"theory": 30, "practice": 50})
        self.assertEqual(ctx.exception.code, "GRADING_APPOINTMENT_UNKNOWN")
        cases = [
            ({"theory": 30, "practice": 61}, "超满分"),
            ({"theory": -1, "practice": 50}, "负分"),
            ({"theory": 30}, "缺项"),
            ({"theory": 30, "practice": 50, "extra": 1}, "未知项"),
            ({"theory": True, "practice": 50}, "布尔冒充整数"),
            ({"theory": "30", "practice": 50}, "字符串"),
        ]
        for scores, label in cases:
            with self.subTest(label=label):
                with self.assertRaises(ServiceError) as ctx:
                    gb.submit_review("revA", "RA-1", scores)
                self.assertEqual(ctx.exception.code, "GRADING_SCORE_INVALID")
        # 字典或 [{item_id,score}] 两种形态都接受
        gb.submit_review("revA", "RA-1", [
            {"item_id": "theory", "score": 30},
            {"item_id": "practice", "score": 50},
        ])
        self.assertTrue(gb.review_view("revA", "RA-1")["submitted"])
        # 每指派仅一份
        with self.assertRaises(ServiceError) as ctx:
            gb.submit_review("revA", "RA-1", {"theory": 31, "practice": 51})
        self.assertEqual(ctx.exception.code, "GRADING_REVIEW_ALREADY_SUBMITTED")

    def test_agreed_items_floor_average_and_tolerance_boundary(self):
        gb = self.gb
        gb.assign_reviewers("reg", "HW1", "revA", "revB")
        # theory: 31 vs 32，差 1 <= 4 -> (31+32)//2 = 31（向下取整）
        # practice: 50 vs 58，差 8 > 6 -> 争议
        gb.submit_review("revA", "RA-1", {"theory": 31, "practice": 50})
        gb.submit_review("revB", "RA-2", {"theory": 32, "practice": 58})
        proj = work_projection(gb._state, "HW1")
        self.assertEqual(proj["resolutions"]["theory"]["state"], "agreed")
        self.assertEqual(proj["finals"]["theory"], 31)
        self.assertEqual(proj["resolutions"]["theory"]["floor_average"], 31)
        self.assertEqual(proj["disputed_items"], ["practice"])
        self.assertNotIn("practice", proj["finals"])
        self.assertFalse(proj["complete"])
        # 分差恰好等于允许值 -> 一致
        gb.assign_reviewers("reg", "HW3", "revF", "revG")
        gb.submit_review("revF", "RA-3", {"theory": 20, "practice": 30})
        gb.submit_review("revG", "RA-4", {"theory": 24, "practice": 36})
        proj3 = work_projection(gb._state, "HW3")
        # theory 差 4 == tolerance 4 -> 22；practice 差 6 == tol 6 -> 33
        self.assertEqual(proj3["disputed_items"], [])
        self.assertEqual(proj3["finals"], {"theory": 22, "practice": 33})


class ArbitrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="grading-arb-")
        self.gb, self.factory = make_env(self.tmp)
        lock_room(self.factory)
        setup_batch(self.gb)
        self.pair = setup_hw1_pair(self.gb)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_arbitrator_eligibility_and_assignment_gates(self):
        gb = self.gb
        # HW3 只有一份评分 -> 评分对不齐
        gb.assign_reviewers("reg", "HW3", "revF", "revG")
        gb.submit_review("revF", "RA-3", {"theory": 20, "practice": 30})
        with self.assertRaises(ServiceError) as ctx:
            gb.assign_arbitrator("reg", "HW3", "arbX")
        self.assertEqual(ctx.exception.code, "GRADING_SCORE_PAIR_INCOMPLETE")
        # HW3 两份评分且全部不超差 -> 无需仲裁
        gb.submit_review("revG", "RA-4", {"theory": 24, "practice": 36})
        with self.assertRaises(ServiceError) as ctx:
            gb.assign_arbitrator("reg", "HW3", "arbX")
        self.assertEqual(ctx.exception.code, "GRADING_NO_DISPUTED_ITEM")
        # HW1 已有生效仲裁指派（未提交也算）-> 不能重复指派同一对
        with self.assertRaises(ServiceError) as ctx:
            gb.assign_arbitrator("reg", "HW1", "arb2")
        self.assertEqual(ctx.exception.code, "GRADING_ARBITRATION_ALREADY_ASSIGNED")
        # HW2 双评齐备且超差；评阅人不能仲裁同一份作业
        gb.assign_reviewers("reg", "HW2", "revC", "revD")
        gb.submit_review("revC", "RA-5", {"theory": 38, "practice": 40})
        gb.submit_review("revD", "RA-6", {"theory": 30, "practice": 42})
        with self.assertRaises(ServiceError) as ctx:
            gb.assign_arbitrator("reg", "HW2", "revC")
        self.assertEqual(ctx.exception.code, "GRADING_ARBITRATOR_CONFLICT")
        # 作者不能仲裁
        with self.assertRaises(ServiceError) as ctx:
            gb.assign_arbitrator("reg", "HW2", "stu2")
        self.assertEqual(ctx.exception.code, "GRADING_AUTHOR_CANNOT_PARTICIPATE")
        # 回避关系命中
        gb.set_recusal("reg", "arbX", "stu2", True)
        with self.assertRaises(ServiceError) as ctx:
            gb.assign_arbitrator("reg", "HW2", "arbX")
        self.assertEqual(ctx.exception.code, "GRADING_RECUSAL_CONFLICT")

    def test_arbitration_view_anonymous_and_binds_pair_token(self):
        view = self.pair["view"]
        self.assertEqual(view["schema"], "grading-arbitration-task/1")
        self.assertEqual(view["disputed_items"], ["practice"])
        self.assertEqual([s["sheet"] for s in view["score_sheets"]], [1, 2])
        blob = json.dumps(view, ensure_ascii=False)
        for secret in ("revA", "revB", "RA-1", "RA-2", "stu1"):
            self.assertNotIn(secret, blob)
        self.assertEqual(view["pair_token"], self.pair["pair_token"])
        # 非仲裁本人不能看
        with self.assertRaises(ServiceError):
            self.gb.arbitration_view("arb2", self.pair["arb_id"])

    def test_submit_arbitration_requires_matching_token_and_disputed_only(self):
        gb = self.gb
        arb_id = self.pair["arb_id"]
        token = self.pair["pair_token"]
        # 错误令牌
        with self.assertRaises(ServiceError) as ctx:
            gb.submit_arbitration("arb1", arb_id, "pair-wrong", {"practice": 55})
        self.assertEqual(ctx.exception.code, "GRADING_ARBITRATION_BASE_STALE")
        # 只允许超差项且必须全覆盖
        with self.assertRaises(ServiceError) as ctx:
            gb.submit_arbitration("arb1", arb_id, token, {"theory": 31})
        self.assertEqual(ctx.exception.code, "GRADING_SCORE_INVALID")
        with self.assertRaises(ServiceError) as ctx:
            gb.submit_arbitration("arb1", arb_id, token, {"practice": 99})
        self.assertEqual(ctx.exception.code, "GRADING_SCORE_INVALID")
        # 合法提交后重复裁决被拒
        gb.submit_arbitration("arb1", arb_id, token, {"practice": 55})
        with self.assertRaises(ServiceError) as ctx:
            gb.submit_arbitration("arb1", arb_id, token, {"practice": 56})
        self.assertEqual(ctx.exception.code, "GRADING_ARBITRATION_ALREADY_SUBMITTED")

    def test_unsubmitted_arbitration_voided_by_pair_break_and_recovered(self):
        """仲裁已指派但未裁决时评分对断裂：旧仲裁作废，替补后可重新仲裁公布。"""
        gb = self.gb
        token = self.pair["pair_token"]
        # 新增回避命中槽位 1 评阅人 revA（HW1 作者正是 stu1）
        result = gb.set_recusal("registrar", "revA", "stu1", True)
        invalid = {x["appointment_id"]: x["reason_code"]
                   for x in result["invalidated_appointments"]}
        self.assertEqual(invalid, {"RA-1": "RECUSAL_ADDED", "AR-1": "BASE_PAIR_BROKEN"})
        # 未提交的仲裁视图/提交都被拒
        with self.assertRaises(ServiceError) as ctx:
            gb.arbitration_view("arb1", "AR-1")
        self.assertEqual(ctx.exception.code, "GRADING_APPOINTMENT_INVALIDATED")
        with self.assertRaises(ServiceError) as ctx:
            gb.submit_arbitration("arb1", "AR-1", token, {"practice": 55})
        self.assertEqual(ctx.exception.code, "GRADING_APPOINTMENT_INVALIDATED")
        # revB 的评分保留；派替补 RA-3 且打出相同分数
        self.assertEqual(gb._state.appointments["RA-2"]["status"], "active")
        sub = gb.assign_substitute_reviewer("registrar", "HW1", "revE", slot=1)
        self.assertEqual(sub["appointment_id"], "RA-3")
        gb.submit_review("revE", "RA-3", {"theory": 30, "practice": 50})
        proj = work_projection(gb._state, "HW1")
        self.assertNotEqual(proj["pair_token"], token)
        assigned = gb.assign_arbitrator("registrar", "HW1", "arb2")
        self.assertEqual(assigned["arbitration_id"], "AR-2")
        view = gb.arbitration_view("arb2", "AR-2")
        gb.submit_arbitration("arb2", "AR-2", view["pair_token"],
                              {"practice": 55})
        pub = gb.publish_grades("registrar", "HW1")
        self.assertEqual(pub["publication_id"], "PG-1")
        self.assertEqual(gb.claim_grades("stu1", "PG-1")["total"], 86)

    def test_publish_and_claim_report_hides_identities(self):
        gb = self.gb
        gb.submit_arbitration("arb1", self.pair["arb_id"], self.pair["pair_token"],
                              {"practice": 55})
        pub = gb.publish_grades("registrar", "HW1")
        self.assertEqual(pub["publication_id"], "PG-1")
        self.assertEqual(pub["total"], 86)          # 31 + 55
        self.assertTrue(pub["claimable"])
        report = gb.claim_grades("stu1", "PG-1")
        self.assertEqual(report["total"], 86)
        self.assertEqual([(i["item_id"], i["score"]) for i in report["items"]],
                         [("theory", 31), ("practice", 55)])
        blob = json.dumps(report, ensure_ascii=False)
        for secret in ("revA", "revB", "arb1", "RA-", "AR-"):
            self.assertNotIn(secret, blob)
        # 非作者不能领取
        with self.assertRaises(ServiceError) as ctx:
            gb.claim_grades("stu9", "PG-1")
        self.assertEqual(ctx.exception.code, "GRADING_AUTHOR_ONLY")
        # 未知编号
        with self.assertRaises(ServiceError) as ctx:
            gb.claim_grades("stu1", "PG-99")
        self.assertEqual(ctx.exception.code, "GRADING_PUBLICATION_UNKNOWN")
        # 作者列表能看到编号与可领取状态
        mine = gb.author_publications("stu1")
        self.assertEqual([m["publication_id"] for m in mine], ["PG-1"])
        self.assertTrue(mine[0]["claimable"])


class RecusalCascadeTest(unittest.TestCase):
    """完整编号链：HW1 先走完全程（RA-1/2、AR-1、PG-1），HW2 为
    RA-3/4、AR-2、PG-2，替补 RA-5、新仲裁 AR-3、新发布 PG-3。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="grading-recusal-")
        self.gb, self.factory = make_env(self.tmp)
        lock_room(self.factory)
        setup_batch(self.gb)
        complete_hw1(self.gb)  # PG-1（HW1，作者 stu1）
        # HW2：revC(槽1)/revD(槽2)，theory 超差仲裁，已发布 PG-2
        self.gb.assign_reviewers("reg", "HW2", "revC", "revD", wall_now=4)
        self.gb.submit_review("revC", "RA-3", {"theory": 38, "practice": 40}, wall_now=13)
        self.gb.submit_review("revD", "RA-4", {"theory": 30, "practice": 42}, wall_now=14)
        assigned = self.gb.assign_arbitrator("reg", "HW2", "arb2", wall_now=15)
        self.arb2_id = assigned["arbitration_id"]
        self.view2 = self.gb.arbitration_view("arb2", self.arb2_id)
        self.gb.submit_arbitration("arb2", self.arb2_id, self.view2["pair_token"],
                                  {"theory": 35}, wall_now=16)
        self.pub2 = self.gb.publish_grades("reg", "HW2", wall_now=17)
        self.assertEqual(self.pub2["publication_id"], "PG-2")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_recusal_against_any_coauthor_invalidates_chain(self):
        gb = self.gb
        # HW2 有两位作者 stu2/stu3；对第二位登记回避即命中
        result = gb.set_recusal("reg", "revC", "stu3", True, wall_now=18)
        invalid_ids = {x["appointment_id"]: x for x in result["invalidated_appointments"]}
        self.assertEqual(set(invalid_ids), {"RA-3", "AR-2"})
        self.assertEqual(invalid_ids["RA-3"]["reason_code"], "RECUSAL_ADDED")
        self.assertEqual(invalid_ids["AR-2"]["reason_code"], "BASE_PAIR_BROKEN")
        # 另一名有效评阅人 revD 的指派与评分保留
        self.assertEqual(gb._state.appointments["RA-4"]["status"], "active")
        self.assertIn("RA-4", gb._state.review_scores)
        # 原发布编号立即停止领取（两位作者都不行）
        for author in ("stu2", "stu3"):
            with self.assertRaises(ServiceError) as ctx:
                gb.claim_grades(author, "PG-2", wall_now=19)
            self.assertEqual(ctx.exception.code, "GRADING_PUBLICATION_STOPPED")
            self.assertTrue(ctx.exception.details["invalid_basis"])
        # 审计链保留失效原因
        history = gb.publication_history("HW2")
        p2 = next(p for p in history if p["publication_id"] == "PG-2")
        self.assertFalse(p2["claimable"])
        codes = {b["appointment_id"]: b["reason_code"] for b in p2["invalid_basis"]}
        self.assertEqual(codes["RA-3"], "RECUSAL_ADDED")
        self.assertEqual(codes["AR-2"], "BASE_PAIR_BROKEN")
        audit = gb.work_status("HW2")
        reasons = {a["appointment_id"]: a["reason_code"] for a in audit["appointments"]}
        self.assertEqual(reasons["RA-3"], "RECUSAL_ADDED")
        self.assertEqual(reasons["AR-2"], "BASE_PAIR_BROKEN")
        # 基于已失效指派的迟到提交（评阅/仲裁）一律拒绝
        with self.assertRaises(ServiceError) as ctx:
            gb.submit_review("revC", "RA-3", {"theory": 39, "practice": 41}, wall_now=20)
        self.assertEqual(ctx.exception.code, "GRADING_APPOINTMENT_INVALIDATED")
        with self.assertRaises(ServiceError) as ctx:
            gb.submit_arbitration("arb2", "AR-2", self.view2["pair_token"],
                                  {"theory": 36}, wall_now=20)
        self.assertEqual(ctx.exception.code, "GRADING_APPOINTMENT_INVALIDATED")
        # 作者列表中 PG-2 标记为不可领取；HW1 的 PG-1 不受影响
        listing = {m["publication_id"]: m for m in gb.author_publications("stu2")}
        self.assertFalse(listing["PG-2"]["claimable"])
        self.assertTrue(gb.publication_record("PG-1")["claimable"])

    def test_substitute_identical_scores_does_not_revive_old_arbitration(self):
        gb = self.gb
        gb.set_recusal("reg", "revC", "stu3", True, wall_now=18)
        old_token = self.view2["pair_token"]
        # 不传 slot：自动选择唯一失效的槽位 1，派替补 RA-5
        sub = gb.assign_substitute_reviewer("reg", "HW2", "revE", wall_now=21)
        new_ra = sub["appointment_id"]
        self.assertEqual(new_ra, "RA-5")
        self.assertEqual(sub["slot"], 1)
        # 仍有效的槽位不能重复替补
        with self.assertRaises(ServiceError) as ctx:
            gb.assign_substitute_reviewer("reg", "HW2", "revE", slot=2, wall_now=21)
        self.assertEqual(ctx.exception.code, "GRADING_REVIEW_SLOT_ALREADY_FILLED")
        # 替补打出与 revC 完全相同的分数
        gb.submit_review("revE", new_ra, {"theory": 38, "practice": 40}, wall_now=22)
        proj = work_projection(gb._state, "HW2")
        self.assertNotEqual(proj["pair_token"], old_token)
        self.assertEqual(proj["disputed_items"], ["theory"])
        # 旧仲裁 AR-2 仍作废
        with self.assertRaises(ServiceError) as ctx:
            gb.submit_arbitration("arb2", "AR-2", old_token, {"theory": 35})
        self.assertEqual(ctx.exception.code, "GRADING_APPOINTMENT_INVALIDATED")
        # 新评分对需要新仲裁人 AR-3
        assigned3 = gb.assign_arbitrator("reg", "HW2", "arb3", wall_now=23)
        self.assertEqual(assigned3["arbitration_id"], "AR-3")
        view3 = gb.arbitration_view("arb3", "AR-3")
        self.assertEqual(view3["pair_token"], proj["pair_token"])
        # 新仲裁看到的数值与旧对相同，但令牌/指派编号不同
        self.assertEqual(view3["score_sheets"][0]["scores"],
                         {"theory": 38, "practice": 40})
        gb.submit_arbitration("arb3", "AR-3", view3["pair_token"],
                              {"theory": 33}, wall_now=24)
        pub3 = gb.publish_grades("reg", "HW2", wall_now=25)
        self.assertEqual(pub3["publication_id"], "PG-3")
        self.assertEqual(pub3["total"], 33 + 41)
        report = gb.claim_grades("stu2", "PG-3", wall_now=26)
        self.assertEqual(report["items"][0]["score"], 33)
        self.assertEqual(report["items"][1]["score"], 41)
        # 旧编号 PG-2 仍然停止；新编号 PG-3 两位作者都可领取
        with self.assertRaises(ServiceError):
            gb.claim_grades("stu3", "PG-2")
        self.assertEqual(gb.claim_grades("stu3", "PG-3")["total"], 74)
        history = [p["publication_id"] for p in gb.publication_history("HW2")]
        self.assertEqual(history, ["PG-2", "PG-3"])
        # 新报告同样不泄露身份
        blob = json.dumps(report, ensure_ascii=False)
        for secret in ("revC", "revE", "revD", "arb2", "arb3"):
            self.assertNotIn(secret, blob)

    def test_substitute_cannot_match_other_active_reviewer(self):
        gb = self.gb
        gb.set_recusal("reg", "revC", "stu3", True, wall_now=18)  # RA-3 失效
        # 想让槽位 1 的替补就是槽位 2 在任评阅人 revD -> 拒绝
        with self.assertRaises(ServiceError) as ctx:
            gb.assign_substitute_reviewer("reg", "HW2", "revD", slot=1, wall_now=21)
        self.assertEqual(ctx.exception.code, "GRADING_REVIEWERS_MUST_DIFFER")
        # 没有失效槽位时不能派替补
        gb.set_recusal("reg", "revD", "stu2", True, wall_now=22)  # RA-4 也失效
        # 此时两个槽位都失效；显式给已失效的槽位 2 派 revE 可以
        sub = gb.assign_substitute_reviewer("reg", "HW2", "revE", slot=2, wall_now=23)
        self.assertEqual(sub["slot"], 2)

    def test_revoke_recusal_only_restores_future_eligibility(self):
        gb = self.gb
        gb.set_recusal("reg", "revC", "stu3", True, wall_now=18)
        gb.set_recusal("reg", "revC", "stu3", False, wall_now=27)
        self.assertFalse(gb._state.active_recusal("revC", "stu3"))
        # 旧指派仍失效，迟到提交仍被拒
        with self.assertRaises(ServiceError) as ctx:
            gb.submit_review("revC", "RA-3", {"theory": 39, "practice": 41})
        self.assertEqual(ctx.exception.code, "GRADING_APPOINTMENT_INVALIDATED")
        # 撤销后 revC 对新批次中作者 stu3 的作业恢复指派资格
        gb.register_batch(
            "reg", "C-301", "B2",
            [{"work_id": "HW4", "authors": ["stu3"], "body": "新批次正文"}],
            RULES, wall_now=28,
        )
        gb.start_batch("reg", "B2", wall_now=29)
        gb.assign_reviewers("reg", "HW4", "revC", "revH", wall_now=30)
        # 评阅序号已用到 RA-5（HW2 替补尚未发生；HW1 占 RA-1/2，HW2 占 RA-3/4）
        self.assertEqual(gb._state.appointments["RA-5"]["person_id"], "revC")
        self.assertEqual(gb._state.appointments["RA-5"]["status"], "active")

    def test_recusal_hits_arbitrator_directly(self):
        gb = self.gb
        # arb2 不是 HW2 作者，但教务登记 arb2 与作者 stu2 的回避
        gb.set_recusal("reg", "arb2", "stu2", True, wall_now=18)
        appt = gb._state.appointments["AR-2"]
        self.assertEqual(appt["status"], "invalidated")
        self.assertEqual(appt["reason_code"], "RECUSAL_ADDED")
        # 已提交裁决不能继续采用 -> PG-2 停止；HW1 的 PG-1 不受影响
        with self.assertRaises(ServiceError) as ctx:
            gb.claim_grades("stu2", "PG-2")
        self.assertEqual(ctx.exception.code, "GRADING_PUBLICATION_STOPPED")
        self.assertTrue(gb.claim_grades("stu1", "PG-1"))

    def test_recusal_unrelated_work_unaffected(self):
        gb = self.gb
        # setUp 已完成 HW1/PG-1；登记 revC 与 HW2 作者 stu2 的回避只影响 HW2
        gb.set_recusal("reg", "revC", "stu2", True, wall_now=18)
        self.assertTrue(gb.publication_record("PG-1")["claimable"])
        report = gb.claim_grades("stu1", "PG-1")
        self.assertEqual(report["publication_id"], "PG-1")
        # HW2 链被级联
        self.assertFalse(gb.publication_record("PG-2")["claimable"])


class RestartAndConcurrencyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="grading-restart-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_restart_restores_state_and_continues_unfinished_work(self):
        gb, factory = make_env(self.tmp)
        lock_room(factory)
        setup_batch(gb)
        gb.assign_reviewers("reg", "HW3", "revF", "revG", wall_now=3)
        gb.submit_review("revF", "RA-1", {"theory": 20, "practice": 30}, wall_now=5)
        # revG 尚未提交；重启
        reborn, _ = reopen(self.tmp)
        self.assertEqual(reborn.work_status("HW3"), gb.work_status("HW3"))
        self.assertEqual(reborn.status(), gb.status())
        # 新进程继续未完成流程
        reborn.submit_review("revG", "RA-2", {"theory": 24, "practice": 36}, wall_now=6)
        proj = work_projection(reborn._state, "HW3")
        self.assertEqual(proj["finals"], {"theory": 22, "practice": 33})
        pub = reborn.publish_grades("registrar", "HW3", wall_now=7)
        self.assertEqual(pub["publication_id"], "PG-1")
        report = reborn.claim_grades("stu4", "PG-1", wall_now=8)
        self.assertEqual(report["total"], 55)
        # 再次重启，发布与领取状态保留
        reborn2, _ = reopen(self.tmp)
        self.assertTrue(reborn2.publication_record("PG-1")["claimable"])
        self.assertEqual(reborn2.claim_grades("stu4", "PG-1")["total"], 55)

    def test_restart_keeps_stopped_publication_state_and_reasons(self):
        gb, factory = make_env(self.tmp)
        lock_room(factory)
        setup_batch(gb)
        gb.assign_reviewers("reg", "HW2", "revC", "revD", wall_now=4)
        gb.submit_review("revC", "RA-1", {"theory": 38, "practice": 40}, wall_now=13)
        gb.submit_review("revD", "RA-2", {"theory": 30, "practice": 42}, wall_now=14)
        assigned = gb.assign_arbitrator("reg", "HW2", "arb2", wall_now=15)
        view = gb.arbitration_view("arb2", assigned["arbitration_id"])
        gb.submit_arbitration("arb2", assigned["arbitration_id"],
                              view["pair_token"], {"theory": 35}, wall_now=16)
        gb.publish_grades("reg", "HW2", wall_now=17)   # 本日志首个发布 PG-1
        gb.set_recusal("reg", "revC", "stu3", True, wall_now=18)
        reborn, _ = reopen(self.tmp)
        with self.assertRaises(ServiceError) as ctx:
            reborn.claim_grades("stu2", "PG-1")
        self.assertEqual(ctx.exception.code, "GRADING_PUBLICATION_STOPPED")
        # 失效原因在重放后仍可核对
        history = reborn.publication_history("HW2")
        self.assertEqual(len(history), 1)
        self.assertFalse(history[0]["claimable"])
        codes = {b["appointment_id"]: b["reason_code"]
                 for b in history[0]["invalid_basis"]}
        self.assertEqual(codes["RA-1"], "RECUSAL_ADDED")
        self.assertEqual(codes["AR-1"], "BASE_PAIR_BROKEN")
        # 重放实例上仍可派替补继续流程
        sub = reborn.assign_substitute_reviewer("reg", "HW2", "revE", slot=1,
                                                wall_now=21)
        self.assertEqual(sub["appointment_id"], "RA-3")

    def test_truncated_last_line_not_effective(self):
        gb, factory = make_env(self.tmp)
        lock_room(factory)
        setup_batch(gb)
        gb.assign_reviewers("reg", "HW1", "revA", "revB")
        path = os.path.join(self.tmp, "grading.events.jsonl")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write('{"type":"GradePublished","event_id":999,"wall_at":1,'
                     '"publication_id":"PG-99"')
        reborn, _ = reopen(self.tmp)
        self.assertNotIn("PG-99", reborn._state.publications)
        self.assertIn("RA-1", reborn._state.appointments)
        # 截断命令视为未生效；实例内仍可继续提交
        reborn.submit_review("revA", "RA-1", {"theory": 30, "practice": 50})
        self.assertIn("RA-1", reborn._state.review_scores)

    def test_concurrent_reads_and_cascade_serialize(self):
        gb, factory = make_env(self.tmp)
        lock_room(factory)
        setup_batch(gb)
        gb.assign_reviewers("reg", "HW2", "revC", "revD", wall_now=4)
        gb.submit_review("revC", "RA-1", {"theory": 38, "practice": 40}, wall_now=13)
        gb.submit_review("revD", "RA-2", {"theory": 30, "practice": 42}, wall_now=14)
        assigned = gb.assign_arbitrator("reg", "HW2", "arb2", wall_now=15)
        view = gb.arbitration_view("arb2", assigned["arbitration_id"])
        gb.submit_arbitration("arb2", assigned["arbitration_id"],
                              view["pair_token"], {"theory": 35}, wall_now=16)
        gb.publish_grades("reg", "HW2", wall_now=17)   # PG-1

        errors = []
        stop = threading.Event()

        def reader():
            try:
                while not stop.is_set():
                    gb.status()
                    gb.work_status("HW2")
                    gb.author_publications("stu2")
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=reader) for _ in range(6)]
        for t in threads:
            t.start()
        gb.set_recusal("reg", "revC", "stu3", True, wall_now=18)
        sub = gb.assign_substitute_reviewer("reg", "HW2", "revE", slot=1, wall_now=21)
        gb.submit_review("revE", sub["appointment_id"],
                         {"theory": 38, "practice": 40}, wall_now=22)
        assigned3 = gb.assign_arbitrator("reg", "HW2", "arb3", wall_now=23)
        v3 = gb.arbitration_view("arb3", assigned3["arbitration_id"])
        gb.submit_arbitration("arb3", assigned3["arbitration_id"],
                              v3["pair_token"], {"theory": 33}, wall_now=24)
        gb.publish_grades("reg", "HW2", wall_now=25)   # PG-2
        stop.set()
        for t in threads:
            t.join(timeout=5)
        self.assertEqual(errors, [])
        # 并发交错后，新进程重放得到的审计状态与运行实例一致
        reborn, _ = reopen(self.tmp)
        self.assertEqual(reborn.work_status("HW2"), gb.work_status("HW2"))
        self.assertEqual(
            [p["publication_id"] for p in reborn.publication_history("HW2")],
            ["PG-1", "PG-2"],
        )


class PureRuleTest(unittest.TestCase):
    def test_pair_token_changes_with_appointment_even_for_identical_scores(self):
        from classroom_service.grading import pair_token

        sheets_old = [
            {"appointment_id": "RA-3", "scores": {"a": 80, "b": 40}},
            {"appointment_id": "RA-4", "scores": {"a": 95, "b": 42}},
        ]
        sheets_new = [
            {"appointment_id": "RA-5", "scores": {"a": 80, "b": 40}},
            {"appointment_id": "RA-4", "scores": {"a": 95, "b": 42}},
        ]
        t1 = pair_token(batch_id="B", work_id="W", item_ids=["a", "b"], sheets=sheets_old)
        t2 = pair_token(batch_id="B", work_id="W", item_ids=["a", "b"], sheets=sheets_new)
        self.assertNotEqual(t1, t2)
        # 同一对评分重复计算令牌稳定
        t1b = pair_token(batch_id="B", work_id="W", item_ids=["a", "b"], sheets=sheets_old)
        self.assertEqual(t1, t1b)


class GradingDemoScriptTest(unittest.TestCase):
    """以隔离模式子进程跑示例脚本的两段：运行 + 新进程重放续跑。"""

    def test_demo_script_run_and_replay(self):
        root = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        )
        script = os.path.join(root, "examples", "grading_demo.py")
        data_dir = tempfile.mkdtemp(prefix="grading-demo-sub-")
        try:
            run = subprocess.run(
                [sys.executable, "-I", script, data_dir],
                check=True, capture_output=True, text=True, cwd=data_dir,
            )
            self.assertIn("PG-3", run.stdout)
            self.assertIn("GRADING_PUBLICATION_STOPPED", run.stdout)
            replay = subprocess.run(
                [sys.executable, "-I", script, data_dir, "--replay"],
                check=True, capture_output=True, text=True, cwd=data_dir,
            )
            self.assertIn("REPLAY OK", replay.stdout)
            self.assertIn("PG-4", replay.stdout)
            self.assertIn("PG-5", replay.stdout)
            # 两段之后事件日志可被新协调器完整重放
            gb, _ = make_env(data_dir)
            self.assertEqual(
                [p["publication_id"] for p in gb.publication_history("HW-02")],
                ["PG-2", "PG-3"],
            )
            self.assertTrue(gb.publication_record("PG-5")["claimable"])
        except subprocess.CalledProcessError as exc:
            self.fail(
                f"示例脚本失败 exit={exc.returncode}\n"
                f"STDOUT:\n{exc.stdout}\nSTDERR:\n{exc.stderr}"
            )
        finally:
            shutil.rmtree(data_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
