"""DB 접근 계층 (SQLAlchemy). Oracle / Tibero(ODBC) / PostgreSQL / SQLite 등 공통."""
from __future__ import annotations

import re
import time
from datetime import date, datetime
from decimal import Decimal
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


def sql_literal(dialect: str, v: datetime) -> str:
    """미리보기용 날짜 리터럴 (그대로 복사해 SQL 도구에서 실행 가능한 형태)."""
    if dialect == "oracle":
        return f"TO_DATE('{v:%Y-%m-%d %H:%M:%S}', 'YYYY-MM-DD HH24:MI:SS')"
    return f"'{v:%Y-%m-%d %H:%M:%S}'"


TRACE_SQL_MAX = 5000      # 기록하는 쿼리 1건당 최대 글자 수
TRACE_MAX = 50            # DB 1곳당 기록하는 쿼리 최대 개수


def _literal(dialect: str, v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, datetime):
        return sql_literal(dialect, v)
    if isinstance(v, date):
        return sql_literal(dialect, datetime.combine(v, datetime.min.time()))
    if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool):
        return str(v)
    return "'" + str(v).replace("'", "''") + "'"


def render_sql(sql: str, params: dict, dialect: str) -> str:
    """실행한 쿼리를 바인드 변수 대신 실제 값으로 보여준다 (기록/표시용)."""
    out = _PARAM_RE.sub(lambda m: _literal(dialect, params[m.group(1)]) if m.group(1) in params else m.group(0), sql)
    return out.replace("\\:", ":")


def render_user_sql(sql: str, window: dict[str, datetime], dialect: str) -> str:
    """사용자 조건식의 :win_start/:win_end/:run_time 을 실제 값으로 치환 (화면 표시용, 실행에는 바인드 변수 사용)."""
    def rep(m: re.Match) -> str:
        name = m.group(1)
        return sql_literal(dialect, window[name]) if name in KNOWN_PARAMS and name in window else m.group(0)

    return _PARAM_RE.sub(rep, sql)


class Source:
    def __init__(self, label: str, conn: Connection):
        self.label = label
        self.schema = conn.schema
        self.engine: Engine = create_engine(conn.url, pool_pre_ping=True)
        self.trace: list[dict] | None = None   # 리스트를 넣으면 실행한 쿼리를 기록
        if self.engine.dialect.name == "oracle":
            # NUMBER 를 float 로 받으면 소수점 끝자리가 유실될 수 있으므로 Decimal 로 조회
            import oracledb

            oracledb.defaults.fetch_decimals = True

    def preview_count_sql(self, table: str, conditions: Sequence[str | None], window: dict[str, datetime]) -> str:
        """count() 가 실행하는 쿼리를 바인드 변수 대신 실제 값으로 보여준다."""
        conds = [render_user_sql(c, window, self.engine.dialect.name) for c in conditions if c]
        sql = f"SELECT COUNT(*)\n  FROM {self.qualified(table)}"
        for i, c in enumerate(conds):
            sql += f"\n {'WHERE' if i == 0 else '  AND'} ({c})"
        return sql

    def _record(self, step: str, stmt, params: dict, started: float, rows: int | None, error: str | None = None):
        if self.trace is None:
            return
        if len(self.trace) >= TRACE_MAX:
            if len(self.trace) == TRACE_MAX:
                self.trace.append({"step": "(이후 쿼리 기록 생략)", "sql": "", "rows": None, "sec": 0})
            return
        sql = render_sql(str(stmt), params, self.engine.dialect.name)
        if len(sql) > TRACE_SQL_MAX:
            sql = sql[:TRACE_SQL_MAX] + f"\n... (이하 생략, 전체 {len(sql):,}자)"
        self.trace.append({"step": step, "sql": sql, "rows": rows, "sec": round(time.perf_counter() - started, 3),
                           **({"error": error} if error else {})})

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
        return self._run(stmt, params, "대상 행 조회")

    def count(self, table: str, conditions: Sequence[str | None], window: dict[str, datetime]) -> int:
        stmt, params = self._build(table, conditions, None, window, select="COUNT(*)")
        t0 = time.perf_counter()
        try:
            with self.engine.connect() as c:
                n = int(c.execute(stmt, params).scalar())
        except Exception as e:
            self._record("건수 조회", stmt, params, t0, None, f"{type(e).__name__}: {e}")
            raise
        self._record("건수 조회", stmt, params, t0, n)
        return n

    def fetch_by_keys(self, table: str, keys: Sequence[str], key_values: Iterable[tuple],
                      base_filter: str | None, window: dict[str, datetime],
                      columns: Sequence[str] | None = None) -> tuple[list[str], list[tuple]]:
        """키 목록으로 상대편 행 조회 (IN-list 청크 단위)."""
        key_values = list(key_values)
        all_cols: list[str] = []
        all_rows: list[tuple] = []
        filt_sql, used = prepare_user_sql(base_filter) if base_filter else (None, [])
        cols = ", ".join(columns) if columns else "*"
        n_chunks = (len(key_values) + KEY_CHUNK - 1) // KEY_CHUNK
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
            step = f"상대편 키 재조회 ({len(chunk)}건" + (f", {i // KEY_CHUNK + 1}/{n_chunks})" if n_chunks > 1 else ")")
            c, r = self._run(stmt, params, step)
            all_cols = all_cols or c
            all_rows.extend(r)
        return all_cols, all_rows

    def _run(self, stmt, params, step: str = "조회") -> tuple[list[str], list[tuple]]:
        rows: list[tuple] = []
        t0 = time.perf_counter()
        try:
            with self.engine.connect() as c:
                res = c.execution_options(stream_results=True).execute(stmt, params)
                cols = [str(k).upper() for k in res.keys()]
                while batch := res.fetchmany(FETCH_BATCH):
                    rows.extend(tuple(r) for r in batch)
        except Exception as e:
            self._record(step, stmt, params, t0, None, f"{type(e).__name__}: {e}")
            raise
        self._record(step, stmt, params, t0, len(rows))
        return cols, rows

    def dispose(self) -> None:
        self.engine.dispose()
