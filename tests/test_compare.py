"""엄격 비교 회귀 테스트:  python -m unittest discover tests"""
import unittest
from datetime import datetime
from decimal import Decimal

from etl_tester.compare import CompareResult, RowSet, compare_keyed, diff_note, normalize_value
from etl_tester.config import Normalize

STRICT = Normalize()


def eq(a, b, n=STRICT):
    return normalize_value(a, n) == normalize_value(b, n)


class StrictDefaults(unittest.TestCase):
    def test_whitespace_is_difference(self):
        self.assertFalse(eq("PAID", "PAID "))
        self.assertFalse(eq("PAID", " PAID"))
        self.assertFalse(eq("A B", "A  B"))
        self.assertFalse(eq("A\tB", "A B"))
        self.assertFalse(eq("AB", "AB\n"))

    def test_empty_string_vs_null(self):
        self.assertFalse(eq("", None))

    def test_case(self):
        self.assertFalse(eq("Paid", "PAID"))

    def test_decimal_places(self):
        self.assertFalse(eq(Decimal("100.1"), Decimal("100.1000001")))
        self.assertFalse(eq(0.1 + 0.2, 0.3))           # float 오차도 차이
        self.assertFalse(eq(Decimal("1E-20"), 0))
        self.assertTrue(eq(Decimal("1.50"), Decimal("1.5")))  # 같은 수치값
        self.assertTrue(eq(5, Decimal("5")))

    def test_number_vs_string_type(self):
        self.assertFalse(eq(Decimal("100"), "100"))

    def test_datetime_micro(self):
        self.assertFalse(eq(datetime(2026, 1, 1, 0, 0, 0, 1), datetime(2026, 1, 1)))

    def test_relaxed_options_work(self):
        n = Normalize(strip_strings=True, empty_string_as_null=True, float_precision=2,
                      datetime_precision="seconds", case_insensitive=True)
        self.assertTrue(eq("PAID ", "paid", n))
        self.assertTrue(eq("", None, n))
        self.assertTrue(eq(1.001, 1.004, n))
        self.assertTrue(eq(datetime(2026, 1, 1, 0, 0, 0, 5), datetime(2026, 1, 1), n))


class Notes(unittest.TestCase):
    def test_notes(self):
        self.assertEqual(diff_note("PAID", "PAID   "), "뒤 공백 차이")
        self.assertEqual(diff_note(" PAID", "PAID"), "앞 공백 차이")
        self.assertEqual(diff_note("A B", "A  B"), "내부 공백/개행 차이")
        self.assertEqual(diff_note("", None), "빈문자열('') ↔ NULL")
        self.assertEqual(diff_note(Decimal("1.1"), Decimal("1.1001")), "소수점 차이 (+0.0001)")
        self.assertEqual(diff_note("Paid", "PAID"), "대소문자 차이")


class KeyedCompare(unittest.TestCase):
    def test_classification(self):
        cols = ["ID", "V"]
        L = RowSet(cols, [(1, "a"), (2, "b"), (3, "c"), (3, "c")], ("ID",), STRICT)
        N = RowSet(cols, [(1, "a"), (2, "b "), (4, "d")], ("ID",), STRICT)
        r = CompareResult()
        compare_keyed(("ID",), ["V"], L, N, r)
        self.assertEqual(r.counts["MATCH"], 1)
        self.assertEqual(r.counts["VALUE_DIFF"], 1)
        self.assertEqual(r.counts["MISSING_IN_NEW"], 1)
        self.assertEqual(r.counts["EXTRA_IN_NEW"], 1)
        self.assertEqual(r.counts["DUP_KEY"], 1)
        self.assertEqual(r.status, "FAIL")
        vd = [d for d in r.diffs if d.diff_type == "VALUE_DIFF"][0]
        self.assertEqual((vd.legacy_value, vd.new_value, vd.note), ("b", "b ", "뒤 공백 차이"))


if __name__ == "__main__":
    unittest.main()


