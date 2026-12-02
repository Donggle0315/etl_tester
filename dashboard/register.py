"""테이블 등록 화면.

등록 결과는 <설정폴더>/tables/<테이블명>.yaml 로 저장되고,
상시 실행 중인 스케줄러가 자동으로 다시 읽는다.
"""
from __future__ import annotations

import hashlib
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pandas as pd
import streamlit as st
import yaml

from etl_tester.config import AppConfig, _check_times, generate_times, parse_hhmm
from etl_tester.db import Source
from etl_tester.discover import LOAD_MARKERS, column_details, inspect_table

NEW = "➕ 새 테이블 등록"
CUSTOM = "✏️ 직접 입력"


# --------------------------------------------------------------------------- #
@st.cache_resource(show_spinner=False)
def _sources(cfg_path: str, _cfg: AppConfig) -> tuple[Source, Source]:
    return Source("legacy", _cfg.legacy), Source("new", _cfg.new)


@st.cache_data(ttl=300, show_spinner="DB 에서 컬럼 정보를 읽는 중...")
def _columns(cfg_path: str, table: str, _cfg: AppConfig):
    legacy, new = _sources(cfg_path, _cfg)
    lc, nc = column_details(legacy, table), column_details(new, table)
    lk = inspect_table(legacy, table) if lc else None
    nk = inspect_table(new, table) if nc else None
    return lc, nc, (lk.keys if lk else []) or (nk.keys if nk else [])


def _raw_entry(cfg: AppConfig, name: str) -> dict:
    """등록 파일에 저장된 원본 항목 (템플릿 이름 등 그대로)."""
    rule = cfg.find(name)
    if not rule or not rule.source:
        return {}
    data = yaml.safe_load(Path(rule.source).read_text(encoding="utf-8")) or []
    items = (data.get("tables") or []) if isinstance(data, dict) else data
    for t in items:
        if str(t.get("name", "")).upper() == name.upper():
            return t
    return {}


def _is_registered_file(cfg: AppConfig, name: str) -> bool:
    rule = cfg.find(name)
    # 화면에서 관리하는 파일 = tables/<테이블명>.yaml (테이블 1개짜리)
    return bool(rule and rule.source and Path(rule.source) == cfg.tables_dir / f"{rule.name}.yaml")


def _t(v: str | None, default: str) -> time:
    try:
        return parse_hhmm(v) if v else parse_hhmm(default)
    except ValueError:
        return parse_hhmm(default)


def _fmt_window(hhmm: str, load: int, lag: int) -> tuple[str, str]:
    s = datetime.combine(date.today(), parse_hhmm(hhmm))
    e = s + timedelta(minutes=load)
    r = e + timedelta(minutes=lag)
    day = lambda d: "" if d.date() == s.date() else "(+1일) "  # noqa: E731
    return f"{s:%H:%M} ~ {day(e)}{e:%H:%M}", f"{day(r)}{r:%H:%M}"


