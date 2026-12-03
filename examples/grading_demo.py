"""作业双评 / 仲裁 / 回避更正 / 重启续跑的可复跑示例（教务 + 评阅人 + 作者视角）。

剧情覆盖需求的每一条关键规则：

1. 教务为**已锁定课堂**登记一批作业（编号、一位/多位作者、去身份正文）
   与各评分项的整数满分、允许分差；start_batch 后作业/作者/规则固定。
2. 每份作业指派两名不同评阅人；评阅人只看到匿名正文与评分规则；
   每条有效指派提交一份完整整数分项评分。
3. 两份评分齐备：不超差项取平均分向下取整；超差项由教务另派仲裁人；
   仲裁人看到匿名正文与两份匿名评分，凭 pair_token 确认依据的仍是
   当时那一对评分，只为超差项定分，分数均在 [0, 满分]。
4. 作者不能评阅/仲裁自己的作业；两名评阅人不能仲裁同一份作业；
   教务随时登记/撤销回避；多作者作业涉及任一位即回避。
5. 新增回避立即失效涉及指派：已交评分/仲裁不能继续采用；另一有效
   评阅人的评分保留；旧仲裁连带作废——替补打出完全相同分数也不复活旧仲裁。
6. 撤销回避只恢复未来指派资格；旧编号的迟到提交在重新指派后仍被拒绝。
7. 全部定分后教务公布分项+总分（新编号）；只有作者能领取，报告不披露
   评阅人/仲裁人身份；依据失效后原编号立即停止领取；教务可核对历次
   发布依据的评分/裁决及失效原因；重新定分后另公布新编号。
8. 落盘重启：新进程仅重放事件日志，继续未完成的 HW-03/HW-04，
   已确认的指派、评分、发布与停止状态全部保留。

运行：
  python3 examples/grading_demo.py                 # 临时目录，跑完即清理
  python3 examples/grading_demo.py ./grading-data  # 落到指定目录（重跑先清空）
  python3 examples/grading_demo.py ./grading-data --replay   # 新进程重启续跑
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from classroom_service.gradebook import GradebookCoordinator  # noqa: E402
from classroom_service.grading import work_projection  # noqa: E402
from classroom_service.service import ClassroomService, ServiceError  # noqa: E402
from classroom_service.storage import EventStore  # noqa: E402


RULES = [
    {"item_id": "theory", "label": "理论题", "max_score": 40, "tolerance": 4},
    {"item_id": "practice", "label": "实践题", "max_score": 60, "tolerance": 6},
]

BATCH_WORKS = [
    {
        "work_id": "HW-01",
        "authors": ["stu-1"],
        "body": "《数据结构》期末作业正文：阐述平衡二叉树的旋转条件，"
                "并给出三种遍历的非递归实现（正文已去除姓名、学号等身份信息）。",
    },
    {
        "work_id": "HW-02",
        "authors": ["stu-2", "stu-3"],
        "body": "《操作系统》期末作业正文：分析调度算法的饥饿现象，"
                "对比时间片轮转与多级反馈队列（两位作者合作，正文已去身份）。",
    },
    {
        "work_id": "HW-03",
        "authors": ["stu-4"],
        "body": "《编译原理》期末作业正文：给出 LR(1) 分析表的构造过程，"
                "并讨论冲突消解（正文已去身份；第二位评阅人尚未交分）。",
    },
]


def _factory(data_dir: str):
    def factory(classroom_id: str) -> ClassroomService:
        return ClassroomService(
            EventStore(os.path.join(data_dir, f"{classroom_id}.events.jsonl")),
            data_dir=data_dir,
        )

    return factory


def _coordinator(data_dir: str) -> GradebookCoordinator:
    return GradebookCoordinator(
        EventStore(os.path.join(data_dir, "grading.events.jsonl")),
        _factory(data_dir),
    )


def _show(title: str, payload) -> None:
    print(f"\n=== {title} ===")
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def _expect_error(fn, code: str, label: str) -> None:
    try:
        fn()
    except ServiceError as err:
        print(f"  拒绝[{label}] -> {err.code}")
        assert err.code == code, (label, err.code, code)
        return
    raise AssertionError(f"期望被拒绝但成功了：{label}")


def prepare_locked_classroom(data_dir: str) -> None:
    """登记批次的前置：课堂必须已锁定（这里真实开场并锁定）。"""
    os.makedirs(data_dir, exist_ok=True)
    room = _factory(data_dir)("C-301")
    room.start_class("C-301", wall_now=0, screens={"main": "DEV-MAIN-1"})
    room.lock("director", wall_now=200)


def run(data_dir: str) -> dict:
    prepare_locked_classroom(data_dir)
    gb = _coordinator(data_dir)

    # ---- 1. 教务登记批次并开始评阅 -------------------------------------
    gb.register_batch(
        "registrar", "C-301", "B-2025-FINAL", BATCH_WORKS, RULES, wall_now=10,
    )
    gb.start_batch("registrar", "B-2025-FINAL", wall_now=11)
    print("批次 B-2025-FINAL 已开始评阅：3 份作业，2 个评分项"
          "（theory 满分40/允许差4；practice 满分60/允许差6）")

    # ---- 2. HW-01：一致项取整 + 超差仲裁 + 公布领取 ---------------------
    print("\n----- HW-01（作者 stu-1）：顺利流程 -----")
    gb.assign_reviewers("registrar", "HW-01", "rev-a", "rev-b", wall_now=12)
    task_a = gb.review_view("rev-a", "RA-1")
    print(f"评阅人 rev-a 看到匿名作业 {task_a['anon_code']}，"
          f"评分项 {[i['item_id'] for i in task_a['items']]}；"
          f"视图中不含作者与另一评阅人："
          f"{('stu-1' not in json.dumps(task_a, ensure_ascii=False))}")

    gb.submit_review("rev-a", "RA-1", {"theory": 30, "practice": 50}, wall_now=13)
    gb.submit_review("rev-b", "RA-2", {"theory": 32, "practice": 58}, wall_now=14)
    p1 = gb.work_status("HW-01")["projection"]
    print("两份评分：theory 30/32（差2≤4）-> 向下取整", p1["finals"]["theory"],
          "；practice 50/58（差8>6）-> 争议项", p1["disputed_items"])

    assigned = gb.assign_arbitrator("registrar", "HW-01", "arb-1", wall_now=15)
    arb_view = gb.arbitration_view("arb-1", assigned["arbitration_id"])
    print("仲裁人 arb-1 看到两份匿名评分单：",
          [(s["sheet"], s["scores"]) for s in arb_view["score_sheets"]],
          "；令牌", arb_view["pair_token"])
    # 仲裁提交必须带回当时看到的令牌；伪造令牌被拒
    _expect_error(
        lambda: gb.submit_arbitration(
            "arb-1", "AR-1", "pair-tampered", {"practice": 55}, wall_now=16),
        "GRADING_ARBITRATION_BASE_STALE", "伪造仲裁令牌",
    )
    gb.submit_arbitration("arb-1", "AR-1", arb_view["pair_token"],
                          {"practice": 55}, wall_now=17)
    pub1 = gb.publish_grades("registrar", "HW-01", wall_now=18)
    print(f"教务公布 {pub1['publication_id']}：分项 "
          f"{[(i['item_id'], i['score']) for i in pub1['item_scores']]}，"
          f"总分 {pub1['total']}")

    report1 = gb.claim_grades("stu-1", "PG-1", wall_now=19)
    _show("作者 stu-1 领取的成绩报告（无评阅人/仲裁人身份）", report1)
    assert "rev-a" not in json.dumps(report1, ensure_ascii=False)
    _expect_error(lambda: gb.claim_grades("stu-9", "PG-1"),
                  "GRADING_AUTHOR_ONLY", "非作者领取")

    # ---- 3. HW-02：多作者 + 回避更正 + 级联作废 + 替补 + 新编号 --------
    print("\n----- HW-02（作者 stu-2、stu-3）：回避更正与替补 -----")
    gb.assign_reviewers("registrar", "HW-02", "rev-c", "rev-d", wall_now=20)
    gb.submit_review("rev-c", "RA-3", {"theory": 38, "practice": 40}, wall_now=21)
    gb.submit_review("rev-d", "RA-4", {"theory": 30, "practice": 42}, wall_now=22)
    p2_before = gb.work_status("HW-02")["projection"]
    print("两份评分：theory 38/30（差8>4）争议；practice 40/42（差2≤6）"
          "-> 取整", p2_before["finals"]["practice"])

    a2 = gb.assign_arbitrator("registrar", "HW-02", "arb-2", wall_now=23)
    view2 = gb.arbitration_view("arb-2", a2["arbitration_id"])
    token_old = view2["pair_token"]
    gb.submit_arbitration("arb-2", "AR-2", token_old, {"theory": 35}, wall_now=24)
    pub2 = gb.publish_grades("registrar", "HW-02", wall_now=25)
    print(f"首次公布 {pub2['publication_id']}：theory 仲裁 35 + practice 取整 41 "
          f"= 总分 {pub2['total']}")
    print("stu-2 领取：", gb.claim_grades("stu-2", "PG-2")["total"],
          "；合作作者 stu-3 也可领取：", gb.claim_grades("stu-3", "PG-2")["total"])

    # 教务新增回避：rev-c 与作者 stu-3（HW-02 的第二位作者）
    cascade = gb.set_recusal("registrar", "rev-c", "stu-3", True, wall_now=26)
    print("登记回避 rev-c ↔ stu-3 后，同批原子失效：",
          [(x["appointment_id"], x["reason_code"])
           for x in cascade["invalidated_appointments"]])
    assert {x["appointment_id"] for x in cascade["invalidated_appointments"]} == {
        "RA-3", "AR-2"}
    print("另一评阅人 rev-d 的评分（RA-4）保留：",
          gb._state.appointments["RA-4"]["status"] == "active")

    _expect_error(lambda: gb.claim_grades("stu-2", "PG-2", wall_now=27),
                  "GRADING_PUBLICATION_STOPPED", "旧编号 PG-2 停止领取")
    _expect_error(
        lambda: gb.submit_review("rev-c", "RA-3",
                                  {"theory": 39, "practice": 41}, wall_now=28),
        "GRADING_APPOINTMENT_INVALIDATED", "失效指派的迟到评分",
    )
    _expect_error(
        lambda: gb.submit_arbitration("arb-2", "AR-2", token_old,
                                      {"theory": 36}, wall_now=28),
        "GRADING_APPOINTMENT_INVALIDATED", "旧仲裁的迟到裁决",
    )
    history2 = gb.publication_history("HW-02")
    _show("教务核对 PG-2 的依据链与失效原因",
          [p for p in history2 if p["publication_id"] == "PG-2"])

    # 教务派替补 rev-e 接槽位 1；替补打出与 rev-c 完全相同的分数
    sub = gb.assign_substitute_reviewer("registrar", "HW-02", "rev-e",
                                        wall_now=29)  # 自动选失效槽位
    new_ra = sub["appointment_id"]
    gb.submit_review("rev-e", new_ra, {"theory": 38, "practice": 40}, wall_now=30)
    proj_new = work_projection(gb._state, "HW-02")
    print(f"替补 {new_ra} 打出与 rev-c 完全相同的分数；新评分对令牌 "
          f"{proj_new['pair_token']} ≠ 旧令牌 {token_old}："
          f"{proj_new['pair_token'] != token_old}")
    assert proj_new["pair_token"] != token_old
    # 旧仲裁不复活；为新评分对另派仲裁人 arb-3
    a3 = gb.assign_arbitrator("registrar", "HW-02", "arb-3", wall_now=31)
    view3 = gb.arbitration_view("arb-3", a3["arbitration_id"])
    gb.submit_arbitration("arb-3", "AR-3", view3["pair_token"],
                          {"theory": 33}, wall_now=32)
    pub3 = gb.publish_grades("registrar", "HW-02", wall_now=33)
    print(f"重新定分后另行公布 {pub3['publication_id']}（新编号）："
          f"theory 33 + practice 41 = 总分 {pub3['total']}")
    report3 = gb.claim_grades("stu-2", "PG-3", wall_now=34)
    assert report3["total"] == 74
    _expect_error(lambda: gb.claim_grades("stu-3", "PG-2"),
                  "GRADING_PUBLICATION_STOPPED", "PG-2 仍停止")
    print("stu-2 领取新编号 PG-3 成功，总分", report3["total"],
          "；PG-2 保持停止，等待审计")

    # 撤销回避：只恢复未来资格，不恢复旧指派
    gb.set_recusal("registrar", "rev-c", "stu-3", False, wall_now=35)
    assert gb._state.appointments["RA-3"]["status"] == "invalidated"
    _expect_error(
        lambda: gb.submit_review("rev-c", "RA-3",
                                 {"theory": 39, "practice": 41}, wall_now=36),
        "GRADING_APPOINTMENT_INVALIDATED", "撤销回避后旧编号迟到提交仍拒绝",
    )
    print("撤销回避 rev-c ↔ stu-3：旧 RA-3 仍失效，旧编号迟到提交依旧被拒")

    # ---- 4. HW-03：只交了一份评分，留待重启后续跑 -----------------------
    print("\n----- HW-03（作者 stu-4）：评阅未完成，留给重启 -----")
    gb.assign_reviewers("registrar", "HW-03", "rev-f", "rev-g", wall_now=37)
    gb.submit_review("rev-f", "RA-6", {"theory": 20, "practice": 30}, wall_now=38)
    print("rev-f（RA-6）已交分；rev-g（RA-7）尚未提交，HW-03 未公布")

    # ---- 5. 第二批作业：回避在登记新指派时的资格拦截与撤销后恢复 ----------
    print("\n----- B-2025-EXTRA / HW-04（作者 stu-3）：回避资格 -----")
    gb.register_batch(
        "registrar", "C-301", "B-2025-EXTRA",
        [{"work_id": "HW-04", "authors": ["stu-3"],
          "body": "附加作业正文：……（作者 stu-3，与 HW-02 同一作者）"}],
        RULES, wall_now=39,
    )
    gb.start_batch("registrar", "B-2025-EXTRA", wall_now=40)
    # 注意：上面已经撤销了 rev-c↔stu-3，这里先重新登记一次回避来演示拦截
    gb.set_recusal("registrar", "rev-c", "stu-3", True, wall_now=41)
    _expect_error(
        lambda: gb.assign_reviewers("registrar", "HW-04", "rev-c", "rev-h"),
        "GRADING_RECUSAL_CONFLICT", "回避有效时指派 rev-c 给 stu-3 的新作业",
    )
    gb.set_recusal("registrar", "rev-c", "stu-3", False, wall_now=42)
    gb.assign_reviewers("registrar", "HW-04", "rev-c", "rev-h", wall_now=43)
    print("撤销回避后 rev-c 获得未来指派资格：HW-04 指派 RA-8(rev-c)/RA-9(rev-h)，"
          "两人均尚未交分")

    state_file = os.path.join(data_dir, "grading-demo-state.json")
    with open(state_file, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "classroom": "C-301",
                "pg1": "PG-1", "pg2": "PG-2", "pg3": "PG-3",
                "hw3_pending_appointment": "RA-7",
                "hw4_appointments": ["RA-8", "RA-9"],
                "expected": {"pg1_total": 86, "pg3_total": 74,
                             "hw3_total": 55, "hw4_total": 88},
            },
            fh, ensure_ascii=False, indent=2, sort_keys=True,
        )

    summary = {
        "batches": [b["batch_id"] for b in gb.status()["batches"]],
        "publications": [
            pub_id
            for b in gb.status()["batches"]
            for w in b["works"]
            for pub_id in w["publications"]
        ],
        "hw1_report": report1,
        "hw2_pg3_report": report3,
        "stopped_pg2": not gb.publication_record("PG-2")["claimable"],
        "data_dir": data_dir,
    }
    print(f"\n运行段完成，状态文件：{state_file}")
    return summary


def replay(data_dir: str) -> dict:
    """新进程视角：仅从评阅事件日志重建，继续未完成作业并核对发布状态。"""
    with open(os.path.join(data_dir, "grading-demo-state.json"), encoding="utf-8") as fh:
        saved = json.load(fh)
    gb = _coordinator(data_dir)

    overview = gb.status()
    result = {
        "restored_batches": [b["batch_id"] for b in overview["batches"]],
        "restored_publications": sorted(
            gb._state.publications,
            key=lambda pid: int(pid.split("-")[1]),
        ),
        "claims": {},
        "continued": {},
    }

    # 已发布编号的状态在重启后保持
    r1 = gb.claim_grades("stu-1", saved["pg1"])
    result["claims"]["PG-1/stu-1"] = {"ok": True, "total": r1["total"]}
    assert r1["total"] == saved["expected"]["pg1_total"]
    try:
        gb.claim_grades("stu-2", saved["pg2"])
        raise AssertionError("PG-2 应仍停止领取")
    except ServiceError as err:
        assert err.code == "GRADING_PUBLICATION_STOPPED"
        result["claims"]["PG-2/stu-2"] = {"ok": False, "error": err.code}
    r3 = gb.claim_grades("stu-2", saved["pg3"])
    result["claims"]["PG-3/stu-2"] = {"ok": True, "total": r3["total"]}
    assert r3["total"] == saved["expected"]["pg3_total"]

    # 跨重启的旧指派迟到提交仍被拒绝
    try:
        gb.submit_review("rev-c", "RA-3", {"theory": 99, "practice": 99})
        raise AssertionError("旧 RA-3 迟到提交应被拒绝")
    except ServiceError as err:
        result["claims"]["late-submit-RA-3"] = {"ok": False, "error": err.code}
        assert err.code == "GRADING_APPOINTMENT_INVALIDATED"

    # 续跑 HW-03：rev-g 交分（与 rev-f 恰好都在允许差内）-> 全部取整 -> 公布 PG-4
    gb.submit_review("rev-g", saved["hw3_pending_appointment"],
                     {"theory": 24, "practice": 36}, wall_now=50)
    proj3 = work_projection(gb._state, "HW-03")
    assert proj3["finals"] == {"theory": 22, "practice": 33}, proj3["finals"]
    pub4 = gb.publish_grades("registrar", "HW-03", wall_now=51)
    report4 = gb.claim_grades("stu-4", pub4["publication_id"], wall_now=52)
    assert report4["total"] == saved["expected"]["hw3_total"]
    result["continued"]["HW-03"] = {
        "publication_id": pub4["publication_id"], "finals": proj3["finals"],
        "total": report4["total"], "claimant": "stu-4",
    }

    # 续跑 HW-04：rev-c / rev-h 交分（一致项取整）-> 公布 PG-5；作者 stu-3 领取
    ra_c, ra_h = saved["hw4_appointments"]
    gb.submit_review("rev-c", ra_c, {"theory": 35, "practice": 50}, wall_now=53)
    gb.submit_review("rev-h", ra_h, {"theory": 37, "practice": 54}, wall_now=54)
    proj4 = work_projection(gb._state, "HW-04")
    # theory |35-37|=2<=4 -> 36；practice |50-54|=4<=6 -> 52
    assert proj4["finals"] == {"theory": 36, "practice": 52}, proj4["finals"]
    pub5 = gb.publish_grades("registrar", "HW-04", wall_now=55)
    report5 = gb.claim_grades("stu-3", pub5["publication_id"], wall_now=56)
    assert report5["total"] == saved["expected"]["hw4_total"]
    result["continued"]["HW-04"] = {
        "publication_id": pub5["publication_id"], "finals": proj4["finals"],
        "total": report5["total"], "claimant": "stu-3",
    }

    # 同一作者 stu-3 可看到自己跨作业的历次编号与状态
    result["author_stu3_publications"] = [
        {"publication_id": m["publication_id"], "work_id": m["work_id"],
         "claimable": m["claimable"], "total": m["total"]}
        for m in gb.author_publications("stu-3")
    ]
    return result


def main(argv: list[str]) -> int:
    replay_mode = "--replay" in argv
    args = [a for a in argv[1:] if a != "--replay"]
    owned = not args
    data_dir = args[0] if args else tempfile.mkdtemp(prefix="classroom-grading-demo-")
    try:
        if replay_mode:
            _show("重启后（新进程，仅重放评阅事件日志并续跑）", replay(data_dir))
            print("\nREPLAY OK：未完成作业已续跑，发布/停止状态与失效原因全部保留。")
            return 0
        if os.path.isdir(data_dir):
            shutil.rmtree(data_dir)
        summary = run(data_dir)
        _show("运行段摘要", {
            "batches": summary["batches"],
            "publications": summary["publications"],
            "hw1_total": summary["hw1_report"]["total"],
            "hw2_pg3_total": summary["hw2_pg3_report"]["total"],
            "pg2_stopped": summary["stopped_pg2"],
        })
        print(f"\n数据目录: {data_dir}")
        print("下一步可运行：python3 examples/grading_demo.py "
              f"{data_dir} --replay")
        return 0
    finally:
        if owned and not replay_mode:
            shutil.rmtree(data_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
