"""검증 내용 탭: 테이블마다 무엇을 어떤 기준으로 검증하는지 한눈에 정리."""
from __future__ import annotations

from datetime import datetime, timedelta
from io import BytesIO

import pandas as pd
import streamlit as st

from etl_tester.compare import FAIL_TYPES, WARN_TYPES
from etl_tester.config import AppConfig, Normalize, TableRule
from etl_tester.runner import next_run_at
from etl_tester.store import ALL, ResultStore

MODE_LABEL = {"incremental": "증분 (이번 적재분)", "full": "전체 비교", "count": "건수 비교"}
SIDE = {"legacy": "기존", "new": "신규"}

# 판정 유형: (표시명, 의미, 상태)
DIFF_GUIDE = [
    ("MISSING_IN_NEW", "누락(신규 없음)", "기존 DB 에는 있는데 신규 DB 에 없음"),
    ("EXTRA_IN_NEW", "신규에만 존재", "신규 DB 에만 있음 (과적재·삭제 누락)"),
    ("VALUE_DIFF", "값 불일치", "양쪽에 다 있지만 비교 컬럼 값이 다름. '존재만' 컬럼은 한쪽만 비어 있을 때"),
    ("DUP_KEY", "키 중복", "한쪽 DB 에 같은 키가 2건 이상"),
    ("SCHEMA_DIFF", "컬럼 차이", "한쪽 DB 에만 있는 컬럼 (전체 컬럼 비교일 때)"),
    ("COUNT_DIFF", "건수 불일치", "건수 비교에서 양쪽 건수가 다름"),
    ("LOAD_ONLY_LEGACY", "신규 미적재(경고)", "값은 같지만 이번 주기에 기존 ETL 만 적재함"),
    ("LOAD_ONLY_NEW", "기존 미적재(경고)", "값은 같지만 이번 주기에 신규 ETL 만 적재함"),
]


def _status_of(t: str) -> str:
    return "FAIL" if t in FAIL_TYPES else "WARN" if t in WARN_TYPES else "-"


def normalize_text(n: Normalize) -> str:
    relaxed = []
    if n.strip_strings:
        relaxed.append("앞뒤 공백 무시")
    if n.empty_string_as_null:
        relaxed.append("'' = NULL")
    if n.float_precision is not None:
        relaxed.append(f"숫자 소수 {n.float_precision}자리 반올림")
    if n.datetime_precision != "micro":
        relaxed.append({"seconds": "시각 초 단위까지", "minutes": "시각 분 단위까지",
                        "days": "날짜만"}.get(n.datetime_precision, n.datetime_precision))
    if n.case_insensitive:
        relaxed.append("대소문자 무시")
    return "엄격 비교 (공백·소수점·마이크로초까지)" if not relaxed else "완화: " + ", ".join(relaxed)


def schedule_text(r: TableRule) -> str:
    if r.times:
        rng = f"{r.times[0]}~{r.times[-1]}" if len(r.times) > 1 else r.times[0]
        return f"인터페이스 시각 {len(r.times)}개 ({rng})"
    return f"{r.interval_minutes}분마다 (기준 {r.anchor})"


def window_text(r: TableRule) -> str:
    """'10:00 인터페이스 → 10:00 ≤ 적재시각 < 10:07 을 10:07 에 검증' 형태의 예시."""
    t0 = datetime.combine(datetime.today(), datetime.strptime(r.times[0] if r.times else r.anchor, "%H:%M").time())
    load = r.load_minutes or r.interval_minutes
    we, run = t0 + timedelta(minutes=load), t0 + timedelta(minutes=load + r.lag_minutes)
    s = f"예) {t0:%H:%M} 인터페이스 → {t0:%H:%M} ≤ 적재시각 < {we:%H:%M} 인 행을 {run:%H:%M} 에 검증"
    if r.early_capture:
        side, m = r.early_capture
        s += f" ({SIDE[side]} DB 는 {t0 + timedelta(minutes=m + r.lag_minutes):%H:%M} 에 먼저 조회)"
    return s


def compare_text(r: TableRule) -> str:
    if r.mode == "count":
        return "건수만 비교 (값은 비교하지 않음)"
    if not r.keys:
        return "키가 없어 행 전체를 묶음(다중집합)으로 비교 → 누락/추가만 판정"
    cols = f"{', '.join(r.compare_columns)} 만" if r.compare_columns else "양쪽 공통 컬럼 전체 (제외 컬럼 빼고)"
    return f"키 {', '.join(r.keys)} 로 행을 맞춰 {cols} 값 비교"


