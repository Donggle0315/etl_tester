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
