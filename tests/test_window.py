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
