"""DB 접근 계층 (SQLAlchemy). Oracle / Tibero(ODBC) / PostgreSQL / SQLite 등 공통."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Iterable, Sequence

from sqlalchemy import DateTime, bindparam, create_engine, text
from sqlalchemy.engine import Engine

from .config import Connection

# 사용자 조건식에서 쓸 수 있는 바인드 변수
KNOWN_PARAMS = ("win_start", "win_end", "run_time")
_PARAM_RE = re.compile(r"(?<![:\w\\]):([A-Za-z_]\w*)")

KEY_CHUNK = 500
FETCH_BATCH = 10_000

_oracle_initialized = False


def init_oracle_client(lib_dir: str | None) -> None:
    """Oracle 11g 이하 등 thin 모드 미지원 시 thick 모드 사용."""
    global _oracle_initialized
    if lib_dir and not _oracle_initialized:
        import oracledb

        oracledb.init_oracle_client(lib_dir=lib_dir)
        _oracle_initialized = True


def prepare_user_sql(sql: str) -> tuple[str, list[str]]:
    """사용자 조건식의 :win_start 등만 바인드 변수로 남기고
    나머지 콜론(예: 'HH24:MI:SS')은 이스케이프한다."""
    used: list[str] = []

    def rep(m: re.Match) -> str:
        name = m.group(1)
        if name in KNOWN_PARAMS:
            if name not in used:
                used.append(name)
            return m.group(0)
        return "\\:" + name

    return _PARAM_RE.sub(rep, sql), used


class Source:
    def __init__(self, label: str, conn: Connection):
        self.label = label
        self.schema = conn.schema
        self.engine: Engine = create_engine(conn.url, pool_pre_ping=True)
        if self.engine.dialect.name == "oracle":
            # NUMBER 를 float 로 받으면 소수점 끝자리가 유실될 수 있으므로 Decimal 로 조회
            import oracledb

            oracledb.defaults.fetch_decimals = True

    def qualified(self, table: str) -> str:
        return f"{self.schema}.{table}" if self.schema else table

    def ping(self) -> str:
        sql = "SELECT 1 FROM DUAL" if self.engine.dialect.name == "oracle" else "SELECT 1"
        with self.engine.connect() as c:
            c.execute(text(sql))
        return self.engine.dialect.name

    # ------------------------------------------------------------------ #
    def _build(self, table: str, conditions: Sequence[str | None], columns: Sequence[str] | None,
               window: dict[str, datetime], select: str | None = None):
        where_parts, used = [], []
        for cond in conditions:
            if cond:
                sql, u = prepare_user_sql(cond)
                where_parts.append(f"({sql})")
                used += [p for p in u if p not in used]
        cols = select or (", ".join(columns) if columns else "*")
        sql = f"SELECT {cols} FROM {self.qualified(table)}"
        if where_parts:
            sql += " WHERE " + " AND ".join(where_parts)
        stmt = text(sql)
        if used:
            stmt = stmt.bindparams(*[bindparam(p, type_=DateTime()) for p in used])
        params = {p: window[p] for p in used}
        return stmt, params

    def fetch(self, table: str, conditions: Sequence[str | None], window: dict[str, datetime],
              columns: Sequence[str] | None = None) -> tuple[list[str], list[tuple]]:
        stmt, params = self._build(table, conditions, columns, window)
        return self._run(stmt, params)

    def count(self, table: str, conditions: Sequence[str | None], window: dict[str, datetime]) -> int:
        stmt, params = self._build(table, conditions, None, window, select="COUNT(*)")
        with self.engine.connect() as c:
            return int(c.execute(stmt, params).scalar())

    def fetch_by_keys(self, table: str, keys: Sequence[str], key_values: Iterable[tuple],
                      base_filter: str | None, window: dict[str, datetime],
                      columns: Sequence[str] | None = None) -> tuple[list[str], list[tuple]]:
        """키 목록으로 상대편 행 조회 (IN-list 청크 단위)."""
        key_values = list(key_values)
        all_cols: list[str] = []
        all_rows: list[tuple] = []
        filt_sql, used = prepare_user_sql(base_filter) if base_filter else (None, [])
        cols = ", ".join(columns) if columns else "*"
        for i in range(0, len(key_values), KEY_CHUNK):
            chunk = key_values[i:i + KEY_CHUNK]
            params: dict = {p: window[p] for p in used}
            if len(keys) == 1:
                names = []
                for j, kv in enumerate(chunk):
                    params[f"k{j}"] = kv[0]
                    names.append(f":k{j}")
                key_where = f"{keys[0]} IN ({', '.join(names)})"
            else:
                ors = []
                for j, kv in enumerate(chunk):
                    ands = []
                    for c, (kcol, v) in enumerate(zip(keys, kv)):
                        params[f"k{j}_{c}"] = v
                        ands.append(f"{kcol} = :k{j}_{c}")
                    ors.append("(" + " AND ".join(ands) + ")")
                key_where = " OR ".join(ors)
            sql = f"SELECT {cols} FROM {self.qualified(table)} WHERE ({key_where})"
            if filt_sql:
                sql += f" AND ({filt_sql})"
            stmt = text(sql)
            if used:
                stmt = stmt.bindparams(*[bindparam(p, type_=DateTime()) for p in used])
            c, r = self._run(stmt, params)
            all_cols = all_cols or c
            all_rows.extend(r)
        return all_cols, all_rows

    def _run(self, stmt, params) -> tuple[list[str], list[tuple]]:
        rows: list[tuple] = []
        with self.engine.connect() as c:
            res = c.execution_options(stream_results=True).execute(stmt, params)
            cols = [str(k).upper() for k in res.keys()]
            while batch := res.fetchmany(FETCH_BATCH):
                rows.extend(tuple(r) for r in batch)
        return cols, rows

    def dispose(self) -> None:
        self.engine.dispose()
