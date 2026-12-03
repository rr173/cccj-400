"""补课流程可复跑示例（教务视角）。

演示：
1. 教务登记一门课：原课堂 + 两场补课场次，原课/各场门槛与开场前名额；
2. 教务按凭证编号录入、更正、撤销学员在线区间；
3. 原课锁定后结算出勤秒数；未达标学员提交有序补课申请；
4. 候补按提交先后自动订位，已订到座位保留；
5. 原课凭证更正使某学员达标：候补与未开场订位一并取消，空位立即递补；
6. 补课开场冻结当时名单；课后补交/更正凭证并按补课出勤单独判达标；
7. 删除一行的中断重启：已确认结果保留，未完整写入的命令视为未生效。

运行：
  python3 examples/makeup_demo.py                 # 临时目录
  python3 examples/makeup_demo.py ./makeup-data   # 落到指定目录（重复运行先清空）
  python3 examples/makeup_demo.py ./makeup-data --replay   # 新进程仅重放课程与课堂日志
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from classroom_service.course import MakeupCoordinator  # noqa: E402
from classroom_service.service import ClassroomService, ServiceError  # noqa: E402
from classroom_service.storage import EventStore  # noqa: E402


def _factory(data_dir: str):
    def factory(classroom_id: str) -> ClassroomService:
        return ClassroomService(
            EventStore(os.path.join(data_dir, f"{classroom_id}.events.jsonl")),
            data_dir=data_dir,
        )

    return factory


def _show(title: str, payload) -> None:
    print(f"\n=== {title} ===")
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def run(data_dir: str) -> dict:
    os.makedirs(data_dir, exist_ok=True)
    co = MakeupCoordinator(
        EventStore(os.path.join(data_dir, "course.events.jsonl")),
        _factory(data_dir),
    )
    factory = _factory(data_dir)

    # ---- 1. 课程设置 ---------------------------------------------------
    co.configure_course(
        "C-204",
        "C-204-ORIG",
        [
            {"session_id": "MK-A", "classroom_id": "C-204-MK-A", "capacity": 2},
            {"session_id": "MK-B", "classroom_id": "C-204-MK-B", "capacity": 2},
        ],
        original_threshold=120,
        session_thresholds={"C-204-MK-A": 60, "C-204-MK-B": 60},
        wall_now=0,
    )
    _show("课程设置（原课门槛 120 秒；两场补课门槛 60 秒）", co.plan())

    # ---- 2. 原课堂录制 ---------------------------------------------------
    orig = factory("C-204-ORIG")
    orig.start_class(
        "C-204-ORIG", wall_now=0,
        screens={"main": "DEV-MAIN-1", "translation": "DEV-TRANS-1"},
    )
    # 教务登记在线区间（左闭右开墙钟秒）
    co.put_credential("V-S1", "stu-1", "C-204-ORIG", 0, 60)
    co.put_credential("V-S2", "stu-2", "C-204-ORIG", 0, 50)
    co.put_credential("V-S3a", "stu-3", "C-204-ORIG", 0, 40)
    co.put_credential("V-S3b", "stu-3", "C-204-ORIG", 30, 70)   # 换设备，重叠 10 秒
    co.put_credential("V-S4", "stu-4", "C-204-ORIG", 0, 180)
    # 课堂钟在 100..130 暂停：这段墙钟不结算
    orig.pause("director", wall_now=100)
    orig.resume("director", wall_now=130)
    orig.lock("director", wall_now=200)
    co.refresh()

    for student in ("stu-1", "stu-2", "stu-3", "stu-4"):
        status = co.student_status(student)["original"]
        print(
            f"原课结算 {student}: {status['seconds']} 秒 "
            f"（门槛 {status['threshold']}，{'达标' if status['passed'] else '未达标'}）"
        )

    # stu-4 已达标 -> 提交申请被拒；其余三人提交申请
    try:
        co.submit_application("stu-4", ["MK-A", "MK-B"])
    except ServiceError as err:
        print(f"stu-4 申请被拒: {err.code}")

    co.submit_application("stu-1", ["MK-A", "MK-B"])
    co.submit_application("stu-2", ["MK-A", "MK-B"])
    co.submit_application("stu-3", ["MK-A", "MK-B"])
    _show("候补订位（按提交先后：stu-1→MK-A，stu-2→MK-A，stu-3→MK-B）", co.status()["sessions"])

    # ---- 3. 原课凭证更正 -> 达标 -> 自动取消并递补 ---------------------
    # stu-1 的原课凭证被更正为覆盖整节课，达到 120 秒门槛
    co.put_credential("V-S1", "stu-1", "C-204-ORIG", 0, 160)
    print(
        "\n教务更正 stu-1 原课凭证 -> 达标；候补与未开场订位自动取消，"
        "MK-B 的候补名额随之变化"
    )
    _show("更正后的订位", co.status()["sessions"])
    _show("stu-1 达标结果", {
        "original": co.student_status("stu-1")["original"],
        "passed": co.student_status("stu-1")["passed"],
        "application": co.student_status("stu-1")["application"],
    })

    # ---- 4. 开场与补课出勤 ------------------------------------------------
    co.start_session("MK-A", wall_now=300, screens={"main": "DEV-MKA-1"})
    print("\nMK-A 开场，当时订位名单成为实际占席名单:",
          co.status()["sessions"][0]["seats"])
    mk_a = factory("C-204-MK-A")
    # 课后补交凭证：占席的 stu-2 在 MK-A 在线 300..340（40 秒）
    co.put_credential("V-MKA-2", "stu-2", "C-204-MK-A", 300, 340)
    mk_a.lock("director", wall_now=500)
    co.refresh()
    print("MK-A 锁定后 stu-2 补课出勤:",
          co.student_status("stu-2")["sessions"][0])

    # 教务更正同一条凭证，使其达到 60 秒门槛 -> 课程达标
    co.put_credential("V-MKA-2", "stu-2", "C-204-MK-A", 300, 420)
    st2 = co.student_status("stu-2")
    print(
        "更正补课凭证后 stu-2: 补课秒数",
        st2["sessions"][0]["seconds"],
        "；占席那场单独达标 =", st2["passed"],
        "（原课秒数与补课秒数不相加）",
    )

    # stu-3 未进入 MK-A 实际占席名单；即便给 stu-3 登记 MK-A 凭证也不计
    co.put_credential("V-MKA-3", "stu-3", "C-204-MK-A", 300, 500)
    print("stu-3 未实际占席 MK-A，补课秒数始终为",
          co.student_status("stu-3")["sessions"][0]["seconds"])
    co.revoke_credential("V-MKA-3")

    # MK-B 尚未开场：stu-3 的订位仍在，可取消
    print("\nstu-3 取消尚未开场的 MK-B 订位:",
          co.cancel_seat("stu-3", "MK-B"))
    print("取消后 stu-3 保留候补身份:",
          co.student_status("stu-3")["application"])

    # ---- 5. 汇总 ----------------------------------------------------------
    summary = {
        "course": co.plan(),
        "students": {
            s: {
                "original_seconds": co.student_status(s)["original"]["seconds"],
                "seated_session": co.student_status(s)["seated_session"],
                "passed": co.student_status(s)["passed"],
            }
            for s in ("stu-1", "stu-2", "stu-3", "stu-4")
        },
    }
    _show("教务汇总：出勤秒数 / 补课安排 / 达标结果", summary)
    return summary


def replay(data_dir: str) -> dict:
    co = MakeupCoordinator(
        EventStore(os.path.join(data_dir, "course.events.jsonl")),
        _factory(data_dir),
    )
    return {
        "sessions": co.status()["sessions"],
        "applications": co.status()["applications"],
        "students": {
            s: {
                "original_seconds": co.student_status(s)["original"]["seconds"],
                "seated_session": co.student_status(s)["seated_session"],
                "passed": co.student_status(s)["passed"],
            }
            for s in ("stu-1", "stu-2", "stu-3", "stu-4")
        },
    }


def main(argv: list[str]) -> int:
    replay_mode = "--replay" in argv
    args = [a for a in argv[1:] if a != "--replay"]
    owned = not args
    data_dir = args[0] if args else tempfile.mkdtemp(prefix="classroom-makeup-demo-")
    try:
        if replay_mode:
            _show("重启后（新进程，仅重放课程与课堂日志）", replay(data_dir))
            return 0
        if os.path.isdir(data_dir):
            shutil.rmtree(data_dir)
        run(data_dir)
        print(f"\n数据目录: {data_dir}")
        return 0
    finally:
        if owned and not replay_mode:
            shutil.rmtree(data_dir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
