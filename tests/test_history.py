"""이력 삭제 테스트"""
import sqlite3
import tempfile
import unittest
from datetime import datetime as dt
from pathlib import Path

from etl_tester.compare import CompareResult, Diff
from etl_tester.store import ResultStore


def res():
    r = CompareResult()
    r.add(Diff("MISSING_IN_NEW", {"ID": "1"}))
    r.add_row({"ID": "1"}, {"ID": "1", "V": "a"}, None)
    return r


class History(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.s = ResultStore(Path(self._tmp.name) / "r.db")
        self.ids = {}
        for name, day, trig in (("A", 1, "schedule"), ("A", 10, "schedule"), ("B", 1, "manual")):
            t = dt(2026, 11, day, 10, 0)
            self.ids[(name, day)] = self.s.save(
                table=name, mode="incremental", trigger=trig, win_start=t, win_end=t.replace(minute=7),
                started_at=t, finished_at=t, status="FAIL", result=res(), queries={"legacy": [{"sql": "x"}]})

    def tearDown(self):
        self._tmp.cleanup()

    def q(self, sql):
        with sqlite3.connect(self.s.path) as c:
            return c.execute(sql).fetchall()

    def test_details_only_keeps_summary(self):
        before = dt(2026, 11, 5)
        self.assertEqual(self.s.count_runs(before=before), (2, 2))
        self.assertEqual(self.s.delete_runs(before=before, details_only=True), 2)
        self.assertEqual(self.q("SELECT COUNT(*) FROM runs")[0][0], 3)
        self.assertEqual(self.q("SELECT COUNT(*) FROM diffs")[0][0], 1)
        self.assertEqual(self.q("SELECT COUNT(*) FROM diff_rows")[0][0], 1)
        self.assertEqual(self.q("SELECT COUNT(*) FROM runs WHERE queries IS NULL AND details_deleted_at IS NOT NULL")[0][0], 2)
        self.assertEqual(self.s.count_runs(before=before), (2, 0))       # 상세 남은 실행 없음

    def test_delete_all_by_table_and_run_id(self):
        self.s.delete_runs(tables=["B"])
        self.assertEqual(self.q("SELECT DISTINCT table_name FROM runs"), [("A",)])
        self.s.delete_runs(run_ids=[self.ids[("A", 1)]])
        self.assertEqual(self.q("SELECT run_id FROM runs"), [(self.ids[("A", 10)],)])
        self.assertEqual(self.q("SELECT COUNT(*) FROM diffs")[0][0], 1)

    def test_progress_survives_delete(self):
        """이력을 다 지워도 자동 검증이 이미 검증한 구간을 다시 검증하지 않음"""
        self.s.delete_runs()
        self.assertEqual(self.q("SELECT COUNT(*) FROM runs")[0][0], 0)
        self.assertEqual(self.s.last_window_end("A", "incremental"), dt(2026, 11, 10, 10, 7))
        self.assertIsNone(self.s.last_window_end("B", "incremental"))     # 수동 실행은 진행 위치 아님

    def test_progress_migrated_from_old_db(self):
        """progress 가 없던 이전 결과 DB 도 삭제 전에 진행 위치를 옮겨 둔다"""
        self.q("DELETE FROM progress")
        self.s.delete_runs(tables=["A"])
        self.assertEqual(self.s.last_window_end("A", "incremental"), dt(2026, 11, 10, 10, 7))


if __name__ == "__main__":
    unittest.main()
