"""자동 검증 켜기/끄기 테스트"""
import tempfile
import unittest
from datetime import datetime as dt
from pathlib import Path
from unittest import mock

from etl_tester.config import AppConfig, Connection
from etl_tester.runner import Runner, next_run_at, resumed_after
from etl_tester.store import ALL, ResultStore


def make(tmp: Path, **kw):
    cfg = AppConfig(Connection("sqlite://"), Connection("sqlite://"), result_db=tmp / "r.db", tables=[])
    cfg.tables = [cfg.build_rule({"name": n, "keys": ["ID"], "mode": "full", **kw}) for n in ("A", "B")]
    return cfg


class Switch(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.cfg = make(self.tmp, times=["10:00", "10:10", "10:20"], load_minutes=7)
        self.runner = Runner(self.cfg)
        self.ran = []
        self.runner.run = lambda rule, ws, we, **k: self.ran.append((rule.name, ws)) or (0, "PASS")

    def tearDown(self):
        self.runner.close()
        self._tmp.cleanup()

    def test_store_default_on_and_toggle(self):
        s = ResultStore(self.cfg.result_db)
        self.assertEqual(s.switches(), {})
        s.set_switch("A", False)
        self.assertFalse(s.switches()["A"][0])
        t1 = s.switches()["A"][1]
        s.set_switch("A", False)               # 같은 값이면 변경 시각 유지
        self.assertEqual(s.switches()["A"][1], t1)

    def test_tick_skips_disabled_table_and_global_off(self):
        self.runner.store.set_switch("B", False)
        self.runner.tick(dt(2026, 12, 1, 10, 8))
        self.assertEqual(self.ran, [("A", dt(2026, 12, 1, 10, 0))])
        self.ran.clear()
        self.runner.store.set_switch(ALL, False)
        self.assertEqual(self.runner.tick(dt(2026, 12, 1, 10, 18)), 0)
        self.assertEqual(self.ran, [])

    def test_no_catchup_for_windows_before_reenable(self):
        r = self.cfg.tables[0]
        wins = [(dt(2026, 12, 1, 10, 0), dt(2026, 12, 1, 10, 7)), (dt(2026, 12, 1, 10, 10), dt(2026, 12, 1, 10, 17))]
        self.assertEqual(resumed_after(r, wins, dt(2026, 12, 1, 10, 9)), wins[1:])
        self.assertEqual(resumed_after(r, wins, None), wins)

    def test_next_run_at(self):
        r = self.cfg.tables[0]
        self.assertEqual(next_run_at(r, dt(2026, 12, 1, 10, 8)),
                         (dt(2026, 12, 1, 10, 17), dt(2026, 12, 1, 10, 10), dt(2026, 12, 1, 10, 17)))
        # 마지막 시각 이후 → 다음날 첫 시각
        self.assertEqual(next_run_at(r, dt(2026, 12, 1, 10, 30))[0], dt(2026, 12, 2, 10, 7))

    def test_scheduler_status_and_stop(self):
        s = self.runner.store
        self.assertIsNone(s.scheduler_status())
        s.scheduler_register(123, "h", dt.now())
        self.assertTrue(s.scheduler_status()["alive"])
        self.assertFalse(s.scheduler_heartbeat(123, "h"))
        s.scheduler_request_stop()
        self.assertTrue(s.scheduler_heartbeat(123, "h"))
        s.scheduler_unregister(123, "h")
        self.assertIsNone(s.scheduler_status())


if __name__ == "__main__":
    unittest.main()
