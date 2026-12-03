"""ETL 검증 대시보드 (Streamlit)

  streamlit run dashboard/app.py -- --config config/config.yaml
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, time, timedelta
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "dashboard"))

import auto as auto_tab  # noqa: E402
import history  # noqa: E402
from grid_filter import filter_df, signature  # noqa: E402
from etl_tester.config import load_config  # noqa: E402

# 상태 색상: 예약된 status 팔레트 (항상 아이콘 + 라벨과 함께 사용)
STATUS = {
    "PASS": ("#0aac23", "✅"),
    "WARN": ("#fbb315", "⚠️"),
    "FAIL": ("#dc3c3d", "❌"),
    "ERROR": ("#f18a59", "🛑"),
}
STATUS_ORDER = ["PASS", "WARN", "FAIL", "ERROR"]
SEVERITY = {"PASS": 0, "WARN": 1, "ERROR": 2, "FAIL": 3}

# 차이 유형: 범주형 팔레트, 고정 순서
DIFF_TYPES = [
    ("missing_in_new", "누락(신규 없음)", "#257de0"),
    ("extra_in_new", "신규에만 존재", "#f47230"),
    ("value_diff", "값 불일치(행)", "#00b894"),
    ("dup_key", "키 중복", "#f2a600"),
    ("count_diff", "건수 불일치", "#ee7fac"),
    ("schema_diff", "컬럼 차이", "#008a17"),
    ("load_only_legacy", "신규 미적재(경고)", "#6a4ce2"),
    ("load_only_new", "기존 미적재(경고)", "#ec4647"),
]
DIFF_LABEL = {
    "MISSING_IN_NEW": "누락(신규 없음)", "EXTRA_IN_NEW": "신규에만 존재", "VALUE_DIFF": "값 불일치",
    "DUP_KEY": "키 중복", "COUNT_DIFF": "건수 불일치", "SCHEMA_DIFF": "컬럼 차이",
    "LOAD_ONLY_LEGACY": "신규 미적재(경고)", "LOAD_ONLY_NEW": "기존 미적재(경고)",
}

st.set_page_config(page_title="ETL 검증 대시보드", page_icon="🧪", layout="wide",
                   initial_sidebar_state="collapsed")
# 본문을 화면 가득 쓰고, 메뉴(탭)를 맨 위로
st.html("""<style>
[data-testid="stMainBlockContainer"] {
  max-width: 100% !important; padding: 2.75rem 1.5rem 2rem 1.5rem !important;
}
[data-testid="stHeader"] { background: transparent !important; height: 2.5rem !important; }
[data-testid="stSidebarCollapsedControl"], [data-testid="stSidebar"] { display: none !important; }
</style>""")


# --------------------------------------------------------------------------- #
def _cli_config() -> str:
    p = argparse.ArgumentParser()
    import os

    p.add_argument("--config", default=os.environ.get("ETL_TESTER_CONFIG", str(ROOT / "config" / "config.yaml")))
    a, _ = p.parse_known_args(sys.argv[1:])
    return a.config


@st.cache_resource
def get_config(path: str):
    return load_config(path)


@st.cache_data(ttl=20)
def load_runs(db: str, since: str | None) -> pd.DataFrame:
    with sqlite3.connect(db) as c:
        # 실행 쿼리 기록(queries)은 크므로 목록에서는 읽지 않고 상세에서 실행 1건만 읽는다
        cols = [r[1] for r in c.execute("PRAGMA table_info(runs)") if r[1] != "queries"]
        q = (f"SELECT {', '.join(cols)} FROM runs" + (" WHERE started_at >= ?" if since else "")
             + " ORDER BY run_id DESC")
        df = pd.read_sql_query(q, c, params=[since] if since else None)
    for col in ("win_start", "win_end", "started_at", "finished_at"):
        df[col] = pd.to_datetime(df[col])
    return df


@st.cache_data(ttl=20)
def load_queries(db: str, run_id: int) -> str | None:
    with sqlite3.connect(db) as c:
        r = c.execute("SELECT queries FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    return r[0] if r else None


@st.cache_data(ttl=20)
def load_diffs(db: str, run_id: int) -> pd.DataFrame:
    with sqlite3.connect(db) as c:
        return pd.read_sql_query("SELECT * FROM diffs WHERE run_id = ?", c, params=[run_id])


@st.cache_data(ttl=20)
def load_diff_rows(db: str, run_id: int) -> pd.DataFrame:
    with sqlite3.connect(db) as c:
        try:
            return pd.read_sql_query("SELECT key_json, legacy_row, new_row FROM diff_rows WHERE run_id = ?",
                                     c, params=[run_id])
        except Exception:  # noqa: BLE001  이전 버전 결과 DB (테이블 없음)
            return pd.DataFrame(columns=["key_json", "legacy_row", "new_row"])


def render_full_rows(run, d: pd.DataFrame, show_ws: bool, detail: pd.DataFrame) -> None:
    """차이가 난 키의 양쪽 전체 행. 불일치 컬럼은 강조."""
    rows = load_diff_rows(DB, int(run.run_id))
    st.markdown("#### 🧾 차이 난 행 전체 (기존 ↔ 신규)")
    if rows.empty:
        st.caption("저장된 전체 행이 없습니다. (키가 없는 테이블·건수 비교이거나, 전체 행 저장 기능 추가 전 실행)")
        return
    # 키별 유형, 불일치 컬럼
    kinds = d.groupby("key_json").diff_type.first().map(DIFF_LABEL).to_dict()
    bad = set(zip(d[d.diff_type == "VALUE_DIFF"].key_json, d[d.diff_type == "VALUE_DIFF"].column_name))
    recs, cols = [], []
    for kj, lr, nr in rows.itertuples(index=False):
        lr, nr = jload(lr), jload(nr)          # 한쪽 행 없음 = None
        for c in list(lr or {}) + list(nr or {}):
            if c not in cols:
                cols.append(c)
        key = ", ".join(f"{k}={v}" for k, v in (jload(kj) or {}).items())
        recs.append((kj, key, kinds.get(kj, ""), lr, nr))

    from excel_export import build_workbook

    info = {"테이블": run.table_name, "run_id": int(run.run_id), "상태": run.status, "모드": run["mode"],
            "실행구분": run.trigger,
            "검증 구간": f"{run.win_start:%Y-%m-%d %H:%M:%S} ~ {run.win_end:%Y-%m-%d %H:%M:%S} (시작 포함, 끝 미포함)",
            "실행 시각": f"{run.started_at:%Y-%m-%d %H:%M:%S}",
            "기존 건수": int(run.legacy_rows), "신규 건수": int(run.new_rows), "차이 난 키": len(recs),
            "메시지": run.message or ""}
    st.download_button(
        "📗 엑셀로 받기 (기존·신규 전체 행, 다른 칸 강조)",
        build_workbook(info, recs, cols, bad, detail),
        file_name=f"diff_{run.table_name}_{run.run_id}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        key=f"frxlsx_{run.run_id}", type="primary",
        help="시트: 차이 행(키마다 기존/신규 2줄, 값이 다른 칸 빨간색) · 차이 내역 · 실행 정보")

    keys = [r[1] for r in recs]
    pick = st.selectbox(f"행 선택 ({len(recs):,}건) — 컬럼을 세로로 놓고 비교", keys, key=f"fr_{run.run_id}")
    kj, key, kind, lr, nr = recs[keys.index(pick)]
    v = pd.DataFrame({
        "컬럼": cols,
        "기존 값": [(lr or {}).get(c) if lr is not None else "(행 없음)" for c in cols],
        "신규 값": [(nr or {}).get(c) if nr is not None else "(행 없음)" for c in cols],
    })
    rule = cfg.find(run.table_name)
    pres = set(rule.presence_columns) if rule else set()

    def judge(i: int, c: str) -> str:
        if (kj, c) in bad:
            return "❗ 불일치"
        if lr is None or nr is None:
            return ""
        if c in pres:
            return "존재만 비교 (양쪽 값 있음)" if v.loc[i, "기존 값"] != v.loc[i, "신규 값"] else "존재만 비교"
        return "" if v.loc[i, "기존 값"] == v.loc[i, "신규 값"] else "비교 제외·정규화로 같음"
    v["비교"] = [judge(i, c) for i, c in enumerate(cols)]
    if show_ws:
        v = v.assign(**{c: v[c].map(visible_ws) for c in ("기존 값", "신규 값")})
    st.caption(f"유형: {kind} · ❗ 표시 컬럼이 값이 다른 컬럼입니다. "
               "'비교 제외·정규화로 같음'은 적재 시각 컬럼처럼 비교에서 빼거나 정규화 후 같아진 컬럼입니다.")
    st.dataframe(v.style.apply(lambda r: ["background-color: #dc3c3d33; font-weight: 600"
                                          if r["비교"].startswith("❗") else ""] * len(r), axis=1),
                 hide_index=True, width="stretch", height=min(35 * (len(v) + 1) + 3, 420))

    with st.expander(f"전체 펼쳐 보기 · 키마다 기존/신규 2줄 ({len(recs):,}건)"):
        wide = []
        for kj, key, kind, lr, nr in recs:
            for side, r in (("기존", lr), ("신규", nr)):
                wide.append({"키": key, "유형": kind, "구분": side,
                             **({c: (r or {}).get(c) for c in cols} if r is not None else {cols[0]: "(행 없음)"})})
        wdf = pd.DataFrame(wide, columns=["키", "유형", "구분"] + cols)
        bad_by_key = {}
        for k2, c2 in bad:
            bad_by_key.setdefault(k2, set()).add(c2)
        key_of = {r[1]: r[0] for r in recs}

        def hl(row):
            b = bad_by_key.get(key_of.get(row["키"]), set())
            return ["background-color: #dc3c3d33; font-weight: 600" if c in b else "" for c in row.index]
        wdf = filter_df(wdf, f"fw_{run.run_id}", inline=True)
        shown = wdf.assign(**{c: wdf[c].map(visible_ws) for c in cols}) if show_ws else wdf
        st.dataframe(shown.style.apply(hl, axis=1), hide_index=True, width="stretch", height=420)
        st.download_button("⬇️ 전체 행 CSV", wdf.to_csv(index=False).encode("utf-8-sig"),
                           file_name=f"rows_{run.table_name}_{run.run_id}.csv", mime="text/csv",
                           key=f"frcsv_{run.run_id}")


def jload(x, default=None):
    """결과 DB 의 JSON 컬럼 읽기. 빈 값은 pandas 에서 None 또는 NaN(float) 으로 오므로 둘 다 default."""
    return json.loads(x) if isinstance(x, str) and x else default


def visible_ws(v):
    """공백 차이가 눈에 보이도록 공백/탭/개행을 기호로 치환."""
    if not isinstance(v, str):
        return "(NULL)" if v is None or (isinstance(v, float) and pd.isna(v)) else v
    if v == "":
        return "(빈문자열)"
    return v.replace(" ", "␣").replace("\t", "⇥").replace("\r", "␍").replace("\n", "↵")


def badge(s: str) -> str:
    return f"{STATUS[s][1]} {s}" if s in STATUS else s


def style_status(df: pd.DataFrame, col: str = "상태"):
    def color(v):
        for k, (hexc, _) in STATUS.items():
            if isinstance(v, str) and v.endswith(k):
                return f"background-color: {hexc}33; font-weight: 600"
        return ""
    return df.style.map(color, subset=[col])


def plot_layout(fig: go.Figure, height: int = 320) -> go.Figure:
    fig.update_layout(
        height=height, margin=dict(l=8, r=8, t=8, b=8),
        legend=dict(orientation="h", yanchor="bottom", y=1.02, x=0),
        plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)",
        hoverlabel=dict(namelength=-1),
    )
    fig.update_xaxes(showgrid=False)
    fig.update_yaxes(gridcolor="rgba(128,128,128,0.15)", zeroline=False)
    return fig


def render_queries(run) -> None:
    """실행 상세: 양쪽 DB 로 실행한 조회 쿼리 (바인드 변수는 실제 값으로 치환되어 저장됨)."""
    raw = load_queries(DB, int(run.run_id))
    q = jload(raw)
    if not q:
        st.caption("📜 이 실행은 쿼리 기록 기능 추가 전에 실행되어 조회 쿼리가 없습니다.")
        return
    lq, nq = q.get("legacy") or [], q.get("new") or []
    with st.expander(f"📜 실행 쿼리 · 기존 DB {len(lq)}건 / 신규 DB {len(nq)}건", expanded=False):
        st.caption("바인드 변수는 실제 값으로 바꿔 표시합니다. 그대로 복사해 SQL 도구에서 실행할 수 있습니다.")
        cols = st.columns(2)
        for col, label, items in ((cols[0], "기존 DB (legacy)", lq), (cols[1], "신규 DB (new)", nq)):
            col.markdown(f"**{label}**")
            if not items:
                col.caption("실행한 쿼리 없음")
            for i, it in enumerate(items, 1):
                rows = "-" if it.get("rows") is None else f"{it['rows']:,}건"
                col.markdown(f"{i}. {it.get('step', '')} · {rows} · {it.get('sec', 0)}초")
                if it.get("error"):
                    col.error(it["error"])
                if it.get("sql"):
                    col.code(it["sql"], language="sql")


# --------------------------------------------------------------------------- #
# 다른 탭에 있다 돌아와도 조회 조건이 유지되도록 (위젯이 안 그려진 실행에서는 값이 지워지므로)
for _k in ("f_period", "f_tables", "f_status", "f_config"):
    if _k in st.session_state:
        st.session_state[_k] = st.session_state[_k]

cfg_path = st.session_state.get("f_config") or _cli_config()
try:
    cfg = get_config(cfg_path)
except Exception as e:  # noqa: BLE001
    st.error(f"설정 파일을 읽을 수 없습니다: {e}")
    cfg_path = st.text_input("설정 파일", cfg_path, key="f_config")
    st.stop()
DB = str(cfg.result_db)
all_tables = [t.name for t in cfg.tables]

if st.session_state.pop("reg_saved_msg", None) is not None:
    st.toast(st.session_state.pop("reg_saved_text", "저장 완료"), icon="✅")


def _on_tab_change() -> None:
    """탭 이동 시 새로고침: 결과/컬럼 캐시와 설정을 비우고 다시 읽는다 (콜백 후 자동 rerun)."""
    st.cache_data.clear()
    get_config.clear()


TABS = ["📋 테이블 현황", "⏱️ 자동 검증", "📈 추이", "🔍 실행 이력 · 상세", "▶️ 수동 실행", "🗂️ 테이블 등록",
        "📖 검증 내용"]
tabs = st.tabs(TABS, key="main_tab", on_change=_on_tab_change)
tab_overview, tab_auto, tab_trend, tab_runs, tab_manual, tab_reg, tab_rules = tabs
for _e in cfg.load_errors:
    st.error(f"설정 오류로 제외: {_e}")

# 조회 조건: 결과를 보는 탭(현황·추이·이력)에서 메뉴 바로 아래에 표시
PERIODS = {"최근 6시간": 6, "최근 24시간": 24, "최근 7일": 168, "최근 30일": 720, "전체": None}
open_tab = next((t for t in tabs if t.open), tab_overview)
if open_tab in (tab_overview, tab_trend, tab_runs):
    with open_tab:
        f1, f2, f3, f4, f5 = st.columns([1.2, 3, 2, 0.9, 0.9], vertical_alignment="bottom")
        f1.selectbox("실행 기간", list(PERIODS), index=1, key="f_period",
                     help="검증을 실행한 시각 기준입니다. 검증 구간(적재 시각)과는 다를 수 있습니다.")
        f2.multiselect("테이블", all_tables, placeholder="전체", key="f_tables")
        f3.multiselect("상태", STATUS_ORDER, placeholder="전체", key="f_status")
        if f4.button("🔄 새로고침", width="stretch"):
            st.cache_data.clear()
            st.rerun()
        with f5.popover("⚙️ 설정", width="stretch"):
            st.text_input("설정 파일", cfg_path, key="f_config")
            st.caption(f"결과 DB: `{DB}`")
        st.caption(f"{auto_tab.status_line(cfg)} · 조회 시각 {datetime.now():%Y-%m-%d %H:%M:%S}")

hours = PERIODS.get(st.session_state.get("f_period", "최근 24시간"))
since = (datetime.now() - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S") if hours else None
sel_tables = st.session_state.get("f_tables") or []
sel_status = st.session_state.get("f_status") or []

if not Path(DB).exists():
    runs = pd.DataFrame()
else:
    runs = load_runs(DB, since)
if not runs.empty:
    if sel_tables:
        runs = runs[runs.table_name.isin(sel_tables)]
    if sel_status:
        runs = runs[runs.status.isin(sel_status)]
NO_RESULT = ("아직 검증 결과가 없습니다. `python -m etl_tester run ...` 또는 `schedule` 을 먼저 실행하세요."
             if not Path(DB).exists() else "조회 조건에 해당하는 실행 결과가 없습니다.")

# --------------------------------------------------------------------------- #
# 테이블 현황
# --------------------------------------------------------------------------- #
with tab_overview:
    if runs.empty:
        st.info(NO_RESULT)
    else:
        latest = runs.sort_values("run_id").groupby(["table_name", "mode"]).tail(1)
        n_tables = latest.table_name.nunique()
        latest_fail = latest[latest.status.isin(["FAIL", "ERROR"])].table_name.nunique()
        pass_rate = (runs.status == "PASS").mean() * 100

        k = st.columns(6)
        k[0].metric("검증 테이블", f"{n_tables} / {len(all_tables)}")
        k[1].metric("최신 기준 실패 테이블", latest_fail)
        k[2].metric("실행 수", f"{len(runs):,}")
        k[3].metric("PASS 비율", f"{pass_rate:.1f}%")
        k[4].metric("누락 건 합계", f"{int(runs.missing_in_new.sum()):,}")
        k[5].metric("값 불일치 행 합계", f"{int(runs.value_diff.sum()):,}")

        st.subheader("테이블별 최신 결과")
        show = latest.sort_values(["status", "table_name"], key=lambda s: s.map(SEVERITY) if s.name == "status" else s,
                                  ascending=[False, True])
        view = pd.DataFrame({
            "상태": show.status.map(badge),
            "테이블": show.table_name,
            "모드": show["mode"],
            "검증 구간": show.win_start.dt.strftime("%m-%d %H:%M") + " ~ " + show.win_end.dt.strftime("%m-%d %H:%M"),
            "기존 건수": show.legacy_rows, "신규 건수": show.new_rows,
            "일치": show.matched, "누락": show.missing_in_new, "신규만": show.extra_in_new,
            "값불일치": show.value_diff, "키중복": show.dup_key, "건수차": show.count_diff,
            "경고": show.load_only_legacy + show.load_only_new,
            "실행시각": show.started_at.dt.strftime("%m-%d %H:%M:%S"),
            "메시지": show.message,
            "run_id": show.run_id,
        })
        st.dataframe(style_status(view), hide_index=True, width="stretch",
                     column_config={"메시지": st.column_config.TextColumn(
                         width="large", help="전문은 '실행 이력 · 상세' 탭에서 행을 선택하면 볼 수 있습니다")})

        st.subheader("테이블 × 시간 상태 맵")
        st.caption("각 칸은 해당 시간대 실행 중 가장 나쁜 상태입니다. 칸에 마우스를 올리면 상세를 볼 수 있습니다.")
        span_h = (runs.win_end.max() - runs.win_end.min()).total_seconds() / 3600
        freq = "10min" if span_h <= 8 else "h" if span_h <= 72 else "D"
        hm = runs.assign(bucket=runs.win_end.dt.floor(freq), sev=runs.status.map(SEVERITY))
        agg = hm.groupby(["table_name", "bucket"]).agg(sev=("sev", "max"), n=("run_id", "count")).reset_index()
        piv = agg.pivot(index="table_name", columns="bucket", values="sev")
        cnt = agg.pivot(index="table_name", columns="bucket", values="n")
        inv = {v: k for k, v in SEVERITY.items()}
        text = piv.map(lambda v: "" if pd.isna(v) else badge(inv[int(v)]))
        # 이산 색상 스케일 (PASS, WARN, ERROR, FAIL)
        cols = [STATUS["PASS"][0], STATUS["WARN"][0], STATUS["ERROR"][0], STATUS["FAIL"][0]]
        scale = []
        for i, c in enumerate(cols):
            scale += [[i / 4, c], [(i + 1) / 4, c]]
        fig = go.Figure(go.Heatmap(
            z=piv.values, x=piv.columns, y=piv.index, zmin=-0.5, zmax=3.5, colorscale=scale,
            showscale=False, xgap=2, ygap=2, customdata=text.values,
            text=cnt.fillna(0).astype(int).values,
            hovertemplate="<b>%{y}</b><br>%{x}<br>%{customdata} · 실행 %{text}회<extra></extra>",
        ))
        st.plotly_chart(plot_layout(fig, height=max(180, 36 * len(piv) + 60)), width="stretch")
        st.caption(" · ".join(f"{STATUS[s][1]} {s}" for s in STATUS_ORDER))

# --------------------------------------------------------------------------- #
# 자동 검증 (켜기/끄기)
# --------------------------------------------------------------------------- #
with tab_auto:
    auto_tab.render(cfg, cfg_path)

# --------------------------------------------------------------------------- #
# 추이
# --------------------------------------------------------------------------- #
with tab_trend:
    if runs.empty:
        st.info(NO_RESULT)
    else:
        span_h = (runs.started_at.max() - runs.started_at.min()).total_seconds() / 3600
        freq = st.radio("집계 단위", ["10분", "1시간", "1일"], index=1 if span_h <= 72 else 2, horizontal=True)
        f = {"10분": "10min", "1시간": "h", "1일": "D"}[freq]
        tr = runs.assign(bucket=runs.win_end.dt.floor(f))

        st.subheader("상태별 실행 수")
        g = tr.groupby(["bucket", "status"]).size().unstack(fill_value=0)
        fig = go.Figure()
        for s in STATUS_ORDER:
            if s in g:
                fig.add_bar(x=g.index, y=g[s], name=f"{STATUS[s][1]} {s}", marker_color=STATUS[s][0],
                            marker_line=dict(width=1, color="rgba(255,255,255,0.9)"),
                            hovertemplate=f"%{{x}}<br>{s}: %{{y}}회<extra></extra>")
        fig.update_layout(barmode="stack", bargap=0.25)
        st.plotly_chart(plot_layout(fig), width="stretch")

        st.subheader("유형별 차이 건수")
        g2 = tr.groupby("bucket")[[c for c, _, _ in DIFF_TYPES]].sum()
        g2 = g2.loc[:, g2.sum() > 0]
        if g2.empty:
            st.success("기간 내 차이가 없습니다.")
        else:
            fig = go.Figure()
            for col, label, color in DIFF_TYPES:
                if col in g2:
                    fig.add_bar(x=g2.index, y=g2[col], name=label, marker_color=color,
                                marker_line=dict(width=1, color="rgba(255,255,255,0.9)"),
                                hovertemplate=f"%{{x}}<br>{label}: %{{y:,}}건<extra></extra>")
            fig.update_layout(barmode="stack", bargap=0.25)
            st.plotly_chart(plot_layout(fig), width="stretch")

        st.subheader("테이블별 누적 차이 (기간 합계)")
        by_t = runs.groupby("table_name")[[c for c, _, _ in DIFF_TYPES]].sum()
        by_t = by_t.rename(columns={c: l for c, l, _ in DIFF_TYPES})
        by_t = by_t.loc[by_t.sum(axis=1).sort_values(ascending=False).index]
        st.dataframe(by_t, width="stretch")

# --------------------------------------------------------------------------- #
# 실행 이력 · 상세
# --------------------------------------------------------------------------- #
with tab_runs:
    history.show_toast()
    if runs.empty:
        st.info(NO_RESULT)
    else:
        only_bad = st.toggle("실패·경고만 보기", value=False)
        hist = runs[runs.status != "PASS"] if only_bad else runs
        hv = pd.DataFrame({
            "run_id": hist.run_id,
            "상태": hist.status.map(badge),
            "테이블": hist.table_name, "모드": hist["mode"], "실행구분": hist.trigger,
            "검증 구간 시작": hist.win_start, "검증 구간 끝": hist.win_end, "실행 시각": hist.started_at,
            "기존": hist.legacy_rows, "신규": hist.new_rows, "일치": hist.matched,
            "누락": hist.missing_in_new, "신규만": hist.extra_in_new, "값불일치": hist.value_diff,
            "키중복": hist.dup_key, "건수차": hist.count_diff,
            "경고": hist.load_only_legacy + hist.load_only_new,
            "소요(초)": hist.duration_sec, "메시지": hist.message,
        })
        hv = filter_df(hv, "hf")
        hist = hist.loc[hv.index]          # 선택한 행 번호가 필터된 표 기준이 되도록 같이 거른다
        st.caption("행을 선택하면 아래에 상세 차이가 표시됩니다. 여러 행을 선택하면 한꺼번에 삭제할 수 있습니다.")
        # 필터 결과가 바뀌면 선택 초기화 (이전 선택 번호가 다른 행을 가리키지 않도록)
        ev = st.dataframe(style_status(hv), hide_index=True, width="stretch", height=320,
                          on_select="rerun", selection_mode="multi-row", key=f"hist_grid_{signature(hv)}",
                          column_config={
                              "검증 구간 시작": st.column_config.DatetimeColumn(
                                  format="MM-DD HH:mm", help="이 시각 이후(포함)에 적재된 행을 비교 (:win_start)"),
                              "검증 구간 끝": st.column_config.DatetimeColumn(
                                  format="MM-DD HH:mm", help="이 시각 전(미포함)까지 적재된 행을 비교 (:win_end)"),
                              "실행 시각": st.column_config.DatetimeColumn(
                                  format="MM-DD HH:mm:ss", help="검증을 실행한 시각"),
                              "메시지": st.column_config.TextColumn(
                                  width="large", help="행을 선택하면 아래에 전문이 표시됩니다"),
                          })
        rows = ev.selection.rows if ev and ev.selection else []
        if len(rows) > 1:
            st.divider()
            m1, m2 = st.columns([5, 1], vertical_alignment="bottom")
            m1.markdown(f"**{len(rows):,}건 선택됨** · 상세를 보려면 1건만 선택하세요.")
            with m2:
                history.delete_selected_popover(cfg, hist.iloc[rows])
        elif rows:
            run = hist.iloc[rows[0]]
            st.divider()
            h1, h2 = st.columns([5, 1], vertical_alignment="bottom")
            h1.subheader(f"{badge(run.status)} · {run.table_name} · run_id {run.run_id}")
            with h2:
                history.delete_selected_popover(cfg, hist.iloc[rows])
            st.write(f"검증 구간 **{run.win_start:%Y-%m-%d %H:%M} ~ {run.win_end:%Y-%m-%d %H:%M}** · 모드 `{run['mode']}`"
                     f" · 기존 {run.legacy_rows:,}건 / 신규 {run.new_rows:,}건")
            if run.message:
                (st.error if run.status == "ERROR" else st.info)(run.message)
            deleted_at = run.get("details_deleted_at")
            if isinstance(deleted_at, str) and deleted_at:
                st.caption(f"🗑️ 상세 내역(차이 내역·차이 행·실행 쿼리)은 {deleted_at} 에 삭제되었습니다. "
                           "위 건수와 상태는 삭제 전 검증 결과입니다.")
                d = None
            else:
                render_queries(run)
                d = load_diffs(DB, int(run.run_id))
            if d is None:
                pass
            elif d.empty:
                st.success("저장된 차이 내역이 없습니다.")
            else:
                keys = d.key_json.map(lambda s: jload(s, {}) or {})
                kdf = pd.json_normalize(keys.tolist()).add_prefix("KEY.")
                if "note" not in d:
                    d["note"] = None
                detail = pd.concat([d.diff_type.map(DIFF_LABEL).rename("유형").reset_index(drop=True), kdf,
                                    d[["column_name", "note", "legacy_value", "new_value"]].reset_index(drop=True)
                                    .rename(columns={"column_name": "컬럼", "note": "차이 설명",
                                                     "legacy_value": "기존 값", "new_value": "신규 값"})], axis=1)
                # 차이 원인 = note 에서 괄호 설명을 뗀 것 (값 불일치만)
                cause = (d.note.fillna("").str.replace(r" \(.*\)$", "", regex=True).replace("", "기타")
                         .where(d.diff_type == "VALUE_DIFF").reset_index(drop=True))
                rid = int(run.run_id)

                def pick_table(title: str, counts: pd.Series, name: str, k: str) -> list:
                    """요약 표. 행을 클릭(선택)하면 그 값들을 돌려준다."""
                    st.markdown(f"**{title}**")
                    t = counts.rename_axis(name).rename("건수").reset_index()
                    ev2 = st.dataframe(t, hide_index=True, width="stretch", key=f"{k}_{rid}",
                                       on_select="rerun", selection_mode="multi-row",
                                       height=min(35 * (len(t) + 1) + 3, 250))
                    sel = ev2.selection.rows if ev2 and ev2.selection else []
                    return list(t.iloc[sel][name]) if sel else []

                c1, c2 = st.columns([1, 2])
                with c1:
                    st.caption("👆 아래 표의 행이나 막대를 클릭하면 오른쪽 목록이 그 건들만 보입니다 (여러 개 선택 가능).")
                    sel_types = pick_table("유형별 건수", detail.유형.value_counts(), "유형", "pick_type")
                    sel_causes = []
                    if cause.notna().any():
                        sel_causes = pick_table("차이 원인별 건수", cause.value_counts(), "차이 원인", "pick_cause")
                    vd = d[d.diff_type == "VALUE_DIFF"].column_name.value_counts()
                    sel_cols = []
                    if not vd.empty:
                        st.markdown("**값 불일치 컬럼**")
                        fig = go.Figure(go.Bar(x=vd.values[::-1], y=vd.index[::-1], orientation="h",
                                               marker_color="#00b894",
                                               hovertemplate="%{y}: %{x}건<extra></extra>"))
                        fig.update_layout(bargap=0.3, clickmode="event+select", dragmode=False)
                        ev3 = st.plotly_chart(plot_layout(fig, height=max(140, 30 * len(vd) + 40)),
                                              width="stretch", key=f"pick_col_{rid}",
                                              on_select="rerun", selection_mode="points")
                        pts = (ev3.selection.points if ev3 and ev3.selection else []) or []
                        sel_cols = list(dict.fromkeys(p["y"] for p in pts if p.get("y") is not None))
                with c2:
                    dv = detail
                    picks = []
                    if sel_types:
                        dv = dv[dv.유형.isin(sel_types)]
                        picks.append("유형 = " + ", ".join(sel_types))
                    if sel_causes:
                        dv = dv[cause.loc[dv.index].isin(sel_causes)]
                        picks.append("차이 원인 = " + ", ".join(sel_causes))
                    if sel_cols:
                        dv = dv[dv.컬럼.isin(sel_cols)]
                        picks.append("컬럼 = " + ", ".join(sel_cols))
                    if picks:
                        st.info(f"🔎 {' · '.join(picks)} → {len(dv):,} / {len(detail):,}건 "
                                "(왼쪽에서 선택을 풀면 전체가 보입니다)")
                    dv = filter_df(dv, f"df_{rid}")
                    show_ws = st.toggle("공백 문자 표시 (␣ 공백, ⇥ 탭, ↵ 개행)", value=True)
                    st.dataframe(dv.assign(**{c: dv[c].map(visible_ws) for c in ("기존 값", "신규 값")}) if show_ws else dv,
                                 hide_index=True, width="stretch", height=360)
                    st.caption("CSV 는 공백 표시 없이 원본 값 그대로 저장됩니다.")
                    st.download_button("⬇️ CSV 다운로드", dv.to_csv(index=False).encode("utf-8-sig"),
                                       file_name=f"diff_{run.table_name}_{run.run_id}.csv", mime="text/csv")
                render_full_rows(run, d, show_ws, detail)
                if run.diff_truncated:
                    st.warning("차이가 max_diff_rows 를 넘어 일부만 저장되었습니다. 건수는 전체 기준입니다.")

    st.divider()
    history.render_delete_panel(cfg, all_tables)

# --------------------------------------------------------------------------- #
# 수동 실행
# --------------------------------------------------------------------------- #
with tab_manual:
    st.markdown("특정 테이블·기간을 즉시 검증합니다. (결과는 `manual` 로 기록)")
    from etl_tester.runner import Runner, window_for  # 지연 import

    if not all_tables:
        st.info("등록된 테이블이 없습니다. '테이블 등록' 탭에서 먼저 등록하세요.")
    else:
        c1, c2 = st.columns(2)
        t_name = c1.selectbox("테이블", all_tables)
        rule = cfg.table(t_name)
        mode = c2.selectbox("모드", ["incremental", "full", "count"], index=["incremental", "full", "count"].index(rule.mode))
        ws, we = window_for(rule, datetime.now())
        c3, c4 = st.columns(2)
        d1 = c3.date_input("시작일", ws.date())
        t1 = c3.time_input("시작시각", ws.time(), step=600)
        d2 = c4.date_input("종료일", we.date())
        t2 = c4.time_input("종료시각", we.time(), step=600)
        st.caption(f"적재 조건(legacy): `{rule.legacy_condition}` · 공통 필터: `{rule.filter or '-'}` · 키: `{', '.join(rule.keys) or '없음'}`")
        if st.button("검증 실행", type="primary"):
            r = Runner(cfg)
            try:
                with st.spinner("검증 중..."):
                    run_id, status = r.run(rule, datetime.combine(d1, t1), datetime.combine(d2, t2), mode=mode, trigger="manual")
            finally:
                r.close()
            st.cache_data.clear()
            (st.success if status == "PASS" else st.warning if status == "WARN" else st.error)(
                f"{badge(status)} · run_id {run_id} — '실행 이력 · 상세' 탭에서 확인하세요.")

# --------------------------------------------------------------------------- #
# 테이블 등록
# --------------------------------------------------------------------------- #
with tab_reg:
    from register import render as render_register  # noqa: E402

    def _on_saved(msg: str) -> None:
        get_config.clear()
        st.session_state["reg_saved_msg"] = True
        st.session_state["reg_saved_text"] = msg
        st.rerun()

    render_register(cfg, cfg_path, _on_saved)

# --------------------------------------------------------------------------- #
# 검증 내용
# --------------------------------------------------------------------------- #
with tab_rules:
    import rules as rules_tab  # noqa: E402
    from register import _columns  # noqa: E402

    rules_tab.render(cfg, cfg_path, columns_fn=lambda t: _columns(cfg_path, t, cfg))
