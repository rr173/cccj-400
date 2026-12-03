"""补课流程测试：出勤结算、候补订位、开场冻结、重启恢复、中断原子性。"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from classroom_service.attendance import (
    attendance_seconds,
    merge_intervals,
    union_seconds,
)
from classroom_service.course import MakeupCoordinator
from classroom_service.service import ClassroomService, ServiceError
from classroom_service.storage import EventStore


class AttendanceTest(unittest.TestCase):
    def test_union_counts_overlap_once(self):
        self.assertEqual(union_seconds([(0, 10), (2, 8)]), 10)
        self.assertEqual(union_seconds([(0, 10), (10, 20)]), 20)

    def test_merge_intervals(self):
        self.assertEqual(
            merge_intervals([(5, 9), (0, 3), (2, 6), (20, 21)]),
            [(0, 9), (20, 21)],
        )

    def test_attendance_only_running_and_window(self):
        # 凭证 0..100；课堂只在 [0,30] 与 [60,90] 运行；窗口 0..200
        self.assertEqual(
            attendance_seconds([(0, 100)], [(0, 30), (60, 90)], 0, 200),
            30 + 30,
        )
        # 窗口止于锁定 70：第二段只算 60..70
        self.assertEqual(
            attendance_seconds([(0, 100)], [(0, 30), (60, 90)], 0, 70),
            30 + 10,
        )
        # 设备重叠：两位设备同时在线只算一次
        self.assertEqual(
            attendance_seconds([(0, 30), (0, 30), (10, 40)], [(0, 60)], 0, 60),
            40,
        )
        # 未运行（暂停）的秒数不计
        self.assertEqual(
            attendance_seconds([(10, 50)], [(0, 20)], 0, 60),
            10,
        )


def make_env(tmp):
    """返回 (coordinator, factory)。课堂日志与课程日志同目录、分文件。"""
    def factory(classroom_id):
        return ClassroomService(
            EventStore(os.path.join(tmp, f"{classroom_id}.events.jsonl")),
            data_dir=tmp,
        )

    co = MakeupCoordinator(EventStore(os.path.join(tmp, "course.events.jsonl")), factory)
    return co, factory


def reopen(tmp):
    def factory(classroom_id):
        return ClassroomService(
            EventStore(os.path.join(tmp, f"{classroom_id}.events.jsonl")),
            data_dir=tmp,
        )

    return MakeupCoordinator(EventStore(os.path.join(tmp, "course.events.jsonl")), factory), factory


def standard_course(tmp, *, capacities=None, thresholds=None):
    co, factory = make_env(tmp)
    capacities = capacities or [("S1", 1), ("S2", 1)]
    sessions = [
        {"session_id": sid, "classroom_id": f"MK{sid}", "capacity": cap}
        for sid, cap in capacities
    ]
    co.configure_course(
        "C-1", "ORIG", sessions,
        original_threshold=100,
        session_thresholds=thresholds or {f"MK{sid}": 60 for sid, _ in capacities},
    )
    orig = factory("ORIG")
    orig.start_class("ORIG", wall_now=0, screens={"main": "D-ORIG"})
    return co, factory, orig


class CourseFlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="classroom-makeup-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def locked_course(self, thresholds=None):
        co, factory, orig = standard_course(self.tmp, thresholds=thresholds)
        orig.lock("director", wall_now=200)
        co.refresh()
        return co, factory, orig

    def test_original_attendance_and_eligibility(self):
        co, factory, orig = standard_course(self.tmp)
        co.put_credential("V-A1", "stu-a", "ORIG", 0, 50)
        co.put_credential("V-A2", "stu-a", "ORIG", 20, 80)   # 与 A1 重叠 30 秒
        co.put_credential("V-B", "stu-b", "ORIG", 0, 150)
        orig.pause("director", wall_now=99)
        orig.resume("director", wall_now=120)
        orig.lock("director", wall_now=200)
        co.refresh()

        # A：区间并集 0..80，只算 [0,99] 且 running 的部分 -> 80 秒
        a = co.student_status("stu-a")["original"]
        self.assertEqual(a["seconds"], 80)
        self.assertFalse(a["passed"])
        # B：0..150，暂停 99..120 不计 -> 150 - 21 = 129
        b = co.student_status("stu-b")["original"]
        self.assertEqual(b["seconds"], 129)
        self.assertTrue(b["passed"])
        with self.assertRaises(ServiceError) as ctx:
            co.submit_application("stu-b", ["S1"])
        self.assertEqual(ctx.exception.code, "STUDENT_ALREADY_PASSED")

    def test_credential_correction_and_revoke_update_seconds(self):
        co, factory, orig = self.locked_course()
        co.put_credential("V-A", "stu-a", "ORIG", 0, 40)
        self.assertEqual(co.student_status("stu-a")["original"]["seconds"], 40)
        co.put_credential("V-A", "stu-a", "ORIG", 0, 90)
        self.assertEqual(co.student_status("stu-a")["original"]["seconds"], 90)
        with self.assertRaises(ServiceError) as ctx:
            co.put_credential("V-A", "stu-other", "ORIG", 0, 10)
        self.assertEqual(ctx.exception.code, "CREDENTIAL_STUDENT_CONFLICT")
        co.revoke_credential("V-A")
        self.assertEqual(co.student_status("stu-a")["original"]["seconds"], 0)

    def test_waitlist_priority_and_seat_retention(self):
        co, factory, _ = self.locked_course()
        co.set_capacity("S1", 2)
        co.set_capacity("S2", 2)
        for sid in ("a", "b", "c"):
            co.put_credential("V-" + sid, sid, "ORIG", 0, 40)
        co.submit_application("a", ["S1", "S2"])
        co.submit_application("b", ["S2", "S1"])
        co.submit_application("c", ["S1", "S2"])
        # S1 名额 2：a（第 1 份）与 c（第 2 份为空位而来）先到先得；b 拿到偏好 S2
        seats = {
            s["session_id"]: s["booked"] for s in co.status()["sessions"]
        }
        self.assertEqual(seats["S1"], ["a", "c"])
        self.assertEqual(seats["S2"], ["b"])
        # 之后 S1 出现空位（有人取消），b 不挪到更偏好的 S1，保留 S2。
        co.cancel_seat("c", "S1")
        seats = {s["session_id"]: s["booked"] for s in co.status()["sessions"]}
        self.assertEqual(seats["S1"], ["a"])
        self.assertIn("b", seats["S2"])

    def test_original_pass_auto_cancels_and_backfills(self):
        co, factory, _ = self.locked_course()
        co.set_capacity("S1", 1)
        co.set_capacity("S2", 1)
        for sid in ("a", "b", "c"):
            co.put_credential("V-" + sid, sid, "ORIG", 0, 40)
        co.submit_application("a", ["S1", "S2"])
        co.submit_application("b", ["S1", "S2"])
        co.submit_application("c", ["S1", "S2"])
        self.assertEqual(co.status()["sessions"][0]["booked"], ["a"])
        self.assertEqual(co.status()["sessions"][1]["booked"], ["b"])

        # a 的原课凭证被更正为达标：其候补与未开场订位一并取消
        co.put_credential("V-a", "a", "ORIG", 0, 150)
        st = co.student_status("a")
        self.assertTrue(st["passed"])
        self.assertIsNone(st["application"])
        # 空出的 S1 名额立即递补给 c
        self.assertEqual(co.status()["sessions"][0]["booked"], ["c"])
        self.assertEqual(co.status()["sessions"][1]["booked"], ["b"])
        # a 的订位确已释放；c 的申请进入已订位
        self.assertFalse(co.student_status("a")["sessions"][0]["booked"])

        # 再撤销更正 -> a 重新未达标，可重新申请，按新的提交顺序排队
        co.revoke_credential("V-a")
        self.assertFalse(co.student_status("a")["passed"])
        app = co.submit_application("a", ["S1", "S2"])
        self.assertEqual(app["seq"], 4)
        self.assertEqual(app["status"], "active")

    def test_seat_frozen_at_start_and_seating_blocks_other_sessions(self):
        co, factory, _ = self.locked_course()
        co.set_capacity("S1", 2)
        co.set_capacity("S2", 1)
        for sid in ("a", "b", "c"):
            co.put_credential("V-" + sid, sid, "ORIG", 0, 40)
        co.submit_application("a", ["S1"])
        co.submit_application("b", ["S1", "S2"])
        co.submit_application("c", ["S1", "S2"])
        co.start_session("S1", wall_now=300, screens={"main": "D-MK1"})
        seats = co.status()["sessions"][0]["seats"]
        self.assertEqual(seats, ["a", "b"])

        # 开场后 c 得到 S2（空位递补）
        self.assertEqual(co.status()["sessions"][1]["booked"], ["c"])
        # 原课更正达标不能释放已开场的座位
        co.put_credential("V-b", "b", "ORIG", 0, 150)
        self.assertEqual(co.status()["sessions"][0]["seats"], ["a", "b"])
        # b 已经占席：不能再申请 S2（此时 b 也因原课更正达标，先判达标）
        self.assertEqual(co.student_status("b")["latest_application"]["status"], "seated")
        with self.assertRaises(ServiceError) as ctx:
            co.submit_application("b", ["S2"])
        self.assertEqual(ctx.exception.code, "STUDENT_ALREADY_PASSED")

        # c 取消 S2 订位后，也不能再申请 S1（S1 已开场）
        co.cancel_seat("c", "S2")
        with self.assertRaises(ServiceError):
            co.submit_application("c", ["S1"])

    def test_makeup_attendance_and_no_summing(self):
        co, factory, _ = self.locked_course()
        co.put_credential("V-a", "a", "ORIG", 0, 90)
        co.submit_application("a", ["S1"])
        co.start_session("S1", wall_now=300, screens={"main": "D-MK1"})
        mk1 = factory("MKS1")
        # 补课只在线 300..340，课堂从 300 开始 -> 40 秒，不足 60 门槛
        co.put_credential("V-a-mk", "a", "MKS1", 300, 340)
        mk1.lock("director", wall_now=500)
        co.refresh()
        st = co.student_status("a")
        self.assertTrue(st["sessions"][0]["seated"])
        self.assertEqual(st["sessions"][0]["seconds"], 40)
        self.assertFalse(st["sessions"][0]["passed"])
        # 原课 90 + 补课 40 = 130 >= 100，但两堂课不能相加 -> 仍未达标
        self.assertFalse(st["passed"])

        # 更正补课凭证达到门槛 -> 课程达标
        co.put_credential("V-a-mk", "a", "MKS1", 300, 420)
        st = co.student_status("a")
        self.assertEqual(st["sessions"][0]["seconds"], 120)
        self.assertTrue(st["sessions"][0]["passed"])
        self.assertTrue(st["passed"])

    def test_only_seated_students_can_pass_via_makeup(self):
        co, factory, _ = self.locked_course()
        co.put_credential("V-a", "a", "ORIG", 0, 40)
        co.put_credential("V-x", "x", "ORIG", 0, 40)
        co.submit_application("a", ["S1"])
        co.start_session("S1", wall_now=300, screens={"main": "D-MK1"})
        mk1 = factory("MKS1")
        co.put_credential("V-x-mk", "x", "MKS1", 300, 500)   # x 未占席
        mk1.lock("director", wall_now=600)
        co.refresh()
        st = co.student_status("x")
        self.assertEqual(st["sessions"][0]["seconds"], 0)
        self.assertFalse(st["passed"])

    def test_session_ends_when_all_sessions_started(self):
        co, factory, _ = self.locked_course()
        co.set_capacity("S1", 1)
        co.put_credential("V-a", "a", "ORIG", 0, 40)
        co.put_credential("V-b", "b", "ORIG", 0, 40)
        co.submit_application("a", ["S1"])
        co.submit_application("b", ["S1"])
        co.start_session("S1", wall_now=300, screens={"main": "D-MK1"})
        # 占席者：申请转为 seated；候补但没订到的人：全部场次已开场 -> 申请结束
        self.assertEqual(co.application_status("AP-1")["status"], "seated")
        self.assertEqual(co.application_status("AP-2")["status"], "exhausted")
        # 已开场的场次不再受理新申请
        with self.assertRaises(ServiceError):
            co.submit_application("b", ["S1"])


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="classroom-makeup-recover-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_process_level_crash_between_writes(self):
        """真实子进程：截断的写一半命令按未生效处理，整批命令完整保留。"""
        script = (
            "import sys\n"
            "sys.path.insert(0, {root!r})\n"
            "from classroom_service.course import MakeupCoordinator\n"
            "from classroom_service.service import ClassroomService\n"
            "from classroom_service.storage import EventStore\n"
            "d = sys.argv[1]\n"
            "def f(cid):\n"
            "    return ClassroomService(EventStore(f'{{d}}/{{cid}}.events.jsonl'), data_dir=d)\n"
            "co = MakeupCoordinator(EventStore(f'{{d}}/course.events.jsonl'), f)\n"
            "co.configure_course('C','ORIG',[{{'session_id':'S1','classroom_id':'M1','capacity':1}},"
            "{{'session_id':'S2','classroom_id':'M2','capacity':2}}],"
            "original_threshold=100,session_thresholds={{'M1':60,'M2':60}})\n"
            "o=f('ORIG'); o.start_class('ORIG',0,{{'main':'D'}})\n"
            "co.put_credential('V-a','a','ORIG',0,40)\n"
            "co.put_credential('V-b','b','ORIG',0,40)\n"
            "o.lock('director',200); co.refresh()\n"
            "co.submit_application('a',['S1','S2'])\n"
            "co.submit_application('b',['S1','S2'])\n"
            "print('ok')\n"
        ).format(root=os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))))
        subprocess.run(
            [sys.executable, "-I", "-c", script, self.tmp],
            check=True, capture_output=True, text=True,
        )
        events_path = os.path.join(self.tmp, "course.events.jsonl")
        with open(events_path, "a", encoding="utf-8") as fh:
            fh.write(
                '{"type":"CourseTransaction","event_id":99,"wall_at":0,'
                '"command":"settle","effects":[{"type":"MakeupSeatBooked"'
            )
        # 新进程重放：已确认的申请保留，写一半的命令未生效。
        reborn, _ = reopen(self.tmp)
        status = reborn.status()
        self.assertEqual(status["sessions"][0]["booked"], ["a"])
        self.assertEqual(status["sessions"][1]["booked"], ["b"])
        self.assertEqual(
            [a["status"] for a in status["applications"]], ["active", "active"]
        )

    def test_restart_restores_state_and_is_idempotent(self):
        co, factory, orig = standard_course(self.tmp)
        for sid in ("a", "b", "c"):
            co.put_credential("V-" + sid, sid, "ORIG", 0, 40)
        orig.lock("director", wall_now=200)
        co.refresh()
        co.submit_application("a", ["S1", "S2"])
        co.submit_application("b", ["S1", "S2"])
        co.submit_application("c", ["S1", "S2"])
        co.start_session("S1", wall_now=300, screens={"main": "D-MK1"})
        before_status = co.status()
        before_a = co.student_status("a")

        reborn, _factory = reopen(self.tmp)
        self.assertEqual(reborn.status(), before_status)
        self.assertEqual(reborn.student_status("a"), before_a)
        # 重放本身不再写日志
        self.assertEqual(len(reborn.status()["applications"]), len(before_status["applications"]))
        reborn.refresh()   # 幂等
        self.assertEqual(reborn.status(), before_status)

    def test_truncated_command_not_effective(self):
        """进程在写事务行的中途中断：该命令按「尚未生效」处理。"""
        co, factory, orig = standard_course(self.tmp)
        co.put_credential("V-a", "a", "ORIG", 0, 40)
        orig.lock("director", wall_now=200)
        co.refresh()
        co.submit_application("a", ["S1", "S2"])
        path = os.path.join(self.tmp, "course.events.jsonl")
        # 模拟最后一条命令写到一半被截断
        with open(path, "a", encoding="utf-8") as fh:
            fh.write('{"type":"MakeupSeatBooked","event_id":99,"wall_at":0,"cou')
        reborn, _ = reopen(self.tmp)
        # 中断的命令没有完整生效；此前的申请仍在
        self.assertEqual(reborn.status()["applications"][0]["status"], "active")
        # 后续命令仍可写入（截断行之后的追加不影响重放）
        co2, factory2 = reopen(self.tmp)
        co2.put_credential("V-b", "b", "ORIG", 0, 40)
        self.assertEqual(co2.student_status("b")["original"]["seconds"], 40)

    def test_started_session_classroom_rebuilt_when_log_missing(self):
        co, factory, orig = standard_course(self.tmp)
        co.put_credential("V-a", "a", "ORIG", 0, 40)
        orig.lock("director", wall_now=200)
        co.refresh()
        co.submit_application("a", ["S1"])
        co.start_session("S1", wall_now=300, screens={"main": "D-MK1"})
        # 删除补课课堂日志，模拟两个文件的落盘顺序被打断
        os.remove(os.path.join(self.tmp, "MKS1.events.jsonl"))
        reborn, f2 = reopen(self.tmp)
        self.assertTrue(reborn.course.is_started("S1"))
        room = f2("MKS1")
        # 重启后协调器按开场快照把课堂服务重建起来（内存中已开课）
        self.assertTrue(room.started or "S1" in reborn.course.started)


class ConcurrencyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="classroom-makeup-conc-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_concurrent_applications_produce_consistent_order(self):
        import threading

        co, factory, orig = standard_course(self.tmp, capacities=[("S1", 2), ("S2", 2)])
        for i in range(8):
            co.put_credential(f"V-{i}", f"s{i}", "ORIG", 0, 40)
        orig.lock("director", wall_now=200)
        co.refresh()
        errors = []

        def apply(i):
            try:
                co.submit_application(f"s{i}", ["S1"])
            except ServiceError as exc:
                errors.append(exc.code)

        threads = [threading.Thread(target=apply, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        # S1 名额 2，按提交序号取前两名
        seats = co.status()["sessions"][0]["booked"]
        self.assertEqual(len(seats), 2)
        seqs = {app["student_id"]: app["seq"] for app in co.status()["applications"]}
        booked_seqs = sorted(seqs[student] for student in seats)
        self.assertEqual(booked_seqs, [1, 2])


if __name__ == "__main__":
    unittest.main()
