"""DB별 적재 완료 시간이 다를 때: 빠른 쪽 선조회 + 늦은 적재 감지"""
import sqlite3
import tempfile
import unittest
from datetime import datetime as dt
from pathlib import Path

from etl_tester.config import AppConfig, Connection
from etl_tester.runner import Runner, early_window

S = dt(2026, 12, 1, 10, 0)


def at(m, s=0):
    return dt(2026, 12, 1, 10, m, s)


class EarlyCapture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.dbs = {}
        for side in ("legacy", "new"):
            f = tmp / f"{side}.db"
            c = sqlite3.connect(f)
            c.execute("CREATE TABLE T (ID INTEGER PRIMARY KEY, VAL TEXT, IF_DATE TIMESTAMP)")
            c.commit()
            c.close()
            self.dbs[side] = f
        cfg = AppConfig(Connection(f"sqlite:///{self.dbs['legacy']}"), Connection(f"sqlite:///{self.dbs['new']}"),
                        result_db=tmp / "r.db", tables=[])
        cfg.defaults = {"exclude_columns": ["IF_DATE"]}
        cfg.tables = [cfg.build_rule({
            "name": "T", "keys": ["ID"], "interval_minutes": 5,
            "load_minutes": {"legacy": 4, "new": 1},
            "load_condition": "IF_DATE >= :win_start AND IF_DATE < :win_end"})]
        self.rule = cfg.tables[0]
        self.runner = Runner(cfg)

    def tearDown(self):
        self.runner.close()
        self._tmp.cleanup()

    def load(self, side, rows):
        c = sqlite3.connect(self.dbs[side])
        c.executemany("INSERT OR REPLACE INTO T VALUES (?, ?, ?)",
                      [(i, v, t.strftime("%Y-%m-%d %H:%M:%S.%f")) for i, v, t in rows])
        c.commit()
        c.close()

    def last(self):
        with sqlite3.connect(self.runner.cfg.result_db) as c:
            return c.execute("SELECT status, message FROM runs ORDER BY run_id DESC LIMIT 1").fetchone()

    def test_config(self):
        self.assertEqual(self.rule.load_minutes, 4)
        self.assertEqual(self.rule.early_capture, ("new", 1))
        self.assertEqual(early_window(self.rule, at(0, 30)), None)          # 빠른 쪽도 아직 적재 중
        self.assertEqual(early_window(self.rule, at(1)), (S, at(4)))
        self.assertEqual(early_window(self.rule, at(4)), None)              # 이제 본 검증 시각

    def test_fast_side_overwritten_after_capture(self):
        """신규(빠름)가 다음 주기에 값을 덮어써도, 선조회해 둔 값으로 비교 → 거짓 불일치 없음"""
        self.load("new", [(1, "a", at(0, 5)), (2, "a", at(0, 5))])
        self.runner.tick(at(1))                                             # 선조회 (+ 직전 구간 검증)
        self.assertIn(("T", "incremental", S), self.runner._pre)
        self.load("legacy", [(1, "a", at(3, 30)), (2, "a", at(3, 40))])
        self.load("new", [(1, "b", at(5, 5))])                             # 10:05 다음 주기 upsert
        self.assertEqual(self.runner.tick(at(5, 30)), 1)                    # 검증이 늦게 돈 경우
        status, msg = self.last()
        self.assertEqual(status, "PASS", msg)
        self.assertIn("먼저 조회", msg)

    def test_without_capture_shows_false_diff(self):
        """비교용: 선조회가 없으면 덮어쓴 값과 비교하게 됨 (기존 동작)"""
        self.load("new", [(1, "a", at(0, 5)), (2, "a", at(0, 5))])
        self.load("legacy", [(1, "a", at(3, 30)), (2, "a", at(3, 40))])
        self.load("new", [(1, "b", at(5, 5))])
        self.runner.run(self.rule, S, at(4))
        self.assertEqual(self.last()[0], "FAIL")

    def test_late_rows_warning(self):
        self.load("new", [(1, "a", at(0, 5)), (2, "a", at(0, 5))])
        self.load("legacy", [(1, "a", at(3, 30)), (2, "a", at(4, 20))])      # 4분 넘겨서 적재
        self.runner.run(self.rule, S, at(4))
        status, msg = self.last()
        self.assertEqual(status, "WARN", msg)                               # 신규에만 적재로 보임 (값은 같음)
        self.assertIn("구간 종료 후 적재된 행 기존 1건", msg)

    def test_late_rows_alone_not_pass(self):
        """다른 차이가 없어도 구간 밖으로 밀린 행이 있으면 PASS 가 아님 (그 행은 검증되지 않았음)"""
        self.load("new", [(1, "a", at(0, 5)), (3, "c", dt(2026, 12, 1, 9, 58))])
        self.load("legacy", [(1, "a", at(3, 30)), (3, "c", at(4, 20))])      # 3번은 늦게 적재
        self.runner.run(self.rule, S, at(4))
        status, msg = self.last()
        self.assertEqual(status, "WARN", msg)
        self.assertIn("구간 종료 후 적재된 행 기존 1건", msg)

    def test_fast_side_loaded_after_capture(self):
        """빠른 쪽 적재가 선조회 이후까지 이어지면 WARN + 빠른 쪽 load_minutes 안내"""
        self.load("new", [(1, "a", at(0, 5))])
        self.runner.tick(at(1))                                             # 선조회: 1건
        self.load("new", [(2, "a", at(1, 20))])                             # 선조회 후 추가 적재 (구간 안)
        self.load("legacy", [(1, "a", at(3, 30)), (2, "a", at(3, 40))])
        self.runner.clock = lambda: at(4, 10)                               # 다음 적재(10:05) 전에 검증
        self.runner.tick(at(4))
        status, msg = self.last()
        self.assertEqual(status, "WARN", msg)
        self.assertIn("신규 DB 선조회 이후 건수 변경 1 → 2건", msg)
        self.assertIn("'미적재' 경고 일부는 이 때문", msg)

    def test_no_recount_after_next_load(self):
        """다음 적재가 시작된 뒤 검증하면 건수 재확인은 하지 않음 (덮어쓰기로 건수가 바뀌므로)"""
        self.load("new", [(1, "a", at(0, 5))])
        self.runner.tick(at(1))
        self.load("new", [(2, "a", at(1, 20))])
        self.load("legacy", [(1, "a", at(3, 30)), (2, "a", at(3, 40))])
        self.runner.clock = lambda: at(5, 30)
        self.runner.tick(at(5, 30))
        self.assertNotIn("건수 변경", self.last()[1])

    def test_post_check_failure_keeps_result(self):
        """구간 후 적재 확인 쿼리가 실패해도 비교 결과(PASS)는 유지하고 안내만 붙임"""
        self.load("new", [(1, "a", at(0, 5))])
        self.load("legacy", [(1, "a", at(3, 30))])

        def boom(*a, **k):
            raise RuntimeError("권한 없음")
        self.runner.late_rows = boom
        self.runner.run(self.rule, S, at(4))
        status, msg = self.last()
        self.assertEqual(status, "PASS", msg)
        self.assertIn("구간 종료 후 적재 확인 실패(RuntimeError: 권한 없음)", msg)

    def test_invalid(self):
        with self.assertRaises(ValueError):
            self.runner.cfg.build_rule({"name": "X", "keys": ["ID"], "mode": "full", "interval_minutes": 5,
                                        "load_minutes": {"legacy": 4}})
        with self.assertRaises(ValueError):
            self.runner.cfg.build_rule({"name": "X", "keys": ["ID"], "mode": "full", "interval_minutes": 5,
                                        "load_minutes": {"legacy": 6, "new": 1}})


if __name__ == "__main__":
    unittest.main()


class EarlyCaptureRules(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.cfg = AppConfig(Connection("sqlite://"), Connection("sqlite://"), result_db=tmp / "r.db", tables=[])

    def tearDown(self):
        self._tmp.cleanup()

    def test_full_mode_not_captured(self):
        r = self.cfg.build_rule({"name": "T", "keys": ["ID"], "mode": "full", "interval_minutes": 5,
                                 "load_minutes": {"legacy": 4, "new": 1}})
        self.assertIsNone(early_window(r, at(1)))

    def test_reload_drops_captures(self):
        cfg_file = Path(self._tmp.name) / "c.yaml"
        cfg_file.write_text("connections: {legacy: {url: 'sqlite://'}, new: {url: 'sqlite://'}}\nresult_db: r.db\n")
        from etl_tester.config import load_config
        runner = Runner(load_config(cfg_file))
        runner._fingerprint = ()
        runner._pre[("T", "incremental", S)] = {"side": "new"}
        self.assertTrue(runner.reload_if_changed())
        self.assertEqual(runner._pre, {})
        runner.close()