def describe(r: TableRule) -> dict:
    """테이블 규칙을 사람이 읽는 문장으로 (요약 표·엑셀 공용)."""
    cond_same = r.legacy_condition == r.new_condition
    if r.mode == "full":
        cond = "없음 (테이블 전체)"
    elif cond_same:
        cond = r.legacy_condition or "-"
    else:
        cond = f"기존: {r.legacy_condition} / 신규: {r.new_condition}"
    if r.early_capture:
        side, m = r.early_capture
        load = f"기존 {m if side == 'legacy' else r.load_minutes}분 / 신규 {m if side == 'new' else r.load_minutes}분"
    else:
        load = f"{r.load_minutes}분" if r.load_minutes else f"주기 전체 ({r.interval_minutes}분)"
    return {
        "테이블": r.name,
        "설명": r.description,
        "검증 방식": MODE_LABEL.get(r.mode, r.mode),
        "무엇을 비교": compare_text(r),
        "키": ", ".join(r.keys) or "없음",
        "값 비교 컬럼": ", ".join(r.compare_columns) if r.compare_columns else ("-" if r.mode == "count" else "전체"),
        "존재만 확인": ", ".join(r.presence_columns) or "-",
        "제외 컬럼": ", ".join(c for c in r.exclude_columns if c not in r.presence_columns) or "-",
        "일정": schedule_text(r),
        "적재 완료 시간": load,
        "추가 대기": f"{r.lag_minutes}분",
        "검증 구간": window_text(r),
        "적재 판별 조건": cond,
        "공통 필터": r.filter or "-",
        "값 비교 규칙": "-" if r.mode == "count" else normalize_text(r.normalize),
        "추가 전체 비교": f"{r.full_interval_minutes}분마다" if r.full_interval_minutes else "-",
        "차이 저장 최대": f"{r.max_diff_rows:,}건",
        "설정 파일": r.source or "-",
    }


def _excel(df: pd.DataFrame, guide: pd.DataFrame) -> bytes:
    buf = BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        df.to_excel(xw, sheet_name="테이블별 검증 내용", index=False)
        guide.to_excel(xw, sheet_name="판정 기준", index=False)
        for ws in xw.book.worksheets:
            ws.freeze_panes = "A2"
            for col in ws.columns:
                w = max(len(str(c.value or "")) for c in col)
                ws.column_dimensions[col[0].column_letter].width = min(max(10, w * 1.2), 70)
    return buf.getvalue()


