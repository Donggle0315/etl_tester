"""CLI

  python -m etl_tester -c config/config.yaml check-conn
  python -m etl_tester -c config/config.yaml list
  python -m etl_tester -c config/config.yaml run  --table TB_ORDER            # 최근 완료 윈도우
  python -m etl_tester -c config/config.yaml run  --table TB_ORDER --start "2026-12-01 09:00" --end "2026-12-01 10:00"
  python -m etl_tester -c config/config.yaml run  --all --mode full
  python -m etl_tester -c config/config.yaml backfill --table TB_ORDER --start "2026-12-01 00:00" --end "2026-12-01 12:00"
  python -m etl_tester -c config/config.yaml schedule                          # 상시 실행
  python -m etl_tester -c config/config.yaml discover 'TB_%' -o config/tables/auto.yaml  # 설정 자동 생성
  python -m etl_tester -c config/config.yaml run --table TB_NEW --keys ID --condition if_date  # 설정에 없는 테이블
  python -m etl_tester -c config/config.yaml purge --days 30 --details-only     # 30일 지난 상세 내역 삭제
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, timedelta
from pathlib import Path

from .config import load_config
from .runner import Runner, slot_floor, slot_next, window_for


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


def _adhoc_args(sp) -> None:
    g = sp.add_argument_group("설정에 없는 테이블 임시 실행 (미지정 시 DB 카탈로그로 자동 판단)")
    g.add_argument("--keys", help="비교 키 컬럼, 쉼표 구분 (예: ORDER_ID,LINE_NO). 키 없이 비교하려면 --keys ''")
    g.add_argument("--condition", help="적재 판별 조건: 템플릿 이름(if_date 등) 또는 WHERE 절 SQL")
    g.add_argument("--filter", help="양쪽 공통 추가 조건 (WHERE 절 SQL)")
    g.add_argument("--interval", type=int, help="적재주기(분)")
    g.add_argument("--load-minutes", type=int, dest="load_minutes", help="적재 완료 시간(분). 예: 10분 주기에 7")


def _resolve_rules(cfg, runner, a) -> list:
    """설정에 있으면 설정값, 없으면 카탈로그 자동 판단 + CLI 옵션으로 임시 규칙 생성."""
    from .discover import suggest, to_yaml

    if getattr(a, "all", False):
        return [t for t in cfg.tables if t.enabled]
    rules = []
    for name in a.table:
        rule = cfg.find(name)
        overrides = {k: v for k, v in (("keys", a.keys), ("load_condition", a.condition), ("filter", a.filter),
                                        ("interval_minutes", a.interval),
                                        ("load_minutes", a.load_minutes)) if v is not None}
        if rule is not None:
            if overrides:
                print(f"[안내] {rule.name} 은(는) 설정에 있으므로 --keys/--condition/--filter/--interval/--load-minutes 는 무시합니다.")
            rules.append(rule)
            continue

        print(f"[안내] {name.upper()} 은(는) 설정 파일에 없어 DB 카탈로그로 임시 설정을 만듭니다.")
        sug = suggest(cfg, runner.legacy, runner.new, name)
        if not sug.ok:
            raise SystemExit(f"[오류] {'; '.join(sug.notes)}")
        entry = {**sug.entry, **overrides}
        if a.condition and "mode" not in overrides and not getattr(a, "mode", None):
            entry["mode"] = "incremental"
        if getattr(a, "mode", None):
            entry["mode"] = a.mode
        if entry.get("mode") == "incremental" and not entry.get("load_condition"):
            raise SystemExit(f"[오류] {name.upper()}: 적재 판별 컬럼을 찾지 못했습니다. "
                             f"--condition 으로 조건을 주거나 --mode full / --mode count 로 실행하세요.")
        try:
            rule = cfg.build_rule(entry)
        except ValueError as e:
            raise SystemExit(f"[오류] {e}")
        sug.entry = entry
        print("       사용한 설정 (config 의 tables 에 붙여넣으면 고정됩니다):")
        print("\n".join("       " + ln for ln in to_yaml(sug).splitlines()))
        rules.append(rule)
    return rules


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
    _adhoc_args(r)

    b = sub.add_parser("backfill", help="기간 내 모든 적재 윈도우를 순차 검증")
    b.add_argument("--table", action="append", required=True)
    b.add_argument("--start", type=_dt, required=True)
    b.add_argument("--end", type=_dt, required=True)
    _adhoc_args(b)

    d = sub.add_parser("discover", help="DB 카탈로그를 읽어 테이블 설정(YAML) 자동 생성")
    d.add_argument("tables", nargs="+", help="테이블명 또는 패턴 (예: TB_ORDER  'TB_%%'  'TB_*')")
    d.add_argument("-o", "--out", help="결과를 저장할 YAML 파일 (config 의 table_files 에 등록해서 사용)")

    s = sub.add_parser("schedule", help="적재주기마다 자동 검증 (상시 실행)")
    s.add_argument("--poll", type=int, default=10, help="스케줄 확인 주기(초)")

    pg = sub.add_parser("purge", help="검증 이력 삭제")
    pg.add_argument("--days", type=int, help="실행한 지 N일 지난 이력만 (미지정 시 기간 제한 없음)")
    pg.add_argument("--table", action="append", help="테이블명 (여러 번 지정 가능)")
    pg.add_argument("--status", action="append", choices=["PASS", "WARN", "FAIL", "ERROR"])
    pg.add_argument("--details-only", action="store_true",
                    help="요약(건수·상태)은 두고 차이 내역·차이 행·실행 쿼리만 삭제")
    pg.add_argument("-y", "--yes", action="store_true", help="확인 없이 삭제")

    a = p.parse_args(argv)
    cfg = load_config(a.config)
    _setup_logging(cfg.result_db.parent / "logs", a.verbose)

    if a.cmd == "list":
        for t in cfg.tables:
            load = f"(적재 {t.load_minutes}분)" if t.load_minutes else ""
            if t.times:
                load += f" 시각 {len(t.times)}개 {t.times[0]}~{t.times[-1]}"
            print(f"{'  ' if t.enabled else '# '}{t.name:<30} mode={t.mode:<11} 주기={t.interval_minutes}분{load} "
                  f"키={','.join(t.keys) or '(없음)'}  {t.description}")
        for e in cfg.load_errors:
            print(f"[설정 오류, 건너뜀] {e}")
        return 0

    if a.cmd == "purge":
        from .store import ResultStore

        store = ResultStore(cfg.result_db)
        flt = {"before": datetime.now() - timedelta(days=a.days) if a.days is not None else None,
               "tables": [t.strip().upper() for t in a.table or []], "statuses": a.status}
        n, with_detail = store.count_runs(**flt)
        what = "상세 내역(차이 내역·차이 행·쿼리)" if a.details_only else "실행 이력 전체"
        target = n if not a.details_only else with_detail
        if not target:
            print("삭제할 이력이 없습니다.")
            return 0
        if not a.yes:
            ans = input(f"{target:,}건의 {what}을(를) 삭제합니다. 계속할까요? [y/N] ")
            if ans.strip().lower() not in ("y", "yes"):
                print("취소했습니다.")
                return 1
        before = store.size_bytes()
        store.delete_runs(details_only=a.details_only, **flt)
        print(f"{target:,}건 삭제 완료 · 결과 DB {before / 1048576:.1f}MB → {store.size_bytes() / 1048576:.1f}MB")
        return 0

    for e in cfg.load_errors:
        print(f"[설정 오류, 건너뜀] {e}", file=sys.stderr)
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
            from .runner import SchedulerAlreadyRunning

            try:
                runner.serve(a.poll)
            except SchedulerAlreadyRunning as e:
                print(f"[오류] {e}", file=sys.stderr)
                return 1
            except KeyboardInterrupt:
                pass
            return 0

        if a.cmd == "discover":
            from .discover import list_tables, suggest, to_yaml

            names = list_tables(runner.legacy, a.tables)
            if not names:
                print("[오류] 패턴에 맞는 테이블이 기존(legacy) DB 에 없습니다.")
                return 1
            blocks, ok = [], 0
            for n in names:
                if cfg.find(n):
                    print(f"# {n}: 이미 설정에 있음 → 건너뜀", file=sys.stderr)
                    continue
                sug = suggest(cfg, runner.legacy, runner.new, n)
                ok += sug.ok
                blocks.append(to_yaml(sug))
            text = "# etl_tester discover 로 생성. 주석(#) 내용을 확인하고 keys / 주기 / 조건을 검토할 것\ntables:\n" \
                + "\n\n".join(blocks) + "\n"
            if a.out:
                Path(a.out).parent.mkdir(parents=True, exist_ok=True)
                Path(a.out).write_text(text, encoding="utf-8")
                print(f"{ok}개 테이블 설정을 {a.out} 에 저장했습니다. config 의 table_files 에 등록하세요.")
            else:
                print(text)
            return 0

        rules = _resolve_rules(cfg, runner, a)
        failed = 0
        for rule in rules:
            if a.cmd == "run":
                ws, we = window_for(rule, datetime.now())
                ws, we = a.start or ws, a.end or we
                windows = [(ws, we)]
                mode = a.mode
            else:  # backfill
                load = timedelta(minutes=rule.load_minutes or rule.interval_minutes)
                # a.start 를 포함하는 인터페이스부터 a.end 이전에 끝나는 구간까지
                ws, windows = slot_floor(rule, a.start), []
                if ws < a.start:
                    ws = slot_next(rule, ws)
                while ws + load <= a.end:
                    windows.append((ws, ws + load))
                    ws = slot_next(rule, ws)
                mode = None
            for ws, we in windows:
                run_id, status = runner.run(rule, ws, we, mode=mode, trigger="manual")
                print(f"{rule.name:<30} {ws:%m-%d %H:%M}~{we:%m-%d %H:%M}  {status:<5} run_id={run_id}")
                if a.cmd == "backfill" and rule.load_minutes and rule.load_minutes < rule.interval_minutes and windows.index((ws, we)) == 0:
                    print("       [주의] 지난 구간 재검증은 이후 적재로 덮어쓴 현재 값과 비교하므로 실시간 검증과 결과가 다를 수 있음")
                failed += status in ("FAIL", "ERROR")
        return 1 if failed else 0
    finally:
        runner.close()


if __name__ == "__main__":
    sys.exit(main())
