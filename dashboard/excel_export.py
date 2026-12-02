"""검증 결과(차이 난 행) 엑셀 내보내기.

시트
  차이 행    키마다 기존/신규 2줄, 전체 컬럼. 값이 다른 칸은 빨간 배경
  차이 내역  컬럼 단위 차이 목록 (유형, 키, 컬럼, 차이 설명, 기존 값, 신규 값)
  실행 정보  테이블, run_id, 검증 구간, 상태, 메시지 등
"""
from __future__ import annotations

from io import BytesIO

import pandas as pd
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

NULL = "(NULL)"
NO_ROW = "(행 없음)"

HEAD_FILL = PatternFill("solid", fgColor="E7E6E6")
DIFF_FILL = PatternFill("solid", fgColor="F8CBCB")
NEW_FILL = PatternFill("solid", fgColor="F5F9FF")
GREY = Font(color="9A9A9A", italic=True)
BOLD = Font(bold=True)
GROUP_TOP = Border(top=Side(style="thin", color="A6A6A6"))


def _text(v):
    """값은 모두 문자열로 (앞자리 0, 끝 공백, 긴 숫자 보존). 엑셀에 못 넣는 제어문자는 \\xNN 으로 표시."""
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    s = str(v)
    return ILLEGAL_CHARACTERS_RE.sub(lambda m: f"\\x{ord(m.group(0)):02x}", s)


def _header(ws, names: list[str]) -> None:
    ws.append(names)
    for c in ws[1]:
        c.font, c.fill = BOLD, HEAD_FILL
        c.alignment = Alignment(vertical="center")
    ws.freeze_panes = "A2"


def _widths(ws, max_width: int = 50) -> None:
    for i, col in enumerate(ws.iter_cols(min_row=1, max_row=min(ws.max_row, 300)), 1):
        w = max((len(str(c.value)) if c.value is not None else 0) for c in col)
        ws.column_dimensions[get_column_letter(i)].width = min(max(8, w * 1.3 + 2), max_width)


def build_workbook(info: dict, records: list[tuple], cols: list[str], bad: set[tuple[str, str]],
                   detail: pd.DataFrame) -> bytes:
    """records: [(key_json, 키 표시, 유형, 기존 행 dict|None, 신규 행 dict|None)], bad: {(key_json, 컬럼)}."""
    wb = Workbook()

    # ---------------------------------------------------------------- 차이 행
    ws = wb.active
    ws.title = "차이 행"
    fixed = ["키", "유형", "구분", "다른 컬럼"]
    _header(ws, fixed + cols)
    for kj, key, kind, lr, nr in records:
        diff_cols = [c for c in cols if (kj, c) in bad]
        for side, row in (("기존", lr), ("신규", nr)):
            if row is None:
                vals = [NO_ROW] + [None] * (len(cols) - 1)
            else:
                vals = [_text(row.get(c)) if row.get(c) is not None else NULL for c in cols]
            ws.append([key, kind, side, ", ".join(diff_cols)] + vals)
            r = ws.max_row
            if side == "기존":
                for c in ws[r]:
                    c.border = GROUP_TOP
            else:
                for c in ws[r][: len(fixed)]:
                    c.fill = NEW_FILL
            for j, c in enumerate(cols):
                cell = ws.cell(row=r, column=len(fixed) + 1 + j)
                if (kj, c) in bad:
                    cell.fill, cell.font = DIFF_FILL, BOLD
                elif cell.value in (NULL, NO_ROW):
                    cell.font = GREY
    ws.auto_filter.ref = ws.dimensions
    _widths(ws)

    # ---------------------------------------------------------------- 차이 내역
    ws2 = wb.create_sheet("차이 내역")
    _header(ws2, list(detail.columns))
    for rec in detail.itertuples(index=False):
        ws2.append([_text(v) for v in rec])
    ws2.auto_filter.ref = ws2.dimensions
    _widths(ws2)

    # ---------------------------------------------------------------- 실행 정보
    ws3 = wb.create_sheet("실행 정보")
    for k, v in info.items():
        ws3.append([k, _text(v)])
        ws3.cell(row=ws3.max_row, column=1).font = BOLD
    ws3.column_dimensions["A"].width = 16
    ws3.column_dimensions["B"].width = 100
    for row in ws3.iter_rows(min_col=2, max_col=2):
        row[0].alignment = Alignment(wrap_text=True, vertical="top")

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()
