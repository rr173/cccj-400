"""服务级不变式测试：迟到定位、fencing、锁定补充、重启恢复。"""

import os
import shutil
import tempfile
import unittest

from classroom_service.content import Content
from classroom_service.index import index_digest
from classroom_service.playback import playback_bundle, render_transcript, segment_role
from classroom_service.service import ClassroomService, ServiceError
from classroom_service.sim import SimDevice
from classroom_service.storage import EventStore


def make_service(tmp: str) -> ClassroomService:
    store = EventStore(os.path.join(tmp, "events.jsonl"))
    svc = ClassroomService(store, data_dir=tmp)
    svc.start_class(
        "ROOM-1", wall_now=0,
        screens={"main": "D-M1", "translation": "D-T1"},
    )
    return svc


def slide(cid: str, text: str = "x") -> Content:
    return Content(cid, "slide", text, "lecturer")


def sub(cid: str, text: str = "y") -> Content:
    return Content(cid, "subtitle", text, "translator")


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="classroom-test-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def open_service(self) -> ClassroomService:
        store = EventStore(os.path.join(self.tmp, "events.jsonl"))
        return ClassroomService(store, data_dir=self.tmp)

    def test_live_display_advances_with_clock(self):
        svc = make_service(self.tmp)
        dev = SimDevice("D-M1", "main", 1)
        c = slide("S1")
        svc.display("main", c, dev.make_proof(c, 1, clock=10, wall_saved_at=10), 10)
        view = svc.live_view(10)
        self.assertEqual(view["screens"]["main"]["current_content"]["content_id"], "S1")
        self.assertEqual(view["classroom_clock"], 10)

    def test_live_rejected_while_paused_and_clock_frozen(self):
        svc = make_service(self.tmp)
        dev = SimDevice("D-M1", "main", 1)
        svc.pause("director", 20)
        view = svc.live_view(50)
        self.assertEqual(view["classroom_clock"], 20)
        self.assertEqual(view["clock_state"], "paused")
        c = slide("S-X")
        with self.assertRaises(ServiceError) as ctx:
            svc.display("main", c, dev.make_proof(c, 1, clock=20, wall_saved_at=40), 40)
        self.assertEqual(ctx.exception.code, "LIVE_REJECTED_WHILE_PAUSED")
    def test_ab_same_clock_different_interval_roles(self):
        """甲=区间1尾部，乙=区间2开头，同课堂钟同内容，记录必须可区分。"""
        svc = make_service(self.tmp)
        dev = SimDevice("D-T1", "translation", 1)

        c_a = sub("SUB-X", "要点")
        proof_a = dev.make_proof(c_a, interval_seq=1, clock=30, wall_saved_at=29)
        svc.pause("director", 30)           # 冻结 clock=30，区间1闭合
        svc.resume("director", 100)

        c_b = sub("SUB-X", "要点")
        svc.display(
            "translation", c_b,
            dev.make_proof(c_b, interval_seq=2, clock=30, wall_saved_at=100), 100,
        )
        svc.deliver_late("translation", c_a, proof_a, wall_now=110)

        index = svc.recording_index()
        i1 = index["screens"]["translation"]["intervals"]["1"]
        i2 = index["screens"]["translation"]["intervals"]["2"]
        self.assertEqual(len(i1), 1)
        self.assertEqual(len(i2), 1)
        self.assertEqual(i1[0]["classroom_clock"], i2[0]["classroom_clock"])
        self.assertEqual(
            i1[0]["content"]["content_id"], i2[0]["content"]["content_id"]
        )
        self.assertTrue(i1[0]["late_delivery"])
        self.assertFalse(i2[0]["late_delivery"])
        facts_i1 = [e for e in svc.events if type(e).__name__ == "DisplayFact"
                    and e.proof.interval_seq == 1 and e.screen_id == "translation"]
        facts_i2 = [e for e in svc.events if type(e).__name__ == "DisplayFact"
                    and e.proof.interval_seq == 2 and e.screen_id == "translation"]
        self.assertEqual(segment_role(facts_i1, facts_i1[0].proof.beat), "only")
        transcript = render_transcript(list(svc.events))
        self.assertIn("区间1", transcript)
        self.assertIn("区间2", transcript)

    def test_late_material_maps_back_but_does_not_change_live_view(self):
        svc = make_service(self.tmp)
        dev = SimDevice("D-M1", "main", 1)
        c1 = slide("S1")
        svc.display("main", c1, dev.make_proof(c1, 1, clock=10, wall_saved_at=10), 10)
        svc.pause("director", 20)
        svc.resume("director", 50)
        c2 = slide("S2")
        svc.display("main", c2, dev.make_proof(c2, 2, clock=25, wall_saved_at=55), 55)

        # 迟到材料属于区间1
        c_late = slide("S-LATE")
        proof = dev.make_proof(c_late, interval_seq=1, clock=15, wall_saved_at=15)
        svc.deliver_late("main", c_late, proof, wall_now=60)

        index = svc.recording_index()
        self.assertEqual(
            [e["content"]["content_id"] for e in index["screens"]["main"]["intervals"]["1"]],
            ["S1", "S-LATE"],
        )
        view = svc.live_view(60)
        self.assertEqual(view["screens"]["main"]["current_content"]["content_id"], "S2")

    def test_device_switch_fences_old_device_and_backfill_accepted(self):
        svc = make_service(self.tmp)
        old = SimDevice("D-T1", "translation", 1)
        c_saved = sub("T-OLD")
        proof_saved = old.make_proof(c_saved, 1, clock=12, wall_saved_at=12)

        svc.switch_device("director", "translation", "D-T2", wall_now=20)
        new = SimDevice("D-T2", "translation", 2)
        # 该区间已存在旧设备的 beat1（补录事实），新设备从下一拍继续
        new.next_beat[1] = 2

        # 旧设备新直播被 fencing（用独立模拟器对象代表这次失败尝试，
        # 不污染真实设备后续的本地拍号）
        old_retry = SimDevice("D-T1", "translation", 1)
        old_retry.save_seq = old.save_seq
        c_live = sub("T-LIVE")
        with self.assertRaises(ServiceError) as ctx:
            svc.display(
                "translation", c_live,
                old_retry.make_proof(c_live, 1, clock=25, wall_saved_at=25), 25,
            )
        self.assertEqual(ctx.exception.code, "DEVICE_FENCED")

        # 旧设备切换前保存的事实可补录，映射回原课堂
        svc.deliver_late("translation", c_saved, proof_saved, wall_now=30)
        index = svc.recording_index()
        entry = index["screens"]["translation"]["intervals"]["1"][0]
        self.assertEqual(entry["device_id"], "D-T1")
        self.assertEqual(entry["epoch"], 1)

        # 新设备直播正常（区间1已有补录的 beat1，下一拍为 beat2）
        c_new = sub("T-NEW")
        svc.display(
            "translation", c_new,
            new.make_proof(c_new, 1, clock=35, wall_saved_at=35), 35,
        )
        self.assertEqual(
            svc.live_view(35)["screens"]["translation"]["device_id"], "D-T2"
        )

    def test_switch_is_independent_per_screen(self):
        svc = make_service(self.tmp)
        svc.switch_device("director", "main", "D-M2", wall_now=10)
        view = svc.live_view(10)
        self.assertEqual(view["screens"]["main"]["device_id"], "D-M2")
        self.assertEqual(view["screens"]["translation"]["device_id"], "D-T1")
        with self.assertRaises(ServiceError):
            svc.switch_device("student", "main", "D-M3", wall_now=11)

    def test_lock_then_supplement_and_index_unchanged(self):
        svc = make_service(self.tmp)
        dev = SimDevice("D-M1", "main", 1)
        c1 = slide("S1")
        svc.display("main", c1, dev.make_proof(c1, 1, clock=10, wall_saved_at=10), 10)
        svc.lock("director", wall_now=40)
        digest_before = index_digest(svc.recording_index())

        # 锁定后直播被拒
        c2 = slide("S2")
        with self.assertRaises(ServiceError) as ctx:
            svc.display("main", c2, dev.make_proof(c2, 1, clock=50, wall_saved_at=50), 50)
        self.assertEqual(ctx.exception.code, "RECORDING_LOCKED")

        # 锁定前已保存的迟到材料 -> 补充记录
        c_supp = slide("S-SUPP")
        proof = dev.make_proof(c_supp, 1, clock=30, wall_saved_at=30)
        out = svc.deliver_late("main", c_supp, proof, wall_now=60)
        self.assertIn("supplement", out)
        self.assertEqual(index_digest(svc.recording_index()), digest_before)
        self.assertEqual(len(svc.supplements()), 1)

        # 无法证明锁定前播放（保存时刻晚于锁定墙上时间）-> 拒绝
        c_fake = slide("S-FAKE")
        bad = dev.make_proof(c_fake, 1, clock=30, wall_saved_at=55)
        with self.assertRaises(ServiceError) as ctx:
            svc.deliver_late("main", c_fake, bad, wall_now=70)
        self.assertEqual(ctx.exception.code, "PROOF_AFTER_LOCK_WINDOW")
        self.assertEqual(index_digest(svc.recording_index()), digest_before)

    def test_proof_verification_rejects_tampering_and_replay(self):
        svc = make_service(self.tmp)
        dev = SimDevice("D-M1", "main", 1)
        c = slide("S1")
        good = dev.make_proof(c, 1, clock=10, wall_saved_at=10)

        # 篡改内容导致指纹不符
        tampered = sub("S1")
        with self.assertRaises(ServiceError) as ctx:
            svc.display("main", tampered, good, 10)
        self.assertEqual(ctx.exception.code, "PROOF_DIGEST_MISMATCH")
        svc.display("main", c, good, 10)

        # 同一证据重复提交
        with self.assertRaises(ServiceError) as ctx:
            svc.deliver_late("main", c, good, 11)
        self.assertEqual(ctx.exception.code, "PROOF_DUPLICATE")

    def test_restart_rebuilds_identical_playback(self):
        svc = make_service(self.tmp)
        main_dev = SimDevice("D-M1", "main", 1)
        trans_dev = SimDevice("D-T1", "translation", 1)
        c = slide("S1")
        svc.display("main", c, main_dev.make_proof(c, 1, clock=10, wall_saved_at=10), 10)
        t = sub("T1")
        svc.display("translation", t, trans_dev.make_proof(t, 1, clock=10, wall_saved_at=10), 10)
        svc.pause("director", 20)
        svc.resume("director", 40)
        late = slide("S2")
        proof = main_dev.make_proof(late, 1, clock=15, wall_saved_at=15)
        svc.deliver_late("main", late, proof, 45)
        svc.switch_device("director", "main", "D-M2", 50)
        svc.lock("director", 60)
        supp = sub("T-S")
        supp_proof = trans_dev.make_proof(supp, 2, clock=35, wall_saved_at=55)
        svc.deliver_late("translation", supp, supp_proof, 70)

        before = playback_bundle(list(svc.events), svc.supplements())

        reborn = self.open_service()
        after = playback_bundle(list(reborn.events), reborn.supplements())
        self.assertEqual(after["transcript"], before["transcript"])
        self.assertEqual(after["transcript_digest"], before["transcript_digest"])
        self.assertEqual(after["index_digest"], before["index_digest"])
        self.assertEqual(after["event_count"], before["event_count"])
        self.assertEqual(after["supplement_count"], before["supplement_count"])

    def test_two_pause_cycles_keep_monotonic_ordering(self):
        svc = make_service(self.tmp)
        dev = SimDevice("D-M1", "main", 1)
        for i, (wall, clock, iv) in enumerate(
            [(10, 10, 1), (20, 20, 1)], start=1
        ):
            c = slide(f"S{i}")
            svc.display("main", c, dev.make_proof(c, iv, clock=clock, wall_saved_at=wall), wall)
        svc.pause("director", 30)
        svc.resume("director", 40)
        c3 = slide("S3")
        svc.display("main", c3, dev.make_proof(c3, 2, clock=35, wall_saved_at=45), 45)
        svc.pause("director", 50)           # 冻结 clock=40，区间2闭合
        svc.resume("director", 60)
        c4 = slide("S4")
        svc.display("main", c4, dev.make_proof(c4, 3, clock=45, wall_saved_at=65), 65)

        index = svc.recording_index()
        self.assertEqual(
            sorted(index["screens"]["main"]["intervals"], key=int),
            ["1", "2", "3"],
        )


if __name__ == "__main__":
    unittest.main()
