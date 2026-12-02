"""기존(legacy) ↔ 신규(new) 데이터 비교 로직.

판정 유형
  MISSING_IN_NEW    기존 DB 에는 있는데 신규 DB 에 없음 (누락)
  EXTRA_IN_NEW      신규 DB 에만 있음 (과적재 / 삭제 누락)
  VALUE_DIFF        양쪽 다 있으나 컬럼 값이 다름 (컬럼 단위로 기록)
  DUP_KEY           한쪽에 같은 키가 2건 이상
  SCHEMA_DIFF       한쪽에만 있는 컬럼
  LOAD_ONLY_LEGACY  값은 같지만 이번 적재주기에 기존 ETL 만 적재함 (경고)
  LOAD_ONLY_NEW     값은 같지만 이번 적재주기에 신규 ETL 만 적재함 (경고)
  COUNT_DIFF        count 모드에서 건수 불일치
"""
from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, localcontext

from .config import Normalize

FAIL_TYPES = ("MISSING_IN_NEW", "EXTRA_IN_NEW", "VALUE_DIFF", "DUP_KEY", "SCHEMA_DIFF", "COUNT_DIFF")
WARN_TYPES = ("LOAD_ONLY_LEGACY", "LOAD_ONLY_NEW")


# --------------------------------------------------------------------------- #
# 값 정규화
# --------------------------------------------------------------------------- #
def normalize_value(v, n: Normalize):
    if v is None:
        return None
    if isinstance(v, (bytes, bytearray, memoryview)):
        return bytes(v).hex()
    if isinstance(v, str):
        if n.strip_strings:
            v = v.strip()
        if n.empty_string_as_null and v == "":
            return None
        return v.upper() if n.case_insensitive else v
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, int):
        return Decimal(v)
    if isinstance(v, (float, Decimal)):
        with localcontext() as ctx:
            ctx.prec = 60
            try:
                d = Decimal(repr(v)) if isinstance(v, float) else v
                if n.float_precision is not None:
                    d = round(d, n.float_precision)
                return d.normalize() if d != 0 else Decimal(0)
            except InvalidOperation:
                return v
    if isinstance(v, datetime):
        p = n.datetime_precision
        if p == "seconds":
            v = v.replace(microsecond=0)
        elif p == "minutes":
            v = v.replace(second=0, microsecond=0)
        elif p == "days":
            return v.date().isoformat()
        return v.isoformat(sep=" ")
    if isinstance(v, date):
        return v.isoformat()
    return v


def present(v) -> bool:
    """존재 여부만 비교하는 컬럼용: NULL·빈 문자열(공백만 포함)이면 없음."""
    return not (v is None or (isinstance(v, str) and v.strip() == ""))


def display(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, Decimal):
        return format(v, "f")
    return str(v)


def _num(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, Decimal)):
        return Decimal(v)
    if isinstance(v, float):
        return Decimal(repr(v))
    return None


def diff_note(a, b) -> str:
    """원본 값 기준으로 차이 원인을 사람이 읽을 수 있게 설명."""
    if a is None or b is None:
        if a == "" or b == "":
            return "빈문자열('') ↔ NULL"
        return "NULL ↔ 값" if a is None else "값 ↔ NULL"
    na, nb = _num(a), _num(b)
    if na is not None and nb is not None:
        d = nb - na
        if na.to_integral_value() == nb.to_integral_value() or abs(d) < 1:
            return f"소수점 차이 ({d:+})"
        return f"숫자 차이 ({d:+})"
    if isinstance(a, str) and isinstance(b, str):
        if a.strip() == b.strip():
            lead = a[:len(a) - len(a.lstrip())] != b[:len(b) - len(b.lstrip())]
            trail = a[len(a.rstrip()):] != b[len(b.rstrip()):]
            return "앞뒤 공백 차이" if lead and trail else "앞 공백 차이" if lead else "뒤 공백 차이"
        if "".join(a.split()) == "".join(b.split()):
            return "내부 공백/개행 차이"
        if a.casefold() == b.casefold():
            return "대소문자 차이"
        if len(a) != len(b):
            return f"문자열 차이 (길이 {len(a)} ↔ {len(b)})"
        return "문자열 차이"
    if isinstance(a, datetime) and isinstance(b, datetime):
        delta = b - a
        return f"시간 차이 ({'+' if delta.total_seconds() >= 0 else ''}{delta})"
    if type(a) is not type(b):
        return f"타입 차이 ({type(a).__name__} ↔ {type(b).__name__})"
    return ""


