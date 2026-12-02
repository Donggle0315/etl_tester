"""자동 검증 탭: 스케줄러 실행 상태, 전체/테이블별 켜기·끄기, 다음 검증 예정 시각."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import pandas as pd
import streamlit as st

from etl_tester.config import AppConfig, TableRule
from etl_tester.runner import next_run_at
from etl_tester.store import ALL, ResultStore

ROOT = Path(__file__).resolve().parents[1]
STATUS_ICON = {"PASS": "✅", "WARN": "⚠️", "FAIL": "❌", "ERROR": "🛑"}


def store(cfg: AppConfig) -> ResultStore:
    return ResultStore(cfg.result_db)


def _background_python() -> str:
    """백그라운드용 파이썬 실행 파일. Windows 는 콘솔 창이 없는 pythonw.exe 를 쓴다."""
    exe = Path(sys.executable)
    if os.name == "nt":
        w = exe.with_name("pythonw.exe")
        if w.exists():
            return str(w)
    return str(exe)


def _tail(path: Path, n: int = 5) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").strip().splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-n:])


def start_scheduler(cfg_path: str, cfg: AppConfig) -> str | None:
    """스케줄러를 백그라운드 프로세스로 띄운다. 대시보드를 꺼도 계속 실행된다. 실패 시 오류 메시지."""
    log_dir = cfg.result_db.parent / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "scheduler_console.log"
    out = open(log_file, "ab")  # noqa: SIM115 (자식 프로세스가 사용)
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}   # Windows 콘솔 인코딩(cp949) 영향 차단
    kw: dict = {"cwd": str(ROOT), "stdin": subprocess.DEVNULL, "stdout": out, "stderr": out, "env": env}
    if os.name == "nt":
        # DETACHED_PROCESS 는 쓰지 않는다: venv 의 python.exe 는 실제 python 을 자식으로 띄우는 런처라서
        # 콘솔 없는 런처의 자식이 새 콘솔 창(빈 터미널)을 연다. CREATE_NO_WINDOW 는 보이지 않는 콘솔을 만들어
        # 자식까지 물려주고, 대시보드 콘솔과도 분리되어 대시보드를 꺼도 계속 실행된다.
        kw["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE
        kw["startupinfo"] = si
    else:
        kw["start_new_session"] = True
    s = store(cfg)
    prev = s.scheduler_status()
    prev_id = prev and (prev["pid"], prev["host"], prev["started_at"])
    try:
        proc = subprocess.Popen([_background_python(), "-m", "etl_tester", "-c", str(Path(cfg_path).resolve()),
                                 "schedule"], **kw)
    except OSError as e:
        return f"스케줄러를 실행하지 못했습니다: {e}"
    finally:
        out.close()
    for _ in range(60):                       # 최대 약 15초 동안 시작 확인
        time.sleep(0.25)
        if proc.poll() is not None:
            tail = _tail(log_file)
            return (f"스케줄러가 바로 종료되었습니다 (코드 {proc.returncode}). 로그: {log_file}"
                    + (f"\n\n```\n{tail}\n```" if tail else ""))
        st_ = s.scheduler_status()
        # pid 로 비교하지 않는다: Windows venv 런처는 Popen 의 pid 와 실제 스케줄러 pid 가 다르다.
        # 시작 전에 등록돼 있던 것과 다른 스케줄러가 살아 있으면 이번에 띄운 것이다.
        if st_ and st_["alive"] and (st_["pid"], st_["host"], st_["started_at"]) != prev_id:
            return None
    return f"스케줄러 시작을 확인하지 못했습니다. 로그: {log_file}"


def status_line(cfg: AppConfig) -> str:
    """사이드바용 한 줄 상태."""
    s = store(cfg)
    on = s.switches().get(ALL, (True, None))[0]
    sch = s.scheduler_status()
    if not on:
        return "⏸️ 자동 검증 꺼짐"
    if sch and sch["alive"]:
        return "🟢 자동 검증 실행 중"
    return "🔴 자동 검증 켜짐 · 스케줄러 미실행"


def _schedule_text(r: TableRule) -> str:
    if r.times:
        rng = f"{r.times[0]}~{r.times[-1]}" if len(r.times) > 1 else r.times[0]
        return f"시각 {len(r.times)}개 ({rng})"
    return f"{r.interval_minutes}분 주기 (기준 {r.anchor})"


def _ago(dt: datetime | None) -> str:
    if not dt:
        return "-"
    sec = int((datetime.now() - dt).total_seconds())
    return f"{sec}초 전" if sec < 120 else f"{sec // 60}분 전" if sec < 7200 else f"{dt:%m-%d %H:%M}"


# --------------------------------------------------------------------------- #
def render(cfg: AppConfig, cfg_path: str) -> None:
    s = store(cfg)
    sw = s.switches()
    all_on = sw.get(ALL, (True, None))[0]
    sch = s.scheduler_status()
    alive = bool(sch and sch["alive"])

    st.markdown("등록한 인터페이스 시각마다 검증 구간이 끝나면 자동으로 검증합니다. "
                "켜고 끄면 스케줄러가 10초 안에 반영합니다.")

    # ------------------------------------------------------------------ 전체
    c1, c2 = st.columns([1, 2])
    with c1:
        new_on = st.toggle("**자동 검증 전체**", value=all_on,
                           help="끄면 모든 테이블의 자동 검증을 멈춥니다. 다시 켜면 켠 이후 구간부터 검증합니다 "
                                "(꺼져 있던 동안의 구간은 따라잡지 않습니다).")
        if new_on != all_on:
            s.set_switch(ALL, new_on)
            if new_on and not alive:
                with st.spinner("스케줄러 시작 중..."):
                    err = start_scheduler(cfg_path, cfg)
                if err:
                    st.session_state["auto_err"] = err
            st.rerun()
    with c2:
        if alive:
            st.success(f"🟢 스케줄러 실행 중 · pid {sch['pid']} ({sch['host']}) · 시작 {sch['started_at']:%m-%d %H:%M} · "
                       f"마지막 확인 {_ago(sch['heartbeat_at'])}"
                       + ("" if all_on else " · ⏸️ 자동 검증 꺼짐 (대기 중)"))
        elif sch:
            st.error(f"🔴 스케줄러 응답 없음 · pid {sch['pid']} ({sch['host']}) · 마지막 확인 {_ago(sch['heartbeat_at'])}")
        else:
            st.warning("스케줄러가 실행 중이 아닙니다." + (" 아래 버튼으로 시작하세요." if all_on else ""))

    if err := st.session_state.pop("auto_err", None):
        st.error(err)

    b1, b2, _ = st.columns([1, 1, 3])
    if not alive and b1.button("▶️ 스케줄러 시작", type="primary", width="stretch"):
        with st.spinner("스케줄러 시작 중..."):
            err = start_scheduler(cfg_path, cfg)
        if err:
            st.session_state["auto_err"] = err
        st.rerun()
    if alive and b2.button("⏹️ 스케줄러 종료", width="stretch",
                           help="스케줄러 프로세스를 끝냅니다. 진행 중인 검증이 있으면 끝난 뒤 종료됩니다. "
                                "잠시 멈추기만 하려면 위 '자동 검증 전체'를 끄세요."):
        s.scheduler_request_stop()
        with st.spinner("스케줄러 종료 중..."):
            for _ in range(60):               # 하트비트(5초)마다 요청을 확인하므로 보통 5초 안에 종료
                time.sleep(0.25)
                cur = s.scheduler_status()
                if not (cur and cur["alive"]):
                    break
        if cur and cur["alive"]:
            st.toast("종료 요청을 보냈습니다. 진행 중인 검증이 끝나면 종료됩니다.", icon="⏹️")
        else:
            st.toast("스케줄러를 종료했습니다.", icon="⏹️")
        st.rerun()

    # ------------------------------------------------------------------ 테이블별
    st.subheader("테이블별 자동 검증")
    if not cfg.tables:
        st.info("등록된 테이블이 없습니다. '테이블 등록' 탭에서 먼저 등록하세요.")
        return

    now = datetime.now()
    last = s.last_schedule_runs()
    rows = []
    for r in cfg.tables:
        on = sw.get(r.name, (True, None))[0]
        try:
            due, ws, we = next_run_at(r, now)
            nxt = f"{due:%m-%d %H:%M}  (구간 {ws:%H:%M}~{we:%H:%M})"
        except Exception as e:  # noqa: BLE001
            nxt = f"계산 실패: {e}"
        lr = last.get(r.name)
        if not r.enabled:
            state = "설정 파일에서 제외 (enabled: false)"
        elif not all_on:
            state = "⏸️ 전체 꺼짐"
        elif not on:
            state = "⏸️ 꺼짐"
        elif not alive:
            state = "🔴 스케줄러 미실행"
        else:
            state = "🟢 대기 중"
        rows.append({
            "자동 검증": bool(on and r.enabled),
            "테이블": r.name,
            "상태": state,
            "모드": r.mode,
            "일정": _schedule_text(r),
            "적재 완료(분)": (f"{r.load_minutes} ({'신규' if r.early_capture[0] == 'new' else '기존'} "
                            f"{r.early_capture[1]}분에 선조회)" if r.early_capture
                            else str(r.load_minutes or r.interval_minutes)),
            "다음 검증": nxt if (on and r.enabled and all_on) else "-",
            "마지막 자동 검증": f"{STATUS_ICON.get(lr[1], '')} {lr[1]} · {lr[0]:%m-%d %H:%M}" if lr else "-",
            "설명": r.description,
        })
    df = pd.DataFrame(rows)

    a1, a2, _ = st.columns([1, 1, 4])
    if a1.button("모두 켜기", width="stretch"):
        for r in cfg.tables:
            s.set_switch(r.name, True)
        st.rerun()
    if a2.button("모두 끄기", width="stretch"):
        for r in cfg.tables:
            s.set_switch(r.name, False)
        st.rerun()

    # 스위치 값이 바뀌면 편집기를 새로 만들기 위해 key 에 상태를 반영
    ver = abs(hash(tuple(df["자동 검증"]))) % 10**8
    edited = st.data_editor(
        df, key=f"auto_tbl_{ver}", hide_index=True, width="stretch",
        disabled=[c for c in df.columns if c != "자동 검증"],
        column_config={"자동 검증": st.column_config.CheckboxColumn(help="체크를 풀면 이 테이블의 자동 검증을 멈춥니다")},
    )
    changed = edited[edited["자동 검증"] != df["자동 검증"]]
    if not changed.empty:
        blocked = []
        for _, row in changed.iterrows():
            rule = cfg.table(row["테이블"])
            if not rule.enabled:
                blocked.append(rule.name)
                continue
            s.set_switch(rule.name, bool(row["자동 검증"]))
        if blocked:
            st.session_state["auto_err"] = (f"{', '.join(blocked)} 은(는) 설정 파일에 enabled: false 로 되어 있어 "
                                            "화면에서 켤 수 없습니다. 설정 파일에서 해당 줄을 지우세요.")
        st.rerun()

    st.caption("다시 켜면 켠 시각 이후에 검증 시각이 오는 구간부터 검증합니다. 꺼져 있던 동안의 구간이 필요하면 "
               "'수동 실행' 탭이나 `backfill` 로 검증하세요 (이후 적재로 덮어쓴 값과 비교하므로 결과가 다를 수 있음).")
