"""검증 결과 저장소 (SQLite). 대시보드가 이 파일을 읽는다."""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id            INTEGER PRIMARY KEY AUTOINCREMENT,
    table_name        TEXT NOT NULL,
    mode              TEXT NOT NULL,
    trigger           TEXT NOT NULL,       -- schedule | manual
    win_start         TEXT,
    win_end           TEXT,
    started_at        TEXT NOT NULL,
    finished_at       TEXT,
    duration_sec      REAL,
    status            TEXT NOT NULL,       -- PASS | WARN | FAIL | ERROR
    legacy_rows       INTEGER DEFAULT 0,
    new_rows          INTEGER DEFAULT 0,
    compared_keys     INTEGER DEFAULT 0,
    matched           INTEGER DEFAULT 0,
    missing_in_new    INTEGER DEFAULT 0,
    extra_in_new      INTEGER DEFAULT 0,
    value_diff        INTEGER DEFAULT 0,
    dup_key           INTEGER DEFAULT 0,
    schema_diff       INTEGER DEFAULT 0,
    count_diff        INTEGER DEFAULT 0,
    load_only_legacy  INTEGER DEFAULT 0,
    load_only_new     INTEGER DEFAULT 0,
    diff_truncated    INTEGER DEFAULT 0,
    message           TEXT
);
CREATE INDEX IF NOT EXISTS ix_runs_table ON runs(table_name, mode, win_end);
CREATE INDEX IF NOT EXISTS ix_runs_started ON runs(started_at);

CREATE TABLE IF NOT EXISTS diffs (
    run_id        INTEGER NOT NULL,
    table_name    TEXT NOT NULL,
    diff_type     TEXT NOT NULL,
    key_json      TEXT,
    column_name   TEXT,
    legacy_value  TEXT,
    new_value     TEXT,
    note          TEXT
);
CREATE INDEX IF NOT EXISTS ix_diffs_run ON diffs(run_id);
"""

COUNT_COLUMNS = {
    "MISSING_IN_NEW": "missing_in_new",
    "EXTRA_IN_NEW": "extra_in_new",
    "VALUE_DIFF": "value_diff",
    "DUP_KEY": "dup_key",
    "SCHEMA_DIFF": "schema_diff",
    "COUNT_DIFF": "count_diff",
    "LOAD_ONLY_LEGACY": "load_only_legacy",
    "LOAD_ONLY_NEW": "load_only_new",
}

TS = "%Y-%m-%d %H:%M:%S"


def fmt(dt: datetime | None) -> str | None:
    return dt.strftime(TS) if dt else None


class ResultStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.executescript(SCHEMA)
            cols = {r[1] for r in c.execute("PRAGMA table_info(diffs)")}
            if "note" not in cols:  # 이전 버전 결과 DB 호환
                c.execute("ALTER TABLE diffs ADD COLUMN note TEXT")

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, timeout=30)
        c.execute("PRAGMA journal_mode=WAL")
        return c

    def save(self, *, table: str, mode: str, trigger: str, win_start, win_end, started_at: datetime,
             finished_at: datetime, status: str, result=None, message: str = "") -> int:
        row = {
            "table_name": table, "mode": mode, "trigger": trigger,
            "win_start": fmt(win_start), "win_end": fmt(win_end),
            "started_at": fmt(started_at), "finished_at": fmt(finished_at),
            "duration_sec": round((finished_at - started_at).total_seconds(), 3),
            "status": status, "message": message,
        }
        if result is not None:
            row.update(legacy_rows=result.legacy_rows, new_rows=result.new_rows,
                       compared_keys=result.compared_keys, matched=result.matched,
                       diff_truncated=int(result.diff_truncated))
            for t, col in COUNT_COLUMNS.items():
                row[col] = result.counts[t]
        cols = ", ".join(row)
        qs = ", ".join("?" for _ in row)
        with self._conn() as c:
            cur = c.execute(f"INSERT INTO runs ({cols}) VALUES ({qs})", list(row.values()))
            run_id = cur.lastrowid
            if result is not None and result.diffs:
                from .compare import key_json

                c.executemany(
                    "INSERT INTO diffs (run_id, table_name, diff_type, key_json, column_name, legacy_value, new_value, note)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    [(run_id, table, d.diff_type, key_json(d.key), d.column, d.legacy_value, d.new_value, d.note)
                     for d in result.diffs],
                )
        return run_id

    def last_window_end(self, table: str, mode: str) -> datetime | None:
        with self._conn() as c:
            r = c.execute(
                "SELECT MAX(win_end) FROM runs WHERE table_name=? AND mode=? AND trigger='schedule' "
                "AND status <> 'ERROR'", (table, mode)).fetchone()
        return datetime.strptime(r[0], TS) if r and r[0] else None
