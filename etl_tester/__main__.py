"""CLI

  python -m etl_tester -c config/config.yaml check-conn
  python -m etl_tester -c config/config.yaml list
  python -m etl_tester -c config/config.yaml run  --table TB_ORDER            # 최근 완료 윈도우
  python -m etl_tester -c config/config.yaml run  --table TB_ORDER --start "2026-12-01 09:00" --end "2026-12-01 10:00"
  python -m etl_tester -c config/config.yaml run  --all --mode full
  python -m etl_tester -c config/config.yaml backfill --table TB_ORDER --start "2026-12-01 00:00" --end "2026-12-01 12:00"
  python -m etl_tester -c config/config.yaml schedule                          # 상시 실행
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, timedelta
from pathlib import Path

from .config import load_config
from .runner import Runner, window_for


def _dt(s: str) -> datetime:
    for f in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, f)
        except ValueError:
            pass
    raise argparse.ArgumentTypeError(f"날짜 형식 오류: {s} (예: 2026-12-01 09:00)")


def _setup_logging(log_dir: Path, verbose: bool) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(sys.stdout),
                  logging.FileHandler(log_dir / "etl_tester.log", encoding="utf-8")],
    )


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="etl_tester", description="기존/신규 ETL 적재 결과 비교 검증")
    p.add_argument("-c", "--config", default="config/config.yaml")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("check-conn", help="두 DB 접속 확인")
    sub.add_parser("list", help="설정된 테이블 목록")

    r = sub.add_parser("run", help="검증 1회 실행")
    g = r.add_mutually_exclusive_group(required=True)
    g.add_argument("--table", action="append", help="테이블명 (여러 번 지정 가능)")
    g.add_argument("--all", action="store_true")
    r.add_argument("--start", type=_dt)
    r.add_argument("--end", type=_dt)
    r.add_argument("--mode", choices=["incremental", "full", "count"], help="설정 모드 대신 사용")

    b = sub.add_parser("backfill", help="기간 내 모든 적재 윈도우를 순차 검증")
    b.add_argument("--table", action="append", required=True)
    b.add_argument("--start", type=_dt, required=True)
    b.add_argument("--end", type=_dt, required=True)

    s = sub.add_parser("schedule", help="적재주기마다 자동 검증 (상시 실행)")
    s.add_argument("--poll", type=int, default=30, help="스케줄 확인 주기(초)")

    a = p.parse_args(argv)
    cfg = load_config(a.config)
    _setup_logging(cfg.result_db.parent / "logs", a.verbose)

    if a.cmd == "list":
        for t in cfg.tables:
            print(f"{'  ' if t.enabled else '# '}{t.name:<30} mode={t.mode:<11} 주기={t.interval_minutes}분 "
                  f"키={','.join(t.keys) or '(없음)'}  {t.description}")
        return 0

    runner = Runner(cfg)
    try:
        if a.cmd == "check-conn":
            ok = True
            for src in (runner.legacy, runner.new):
                try:
                    print(f"[OK]   {src.label}: {src.ping()}")
                except Exception as e:  # noqa: BLE001
                    ok = False
                    print(f"[FAIL] {src.label}: {e}")
            return 0 if ok else 1

        if a.cmd == "schedule":
            runner.serve(a.poll)
            return 0

        rules = cfg.tables if getattr(a, "all", False) else [cfg.table(t) for t in a.table]
        failed = 0
        for rule in rules:
            if a.cmd == "run":
                ws, we = window_for(rule, datetime.now())
                ws, we = a.start or ws, a.end or we
                windows = [(ws, we)]
                mode = a.mode
            else:  # backfill
                step = timedelta(minutes=rule.interval_minutes)
                windows, ws = [], window_for(rule, a.start + step + timedelta(minutes=rule.lag_minutes))[0]
                while ws + step <= a.end:
                    windows.append((ws, ws + step))
                    ws += step
                mode = None
            for ws, we in windows:
                run_id, status = runner.run(rule, ws, we, mode=mode, trigger="manual")
                print(f"{rule.name:<30} {ws:%m-%d %H:%M}~{we:%m-%d %H:%M}  {status:<5} run_id={run_id}")
                failed += status in ("FAIL", "ERROR")
        return 1 if failed else 0
    finally:
        runner.close()


if __name__ == "__main__":
    sys.exit(main())
