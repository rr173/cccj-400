"""最小 API 用法示例：开课、直播、暂停、迟到补录、切换、锁定。

运行：python3 examples/quickstart.py
"""

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from classroom_service.content import Content
from classroom_service.service import ClassroomService, ServiceError
from classroom_service.sim import SimDevice
from classroom_service.storage import EventStore


def main() -> None:
    data_dir = tempfile.mkdtemp(prefix="classroom-quickstart-")
    store = EventStore(os.path.join(data_dir, "events.jsonl"))
    svc = ClassroomService(store, data_dir=data_dir)

    svc.start_class("ROOM-9", wall_now=0, screens={
        "main": "CAM-MAIN-1",
        "translation": "CAM-TRANS-1",
    })
    main_dev = SimDevice("CAM-MAIN-1", "main", epoch=1)
    trans_dev = SimDevice("CAM-TRANS-1", "translation", epoch=1)

    slide = Content("S1", "slide", "第一页", "lecturer-lin")
    svc.display("main", slide,
                main_dev.make_proof(slide, interval_seq=1, clock=10, wall_saved_at=10),
                wall_now=10)

    # 暂停前设备保存了一份字幕，但网络恢复后才送达
    saved = Content("T1", "subtitle", "暂停前的最后一句", "translator-kim")
    proof = trans_dev.make_proof(saved, interval_seq=1, clock=20, wall_saved_at=20)
    svc.pause("director", wall_now=21)
    svc.resume("director", wall_now=50)
    svc.deliver_late("translation", saved, proof, wall_now=60)

    # 切换翻译屏到备份设备
    svc.switch_device("director", "translation", "CAM-TRANS-2", wall_now=70)
    backup = SimDevice("CAM-TRANS-2", "translation", epoch=2)
    backup.next_beat[2] = 1

    try:
        # 旧设备再发起直播会被 fencing
        stale = Content("T2", "subtitle", "旧设备的越权尝试", "translator-kim")
        svc.display("translation", stale,
                    trans_dev.make_proof(stale, 2, clock=80, wall_saved_at=80), 80)
    except ServiceError as err:
        print("旧设备直播被拒绝:", err.code)

    svc.lock("director", wall_now=90)
    print("数据目录:", data_dir)
    print("当前直播视图:", svc.live_view(90)["screens"]["translation"])
    print("拒绝审计条数:", len(store.load_rejections()))


if __name__ == "__main__":
    main()