# --------------------------------------------------------------------------- #
def render(cfg: AppConfig, cfg_path: str, on_saved) -> None:
    st.markdown("검증할 테이블을 등록하거나 수정합니다. 저장하면 상시 실행 중인 스케줄러에 자동으로 반영됩니다.")
    for e in cfg.load_errors:
        st.error(f"설정 오류로 제외된 등록 항목: {e}")

    registered = [t.name for t in cfg.tables if _is_registered_file(cfg, t.name)]
    in_main = [t.name for t in cfg.tables if not _is_registered_file(cfg, t.name)]
    pick = st.selectbox("등록 대상", [NEW] + registered + [f"{n} (config 파일에서 관리, 읽기 전용)" for n in in_main])
    if pick.endswith("읽기 전용)"):
        name = pick.split(" ")[0]
        st.info(f"{name} 은(는) `{Path(cfg.find(name).source).name}` 에 정의되어 있어 화면에서 수정할 수 없습니다. "
                "화면에서 관리하려면 해당 파일에서 항목을 지운 뒤 여기서 새로 등록하세요.")
        st.code(yaml.safe_dump([_raw_entry(cfg, name)], allow_unicode=True, sort_keys=False), language="yaml")
        return

    editing = pick != NEW
    base = _raw_entry(cfg, pick) if editing else {}
    form_id = hashlib.md5(pick.encode()).hexdigest()[:8]   # 대상 바꾸면 입력값 초기화
    K = lambda k: f"reg_{form_id}_{k}"  # noqa: E731

    # ------------------------------------------------------------------ 1. 테이블
    st.subheader("① 테이블")
    c1, c2 = st.columns([2, 3])
    name = c1.text_input("테이블명", value=base.get("name", ""), key=K("name"),
                         placeholder="예: TB_ORDER").strip().upper()
    desc = c2.text_input("설명", value=base.get("description", ""), key=K("desc"), placeholder="예: 주문 (10분, upsert)")
    if not name:
        st.caption("테이블명을 입력하면 두 DB 에서 컬럼 정보를 읽어옵니다.")
        return
    if not editing and cfg.find(name):
        st.error(f"{name} 은(는) 이미 등록되어 있습니다. 위 '등록 대상'에서 선택해 수정하세요.")
        return

    try:
        lc, nc, pk = _columns(cfg_path, name, cfg)
    except Exception as e:  # noqa: BLE001
        st.error(f"DB 조회 실패: {e}")
        return
    if st.button("🔄 컬럼 정보 다시 읽기", key=K("reload")):
        _columns.clear()
        st.rerun()
    if lc is None and nc is None:
        st.error(f"두 DB 모두에서 {name} 을(를) 찾지 못했습니다. 테이블명 또는 설정의 schema 를 확인하세요.")
        return
    if lc is None or nc is None:
        st.error(f"{'기존(legacy)' if lc is None else '신규(new)'} DB 에 {name} 이(가) 없습니다.")
        return

    # ------------------------------------------------------------------ 2. 컬럼
    st.subheader("② 비교 키 · 비교 컬럼")
    ltype = {c["name"]: c["type"] for c in lc}
    ntype = {c["name"]: c["type"] for c in nc}
    all_cols = list(ltype) + [c for c in ntype if c not in ltype]
    default_excl = {c.upper() for c in (cfg.defaults.get("exclude_columns") or [])} | {m[0] for m in LOAD_MARKERS}
    base_keys = [k.upper() for k in (base["keys"] if "keys" in base else pk) or []]
    base_cmp = [c.upper() for c in (base.get("compare_columns") or [])]
    base_pres = [c.upper() for c in (base.get("presence_columns") or [])]

    col_mode = st.radio("비교 컬럼", ["전체 컬럼", "일부 컬럼 선택"], horizontal=True, key=K("colmode"),
                        index=1 if base_cmp else 0,
                        help="전체: 양쪽에 있는 모든 컬럼 비교 (적재표시 컬럼 제외, 이후 추가되는 컬럼도 자동 포함)\n\n"
                             "일부: 신규 ETL 이 일부 필드만 적재하는 경우 체크한 컬럼만 비교")
    rows = []
    for c in all_cols:
        both = c in ltype and c in ntype
        note = "" if both else ("기존에만 있음" if c in ltype else "신규에만 있음")
        if both and ltype[c] != ntype[c] and ltype[c] and ntype[c]:
            note = "⚠ 타입 다름"
        if c in default_excl:
            note = (note + " · " if note else "") + "적재표시 컬럼(기본 제외)"
        default_cmp = both and c not in default_excl and c not in base_keys
        rows.append({"키": c in base_keys, "비교": (c in base_cmp) if base_cmp else default_cmp,
                     "존재만": c in base_pres, "컬럼": c,
                     "기존 타입": ltype.get(c, "—"), "신규 타입": ntype.get(c, "—"), "비고": note})
    ed = st.data_editor(
        pd.DataFrame(rows), hide_index=True, width="stretch", key=K("cols"),
        height=min(38 * (len(rows) + 1), 420),
        disabled=["컬럼", "기존 타입", "신규 타입", "비고"] + (["비교"] if col_mode == "전체 컬럼" else []),
        column_config={"키": st.column_config.CheckboxColumn(help="비교 키 (PK). 비우면 행 전체를 비교"),
                       "비교": st.column_config.CheckboxColumn(help="'일부 컬럼 선택'일 때 체크한 컬럼만 비교"),
                       "존재만": st.column_config.CheckboxColumn(
                           help="값은 비교하지 않고 양쪽에 값이 있는지(NULL·빈 값이 아닌지)만 확인합니다.\n\n"
                                "IF_DATE 같은 적재 시각 컬럼처럼 두 ETL 에서 값이 다를 수밖에 없지만 "
                                "채워져 있어야 하는 컬럼에 씁니다. 체크하면 값 비교 대상에서는 빠집니다.")},
    )
    keys = ed.loc[ed["키"], "컬럼"].tolist()
    presence = [c for c in ed.loc[ed["존재만"], "컬럼"].tolist() if c not in keys]
    selected = [c for c in ed.loc[ed["비교"], "컬럼"].tolist() if c not in keys and c not in presence]
    one_side = [r["컬럼"] for r in rows if r["비고"].startswith(("기존에만", "신규에만"))]
    bad_sel = ([c for c in selected if c in one_side] if col_mode == "일부 컬럼 선택" else []) \
        + [c for c in presence if c in one_side]
    m1, m2, m3 = st.columns(3)
    m1.metric("키", ", ".join(keys) or "없음")
    n_val = len(selected) if col_mode == "일부 컬럼 선택" else \
        len([r for r in rows if r["비교"] and r["컬럼"] not in presence and r["컬럼"] not in keys])
    m2.metric("비교 컬럼 수", (f"{n_val}" if col_mode == "일부 컬럼 선택" else f"전체 ({n_val})")
              + (f" + 존재만 {len(presence)}" if presence else ""))
    m3.metric("한쪽에만 있는 컬럼", len(one_side))
    if bad_sel:
        st.error(f"한쪽 DB 에만 있는 컬럼은 비교할 수 없습니다: {bad_sel}")
    if not keys:
        st.warning("키가 없으면 행 전체를 다중집합으로 비교합니다 (어느 행이 바뀌었는지 대신 '누락/추가'로만 표시).")

    # ------------------------------------------------------------------ 3. 인터페이스 일정
    st.subheader("③ 인터페이스 일정")
    modes = ["incremental", "full", "count"]
    mode_label = {"incremental": "증분 (이번 적재분 비교)", "full": "전체 비교", "count": "건수 비교"}
    mode = st.selectbox("검증 방식", modes, index=modes.index(base.get("mode", "incremental")), key=K("mode"),
                        format_func=mode_label.get)

    c1, c2, c3 = st.columns(3)
    interval = c1.number_input("주기 (분)", 1, 1440, int(base.get("interval_minutes", 10)), key=K("iv"),
                               help="일배치는 1440")
    t_from = c2.time_input("운영 시작 시각", _t(base.get("time_from"), "00:00"), step=60, key=K("from"))
    t_to = c3.time_input("운영 종료 시각 (포함)", _t(base.get("time_to"), "23:59"), step=60, key=K("to"),
                         help="시작보다 이르면 자정을 넘기는 구간으로 처리 (예: 22:00 ~ 06:00)")
    c4, c5, c6 = st.columns(3)
    base_load = base.get("load_minutes")
    per_side = isinstance(base_load, dict)
    common_load = max(base_load.values()) if per_side else base_load
    split_load = c4.checkbox("기존 / 신규 적재 시간 다르게", value=per_side, key=K("split_load"),
                             help="한쪽이 훨씬 빨리 끝나면, 빠른 쪽은 적재 직후 먼저 조회해 두고 "
                                  "느린 쪽이 끝나면 그쪽만 조회해서 비교합니다. "
                                  "빠른 쪽이 다음 주기에 값을 덮어써도 영향이 없고 검증 시각의 부담이 줄어듭니다.")
    load_help = ("인터페이스 시작 시각부터 몇 분 뒤까지를 이번 적재분으로 볼지.\n\n"
                 "예) 10:00 인터페이스, 7분 → 10:00 ~ 10:07 적재분을 10:07 에 검증")
    if split_load:
        d1, d2 = c4.columns(2)
        dflt = int(common_load or min(7, int(interval)))
        bl = base_load if per_side else {"legacy": dflt, "new": dflt}
        l_load = d1.number_input("기존 적재 (분)", 1, 1440, int(bl["legacy"]), key=K("load_l"), help=load_help)
        n_load = d2.number_input("신규 적재 (분)", 1, 1440, int(bl["new"]), key=K("load_n"), help=load_help)
        load = max(l_load, n_load)
        load_entry = {"legacy": int(l_load), "new": int(n_load)}
        if l_load != n_load:
            fast = "신규" if n_load < l_load else "기존"
            c4.caption(f"{fast} DB는 시작 +{min(l_load, n_load)}분에 먼저 조회, 비교는 +{load}분")
    else:
        load = c4.number_input("적재 완료 시간 (분)", 1, 1440, int(common_load or min(7, int(interval))),
                               key=K("load"), help=load_help)
        load_entry = int(load)
    lag = c5.number_input("추가 대기 (분)", 0, 1440, int(base.get("lag_minutes", 0)), key=K("lag"),
                          help="적재 완료 후 검증 시작까지 더 기다릴 시간")
    extra_txt = c6.text_input("시각 직접 추가", key=K("extra"), placeholder="예: 02:30, 14:05",
                              help="주기에 맞지 않는 인터페이스 시각을 추가 (쉼표 구분)")

    generated = generate_times(int(interval), t_from.strftime("%H:%M"), t_to.strftime("%H:%M"))
    extra, bad_extra = [], []
    for x in [x.strip() for x in extra_txt.split(",") if x.strip()]:
        try:
            v = parse_hhmm(x).strftime("%H:%M")
            if v not in generated and v not in extra:
                extra.append(v)
        except ValueError:
            bad_extra.append(x)
    if bad_extra:
        st.error(f"시각 형식 오류: {bad_extra} (HH:MM)")
    base_times = set(base.get("times") or [])
    # 기존 등록의 시각 중 생성 목록에 없는 것은 '직접 추가'로 유지
    extra += [x for x in sorted(base_times) if x not in generated and x not in extra]

    b1, b2, _ = st.columns([1, 1, 4])
    sel_key = K("slot_sel")
    if b1.button("전체 사용", key=K("all")):
        st.session_state[sel_key] = "all"
    if b2.button("전체 해제", key=K("none")):
        st.session_state[sel_key] = "none"
    mode_sel = st.session_state.get(sel_key)
    slot_rows = []
    for hhmm, kind in [(x, "주기") for x in generated] + [(x, "직접 추가") for x in extra]:
        win, run_at = _fmt_window(hhmm, int(load), int(lag))
        use = {"all": True, "none": False}.get(mode_sel, (hhmm in base_times) if base_times else True)
        slot_rows.append({"사용": use, "인터페이스 시각": hhmm, "구분": kind, "검증 구간 (:win_start ~ :win_end)": win,
                          "검증 실행 시각": run_at})
    slot_rows.sort(key=lambda r: r["인터페이스 시각"])
    sig = hashlib.md5(repr((interval, t_from, t_to, load, lag, extra, mode_sel)).encode()).hexdigest()[:8]
    slots = st.data_editor(pd.DataFrame(slot_rows), hide_index=True, width="stretch", key=K(f"slots_{sig}"),
                           height=min(38 * (len(slot_rows) + 1), 380),
                           disabled=["인터페이스 시각", "구분", "검증 구간 (:win_start ~ :win_end)", "검증 실행 시각"])
    times = slots.loc[slots["사용"], "인터페이스 시각"].tolist()
    if times:
        try:
            _check_times(name, times, int(load), int(lag))
        except ValueError as e:
            st.error(f"일정 오류: {e}")
    st.caption(f"선택된 인터페이스 시각 {len(times)}개 / 전체 {len(slot_rows)}개 · "
               f"검증 구간은 시작 시각 포함, 끝 시각 제외 (예: IF_DATE >= 10:00 AND IF_DATE < 10:{int(load):02d})")

    # ------------------------------------------------------------------ 4. 적재 조건
    st.subheader("④ 적재 판별 조건")
    tpl_names = list(cfg.templates)
    common = set(ltype) & set(ntype)
    markers = [m[0] for m in LOAD_MARKERS]
    base_cond = base.get("load_condition")
    split = st.checkbox("기존 / 신규 DB 조건을 다르게 입력", value=isinstance(base_cond, dict), key=K("split"))

    def col_sql(c: str) -> str:
        return f"{c} >= :win_start AND {c} < :win_end"

    def col_candidates(types: dict[str, str]) -> list[str]:
        """이 테이블의 컬럼을 적재 시각 컬럼 후보 순서로: 적재표시 컬럼 → 날짜/시간 타입·이름 → 나머지."""
        def rank(c: str) -> tuple:
            t = (types.get(c) or "").upper()
            datey = any(x in t for x in ("DATE", "TIME")) or c.endswith(("_DT", "_DATE", "_DTM", "_TIME", "_YMDHMS"))
            return (0 if c in markers else 1 if datey else 2, list(types).index(c))
        return sorted(types, key=rank)

    def cond_input(label: str, raw, k: str, types: dict[str, str]) -> str | None:
        cands = col_candidates(types)
        col_opt = {f"🕒 {c}  ({types.get(c) or '?'})": c for c in cands}
        tpl_opt = {f"📄 템플릿: {t}": t for t in tpl_names}
        opts = list(col_opt) + list(tpl_opt) + [CUSTOM]
        by_sql = {col_sql(c): o for o, c in col_opt.items()}
        if raw in cfg.templates:
            idx = opts.index(f"📄 템플릿: {raw}")
        elif raw and raw.strip() in by_sql:
            idx = opts.index(by_sql[raw.strip()])
        elif raw:
            idx = len(opts) - 1
        else:   # 새 등록: 적재표시 컬럼이 있으면 그 컬럼, 없으면 날짜 컬럼 첫 번째
            idx = 0 if cands else len(opts) - 1
        c1, c2 = st.columns([1, 2])
        choice = c1.selectbox(label, opts, index=idx, key=K(k + "_sel"),
                              help="🕒 이 테이블의 컬럼: 고르면 '컬럼 >= :win_start AND 컬럼 < :win_end' 조건이 됩니다 "
                                   "(적재 시각 컬럼과 날짜·시간 컬럼이 위쪽).\n\n"
                                   "📄 템플릿: 설정 파일의 load_conditions.\n\n"
                                   "직접 입력: 플래그 조건 등. 바인드 변수 :win_start, :win_end, :run_time 사용 가능")
        if choice == CUSTOM:
            v = c2.text_area("조건 (WHERE 절)", value=raw if raw and raw not in cfg.templates else "",
                             key=K(k + "_sql"), height=80,
                             placeholder="예: UPD_DT >= :win_start AND UPD_DT < :win_end AND IF_FLAG = 'Y'")
            return v.strip() or None
        if choice in col_opt:
            sql = col_sql(col_opt[choice])
            c2.code(sql, language="sql")
            return sql
        c2.code(cfg.templates[tpl_opt[choice]], language="sql")
        return tpl_opt[choice]

    if mode == "full":
        st.caption("전체 비교는 적재 조건 없이 테이블 전체(아래 공통 필터 범위)를 비교합니다.")
        cond = None
    elif split:
        cl = cond_input("기존 DB 조건", base_cond.get("legacy") if isinstance(base_cond, dict) else base_cond, "cl", ltype)
        cn = cond_input("신규 DB 조건", base_cond.get("new") if isinstance(base_cond, dict) else base_cond, "cn", ntype)
        cond = {"legacy": cl, "new": cn}
    else:
        cond = cond_input("조건", base_cond if not isinstance(base_cond, dict) else base_cond.get("legacy"), "c",
                          {c: ltype.get(c) or ntype.get(c) for c in all_cols if c in common})
    flt = st.text_input("공통 필터 (선택)", value=base.get("filter") or "", key=K("flt"),
                        placeholder="예: SALE_YMD >= TO_CHAR(:run_time - 7, 'YYYYMMDD')").strip() or None

    # ------------------------------------------------------------------ 5. 기타
    with st.expander("기타 옵션"):
        o2, o3 = st.columns(2)
        full_iv = o2.number_input("추가 전체 비교 주기 (분, 0=안 함)", 0, 100000,
                                  int(base.get("full_interval_minutes") or 0), key=K("fiv"),
                                  help="증분 검증으로는 보이지 않는 물리 삭제를 잡기 위한 주기적 전체 비교")
        maxd = o3.number_input("상세 차이 저장 최대 행", 10, 1_000_000, int(base.get("max_diff_rows", 1000)), key=K("maxd"))

    # ------------------------------------------------------------------ 결과 항목
    entry: dict = {"name": name}
    if desc:
        entry["description"] = desc
    if base.get("enabled") is False:      # 파일에 직접 적은 제외 설정은 유지 (켜기/끄기는 '자동 검증' 탭)
        entry["enabled"] = False
    entry["keys"] = keys
    if col_mode == "일부 컬럼 선택":
        entry["compare_columns"] = selected
    if presence:
        entry["presence_columns"] = presence
    entry["mode"] = mode
    entry["interval_minutes"] = int(interval)
    entry["time_from"] = t_from.strftime("%H:%M")
    entry["time_to"] = t_to.strftime("%H:%M")
    entry["times"] = sorted(times)
    entry["load_minutes"] = load_entry
    entry["lag_minutes"] = int(lag)
    if cond:
        entry["load_condition"] = cond
    if flt:
        entry["filter"] = flt
    if full_iv:
        entry["full_interval_minutes"] = int(full_iv)
    entry["max_diff_rows"] = int(maxd)

    errors = []
    if bad_sel or bad_extra:
        errors.append("위 오류를 먼저 수정하세요.")
    if col_mode == "일부 컬럼 선택" and not selected:
        errors.append("비교할 컬럼을 1개 이상 선택하세요.")
    try:
        rule = cfg.build_rule(entry)
    except ValueError as e:
        errors.append(str(e))
        rule = None

    # ------------------------------------------------------------------ 6. 조건 미리보기
    st.subheader("⑤ 조건 미리보기")
    if rule and times and mode != "full":
        from etl_tester.runner import window_for

        # 기본값: 검증 시각이 이미 지난(적재가 끝난) 가장 최근 인터페이스
        last_ws, _ = window_for(rule, datetime.now())
        slots_sorted = sorted(times)
        last_hhmm = f"{last_ws:%H:%M}"
        p1, p2, p3 = st.columns([1, 1, 1])
        d = p1.date_input("날짜", last_ws.date(), key=K("pv_d"))
        slot = p2.selectbox("인터페이스 시각", slots_sorted, key=K("pv_t"),
                            index=slots_sorted.index(last_hhmm) if last_hhmm in slots_sorted else 0,
                            format_func=lambda x: f"{x}  (가장 최근 완료)" if x == last_hhmm and d == last_ws.date() else x,
                            help="기본값은 적재 완료 시간(+추가 대기)이 지나 검증할 수 있는 가장 최근 인터페이스입니다.")
        ws = datetime.combine(d, parse_hhmm(slot))
        we = ws + timedelta(minutes=int(load))
        p3.markdown(f"<br>구간 **{ws:%m-%d %H:%M} ~ {we:%m-%d %H:%M}**", unsafe_allow_html=True)
        legacy, new = _sources(cfg_path, cfg)
        # :run_time 은 실제 검증 시각(구간 끝 + 대기시간) 기준
        w = {"win_start": ws, "win_end": we, "run_time": we + timedelta(minutes=int(lag))}
        clicked = st.button("양쪽 DB 건수 조회", key=K("pv"))
        r1, r2 = st.columns(2)
        for col, src, c in ((r1, legacy, rule.legacy_condition), (r2, new, rule.new_condition)):
            label = "기존 DB" if src is legacy else "신규 DB"
            if clicked:
                try:
                    col.metric(label, f"{src.count(name, [c, rule.filter], w):,}건")
                except Exception as e:  # noqa: BLE001
                    col.error(f"{src.label}: {e}")
            else:
                col.markdown(f"**{label}**")
            col.code(src.preview_count_sql(name, [c, rule.filter], w), language="sql")
        st.caption("쿼리는 바인드 변수(:win_start, :win_end, :run_time)를 선택한 구간의 실제 값으로 바꿔 보여 줍니다. "
                   "그대로 복사해 SQL 도구에서 실행할 수 있습니다.")
    elif mode == "full":
        st.caption("전체 비교는 적재 조건이 없어 미리보기를 제공하지 않습니다.")
    else:
        st.caption("인터페이스 시각을 하나 이상 선택하고 위 오류를 해결하면 조회할 수 있습니다.")

    # ------------------------------------------------------------------ 7. 저장
    st.subheader("⑥ 저장")
    with st.expander("저장될 설정 (YAML)"):
        shown = dict(entry)
        if len(shown["times"]) > 12:
            shown["times"] = shown["times"][:6] + [f"... 총 {len(times)}개"]
        st.code(yaml.safe_dump({"tables": [shown]}, allow_unicode=True, sort_keys=False, width=1000), language="yaml")
    for e in errors:
        st.error(e)
    if not times:
        st.error("인터페이스 시각을 하나 이상 선택하세요.")

    s1, s2, _ = st.columns([1, 1, 3])
    if s1.button("💾 저장", type="primary", disabled=bool(errors) or not times, key=K("save")):
        cfg.tables_dir.mkdir(parents=True, exist_ok=True)
        path = cfg.tables_dir / f"{name}.yaml"
        header = f"# 테이블 등록 화면에서 저장 ({datetime.now():%Y-%m-%d %H:%M})\n"
        path.write_text(header + yaml.safe_dump({"tables": [entry]}, allow_unicode=True, sort_keys=False, width=1000),
                        encoding="utf-8")
        if editing and pick != name:
            old = cfg.tables_dir / f"{pick}.yaml"
            if old.exists() and old != path:
                old.unlink()
        on_saved(f"{name} 저장 완료 → {path}")

    if editing:
        confirm = s2.checkbox("삭제 확인", key=K("delc"))
        if s2.button("🗑️ 삭제", disabled=not confirm, key=K("del")):
            Path(cfg.find(pick).source).unlink(missing_ok=True)
            on_saved(f"{pick} 삭제 완료 (검증 이력은 유지됨)")
