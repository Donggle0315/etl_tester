"""검증 내용 탭: 규칙 → 설명 문장"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
from rules import describe  # noqa: E402

from etl_tester.config import load_config  # noqa: E402


class Describe(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = load_config(ROOT / "config" / "config.example.yaml")

    def test_every_table_describes(self):
        for r in self.cfg.tables:
            d = describe(r)
            self.assertEqual(d["테이블"], r.name)
            self.assertTrue(d["무엇을 비교"])

    def test_split_load_and_presence(self):
        d = describe(self.cfg.table("TB_STOCK"))
        self.assertEqual(d["적재 완료 시간"], "기존 4분 / 신규 1분")
        self.assertEqual(d["존재만 확인"], "IF_DATE")
        self.assertNotIn("IF_DATE", d["제외 컬럼"])              # 존재만 확인 컬럼은 제외 목록에서 뺌
        self.assertIn("신규 DB 는 00:01 에 먼저 조회", d["검증 구간"])
        self.assertIn("00:00 ≤ 적재시각 < 00:04", d["검증 구간"])

    def test_modes(self):
        self.assertEqual(describe(self.cfg.table("TB_EVENT_LOG"))["무엇을 비교"], "건수만 비교 (값은 비교하지 않음)")
        self.assertEqual(describe(self.cfg.table("TB_SALES_DAILY"))["적재 판별 조건"], "없음 (테이블 전체)")
        self.assertIn("SALE_AMT, SALE_CNT 만", describe(self.cfg.table("TB_SALES_DAILY"))["무엇을 비교"])
        self.assertIn("엄격 비교", describe(self.cfg.table("TB_ORDER"))["값 비교 규칙"])

    def test_split_condition(self):
        d = describe(self.cfg.table("TB_LEGACY_ONLY_SAMPLE"))
        self.assertTrue(d["적재 판별 조건"].startswith("기존: "))
        self.assertIn(" / 신규: ", d["적재 판별 조건"])


if __name__ == "__main__":
    unittest.main()
