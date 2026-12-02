"""검증 결과 저장소 (SQLite). 대시보드가 이 파일을 읽는다."""
from __future__ import annotations

import json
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
    message           TEXT,
    queries           TEXT                 -- 양쪽 DB 로 실행한 쿼리 (JSON: {legacy: [...], new: [...]})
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

-- 차이가 난 키의 양쪽 전체 행 (JSON {컬럼: 값}, 한쪽에 없으면 NULL)
CREATE TABLE IF NOT EXISTS diff_rows (
    run_id      INTEGER NOT NULL,
    key_json    TEXT,
    legacy_row  TEXT,
    new_row     TEXT
);
CREATE INDEX IF NOT EXISTS ix_diff_rows_run ON diff_rows(run_id);

-- 자동 검증 진행 위치 (이력을 지워도 이미 검증한 구간을 다시 검증하지 않도록 따로 보관)
CREATE TABLE IF NOT EXISTS progress (
    table_name    TEXT NOT NULL,
    mode          TEXT NOT NULL,
    last_win_end  TEXT NOT NULL,
    PRIMARY KEY (table_name, mode)
);

-- 자동 검증 켜기/끄기 (name='*' 는 전체). 행이 없으면 켜짐
CREATE TABLE IF NOT EXISTS switches (
    name        TEXT PRIMARY KEY,
    enabled     INTEGER NOT NULL,
    updated_at  TEXT NOT NULL
);

