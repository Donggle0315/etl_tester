"""차이 행 엑셀 내보내기"""
import sys
import unittest
from io import BytesIO
from pathlib import Path

import pandas as pd
from openpyxl import load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard"))
from excel_export import DIFF_FILL, build_workbook  # noqa: E402


class ExcelExport(unittest.TestCase):
    def setUp(self):
        cols = ["ID", "NAME", "AMT", "IF_DATE"]
        recs = [
            ('{"ID": "1"}', "ID=1", "값 불일치",
             {"ID": "1", "NAME": "a ", "AMT": "10", "IF_DATE": "t1"},
             {"ID": "1", "NAME": "a", "AMT": "10", "IF_DATE": None}),
            ('{"ID": "2"}', "ID=2", "누락(신규 없음)", {"ID": "2", "NAME": "b\x01", "AMT": "007", "IF_DATE": "t1"}, None),
        ]
        bad = {('{"ID": "1"}', "NAME")}
        detail = pd.DataFrame({"유형": ["값 불일치"], "KEY.ID": ["1"], "컬럼": ["NAME"],
                               "차이 설명": ["뒤 공백 차이"], "기존 값": ["a "], "신규 값": ["a"]})
        data = build_workbook({"테이블": "T", "run_id": 1}, recs, cols, bad, detail)
        self.wb = load_workbook(BytesIO(data))

    def test_sheets(self):
        self.assertEqual(self.wb.sheetnames, ["차이 행", "차이 내역", "실행 정보"])

    def test_rows_and_highlight(self):
        ws = self.wb["차이 행"]
        rows = [[c.value for c in r] for r in ws.iter_rows()]
        self.assertEqual(rows[0], ["키", "유형", "구분", "다른 컬럼", "ID", "NAME", "AMT", "IF_DATE"])
        self.assertEqual(rows[1], ["ID=1", "값 불일치", "기존", "NAME", "1", "a ", "10", "t1"])   # 끝 공백 보존
        self.assertEqual(rows[2][7], "(NULL)")
        self.assertEqual(rows[3][6], "007")                                                       # 앞자리 0 보존 (문자열)
        self.assertEqual(rows[3][5], "b\\x01")                                                    # 제어문자 표시
        self.assertEqual(rows[4][4], "(행 없음)")
        self.assertEqual(ws.cell(row=2, column=6).fill.fgColor.rgb, "00" + DIFF_FILL.fgColor.rgb[-6:])
        self.assertNotEqual(ws.cell(row=2, column=7).fill.fgColor.rgb, ws.cell(row=2, column=6).fill.fgColor.rgb)


if __name__ == "__main__":
    unittest.main()
