"""조건 미리보기 SQL 치환 테스트"""
import unittest
from datetime import datetime as dt

from etl_tester.config import Connection
from etl_tester.db import Source, render_user_sql

W = {"win_start": dt(2026, 12, 2, 10, 0), "win_end": dt(2026, 12, 2, 10, 7), "run_time": dt(2026, 12, 2, 10, 7)}


class Preview(unittest.TestCase):
    def test_oracle_literal(self):
        sql = render_user_sql("IF_DATE >= :win_start AND IF_DATE < :win_end", W, "oracle")
        self.assertEqual(sql, "IF_DATE >= TO_DATE('2026-12-02 10:00:00', 'YYYY-MM-DD HH24:MI:SS') "
                              "AND IF_DATE < TO_DATE('2026-12-02 10:07:00', 'YYYY-MM-DD HH24:MI:SS')")

    def test_keeps_other_colons(self):
        sql = render_user_sql("TO_CHAR(D, 'HH24:MI:SS') > :run_time AND X = :other", W, "sqlite")
        self.assertEqual(sql, "TO_CHAR(D, 'HH24:MI:SS') > '2026-12-02 10:07:00' AND X = :other")

    def test_count_sql(self):
        src = Source("legacy", Connection("sqlite://", schema="S"))
        self.assertEqual(src.preview_count_sql("T", ["A >= :win_start", None, "B = 1"], W),
                         "SELECT COUNT(*)\n  FROM S.T\n WHERE (A >= '2026-12-02 10:00:00')\n   AND (B = 1)")


if __name__ == "__main__":
    unittest.main()


class Trace(unittest.TestCase):
    def test_render_sql_keys_and_escaped_colon(self):
        from etl_tester.db import render_sql
        sql = render_sql("SELECT * FROM T WHERE ID IN (:k0, :k1) AND NM = :k2 AND F = 'HH24\\:MI'",
                         {"k0": 1, "k1": "A'B", "k2": None}, "oracle")
        self.assertEqual(sql, "SELECT * FROM T WHERE ID IN (1, 'A''B') AND NM = NULL AND F = 'HH24:MI'")

    def test_trace_records_query_and_error(self):
        src = Source("legacy", Connection("sqlite://"))
        src.trace = []
        with src.engine.begin() as c:
            from sqlalchemy import text
            c.execute(text("CREATE TABLE T (ID INT, D TEXT)"))
        src.count("T", ["D >= :win_start"], W)
        with self.assertRaises(Exception):
            src.fetch("NOPE", [None], W)
        self.assertEqual(src.trace[0]["rows"], 0)
        self.assertIn("'2026-12-02 10:00:00'", src.trace[0]["sql"])
        self.assertIn("error", src.trace[1])