-- 상시 실행 중인 스케줄러 상태 (1행)
CREATE TABLE IF NOT EXISTS scheduler (
    id              INTEGER PRIMARY KEY CHECK (id = 1),
    pid             INTEGER,
    host            TEXT,
    started_at      TEXT,
    heartbeat_at    TEXT,
    last_tick_at    TEXT,
    stop_requested  INTEGER DEFAULT 0
);
"""

ALL = "*"                 # 전체 스위치 이름
STALE_SECONDS = 40        # 하트비트가 이보다 오래되면 스케줄러가 멈춘 것으로 판단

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
            run_cols = {r[1] for r in c.execute("PRAGMA table_info(runs)")}
            if "queries" not in run_cols:
                c.execute("ALTER TABLE runs ADD COLUMN queries TEXT")
            if "details_deleted_at" not in run_cols:   # 상세(차이 내역·행·쿼리)만 삭제한 시각
                c.execute("ALTER TABLE runs ADD COLUMN details_deleted_at TEXT")

    def _conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, timeout=30)
        c.execute("PRAGMA journal_mode=WAL")
        return c

    def save(self, *, table: str, mode: str, trigger: str, win_start, win_end, started_at: datetime,
             finished_at: datetime, status: str, result=None, message: str = "", queries: dict | None = None) -> int:
        row = {
            "table_name": table, "mode": mode, "trigger": trigger,
            "win_start": fmt(win_start), "win_end": fmt(win_end),
            "started_at": fmt(started_at), "finished_at": fmt(finished_at),
            "duration_sec": round((finished_at - started_at).total_seconds(), 3),
            "status": status, "message": message,
            "queries": json.dumps(queries, ensure_ascii=False, default=str) if queries else None,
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
            if result is not None and getattr(result, "rows", None):
                from .compare import key_json

                c.executemany(
                    "INSERT INTO diff_rows (run_id, key_json, legacy_row, new_row) VALUES (?,?,?,?)",
                    [(run_id, key_json(k), key_json(lr), key_json(nr)) for k, lr, nr in result.rows],
                )
            if trigger == "schedule" and status != "ERROR" and win_end is not None:
                c.execute("INSERT INTO progress (table_name, mode, last_win_end) VALUES (?,?,?) "
                          "ON CONFLICT(table_name, mode) DO UPDATE SET last_win_end=MAX(last_win_end, excluded.last_win_end)",
                          (table, mode, fmt(win_end)))
        return run_id

    def last_window_end(self, table: str, mode: str) -> datetime | None:
        with self._conn() as c:
            r = c.execute(
                "SELECT MAX(w) FROM ("
                " SELECT MAX(win_end) AS w FROM runs WHERE table_name=? AND mode=? AND trigger='schedule'"
                " AND status <> 'ERROR'"
                " UNION ALL SELECT last_win_end FROM progress WHERE table_name=? AND mode=?)",
                (table, mode, table, mode)).fetchone()
        return datetime.strptime(r[0], TS) if r and r[0] else None

    # ------------------------------------------------------------------ #
    # 이력 삭제
    # ------------------------------------------------------------------ #
    @staticmethod
    def _where(run_ids=None, before: datetime | None = None, tables=None, statuses=None,
               triggers=None) -> tuple[str, list]:
        """삭제 대상 조건. 아무 조건도 없으면 전체."""
        parts, params = [], []
        for col, vals in (("run_id", run_ids), ("table_name", tables), ("status", statuses), ("trigger", triggers)):
            if vals:
                vals = list(vals)
                parts.append(f"{col} IN ({', '.join('?' for _ in vals)})")
                params += vals
        if before is not None:
            parts.append("started_at < ?")
            params.append(fmt(before))
        return (" WHERE " + " AND ".join(parts)) if parts else "", params

    def count_runs(self, **flt) -> tuple[int, int]:
        """조건에 맞는 (실행 수, 그중 상세가 남아 있는 실행 수)."""
        where, params = self._where(**flt)
        with self._conn() as c:
            n, d = c.execute(f"SELECT COUNT(*), SUM(details_deleted_at IS NULL) FROM runs{where}", params).fetchone()
        return int(n or 0), int(d or 0)

    def delete_runs(self, *, details_only: bool = False, vacuum: bool = True, **flt) -> int:
        """검증 이력 삭제. details_only=True 면 요약(건수·상태)은 두고 차이 내역·차이 행·쿼리만 지운다.

        자동 검증 진행 위치(progress)는 지우지 않으므로 이미 검증한 구간을 다시 검증하지 않는다.
        반환: 대상 실행 수
        """
        where, params = self._where(**flt)
        sub = f"SELECT run_id FROM runs{where}"
        with self._conn() as c:
            # 진행 위치가 runs 에만 있던 이전 버전 결과 DB → 지우기 전에 progress 로 옮겨 둔다
            c.execute("INSERT INTO progress (table_name, mode, last_win_end) "
                      "SELECT table_name, mode, MAX(win_end) FROM runs WHERE trigger='schedule' AND status <> 'ERROR' "
                      "AND win_end IS NOT NULL GROUP BY table_name, mode "
                      "ON CONFLICT(table_name, mode) DO UPDATE SET last_win_end=MAX(last_win_end, excluded.last_win_end)")
            n = c.execute(f"SELECT COUNT(*) FROM runs{where}", params).fetchone()[0]
            c.execute(f"DELETE FROM diffs WHERE run_id IN ({sub})", params)
            c.execute(f"DELETE FROM diff_rows WHERE run_id IN ({sub})", params)
            if details_only:
                c.execute(f"UPDATE runs SET queries=NULL, details_deleted_at=? WHERE run_id IN ({sub}) "
                          "AND details_deleted_at IS NULL", [fmt(datetime.now())] + params)
            else:
                c.execute(f"DELETE FROM runs{where}", params)
        if vacuum and n:
            self.vacuum()
        return n

    def vacuum(self) -> None:
        """삭제한 공간을 파일에서 실제로 줄인다."""
        c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            c.execute("VACUUM")
        finally:
            c.close()

    def size_bytes(self) -> int:
        return sum(p.stat().st_size for p in (self.path, Path(f"{self.path}-wal")) if p.exists())

    # ------------------------------------------------------------------ #
    # 자동 검증 켜기/끄기
    # ------------------------------------------------------------------ #
    def switches(self) -> dict[str, tuple[bool, datetime]]:
        """{이름: (켜짐 여부, 마지막 변경 시각)}. 행이 없는 이름은 켜짐."""
        with self._conn() as c:
            rows = c.execute("SELECT name, enabled, updated_at FROM switches").fetchall()
        return {n: (bool(e), datetime.strptime(u, TS)) for n, e, u in rows}

    def set_switch(self, name: str, enabled: bool) -> None:
        with self._conn() as c:
            c.execute("INSERT INTO switches (name, enabled, updated_at) VALUES (?,?,?) "
                      "ON CONFLICT(name) DO UPDATE SET enabled=excluded.enabled, updated_at=excluded.updated_at "
                      "WHERE switches.enabled <> excluded.enabled",
                      (name, int(enabled), fmt(datetime.now())))

    # ------------------------------------------------------------------ #
    # 스케줄러 상태
    # ------------------------------------------------------------------ #
    def scheduler_status(self) -> dict | None:
        with self._conn() as c:
            c.row_factory = sqlite3.Row
            r = c.execute("SELECT * FROM scheduler WHERE id = 1").fetchone()
        if not r or not r["heartbeat_at"]:
            return None
        d = dict(r)
        for k in ("started_at", "heartbeat_at", "last_tick_at"):
            d[k] = datetime.strptime(d[k], TS) if d[k] else None
        d["alive"] = (datetime.now() - d["heartbeat_at"]).total_seconds() < STALE_SECONDS
        return d

    def scheduler_register(self, pid: int, host: str, started_at: datetime) -> None:
        with self._conn() as c:
            c.execute("INSERT OR REPLACE INTO scheduler (id, pid, host, started_at, heartbeat_at, last_tick_at, "
                      "stop_requested) VALUES (1,?,?,?,?,NULL,0)", (pid, host, fmt(started_at), fmt(datetime.now())))

    def scheduler_heartbeat(self, pid: int, host: str, tick: bool = False) -> bool:
        """하트비트 기록. 종료 요청이 있으면 True."""
        now = fmt(datetime.now())
        with self._conn() as c:
            c.execute("UPDATE scheduler SET heartbeat_at=?" + (", last_tick_at=?" if tick else "")
                      + " WHERE id=1 AND pid=? AND host=?", ([now, now] if tick else [now]) + [pid, host])
            r = c.execute("SELECT stop_requested FROM scheduler WHERE id=1 AND pid=? AND host=?",
                          (pid, host)).fetchone()
        return bool(r and r[0])

    def scheduler_request_stop(self) -> None:
        with self._conn() as c:
            c.execute("UPDATE scheduler SET stop_requested=1 WHERE id=1")

    def scheduler_unregister(self, pid: int, host: str) -> None:
        with self._conn() as c:
            c.execute("UPDATE scheduler SET heartbeat_at=NULL WHERE id=1 AND pid=? AND host=?", (pid, host))

    def last_schedule_runs(self) -> dict[str, tuple[datetime, str, datetime | None]]:
        """테이블별 마지막 자동 검증 (실행 시각, 상태, 윈도우 종료)."""
        with self._conn() as c:
            rows = c.execute(
                "SELECT table_name, started_at, status, win_end FROM runs r WHERE trigger='schedule' AND run_id = "
                "(SELECT MAX(run_id) FROM runs WHERE table_name=r.table_name AND trigger='schedule')").fetchall()
        return {t: (datetime.strptime(s, TS), st, datetime.strptime(w, TS) if w else None) for t, s, st, w in rows}
