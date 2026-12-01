"""설정 파일(YAML) 로딩.

config.yaml 구조는 config/config.example.yaml 참고.
비밀번호 등은 ${ENV_VAR} 형태로 환경변수에서 치환된다.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path

import yaml

_ENV_RE = re.compile(r"\$\{(\w+)\}")

VALID_MODES = ("incremental", "full", "count")


def _expand_env(value):
    if isinstance(value, str):
        return _ENV_RE.sub(lambda m: os.environ.get(m.group(1), ""), value)
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env(v) for v in value]
    return value


@dataclass(frozen=True)
class Normalize:
    """두 DB 값 비교 전 적용하는 정규화 규칙."""

    # 기본값 = 엄격 비교 (공백·소수점·시간 정밀도 차이 모두 불일치로 판정)
    # 특정 테이블에서 의도적으로 완화해야 할 때만 table.normalize 로 켠다.
    strip_strings: bool = False         # True: CHAR 패딩/앞뒤 공백 무시
    empty_string_as_null: bool = False  # True: '' 과 NULL 동일 취급
    float_precision: int | None = None  # 정수: 해당 소수 자릿수로 반올림 후 비교 / None: 원값 그대로
    datetime_precision: str = "micro"   # micro | seconds | minutes | days
    case_insensitive: bool = False      # True: 문자열 대소문자 무시


@dataclass(frozen=True)
class Connection:
    url: object            # str 또는 sqlalchemy.engine.URL
    schema: str | None = None


def _build_url(label: str, c: dict):
    """접속 정보 → SQLAlchemy URL.

    url 한 줄로 쓰거나, host/port/user/password/service_name(또는 sid) 를 항목별로 쓴다.
    항목별로 쓰면 비밀번호에 @ : / # % 같은 특수문자가 있어도 자동 처리된다.
    """
    if c.get("url"):
        return c["url"]
    from sqlalchemy.engine import URL

    missing = [k for k in ("host", "user") if not c.get(k)]
    if missing:
        raise ValueError(f"connections.{label}: url 또는 {missing} 항목이 필요함")
    if c.get("service_name") and c.get("sid"):
        raise ValueError(f"connections.{label}: service_name 과 sid 중 하나만 지정")
    query = {"service_name": str(c["service_name"])} if c.get("service_name") else {}
    return URL.create(
        drivername=c.get("driver", "oracle+oracledb"),
        username=str(c["user"]),
        password=None if c.get("password") is None else str(c["password"]),
        host=str(c["host"]),
        port=int(c.get("port", 1521)),
        database=str(c.get("sid") or c.get("database") or "") or None,
        query=query,
    )


@dataclass(frozen=True)
class TableRule:
    name: str
    keys: tuple[str, ...]
    mode: str = "incremental"
    interval_minutes: int = 60
    anchor: str = "00:00"             # 윈도우 기준 시각 (일배치 02:00 기준 등)
    lag_minutes: int = 5              # 윈도우 종료 후 추가 대기시간
    load_minutes: int | None = None   # 적재 완료 시간: 윈도우 = [주기 시작, 주기 시작 + load_minutes)
                                      # 다음 적재 시작 전(조용한 구간)에 검증하기 위함. None = 주기 전체
    legacy_condition: str | None = None
    new_condition: str | None = None
    filter: str | None = None         # 양쪽 공통 추가 조건 (모든 모드)
    compare_columns: tuple[str, ...] | None = None
    exclude_columns: tuple[str, ...] = ()
    full_interval_minutes: int | None = None  # incremental 테이블의 주기적 전체비교
    max_diff_rows: int = 1000
    normalize: Normalize = field(default_factory=Normalize)
    enabled: bool = True
    description: str = ""


@dataclass
class AppConfig:
    legacy: Connection
    new: Connection
    result_db: Path
    tables: list[TableRule]
    oracle_client_lib: str | None = None
    base_dir: Path = Path(".")
    path: Path | None = None
    defaults: dict = field(default_factory=dict)
    templates: dict[str, str] = field(default_factory=dict)

    def find(self, name: str) -> TableRule | None:
        for t in self.tables:
            if t.name.upper() == name.strip().upper():
                return t
        return None

    def table(self, name: str) -> TableRule:
        t = self.find(name)
        if t is None:
            raise KeyError(f"설정에 없는 테이블: {name}")
        return t

    def build_rule(self, t: dict) -> TableRule:
        """tables 항목(dict) → TableRule. 설정 파일 로딩과 임시 실행(설정에 없는 테이블)에 공통 사용."""
        defaults, templates = self.defaults, self.templates
        cond = t.get("load_condition")
        if isinstance(cond, dict):
            legacy_cond = _resolve_condition(cond.get("legacy"), templates)
            new_cond = _resolve_condition(cond.get("new"), templates)
        else:
            legacy_cond = new_cond = _resolve_condition(cond, templates)

        norm = Normalize(**(defaults.get("normalize") or {}))
        if t.get("normalize"):
            norm = replace(norm, **t["normalize"])

        mode = t.get("mode", defaults.get("mode", "incremental"))
        if mode not in VALID_MODES:
            raise ValueError(f"{t['name']}: mode 는 {VALID_MODES} 중 하나여야 함 (입력: {mode})")
        if mode == "incremental" and not (legacy_cond and new_cond):
            raise ValueError(f"{t['name']}: incremental 모드는 load_condition 이 필요함")

        interval = int(t.get("interval_minutes", defaults.get("interval_minutes", 60)))
        load = t.get("load_minutes", defaults.get("load_minutes"))
        load = int(load) if load not in (None, "") else None
        # load_minutes 를 쓰면 "적재 완료 후 즉시" 가 기본 (defaults.lag_minutes 는 적용하지 않음)
        lag = int(t.get("lag_minutes", 0 if load else defaults.get("lag_minutes", 5)))
        if load is not None:
            if load <= 0 or load > interval:
                raise ValueError(f"{t['name']}: load_minutes({load}) 는 1 ~ interval_minutes({interval}) 사이여야 함")
            if load < interval and load + lag >= interval:
                raise ValueError(
                    f"{t['name']}: load_minutes({load}) + lag_minutes({lag}) 가 주기({interval}분) 이상이면 "
                    f"다음 적재가 시작된 뒤에 검증하게 됨 → lag_minutes 를 {interval - load - 1} 이하로 설정")

        compare_cols = t.get("compare_columns")
        return TableRule(
            name=str(t["name"]).strip().upper(),
            keys=_upper_list(t.get("keys")),
            mode=mode,
            interval_minutes=interval,
            anchor=str(t.get("anchor", defaults.get("anchor", "00:00"))),
            lag_minutes=lag,
            load_minutes=load,
            legacy_condition=legacy_cond,
            new_condition=new_cond,
            filter=t.get("filter"),
            compare_columns=_upper_list(compare_cols) if compare_cols else None,
            exclude_columns=_upper_list(defaults.get("exclude_columns")) + _upper_list(t.get("exclude_columns")),
            full_interval_minutes=t.get("full_interval_minutes"),
            max_diff_rows=int(t.get("max_diff_rows", defaults.get("max_diff_rows", 1000))),
            normalize=norm,
            enabled=bool(t.get("enabled", True)),
            description=t.get("description", ""),
        )


def _upper_list(v) -> tuple[str, ...]:
    if v is None:
        return ()
    if isinstance(v, str):
        v = [x for x in v.split(",") if x.strip()]
    return tuple(str(x).strip().upper() for x in v)


def _resolve_condition(raw, templates: dict[str, str]) -> str | None:
    if raw is None:
        return None
    raw = str(raw).strip()
    return templates.get(raw, raw)


def load_config(path: str | Path) -> AppConfig:
    path = Path(path).resolve()
    base_dir = path.parent
    raw = path.read_text(encoding="utf-8").replace("${CONFIG_DIR}", base_dir.as_posix())
    data = _expand_env(yaml.safe_load(raw))

    conns = data["connections"]
    legacy = Connection(_build_url("legacy", conns["legacy"]), conns["legacy"].get("schema"))
    new = Connection(_build_url("new", conns["new"]), conns["new"].get("schema"))

    result_db = Path(data.get("result_db", "results/etl_results.db"))
    if not result_db.is_absolute():
        result_db = (base_dir / result_db).resolve()

    cfg = AppConfig(
        legacy=legacy,
        new=new,
        result_db=result_db,
        tables=[],
        oracle_client_lib=data.get("oracle_client_lib"),
        base_dir=base_dir,
        path=path,
        defaults=data.get("defaults", {}) or {},
        templates={k: str(v).strip() for k, v in (data.get("load_conditions") or {}).items()},
    )
    entries = list(data.get("tables") or [])
    for pattern in data.get("table_files") or []:
        files = sorted(base_dir.glob(pattern))
        if not files and not any(ch in pattern for ch in "*?["):
            raise FileNotFoundError(f"table_files 의 파일이 없음: {base_dir / pattern}")
        for f in files:
            extra = _expand_env(yaml.safe_load(f.read_text(encoding="utf-8"))) or []
            entries += extra.get("tables") or [] if isinstance(extra, dict) else extra

    seen = set()
    for t in entries:
        rule = cfg.build_rule(t)
        if rule.name in seen:
            raise ValueError(f"tables 에 {rule.name} 이(가) 중복 정의됨")
        seen.add(rule.name)
        cfg.tables.append(rule)
    return cfg
