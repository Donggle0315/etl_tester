"""적재 윈도우 계산 테스트"""
import unittest
from datetime import datetime as dt

from etl_tester.config import AppConfig, Connection
from etl_tester.runner import due_windows, next_load_start, window_for


def rule(**kw):
    cfg = AppConfig(Connection("sqlite://"), Connection("sqlite://"), result_db=None, tables=[])
    return cfg.build_rule({"name": "T", "keys": ["ID"], "mode": "full", **kw})


class Window(unittest.TestCase):
    def test_load_minutes_quiet_gap(self):
        r = rule(interval_minutes=10, load_minutes=7)
        self.assertEqual(r.lag_minutes, 0)  # load_minutes 지정 시 lag 기본 0
        # 10:07 에 10:00~10:07 검증 가능, 10:06 에는 아직 이전 주기
        self.assertEqual(window_for(r, dt(2026, 12, 1, 10, 7)), (dt(2026, 12, 1, 10, 0), dt(2026, 12, 1, 10, 7)))
        self.assertEqual(window_for(r, dt(2026, 12, 1, 10, 9, 59)), (dt(2026, 12, 1, 10, 0), dt(2026, 12, 1, 10, 7)))
        self.assertEqual(window_for(r, dt(2026, 12, 1, 10, 6, 59)), (dt(2026, 12, 1, 9, 50), dt(2026, 12, 1, 9, 57)))
        self.assertEqual(next_load_start(r, dt(2026, 12, 1, 10, 0)), dt(2026, 12, 1, 10, 10))

    def test_lag_within_gap(self):
        r = rule(interval_minutes=10, load_minutes=7, lag_minutes=1)
        self.assertEqual(window_for(r, dt(2026, 12, 1, 10, 7, 59))[0], dt(2026, 12, 1, 9, 50))
        self.assertEqual(window_for(r, dt(2026, 12, 1, 10, 8))[0], dt(2026, 12, 1, 10, 0))

    def test_invalid_lag(self):
        with self.assertRaises(ValueError):
            rule(interval_minutes=10, load_minutes=7, lag_minutes=3)
        with self.assertRaises(ValueError):
            rule(interval_minutes=10, load_minutes=11)

    def test_without_load_minutes_unchanged(self):
        r = rule(interval_minutes=10, lag_minutes=5)
        self.assertEqual(window_for(r, dt(2026, 12, 1, 10, 15)), (dt(2026, 12, 1, 10, 0), dt(2026, 12, 1, 10, 10)))
        self.assertIsNone(next_load_start(r, dt(2026, 12, 1, 10, 0)))

    def test_daily_with_anchor(self):
        r = rule(interval_minutes=1440, anchor="02:00", load_minutes=120)
        self.assertEqual(window_for(r, dt(2026, 12, 1, 4, 0)), (dt(2026, 12, 1, 2, 0), dt(2026, 12, 1, 4, 0)))

    def test_catchup_steps_by_interval(self):
        r = rule(interval_minutes=10, load_minutes=7)
        wins = due_windows(r, dt(2026, 12, 1, 10, 8), last_end=dt(2026, 12, 1, 9, 47))
        self.assertEqual(wins, [(dt(2026, 12, 1, 9, 50), dt(2026, 12, 1, 9, 57)),
                                (dt(2026, 12, 1, 10, 0), dt(2026, 12, 1, 10, 7))])


if __name__ == "__main__":
    unittest.main()


class TimeList(unittest.TestCase):
    def setUp(self):
        self.r = rule(interval_minutes=10, times=["10:00", "10:10", "10:20", "14:05"], load_minutes=7)

    def test_window_after_load(self):
        self.assertEqual(window_for(self.r, dt(2026, 12, 1, 10, 7)), (dt(2026, 12, 1, 10, 0), dt(2026, 12, 1, 10, 7)))
        self.assertEqual(window_for(self.r, dt(2026, 12, 1, 10, 26, 59))[0], dt(2026, 12, 1, 10, 10))
        # 마지막 시각 이후 ~ 다음 날 첫 시각 전까지는 14:05 구간
        self.assertEqual(window_for(self.r, dt(2026, 12, 2, 9, 0)), (dt(2026, 12, 1, 14, 5), dt(2026, 12, 1, 14, 12)))

    def test_next_load_and_catchup(self):
        self.assertEqual(next_load_start(self.r, dt(2026, 12, 1, 10, 20)), dt(2026, 12, 1, 14, 5))
        self.assertEqual(next_load_start(self.r, dt(2026, 12, 1, 14, 5)), dt(2026, 12, 2, 10, 0))
        wins = due_windows(self.r, dt(2026, 12, 1, 14, 30), last_end=dt(2026, 12, 1, 10, 17))
        self.assertEqual([w[0] for w in wins], [dt(2026, 12, 1, 10, 20), dt(2026, 12, 1, 14, 5)])

    def test_overlap_rejected(self):
        with self.assertRaises(ValueError):
            rule(interval_minutes=10, times=["10:00", "10:05"], load_minutes=7)
        with self.assertRaises(ValueError):
            rule(interval_minutes=10, times=["10:00"])  # load_minutes 필요

    def test_midnight_crossing(self):
        r = rule(interval_minutes=60, times=["23:30"], load_minutes=50)
        self.assertEqual(window_for(r, dt(2026, 12, 2, 0, 21)), (dt(2026, 12, 1, 23, 30), dt(2026, 12, 2, 0, 20)))