class FullRows(unittest.TestCase):
    """차이가 난 키는 양쪽 전체 행을 저장"""

    def test_rows_kept_for_diffs_only(self):
        from etl_tester.compare import CompareResult, RowSet, compare_keyed
        from etl_tester.config import Normalize
        n = Normalize()
        cols = ["ID", "NAME", "AMT", "IF_DATE"]
        leg = RowSet(cols, [(1, "a", 10, "t1"), (2, "b", 20, "t1"), (3, "c", 30, "t1")], ("ID",), n)
        new = RowSet(cols, [(1, "a", 10, "t2"), (2, "b", 21, "t2"), (4, "d", 40, "t2")], ("ID",), n)
        res = CompareResult()
        compare_keyed(("ID",), ["NAME", "AMT"], leg, new, res)
        rows = {k["ID"]: (lr, nr) for k, lr, nr in res.rows}
        self.assertEqual(set(rows), {"2", "3", "4"})                      # 일치한 1번은 저장 안 함
        self.assertEqual(rows["2"], ({"ID": "2", "NAME": "b", "AMT": "20", "IF_DATE": "t1"},
                                     {"ID": "2", "NAME": "b", "AMT": "21", "IF_DATE": "t2"}))  # 비교 제외 컬럼도 포함
        self.assertIsNone(rows["3"][1])                                   # 신규 누락
        self.assertIsNone(rows["4"][0])                                   # 신규에만 존재

    def test_rows_limited(self):
        from etl_tester.compare import CompareResult, RowSet, compare_keyed
        from etl_tester.config import Normalize
        n = Normalize()
        leg = RowSet(["ID", "V"], [(i, "a") for i in range(10)], ("ID",), n)
        new = RowSet(["ID", "V"], [(i, "b") for i in range(10)], ("ID",), n)
        res = CompareResult(max_diff_rows=3)
        compare_keyed(("ID",), ["V"], leg, new, res)
        self.assertEqual(len(res.rows), 3)
        self.assertTrue(res.diff_truncated)


class Presence(unittest.TestCase):
    """존재 여부만 비교하는 컬럼 (값이 달라도 양쪽에 있으면 일치)"""

    def run_cmp(self, l_rows, n_rows):
        from etl_tester.compare import CompareResult, RowSet, compare_keyed, resolve_columns
        n = Normalize()
        cols = ["ID", "V", "IF_DATE"]
        res = CompareResult()
        vcols = resolve_columns(cols, cols, ("ID",), None, ("IF_DATE",), res, ("IF_DATE",))
        self.assertEqual(vcols, ["V"])
        compare_keyed(("ID",), vcols, RowSet(cols, l_rows, ("ID",), n), RowSet(cols, n_rows, ("ID",), n), res,
                      presence=("IF_DATE",))
        return res

    def test_different_values_both_present(self):
        res = self.run_cmp([(1, "a", "10:00:01")], [(1, "a", "10:03:59")])
        self.assertEqual(res.status, "PASS")

    def test_missing_on_one_side(self):
        for empty in (None, "", "  "):
            res = self.run_cmp([(1, "a", "10:00:01")], [(1, "a", empty)])
            self.assertEqual(res.counts["VALUE_DIFF"], 1)
            d = res.diffs[0]
            self.assertEqual((d.column, d.note), ("IF_DATE", "존재 여부 차이 (값 있음 ↔ 값 없음)"))

    def test_both_missing_is_match(self):
        self.assertEqual(self.run_cmp([(1, "a", None)], [(1, "a", None)]).status, "PASS")

    def test_keyless(self):
        from etl_tester.compare import CompareResult, compare_keyless
        cols = ["V", "IF_DATE"]
        res = CompareResult()
        compare_keyless(["V"], cols, [("a", "t1"), ("b", None)], cols, [("a", "t9"), ("b", "t9")], Normalize(), res,
                        ("IF_DATE",))
        self.assertEqual((res.counts["MATCH"], res.counts["MISSING_IN_NEW"], res.counts["EXTRA_IN_NEW"]), (1, 1, 1))

    def test_config(self):
        from etl_tester.config import AppConfig, Connection
        cfg = AppConfig(Connection("sqlite://"), Connection("sqlite://"), result_db=None, tables=[])
        r = cfg.build_rule({"name": "T", "keys": ["ID"], "mode": "full", "presence_columns": ["if_date", "id"]})
        self.assertEqual(r.presence_columns, ("IF_DATE",))   # 대문자, 키는 제외
