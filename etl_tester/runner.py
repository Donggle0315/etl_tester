"""테이블 단위 검증 실행 + 적재주기 기반 스케줄러."""
from __future__ import annotations

import logging
import os
import signal
import socket
import threading
import time
import traceback
from datetime import datetime, timedelta

from .compare import CompareResult, Diff, RowSet, compare_keyed, compare_keyless, resolve_columns
from .config import AppConfig, TableRule, load_config, parse_hhmm
from .db import Source, init_oracle_client
from .store import ALL, ResultStore

log = logging.getLogger("etl_tester")


# --------------------------------------------------------------------------- #
# 윈도우 계산
# --------------------------------------------------------------------------- #
def _spans(rule: TableRule, interval_minutes: int | None) -> tuple[timedelta, timedelta]:
    """(주기, 윈도우 길이). load_minutes 가 있으면 윈도우 = 주기 시작부터 적재 완료 시간까지."""
    interval = timedelta(minutes=interval_minutes or rule.interval_minutes)
    load = timedelta(minutes=rule.load_minutes) if rule.load_minutes else interval
    if rule.times and not interval_minutes:
        return interval, load
    return interval, min(load, interval)


def _uses_times(rule: TableRule, interval_minutes: int | None) -> bool:
    # full_interval_minutes 로 도는 보조 full 검증은 시각 목록이 아닌 주기 기준
    return bool(rule.times) and not interval_minutes


