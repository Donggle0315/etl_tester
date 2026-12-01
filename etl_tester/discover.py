"""DB 카탈로그를 읽어 테이블 검증 설정을 자동으로 만들어 준다.

- PK(없으면 유니크 인덱스) → keys
- IF_DATE / INTERFACE_DATE / IF_FLAG 컬럼 존재 여부 → load_condition, mode
- 두 DB 의 테이블 존재 여부, 컬럼 차이 → 주석으로 표시
"""
from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field

import yaml
from sqlalchemy import inspect

from .config import AppConfig
from .db import Source

# (컬럼, 템플릿 이름, 템플릿이 설정에 없을 때 쓸 SQL) — 위에서부터 우선 적용
LOAD_MARKERS = [
    ("IF_DATE", "if_date", "IF_DATE >= :win_start AND IF_DATE < :win_end"),
    ("INTERFACE_DATE", "interface_date", "INTERFACE_DATE >= :win_start AND INTERFACE_DATE < :win_end"),
    ("IF_FLAG", "if_flag", "IF_FLAG = 'Y'"),
]


@dataclass
class TableInfo:
    name: str
    columns: list[str]
    keys: list[str]
    key_source: str  # PK | UNIQUE | ""


@dataclass
class Suggestion:
    entry: dict
    notes: list[str] = field(default_factory=list)
    ok: bool = True


def _schema(src: Source) -> str | None:
    # Oracle 등 대문자 기본 DB 는 SQLAlchemy 에 소문자로 넘겨야 대소문자 무시로 처리된다
    if not src.schema:
        return None
    return src.schema.lower() if src.engine.dialect.requires_name_normalize else src.schema


def _catalog(src: Source) -> dict[str, str]:
    """대문자 테이블명 → DB 카탈로그상의 실제 이름."""
    cache = getattr(src, "_catalog_cache", None)
    if cache is None:
        cache = {n.upper(): n for n in inspect(src.engine).get_table_names(schema=_schema(src))}
        src._catalog_cache = cache
    return cache


def list_tables(src: Source, patterns: list[str]) -> list[str]:
    names = sorted(_catalog(src))
    out: list[str] = []
    for p in patterns:
        p = p.strip().upper().replace("%", "*")
        if any(ch in p for ch in "*?["):
            out += [n for n in names if fnmatch.fnmatchcase(n, p) and n not in out]
        elif p not in out:
            out.append(p)
    return out


def inspect_table(src: Source, table: str) -> TableInfo | None:
    insp = inspect(src.engine)
    s = _schema(src)
    t = _catalog(src).get(table.upper())
    if t is None:
        # 카탈로그에 없음: 시노님/타 스키마 권한으로만 보이는 경우 → 컬럼만 직접 조회
        try:
            cols, _ = src.fetch(table, ["1=0"], {})
        except Exception:  # noqa: BLE001
            return None
        return TableInfo(table, cols, [], "SELECT")
    cols = [c["name"].upper() for c in insp.get_columns(t, schema=s)]
    pk = [c.upper() for c in (insp.get_pk_constraint(t, schema=s) or {}).get("constrained_columns") or []]
    if pk:
        return TableInfo(table, cols, pk, "PK")
    for idx in insp.get_indexes(t, schema=s):
        if idx.get("unique") and all(idx.get("column_names") or [None]):
            return TableInfo(table, cols, [c.upper() for c in idx["column_names"]], "UNIQUE")
    return TableInfo(table, cols, [], "")


def suggest(cfg: AppConfig, legacy: Source, new: Source, table: str) -> Suggestion:
    table = table.strip().upper()
    li, ni = inspect_table(legacy, table), inspect_table(new, table)
    if li is None and ni is None:
        return Suggestion({"name": table}, [f"두 DB 모두에 {table} 테이블이 없음 (스키마/이름 확인)"], ok=False)
    if li is None or ni is None:
        side = "기존(legacy)" if li is None else "신규(new)"
        return Suggestion({"name": table}, [f"{side} DB 에 {table} 테이블이 없음"], ok=False)

    notes: list[str] = []
    entry: dict = {"name": table}

    keys = li.keys or ni.keys
    entry["keys"] = keys
    if li.key_source == "UNIQUE" or (not li.keys and ni.keys):
        notes.append(f"PK 없음 → {'유니크 인덱스' if li.keys else '신규 DB'} 기준 키 사용: {keys}")
    if "SELECT" in (li.key_source, ni.key_source):
        notes.append("카탈로그에서 테이블을 못 찾아(시노님/권한) PK 확인 불가 → schema 설정 확인 또는 keys 직접 지정")
    if not keys:
        notes.append("PK/유니크 인덱스 없음 → 행 전체를 다중집합으로 비교. 업무 키를 알면 keys 를 지정할 것")
    if li.keys and ni.keys and li.keys != ni.keys:
        notes.append(f"두 DB 의 PK 가 다름: legacy={li.keys} new={ni.keys}")

    common = set(li.columns) & set(ni.columns)
    marker = next((m for m in LOAD_MARKERS if m[0] in common), None)
    if marker:
        col, tpl, sql = marker
        entry["mode"] = "incremental"
        entry["load_condition"] = tpl if tpl in cfg.templates else sql
        others = [m[0] for m in LOAD_MARKERS if m[0] in common and m[0] != col]
        notes.append(f"적재 판별 컬럼 {col} 사용" + (f" (그 외 존재: {', '.join(others)})" if others else ""))
    else:
        entry["mode"] = "full"
        notes.append("IF_DATE/INTERFACE_DATE/IF_FLAG 없음 → full 비교. 대용량이면 filter 로 범위 제한 또는 count 모드 검토")

    entry["interval_minutes"] = int(cfg.defaults.get("interval_minutes", 60))
    notes.append("interval_minutes 는 기본값임 → 실제 적재주기로 수정")

    only_l = sorted(set(li.columns) - set(ni.columns))
    only_n = sorted(set(ni.columns) - set(li.columns))
    if only_l:
        notes.append(f"기존에만 있는 컬럼: {only_l}")
    if only_n:
        notes.append(f"신규에만 있는 컬럼: {only_n}")
    return Suggestion(entry, notes)


def to_yaml(s: Suggestion) -> str:
    body = yaml.safe_dump([s.entry], allow_unicode=True, sort_keys=False, default_flow_style=None).rstrip()
    lines = [f"  # {n}" for n in s.notes]
    lines += ["  " + ln for ln in body.splitlines()]
    if not s.ok:
        lines = [("  # " + ln.strip()) if not ln.strip().startswith("#") else ln for ln in lines]
    return "\n".join(lines)


def column_details(src: Source, table: str) -> list[dict] | None:
    """[{name, type, nullable}] — 테이블이 없으면 None. 카탈로그에 없으면(시노님 등) 타입 없이 컬럼명만."""
    t = _catalog(src).get(table.strip().upper())
    if t is None:
        info = inspect_table(src, table)
        return None if info is None else [{"name": c, "type": "", "nullable": None} for c in info.columns]
    cols = inspect(src.engine).get_columns(t, schema=_schema(src))
    return [{"name": c["name"].upper(), "type": str(c["type"]), "nullable": c.get("nullable")} for c in cols]