# --------------------------------------------------------------------------- #
@dataclass
class Diff:
    diff_type: str
    key: dict | None
    column: str | None = None
    legacy_value: str | None = None
    new_value: str | None = None
    note: str | None = None


@dataclass
class CompareResult:
    legacy_rows: int = 0
    new_rows: int = 0
    compared_keys: int = 0
    counts: Counter = field(default_factory=Counter)
    diffs: list[Diff] = field(default_factory=list)
    max_diff_rows: int = 1000
    diff_truncated: bool = False
    message: str = ""
    # 차이가 난 키의 양쪽 전체 행: (키, 기존 행 {컬럼: 값} | None, 신규 행 | None). max_diff_rows 개까지
    rows: list[tuple[dict, dict | None, dict | None]] = field(default_factory=list)

    def add_row(self, key: dict, legacy: dict | None, new: dict | None) -> None:
        if len(self.rows) < self.max_diff_rows:
            self.rows.append((key, legacy, new))
        else:
            self.diff_truncated = True

    def add(self, d: Diff, count: bool = True) -> None:
        if count:
            self.counts[d.diff_type] += 1
        if len(self.diffs) < self.max_diff_rows:
            self.diffs.append(d)
        else:
            self.diff_truncated = True

    @property
    def matched(self) -> int:
        return self.counts["MATCH"]

    @property
    def status(self) -> str:
        if any(self.counts[t] for t in FAIL_TYPES):
            return "FAIL"
        if any(self.counts[t] for t in WARN_TYPES):
            return "WARN"
        return "PASS"


# --------------------------------------------------------------------------- #
class RowSet:
    """한쪽 DB 결과를 키 기준으로 인덱싱."""

    def __init__(self, cols: list[str], rows: list[tuple], keys: tuple[str, ...], n: Normalize):
        self.cols = cols
        self.n = n
        self.key_idx = [cols.index(k) for k in keys]
        self.by_key: dict[tuple, tuple] = {}
        self.raw_key: dict[tuple, tuple] = {}
        self.dups: Counter = Counter()
        for r in rows:
            raw = tuple(r[i] for i in self.key_idx)
            nk = tuple(normalize_value(v, n) for v in raw)
            if nk in self.by_key:
                self.dups[nk] += 1
            self.by_key[nk] = r
            self.raw_key[nk] = raw

    def merge(self, other: "RowSet") -> None:
        self.by_key.update(other.by_key)
        self.raw_key.update(other.raw_key)


def _row_dict(cols, r) -> dict | None:
    return None if r is None else {c: display(v) for c, v in zip(cols, r)}


def _key_dict(keys, nk) -> dict:
    return {k: display(v) for k, v in zip(keys, nk)}


def resolve_columns(legacy_cols, new_cols, keys, compare_columns, exclude_columns, result: CompareResult,
                    presence_columns=()):
    """비교 대상 컬럼 결정 + 스키마 차이 기록. presence_columns 는 값 비교 대상에서 빠진다."""
    lset, nset = set(legacy_cols), set(new_cols)
    for k in keys:
        if k not in lset or k not in nset:
            raise ValueError(f"키 컬럼 {k} 이(가) 조회 결과에 없음 (legacy={k in lset}, new={k in nset})")
    missing = [c for c in presence_columns if c not in lset or c not in nset]
    if missing:
        raise ValueError(f"presence_columns(존재 여부만 비교) 중 조회 결과에 없는 컬럼: {missing}")
    excl = set(exclude_columns) | set(presence_columns)
    if compare_columns:
        # 명시적으로 선택한 컬럼은 exclude_columns 보다 우선
        cols = [c for c in compare_columns if c not in keys and c not in presence_columns]
        missing = [c for c in cols if c not in lset or c not in nset]
        if missing:
            raise ValueError(f"compare_columns 중 조회 결과에 없는 컬럼: {missing}")
        return cols
    for c in sorted(lset - nset - excl):
        result.add(Diff("SCHEMA_DIFF", None, c, "컬럼 존재", "컬럼 없음"))
    for c in sorted(nset - lset - excl):
        result.add(Diff("SCHEMA_DIFF", None, c, "컬럼 없음", "컬럼 존재"))
    return [c for c in legacy_cols if c in nset and c not in excl and c not in keys]