def slot_floor(rule: TableRule, t: datetime, interval_minutes: int | None = None) -> datetime:
    """t 이전(포함) 가장 최근 인터페이스 시작 시각."""
    if _uses_times(rule, interval_minutes):
        tms = [parse_hhmm(x) for x in rule.times]
        for d in range(0, 3):
            day = (t - timedelta(days=d)).date()
            cands = [datetime.combine(day, tm) for tm in tms if datetime.combine(day, tm) <= t]
            if cands:
                return max(cands)
        raise RuntimeError(f"{rule.name}: 인터페이스 시각 계산 실패")
    interval, _ = _spans(rule, interval_minutes)
    hh, mm = (int(x) for x in rule.anchor.split(":"))
    anchor = t.replace(hour=hh, minute=mm, second=0, microsecond=0)
    return anchor + ((t - anchor) // interval) * interval   # 음수도 floor 처리됨


def slot_next(rule: TableRule, s: datetime, interval_minutes: int | None = None) -> datetime:
    """s 다음 인터페이스 시작 시각."""
    if _uses_times(rule, interval_minutes):
        tms = [parse_hhmm(x) for x in rule.times]
        for d in range(0, 2):
            day = (s + timedelta(days=d)).date()
            cands = [datetime.combine(day, tm) for tm in tms if datetime.combine(day, tm) > s]
            if cands:
                return min(cands)
    interval, _ = _spans(rule, interval_minutes)
    return s + interval


def window_for(rule: TableRule, now: datetime, interval_minutes: int | None = None) -> tuple[datetime, datetime]:
    """now 기준으로 검증 가능한 가장 최근 적재 윈도우 [start, end).

    검증 가능 시점 = 인터페이스 시작 + 윈도우 길이(load_minutes 또는 주기) + lag_minutes
    예) 10:00 인터페이스, load_minutes=7 → 10:00~10:07 윈도우를 10:07 에 검증 (10:10 다음 적재 전)
    """
    _, load = _spans(rule, interval_minutes)
    start = slot_floor(rule, now - timedelta(minutes=rule.lag_minutes) - load, interval_minutes)
    return start, start + load


def next_load_start(rule: TableRule, win_start: datetime) -> datetime | None:
    """해당 윈도우 다음 적재가 시작되는 시각 (적재 완료 시간이 주기보다 짧을 때만 의미 있음)."""
    if not rule.load_minutes:
        return None
    nxt = slot_next(rule, win_start)
    if win_start + timedelta(minutes=rule.load_minutes) >= nxt:
        return None
    return nxt


def due_windows(rule: TableRule, now: datetime, last_end: datetime | None,
                interval_minutes: int | None = None, max_catchup: int = 3) -> list[tuple[datetime, datetime]]:
    """아직 검증하지 않은 윈도우 목록 (최대 max_catchup 개, 오래된 순)."""
    _, load = _spans(rule, interval_minutes)
    start, end = window_for(rule, now, interval_minutes)
    wins = []
    while (last_end is None or end > last_end) and len(wins) < max_catchup:
        wins.append((start, end))
        if last_end is None:
            break
        start = slot_floor(rule, start - timedelta(microseconds=1), interval_minutes)
        end = start + load
    return list(reversed(wins))


def next_run_at(rule: TableRule, now: datetime) -> tuple[datetime, datetime, datetime]:
    """now 이후 다음 자동 검증 (실행 시각, 윈도우 시작, 윈도우 끝)."""
    _, load = _spans(rule, None)
    start, _ = window_for(rule, now)
    start = slot_next(rule, start)
    return start + load + timedelta(minutes=rule.lag_minutes), start, start + load


def resumed_after(rule: TableRule, wins: list[tuple[datetime, datetime]],
                  on_since: datetime | None) -> list[tuple[datetime, datetime]]:
    """자동 검증을 다시 켠 시각(on_since) 이전에 검증 시각이 지난 윈도우는 제외.

    꺼져 있던 동안의 구간을 나중에 검증하면 이후 적재로 덮어쓴 값과 비교하게 되어 거짓 불일치가 난다.
    """
    if on_since is None:
        return wins
    lag = timedelta(minutes=rule.lag_minutes)
    return [(ws, we) for ws, we in wins if we + lag >= on_since]


def early_window(rule: TableRule, now: datetime) -> tuple[datetime, datetime] | None:
    """빠른 쪽 DB를 먼저 조회할 구간. 빠른 쪽 적재는 끝났고 느린 쪽 검증 시각은 아직 안 된 때만."""
    if not rule.early_capture or rule.mode == "full":   # full 은 테이블 전체를 메모리에 들고 있게 되므로 제외
        return None
    _, load = _spans(rule, None)
    lag = timedelta(minutes=rule.lag_minutes)
    start = slot_floor(rule, now - lag - timedelta(minutes=rule.early_capture[1]))
    if now >= start + load + lag:
        return None
    return start, start + load


class SchedulerAlreadyRunning(RuntimeError):
    pass


# --------------------------------------------------------------------------- #
# 실행
# --------------------------------------------------------------------------- #
class Runner:
    def __init__(self, cfg: AppConfig):
        self.cfg = cfg
        init_oracle_client(cfg.oracle_client_lib)
        self.legacy = Source("legacy", cfg.legacy)
        self.new = Source("new", cfg.new)
        self.store = ResultStore(cfg.result_db)
        self._pre: dict[tuple, dict] = {}   # (테이블, 모드, 구간 시작) → 빠른 쪽 선조회 결과
        self.clock = datetime.now            # 사후 확인(선조회 재확인 등)의 현재 시각 (테스트에서 바꿔 씀)

    def close(self) -> None:
        self.legacy.dispose()
        self.new.dispose()

    def _src(self, side: str) -> Source:
        return self.legacy if side == "legacy" else self.new

    def _fetch_side(self, rule: TableRule, mode: str, side: str, window: dict):
        """한쪽 DB의 비교 대상 조회. count 모드는 건수, 그 외는 (컬럼, 행)."""
        cond = rule.legacy_condition if side == "legacy" else rule.new_condition
        if mode == "count":
            return self._src(side).count(rule.name, [cond, rule.filter], window)
        cond = cond if mode == "incremental" else None
        cols_req = (list(dict.fromkeys(rule.keys + rule.compare_columns + rule.presence_columns))
                    if rule.compare_columns else None)
        return self._src(side).fetch(rule.name, [cond, rule.filter], window, cols_req)

    def _verify(self, rule: TableRule, mode: str, win_start: datetime, win_end: datetime,
                pre: dict | None = None) -> CompareResult:
        """pre = {"side": 먼저 조회한 DB, "data": 그 결과} 가 있으면 그 DB는 다시 조회하지 않는다."""
        window = {"win_start": win_start, "win_end": win_end, "run_time": datetime.now()}
        res = CompareResult(max_diff_rows=rule.max_diff_rows)
        T = rule.name

        def get(side: str):
            if pre and pre["side"] == side:
                return pre["data"]
            return self._fetch_side(rule, mode, side, window)

        if mode == "count":
            res.legacy_rows = get("legacy")
            res.new_rows = get("new")
            if res.legacy_rows != res.new_rows:
                res.add(Diff("COUNT_DIFF", None, "COUNT(*)", str(res.legacy_rows), str(res.new_rows)))
            else:
                res.counts["MATCH"] = res.legacy_rows
            return res

        incremental = mode == "incremental"
        cols_req = (list(dict.fromkeys(rule.keys + rule.compare_columns + rule.presence_columns))
                    if rule.compare_columns else None)

        l_cols, l_rows = get("legacy")
        n_cols, n_rows = get("new")
        res.legacy_rows, res.new_rows = len(l_rows), len(n_rows)
        cols = resolve_columns(l_cols, n_cols, rule.keys, rule.compare_columns, rule.exclude_columns, res,
                               rule.presence_columns)
        pres = rule.presence_columns

        if not rule.keys:
            compare_keyless(cols, l_cols, l_rows, n_cols, n_rows, rule.normalize, res, pres)
            if incremental:
                res.message = "키 미지정: 적재 윈도우 내 행만 다중집합 비교"
            return res

        lrs = RowSet(l_cols, l_rows, rule.keys, rule.normalize)
        nrs = RowSet(n_cols, n_rows, rule.keys, rule.normalize)

        if not incremental:
            compare_keyed(rule.keys, cols, lrs, nrs, res, presence=pres)
            return res

        # 증분: 한쪽 윈도우에만 나타난 키는 상대 DB 에서 (적재조건 없이) 다시 조회
        touched_l, touched_n = set(lrs.by_key), set(nrs.by_key)
        only_l = touched_l - touched_n
        only_n = touched_n - touched_l
        if only_l:
            c, r = self.new.fetch_by_keys(T, rule.keys, [lrs.raw_key[k] for k in only_l], rule.filter, window, cols_req)
            nrs.merge(RowSet(c, r, rule.keys, rule.normalize))
        if only_n:
            c, r = self.legacy.fetch_by_keys(T, rule.keys, [nrs.raw_key[k] for k in only_n], rule.filter, window, cols_req)
            lrs.merge(RowSet(c, r, rule.keys, rule.normalize))
        compare_keyed(rule.keys, cols, lrs, nrs, res, touched_l, touched_n, presence=pres)
        return res

    def capture_early(self, rule: TableRule, mode: str, win_start: datetime, win_end: datetime) -> dict:
        """빠른 쪽 DB를 적재 직후 먼저 조회해 둔다 (느린 쪽 완료 시 run(pre=...) 로 전달)."""
        side = rule.early_capture[0]
        trace: list[dict] = []
        self._src(side).trace = trace
        try:
            now = datetime.now()
            data = self._fetch_side(rule, mode, side, {"win_start": win_start, "win_end": win_end, "run_time": now})
        finally:
            self._src(side).trace = None
        n = data if mode == "count" else len(data[1])
        log.info("[%s] %s 선조회 %s~%s (%s DB %s건)", rule.name, mode, win_start, win_end, side, n)
        return {"side": side, "data": data, "at": now, "queries": trace}

    def recount_early(self, rule: TableRule, mode: str, pre: dict, win_start: datetime,
                      win_end: datetime) -> tuple[int, int]:
        """선조회한 빠른 쪽 DB의 구간 건수를 지금 다시 센다. (현재 건수, 선조회 건수)"""
        side = pre["side"]
        pre_n = pre["data"] if mode == "count" else len(pre["data"][1])
        cond = rule.legacy_condition if side == "legacy" else rule.new_condition
        now_n = self._src(side).count(rule.name, [cond if mode != "full" else None, rule.filter],
                                      {"win_start": win_start, "win_end": win_end, "run_time": datetime.now()})
        return now_n, pre_n

    def late_rows(self, rule: TableRule, win_end: datetime, until: datetime) -> dict[str, int]:
        """검증 구간 끝 ~ 다음 적재 시작 사이에 적재된 행 수 (DB별).

        적재 시각이 행마다 찍히는(SYSDATE) 경우, 적재가 load_minutes 보다 오래 걸리면
        구간 밖으로 밀린 행이 여기 잡힌다. 어느 구간에도 속하지 않으므로 0 이어야 정상.
        """
        out = {}
        for side in ("legacy", "new"):
            cond = rule.legacy_condition if side == "legacy" else rule.new_condition
            if not cond or ":win_start" not in cond or ":win_end" not in cond:
                continue
            n = self._src(side).count(rule.name, [cond, rule.filter],
                                      {"win_start": win_end, "win_end": until, "run_time": until})
            if n:
                out[side] = n
        return out

    def run(self, rule: TableRule, win_start: datetime, win_end: datetime, *, mode: str | None = None,
            trigger: str = "manual", pre: dict | None = None) -> tuple[int, str]:
        mode = mode or rule.mode
        started = datetime.now()
        queries = {"legacy": [], "new": []}
        if pre:
            queries[pre["side"]].extend({**q, "step": f"선조회 {pre['at']:%H:%M:%S} · {q['step']}"}
                                        for q in pre["queries"])
        self.legacy.trace, self.new.trace = queries["legacy"], queries["new"]
        try:
            res = self._verify(rule, mode, win_start, win_end, pre)
            status = res.status
            msg = res.message + (" | 상세 diff 일부만 저장됨" if res.diff_truncated else "")
            label = {"legacy": "기존", "new": "신규"}
            deadline = next_load_start(rule, win_start)
            if pre:
                msg += f" | {label[pre['side']]} DB는 적재 직후 {pre['at']:%H:%M:%S} 에 먼저 조회"
            # 선조회 이후에도 빠른 쪽 적재가 이어졌는지 (빠른 쪽 load_minutes 가 짧게 잡힌 경우).
            # 다음 적재가 시작된 뒤에는 덮어쓰기로 건수가 바뀌므로 확인하지 않는다.
            if pre and mode != "full" and not (deadline and self.clock() >= deadline):
                try:
                    now_n, pre_n = self.recount_early(rule, mode, pre, win_start, win_end)
                    if now_n != pre_n:
                        if status == "PASS":
                            status = "WARN"
                        fast = label[pre["side"]]
                        why = (f"{fast} 적재가 {pre['at']:%H:%M:%S} 이후까지 진행됨, {fast} load_minutes 늘리기 검토"
                               if now_n > pre_n else "선조회 이후 구간 내 행이 삭제·변경됨, 차이 재확인 필요")
                        msg += (f" | {fast} DB 선조회 이후 건수 변경 {pre_n:,} → {now_n:,}건 → {why}"
                                + (" ('미적재' 경고 일부는 이 때문일 수 있음)" if res.counts.get("LOAD_ONLY_LEGACY")
                                   or res.counts.get("LOAD_ONLY_NEW") else ""))
                except Exception as e:  # noqa: BLE001  비교는 끝났으므로 판정은 유지하고 안내만
                    log.warning("[%s] 선조회 건수 재확인 실패: %s", rule.name, e)
                    msg += f" | 선조회 건수 재확인 실패({type(e).__name__}: {e})"
            if mode != "full" and deadline:
                try:
                    late = self.late_rows(rule, win_end, min(self.clock(), deadline))
                except Exception as e:  # noqa: BLE001  비교는 끝났으므로 판정은 유지하고 안내만
                    log.warning("[%s] 구간 종료 후 적재 확인 실패: %s", rule.name, e)
                    late = {}
                    msg += f" | 구간 종료 후 적재 확인 실패({type(e).__name__}: {e})"
                if late:
                    if status == "PASS":   # 구간 밖으로 밀린 행은 검증되지 않았으므로 PASS 로 두지 않음
                        status = "WARN"
                    msg += (" | 구간 종료 후 적재된 행 " + ", ".join(f"{label[k]} {v}건" for k, v in late.items())
                            + f" → 적재가 {win_end:%H:%M} 이후까지 진행됨, load_minutes 늘리기 검토")
            finished = datetime.now()
            if deadline and finished > deadline:
                when = "검증 시작" if started > deadline else "검증 완료"
                msg += (f" | {when} 시각이 다음 적재 시작({deadline:%H:%M}) 이후 → 덮어쓰기/진행 중 적재 영향 가능"
                        + (", 차이 재확인 필요" if status != "PASS" else ""))
            run_id = self.store.save(table=rule.name, mode=mode, trigger=trigger, win_start=win_start,
                                     win_end=win_end, started_at=started, finished_at=finished,
                                     status=status, result=res, message=msg.strip(" |"), queries=queries)
            log.info("[%s] %s %s~%s → %s (legacy=%d new=%d %s)", rule.name, mode, win_start, win_end,
                     status, res.legacy_rows, res.new_rows,
                     {k: v for k, v in res.counts.items() if v})
        except Exception as e:  # noqa: BLE001
            status = "ERROR"
            log.error("[%s] 검증 오류: %s\n%s", rule.name, e, traceback.format_exc())
            run_id = self.store.save(table=rule.name, mode=mode, trigger=trigger, win_start=win_start,
                                     win_end=win_end, started_at=started, finished_at=datetime.now(),
                                     status=status, message=f"{type(e).__name__}: {e}", queries=queries)
        finally:
            self.legacy.trace = self.new.trace = None
        return run_id, status

    # ------------------------------------------------------------------ #
    def tick(self, now: datetime | None = None) -> int:
        """도래한 검증 윈도우를 모두 실행. 실행 건수 반환."""
        now = now or datetime.now()
        done = 0
        sw = self.store.switches()
        all_on, all_since = sw.get(ALL, (True, None))
        if not all_on:
            return 0
        for rule in self.cfg.tables:
            on, since = sw.get(rule.name, (True, None))
            if not rule.enabled or not on:
                continue
            # 켜진 시각 이전 구간은 따라잡지 않음 (전체/테이블 중 나중에 켠 시각 기준)
            on_since = max([d for d in (all_since, since) if d is not None], default=None)
            jobs = [(rule.mode, None)]
            if rule.mode == "incremental" and rule.full_interval_minutes:
                jobs.append(("full", int(rule.full_interval_minutes)))
            for mode, interval in jobs:
                last = self.store.last_window_end(rule.name, mode)
                for ws, we in resumed_after(rule, due_windows(rule, now, last, interval), on_since):
                    pre = self._pre.pop((rule.name, mode, ws), None) if interval is None else None
                    self.run(rule, ws, we, mode=mode, trigger="schedule", pre=pre)
                    done += 1
            ew = early_window(rule, now)
            key = ew and (rule.name, rule.mode, ew[0])
            if ew and key not in self._pre:
                try:
                    self._pre[key] = self.capture_early(rule, rule.mode, *ew)
                except Exception:  # noqa: BLE001  선조회 실패 시 검증 시각에 양쪽 함께 조회
                    log.exception("[%s] 선조회 실패 → 검증 시각에 함께 조회", rule.name)
                    self._pre[key] = None
        # 쓰이지 않고 남은 선조회 정리 (자동 검증을 끈 경우 등)
        old = now - timedelta(days=1)
        self._pre = {k: v for k, v in self._pre.items() if k[2] > old}
        return done

    def reload_if_changed(self) -> bool:
        """설정 파일/등록 테이블 변경 시 테이블 목록 다시 읽기 (DB 접속 정보 변경은 재시작 필요)."""
        fp = self.cfg.fingerprint()
        if fp == self._fingerprint:
            return False
        try:
            new_cfg = load_config(self.cfg.path)
        except Exception:  # noqa: BLE001
            log.exception("설정 다시 읽기 실패 → 기존 설정으로 계속")
            self._fingerprint = fp
            return False
        before = {t.name for t in self.cfg.tables}
        after = {t.name for t in new_cfg.tables}
        self.cfg, self._fingerprint = new_cfg, new_cfg.fingerprint()
        self._pre.clear()   # 바뀐 설정(조건·컬럼)과 다른 기준으로 조회한 선조회는 쓰지 않음
        log.info("설정 변경 반영: 테이블 %d개 (추가 %s, 삭제 %s)", len(after),
                 sorted(after - before) or "-", sorted(before - after) or "-")
        for e in new_cfg.load_errors:
            log.warning("테이블 설정 오류(건너뜀): %s", e)
        return True

    def serve(self, poll_seconds: int = 10) -> None:
        pid, host = os.getpid(), socket.gethostname()
        cur = self.store.scheduler_status()
        if cur and cur["alive"] and (cur["pid"], cur["host"]) != (pid, host):
            raise SchedulerAlreadyRunning(
                f"스케줄러가 이미 실행 중입니다 (pid {cur['pid']}, {cur['host']}, 마지막 확인 {cur['heartbeat_at']:%H:%M:%S})")
        self.store.scheduler_register(pid, host, datetime.now())
        self._fingerprint = self.cfg.fingerprint()
        log.info("스케줄러 시작: 테이블 %d개, poll=%ss, pid=%s", len(self.cfg.tables), poll_seconds, pid)
        for e in self.cfg.load_errors:
            log.warning("테이블 설정 오류(건너뜀): %s", e)

        stop = threading.Event()

        def beat() -> None:   # 검증이 오래 걸려도 살아 있음을 알리기 위해 별도 스레드
            while not stop.wait(5):
                try:
                    if self.store.scheduler_heartbeat(pid, host):
                        log.info("대시보드에서 스케줄러 종료 요청 → 현재 검증이 끝나면 종료")
                        stop.set()
                except Exception:  # noqa: BLE001
                    log.exception("하트비트 기록 실패")

        def on_term(*_):
            raise SystemExit(0)

        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, on_term)
        threading.Thread(target=beat, name="heartbeat", daemon=True).start()
        paused = None
        try:
            while not stop.is_set():
                try:
                    self.reload_if_changed()
                    sw = self.store.switches()
                    now_paused = not sw.get(ALL, (True, None))[0]
                    if now_paused != paused:
                        log.info("자동 검증 %s", "꺼짐 (대기)" if now_paused else "켜짐")
                        paused = now_paused
                    self.tick()
                    self.store.scheduler_heartbeat(pid, host, tick=True)
                except Exception:  # noqa: BLE001
                    log.exception("스케줄 루프 오류")
                stop.wait(poll_seconds)
        finally:
            stop.set()
            self.store.scheduler_unregister(pid, host)
            log.info("스케줄러 종료")
