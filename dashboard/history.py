"""검증 이력 삭제 (실행 이력 · 상세 탭)."""
from __future__ import annotations

from datetime import datetime, time, timedelta

import streamlit as st

from etl_tester.config import AppConfig
from etl_tester.store import ResultStore

SCOPE_DETAIL = "상세 내역만 삭제 (요약 건수·상태는 유지)"
SCOPE_ALL = "실행 이력 전체 삭제"
AGES = {"30일 지난 것": 30, "7일 지난 것": 7, "90일 지난 것": 90, "날짜 지정": None, "기간 제한 없음": None}


def _mb(n: int) -> str:
    return f"{n / 1048576:,.1f}MB"


def _done(msg: str) -> None:
    st.cache_data.clear()
    st.session_state["hist_toast"] = msg
    st.rerun()


def show_toast() -> None:
    if msg := st.session_state.pop("hist_toast", None):
        st.toast(msg, icon="🗑️")


def delete_run_popover(cfg: AppConfig, run) -> None:
    """실행 1건 삭제 (상세 화면 상단)."""
    with st.popover("🗑️ 이 실행 삭제"):
        st.caption(f"run_id {run.run_id} · {run.table_name} · 삭제 후에는 되돌릴 수 없습니다.")
        s = ResultStore(cfg.result_db)
        has_detail = not isinstance(run.get("details_deleted_at"), str)
        if has_detail and st.button("상세 내역만 삭제", key=f"del_d_{run.run_id}", width="stretch",
                                    help="차이 내역·차이 행·실행 쿼리를 지우고 요약(건수·상태)은 남깁니다"):
            s.delete_runs(run_ids=[int(run.run_id)], details_only=True)
            _done(f"run_id {run.run_id} 상세 내역을 삭제했습니다.")
        if st.button("실행 전체 삭제", key=f"del_a_{run.run_id}", type="primary", width="stretch"):
            s.delete_runs(run_ids=[int(run.run_id)])
            _done(f"run_id {run.run_id} 을(를) 삭제했습니다.")


def render_delete_panel(cfg: AppConfig, all_tables: list[str]) -> None:
    with st.expander("🗑️ 이력 삭제"):
        s = ResultStore(cfg.result_db)
        st.caption(f"결과 DB `{cfg.result_db}` · 현재 크기 {_mb(s.size_bytes())}. "
                   "상세 내역(차이 내역·차이 행·실행 쿼리)이 용량 대부분을 차지합니다. "
                   "이력을 지워도 자동 검증이 지난 구간을 다시 검증하지는 않습니다.")
        scope = st.radio("삭제 범위", [SCOPE_DETAIL, SCOPE_ALL], horizontal=True, key="del_scope")
        c1, c2, c3, c4 = st.columns([1.2, 2, 1.5, 1.5])
        age = c1.selectbox("대상 기간 (실행 시각 기준)", list(AGES), key="del_age")
        before = None
        if age == "날짜 지정":
            d = c1.date_input("이 날짜 이전에 실행한 것", datetime.now().date() - timedelta(days=30), key="del_date")
            before = datetime.combine(d, time.min)
        elif AGES[age] is not None:
            before = datetime.now() - timedelta(days=AGES[age])
        tables = c2.multiselect("테이블", all_tables, placeholder="전체", key="del_tables")
        statuses = c3.multiselect("상태", ["PASS", "WARN", "FAIL", "ERROR"], placeholder="전체", key="del_status")
        triggers = c4.multiselect("실행구분", ["schedule", "manual"], placeholder="전체", key="del_trigger")

        flt = {"before": before, "tables": tables, "statuses": statuses, "triggers": triggers}
        n, with_detail = s.count_runs(**flt)
        target = with_detail if scope == SCOPE_DETAIL else n
        cond = []
        if before:
            cond.append(f"{before:%Y-%m-%d %H:%M} 이전 실행")
        cond += [", ".join(x) for x in (tables, statuses, triggers) if x]
        desc = " · ".join(cond) or "전체 기간 · 모든 테이블"
        if scope == SCOPE_DETAIL:
            st.markdown(f"삭제 대상: **{target:,}건**의 상세 내역 ({desc})")
        else:
            st.markdown(f"삭제 대상: **{target:,}건**의 실행 이력 ({desc})")

        # 삭제 후 확인 체크를 풀기 위해 key 를 바꾼다 (그려진 위젯 값은 직접 바꿀 수 없음)
        ok = st.checkbox("삭제한 이력은 되돌릴 수 없음을 확인했습니다", key=f"del_confirm_{st.session_state.get('del_n', 0)}")
        if st.button("삭제", type="primary", disabled=not (ok and target), key="del_go"):
            size0 = s.size_bytes()
            with st.spinner("삭제 중..."):
                s.delete_runs(details_only=scope == SCOPE_DETAIL, **flt)
            st.session_state["del_n"] = st.session_state.get("del_n", 0) + 1
            _done(f"{target:,}건 삭제 완료 · 결과 DB {_mb(size0)} → {_mb(s.size_bytes())}")
        st.caption("정기적으로 지우려면: `python -m etl_tester -c <설정> purge --days 30 --details-only -y` "
                   "를 작업 스케줄러(cron)에 등록하세요.")