def compare_keyed(keys, cols, legacy: RowSet, new: RowSet, result: CompareResult,
                  touched_legacy: set | None = None, touched_new: set | None = None, presence=()) -> None:
    """키 기반 비교. touched_* 가 주어지면(증분 모드) 적재 여부 경고도 판정.
    presence 컬럼은 값 대신 양쪽에 값이 있는지만 비교한다."""
    n = legacy.n
    li = [legacy.cols.index(c) for c in cols]
    ni = [new.cols.index(c) for c in cols]
    pli = [legacy.cols.index(c) for c in presence]
    pni = [new.cols.index(c) for c in presence]

    for side, rs in (("legacy", legacy), ("new", new)):
        for nk, extra in rs.dups.items():
            result.add(Diff("DUP_KEY", _key_dict(keys, nk), None,
                            f"{extra + 1}건" if side == "legacy" else None,
                            f"{extra + 1}건" if side == "new" else None))

    all_keys = set(legacy.by_key) | set(new.by_key)
    if touched_legacy is not None:
        all_keys = touched_legacy | touched_new
    result.compared_keys = len(all_keys)

    def keep_rows(nk, a, b):
        result.add_row(_key_dict(keys, nk), _row_dict(legacy.cols, a), _row_dict(new.cols, b))

    for nk in all_keys:
        a, b = legacy.by_key.get(nk), new.by_key.get(nk)
        if b is None:
            result.add(Diff("MISSING_IN_NEW", _key_dict(keys, nk)))
            keep_rows(nk, a, None)
            continue
        if a is None:
            result.add(Diff("EXTRA_IN_NEW", _key_dict(keys, nk)))
            keep_rows(nk, None, b)
            continue
        differs = False
        for c, x, y in zip(cols, li, ni):
            va, vb = normalize_value(a[x], n), normalize_value(b[y], n)
            if va != vb:
                if not differs:
                    result.counts["VALUE_DIFF"] += 1  # 행 단위 카운트
                    differs = True
                result.add(Diff("VALUE_DIFF", _key_dict(keys, nk), c, display(a[x]), display(b[y]),
                                diff_note(a[x], b[y])), count=False)
        for c, x, y in zip(presence, pli, pni):
            pa, pb = present(a[x]), present(b[y])
            if pa != pb:
                if not differs:
                    result.counts["VALUE_DIFF"] += 1
                    differs = True
                result.add(Diff("VALUE_DIFF", _key_dict(keys, nk), c, display(a[x]), display(b[y]),
                                "존재 여부 차이 (" + ("값 있음" if pa else "값 없음") + " ↔ "
                                + ("값 있음" if pb else "값 없음") + ")"), count=False)
        if differs:
            keep_rows(nk, a, b)
            continue
        if touched_legacy is not None and nk not in touched_new:
            result.add(Diff("LOAD_ONLY_LEGACY", _key_dict(keys, nk)))
            keep_rows(nk, a, b)
        elif touched_legacy is not None and nk not in touched_legacy:
            result.add(Diff("LOAD_ONLY_NEW", _key_dict(keys, nk)))
            keep_rows(nk, a, b)
        else:
            result.counts["MATCH"] += 1


def compare_keyless(cols, l_cols, l_rows, n_cols, n_rows, n: Normalize, result: CompareResult,
                    presence=()) -> None:
    """키가 없는 테이블: 전체 행을 다중집합(multiset)으로 비교. presence 컬럼은 값 있음/없음으로만 비교."""
    li = [l_cols.index(c) for c in cols]
    ni = [n_cols.index(c) for c in cols]
    pli = [l_cols.index(c) for c in presence]
    pni = [n_cols.index(c) for c in presence]

    def sig(r, vi, pi):
        return tuple(normalize_value(r[i], n) for i in vi) + tuple("값 있음" if present(r[i]) else "값 없음" for i in pi)

    ca = Counter(sig(r, li, pli) for r in l_rows)
    cb = Counter(sig(r, ni, pni) for r in n_rows)
    names = list(cols) + list(presence)
    result.compared_keys = len(set(ca) | set(cb))
    for row, cnt in (ca - cb).items():
        for _ in range(cnt):
            result.add(Diff("MISSING_IN_NEW", {c: display(v) for c, v in zip(names, row)}))
    for row, cnt in (cb - ca).items():
        for _ in range(cnt):
            result.add(Diff("EXTRA_IN_NEW", {c: display(v) for c, v in zip(names, row)}))
    result.counts["MATCH"] += sum((ca & cb).values())


def key_json(d: dict | None) -> str | None:
    return None if d is None else json.dumps(d, ensure_ascii=False)
