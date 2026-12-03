"""표(st.dataframe) 위에 붙이는 컬럼 필터.

st.dataframe 은 정렬만 되고 컬럼 필터가 없어서, 컬럼을 고르면 컬럼 타입에 맞는 조건 입력을 보여 준다.
  - 값 종류가 적은 컬럼: 값 선택 (여러 개)
  - 문자열: 포함 검색 (쉼표로 여러 단어 = 하나라도 포함, 앞에 ! = 제외)
  - 숫자: 최소 ~ 최대
  - 날짜/시각: 기간
"""
from __future__ import annotations

import hashlib

import pandas as pd
import streamlit as st

MAX_CHOICES = 30   # 고유값이 이 개수 이하면 값 선택, 넘으면 포함 검색


def _kind(s: pd.Series) -> str:
    if pd.api.types.is_bool_dtype(s):
        return "choice"
    if pd.api.types.is_datetime64_any_dtype(s):
        return "datetime"
    if pd.api.types.is_numeric_dtype(s):
        return "number" if s.nunique(dropna=True) > MAX_CHOICES else "choice"
    return "choice" if s.astype("string").nunique(dropna=True) <= MAX_CHOICES else "text"


def _text_mask(s: pd.Series, query: str) -> pd.Series:
    words = [w.strip() for w in query.split(",") if w.strip()]
    inc = [w for w in words if not w.startswith("!")]
    exc = [w[1:] for w in words if w.startswith("!") and len(w) > 1]
    txt = s.astype("string").fillna("")
    mask = pd.Series(True, index=s.index)
    if inc:
        m = pd.Series(False, index=s.index)
        for w in inc:
            m |= txt.str.contains(w, case=False, regex=False)
        mask &= m
    for w in exc:
        mask &= ~txt.str.contains(w, case=False, regex=False)
    return mask


def filter_df(df: pd.DataFrame, key: str, columns: list[str] | None = None, inline: bool = False) -> pd.DataFrame:
    """필터 UI 를 그리고 필터된 DataFrame 을 돌려준다 (인덱스는 원본 그대로 유지).

    inline=True: 접는 영역(expander) 대신 테두리 상자로 그린다 (expander 안에서 쓸 때. expander 는 중첩 불가)
    """
    cols = [c for c in (columns or list(df.columns)) if c in df.columns]
    picked = st.session_state.get(f"{key}_cols", [])
    active = [c for c in picked if c in cols]
    label = f"🔽 컬럼 필터{f' ({len(active)})' if active else ''}"
    out = df
    box = st.container(border=True) if inline else st.expander(label, expanded=bool(active))
    with box:
        if inline:
            st.markdown(f"**{label}**")
        top1, top2 = st.columns([6, 1], vertical_alignment="bottom")
        chosen = top1.multiselect("필터할 컬럼", cols, key=f"{key}_cols", placeholder="컬럼을 고르세요")
        if top2.button("초기화", key=f"{key}_reset", width="stretch", disabled=not chosen):
            for k in [k for k in st.session_state if str(k).startswith(f"{key}_")]:
                del st.session_state[k]
            st.rerun()
        if chosen:
            grid = st.columns(min(3, len(chosen)))
            for i, c in enumerate(chosen):
                s = df[c]
                kind = _kind(s)
                k = f"{key}_v_{hashlib.md5(c.encode()).hexdigest()[:8]}"
                with grid[i % len(grid)]:
                    if kind == "choice":
                        vals = s.astype("string").fillna("(빈 값)")
                        opts = sorted(vals.unique(), key=str)
                        sel = st.multiselect(c, opts, key=k, placeholder="전체")
                        if sel:
                            out = out[vals.loc[out.index].isin(sel)]
                    elif kind == "text":
                        q = st.text_input(c, key=k, placeholder="포함 검색 · 쉼표=여러 단어 · !단어=제외")
                        if q.strip():
                            out = out[_text_mask(s.loc[out.index], q)]
                    elif kind == "number":
                        if s.dropna().empty:
                            st.caption(f"{c}: 값 없음")
                            continue
                        lo, hi = float(s.min()), float(s.max())
                        a, b = st.columns(2)
                        vmin = a.number_input(f"{c} 최소", value=lo, key=f"{k}_lo")
                        vmax = b.number_input(f"{c} 최대", value=hi, key=f"{k}_hi")
                        if vmin > lo or vmax < hi:
                            x = s.loc[out.index]
                            out = out[(x >= vmin) & (x <= vmax)]
                    else:  # datetime
                        lo, hi = s.min(), s.max()
                        if pd.isna(lo):
                            st.caption(f"{c}: 값 없음")
                            continue
                        rng = st.date_input(c, (lo.date(), hi.date()), key=k)
                        if isinstance(rng, (list, tuple)) and len(rng) == 2:
                            d1, d2 = pd.Timestamp(rng[0]), pd.Timestamp(rng[1]) + pd.Timedelta(days=1)
                            if d1 > lo.normalize() or d2 <= hi:
                                x = s.loc[out.index]
                                out = out[(x >= d1) & (x < d2)]
            st.caption(f"표시 {len(out):,} / 전체 {len(df):,}건")
    return out


def signature(df: pd.DataFrame) -> str:
    """필터 결과가 바뀌면 표의 선택을 초기화하기 위한 key 조각."""
    return hashlib.md5(pd.util.hash_pandas_object(df.index, index=False).values.tobytes()).hexdigest()[:8]