# --------------------------------------------------------------------------- #
def render(cfg: AppConfig, cfg_path: str, columns_fn=None) -> None:
    """columns_fn(table) → (기존 컬럼, 신규 컬럼, PK): 실제 컬럼 목록 확인용 (등록 화면과 같은 조회)."""
    st.markdown("등록된 테이블마다 **무엇을, 언제, 어떤 기준으로** 비교하는지 정리한 화면입니다. "
                "설정 파일과 테이블 등록 화면의 내용을 그대로 보여 줍니다.")
    if not cfg.tables:
        st.info("등록된 테이블이 없습니다. '테이블 등록' 탭에서 먼저 등록하세요.")
        return

    s = ResultStore(cfg.result_db)
    sw = s.switches()
    all_on = sw.get(ALL, (True, None))[0]
    now = datetime.now()

    k = st.columns(5)
    k[0].metric("검증 테이블", len(cfg.tables))
    for i, m in enumerate(("incremental", "full", "count"), 1):
        k[i].metric(MODE_LABEL[m], sum(1 for r in cfg.tables if r.mode == m))
    k[4].metric("자동 검증 켜짐", sum(1 for r in cfg.tables if r.enabled and all_on and sw.get(r.name, (True,))[0]))

    # ------------------------------------------------------------------ 요약 표
    rows = []
    for r in cfg.tables:
        d = describe(r)
        on = r.enabled and all_on and sw.get(r.name, (True,))[0]
        try:
            due, ws, we = next_run_at(r, now)
            nxt = f"{due:%m-%d %H:%M}"
        except Exception:  # noqa: BLE001
            nxt = "-"
        rows.append({"자동": "🟢" if on else "⏸️", **d, "다음 검증": nxt if on else "-"})
    df = pd.DataFrame(rows)
    guide = pd.DataFrame([{"판정": label, "상태": _status_of(t), "의미": desc} for t, label, desc in DIFF_GUIDE]
                         + [{"판정": "구간 밖 적재", "상태": "WARN",
                             "의미": "검증 구간이 끝난 뒤 ~ 다음 적재 시작 전에 적재된 행이 있음 (검증되지 않은 행)"}])

    st.subheader("테이블별 검증 내용")
    short = ["자동", "테이블", "설명", "검증 방식", "키", "값 비교 컬럼", "존재만 확인", "일정", "적재 완료 시간",
             "적재 판별 조건", "다음 검증"]
    st.dataframe(df[short], hide_index=True, width="stretch",
                 column_config={"자동": st.column_config.TextColumn(width="small", help="🟢 자동 검증 켜짐 · ⏸️ 꺼짐"),
                                "적재 판별 조건": st.column_config.TextColumn(width="large")})
    st.download_button("📗 검증 내용 엑셀로 받기", _excel(df, guide), file_name="검증내용.xlsx",
                       mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                       help="시트: 테이블별 검증 내용(전체 항목) · 판정 기준")

    # ------------------------------------------------------------------ 테이블별 상세
    st.subheader("테이블별 상세")
    for r, d in zip(cfg.tables, rows):
        with st.expander(f"{d['자동']} **{r.name}** · {d['검증 방식']} · {d['일정']}" + (f" — {r.description}" if r.description else "")):
            st.markdown(f"**무엇을 비교:** {d['무엇을 비교']}")
            st.markdown(f"**언제:** {d['일정']}, 적재 완료 시간 {d['적재 완료 시간']}, 추가 대기 {d['추가 대기']}  \n"
                        f"{d['검증 구간']}")
            if r.mode != "full":
                if r.legacy_condition == r.new_condition:
                    st.markdown("**이번 적재분 판별 조건** (양쪽 공통)")
                    st.code(r.legacy_condition or "-", language="sql")
                else:
                    c1, c2 = st.columns(2)
                    c1.markdown("**적재 판별 조건 · 기존 DB**")
                    c1.code(r.legacy_condition or "-", language="sql")
                    c2.markdown("**적재 판별 조건 · 신규 DB**")
                    c2.code(r.new_condition or "-", language="sql")
            a, b = st.columns(2)
            a.markdown(f"- **키:** {d['키']}\n- **값 비교 컬럼:** {d['값 비교 컬럼']}\n"
                       f"- **존재만 확인:** {d['존재만 확인']}\n- **제외 컬럼:** {d['제외 컬럼']}")
            b.markdown(f"- **값 비교 규칙:** {d['값 비교 규칙']}\n- **공통 필터:** `{d['공통 필터']}`\n"
                       f"- **추가 전체 비교:** {d['추가 전체 비교']}\n- **차이 저장 최대:** {d['차이 저장 최대']}")
            if r.mode == "incremental" and r.keys:
                st.caption("한쪽에서만 이번 주기에 적재된 키는 상대 DB 를 키로 다시 조회해 값을 비교합니다. "
                           "값이 같으면 '미적재(경고)', 상대 DB 에 아예 없으면 누락/신규에만 존재로 판정합니다.")
            if columns_fn and r.mode != "count" and st.button("🔎 실제 비교 컬럼 보기 (DB 조회)", key=f"rc_{r.name}"):
                _actual_columns(r, columns_fn)
            st.caption(f"설정 파일: `{d['설정 파일']}`")

    # ------------------------------------------------------------------ 판정 기준
    st.subheader("판정 기준")
    st.caption("하나라도 FAIL 유형이 있으면 FAIL, FAIL 없이 경고만 있으면 WARN, 아무 차이도 없으면 PASS 입니다. "
               "실행 중 오류가 나면 ERROR 입니다.")
    st.dataframe(guide, hide_index=True, width="stretch")


def _actual_columns(r: TableRule, columns_fn) -> None:
    try:
        lc, nc, _ = columns_fn(r.name)
    except Exception as e:  # noqa: BLE001
        st.error(f"DB 조회 실패: {e}")
        return
    if lc is None or nc is None:
        st.error(f"{'기존' if lc is None else '신규'} DB 에서 {r.name} 을(를) 찾지 못했습니다.")
        return
    ln, nn = [c["name"] for c in lc], [c["name"] for c in nc]
    common = [c for c in ln if c in nn]
    if r.compare_columns:
        value = [c for c in r.compare_columns if c not in r.keys and c not in r.presence_columns]
    else:
        skip = set(r.keys) | set(r.exclude_columns) | set(r.presence_columns)
        value = [c for c in common if c not in skip]
    rows = []
    for c in list(dict.fromkeys(ln + nn)):
        if c in r.keys:
            role = "🔑 키"
        elif c in r.presence_columns:
            role = "◐ 존재만 확인"
        elif c in value:
            role = "✅ 값 비교"
        elif c not in common and c not in r.exclude_columns:
            role = "⚠ 한쪽에만 있음" + (" (컬럼 차이로 FAIL)" if not r.compare_columns else "")
        else:
            role = "— 비교 안 함 (제외)"
        rows.append({"컬럼": c, "기존": "○" if c in ln else "", "신규": "○" if c in nn else "", "검증": role})
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
