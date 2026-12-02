"""课堂钟状态机测试。"""

import unittest

from classroom_service.clock import ClassroomClock


class ClockTest(unittest.TestCase):
    def test_running_reading_advances(self):
        clock = ClassroomClock(wall_now=0)
        self.assertEqual(clock.reading(10), 10)
        self.assertEqual(clock.reading(25), 25)

    def test_pause_freezes_and_resume_continues(self):
        clock = ClassroomClock(wall_now=0)
        frozen = clock.pause(wall_now=30)
        self.assertEqual(frozen, 30)
        self.assertFalse(clock.running)
        # 暂停多久都不改变读数
        self.assertEqual(clock.reading(999), 30)
        clock.resume(wall_now=100)
        self.assertTrue(clock.running)
        self.assertEqual(clock.reading(100), 30)
        self.assertEqual(clock.reading(115), 45)

    def test_intervals_split_at_pauses(self):
        clock = ClassroomClock(wall_now=10)
        clock.pause(wall_now=40)             # 区间1: 0..30
        clock.resume(wall_now=100)           # 区间2 起点 30
        clock.pause(wall_now=130)            # 区间2: 30..60
        clock.resume(wall_now=200)           # 区间3 起点 60
        self.assertEqual(clock.current_interval_seq(), 3)
        i1, i2, i3 = clock.intervals
        self.assertEqual((i1.start, i1.end), (0, 30))
        self.assertEqual((i2.start, i2.end), (30, 60))
        self.assertEqual(i3.start, 60)
        self.assertIsNone(i3.end)
        self.assertEqual(clock.reading(210), 70)

    def test_double_pause_or_resume_rejected(self):
        clock = ClassroomClock(wall_now=0)
        clock.pause(5)
        with self.assertRaises(ValueError):
            clock.pause(6)
        clock.resume(10)
        with self.assertRaises(ValueError):
            clock.resume(11)

    def test_snapshot_restore_roundtrip(self):
        clock = ClassroomClock(wall_now=0)
        clock.pause(30)
        clock.resume(50)
        restored = ClassroomClock.restore(clock.snapshot())
        self.assertEqual(restored.reading(60), clock.reading(60))
        self.assertEqual(
            [vars(i) for i in restored.intervals],
            [vars(i) for i in clock.intervals],
        )


if __name__ == "__main__":
    unittest.main()
