# ETL 검증 자동화 (기존 ETL ↔ 신규 ETL)

같은 원천에서 데이터를 읽어 **기존 ETL DB**와 **신규 ETL DB**에 각각 적재한 결과를 테이블 단위로 비교합니다.
누락, 값 변경, 중복, 삭제 누락을 찾아 결과를 저장하고 대시보드로 보여줍니다.

```
기존 ETL DB ─┐
             ├─▶ 비교 엔진 (etl_tester) ─▶ results/etl_results.db ─▶ 대시보드 (Streamlit)
신규 ETL DB ─┘     · 적재주기마다 자동 실행 (schedule)
                  · 수동/기간 재검증 (run / backfill)
```

## 빠른 시작 (데모)

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python demo/make_demo.py                       # 샘플 legacy.db / new.db 생성
.venv/bin/python -m etl_tester -c demo/config.demo.yaml backfill \
    --table TB_ORDER --table TB_ORDER_ITEM --table TB_EVENT_LOG \
    --start "$(date -v-6H '+%Y-%m-%d %H:00')" --end "$(date '+%Y-%m-%d %H:%M')"
.venv/bin/python -m etl_tester -c demo/config.demo.yaml run --table TB_CUSTOMER --mode full
.venv/bin/streamlit run dashboard/app.py -- --config demo/config.demo.yaml
```

## 실제 환경 적용

1. `cp config/config.example.yaml config/config.yaml` 후 DB 접속 정보와 테이블 목록을 작성합니다.
2. 접속 정보는 `host`, `port`, `service_name`(또는 `sid`), `user`, `password`를 항목별로 씁니다.
   이렇게 쓰면 비밀번호에 `@ : / # %`가 있어도 그대로 동작합니다.
   비밀번호는 환경변수로 넣는 것을 권장합니다: `export LEGACY_DB_PW='p@ssword' NEW_DB_PW='...'`
   (셸에서는 작은따옴표로 감싸야 특수문자가 해석되지 않습니다.)
   - `service_name`은 DB 이름(DB_NAME)과 다를 수 있습니다. `tnsnames.ora`의 `SERVICE_NAME`이나 SQL Developer/DBeaver/Toad 접속 설정의 "서비스 이름"을 쓰면 됩니다.
   - 접속된 세션에서 확인: `SELECT SYS_CONTEXT('USERENV','SERVICE_NAME') FROM DUAL;`
3. 접속 확인: `python -m etl_tester check-conn`
4. 테이블 1개 시험: `python -m etl_tester run --table TB_ORDER`
   - **설정에 없는 테이블도 바로 실행됩니다.** DB 카탈로그에서 PK를 키로 잡고, `IF_DATE` → `INTERFACE_DATE` → `IF_FLAG` 순서로 적재 판별 컬럼을 고릅니다. 사용한 설정은 화면에 출력됩니다.
   - 직접 지정할 수도 있습니다: `run --table TB_X --keys ORDER_ID,LINE_NO --condition "UPD_DT >= :win_start AND UPD_DT < :win_end"`
   - 적재 판별 컬럼이 없는 테이블은 `--mode full` 또는 `--mode count`로 실행합니다.
   - 테이블 설정 일괄 생성: `python -m etl_tester discover 'TB_%' -o config/tables/auto.yaml`
     → 주석으로 표시된 경고(PK 없음, 컬럼 차이, 주기 기본값)를 검토하고, `table_files`에 등록하면 상시 검증 대상이 됩니다.
5. 상시 실행: 대시보드의 **⏱️ 자동 검증** 탭에서 켭니다. 명령으로 띄우려면 `nohup python -m etl_tester schedule &` (또는 서비스 등록)
6. 대시보드: `streamlit run dashboard/app.py -- --config config/config.yaml` (기본 포트 8501)

> Oracle 11g 이하라서 thin 모드로 접속되지 않으면 `oracle_client_lib`에 Instant Client 경로를 지정합니다.
> 접속은 SQLAlchemy URL 방식이라 PostgreSQL, MySQL, ODBC(Tibero 등)도 드라이버만 설치하면 쓸 수 있습니다.

## 자동 검증 켜기/끄기

대시보드의 **⏱️ 자동 검증** 탭에서 관리합니다. 등록한 인터페이스 시각마다 검증 구간(`시각 ~ 시각+적재 완료 시간`)이 끝나면 자동으로 검증합니다.

- **자동 검증 전체:** 켜면 스케줄러가 없을 때 백그라운드로 띄웁니다. 대시보드를 꺼도 스케줄러는 계속 돕니다. 끄면 스케줄러는 남아 있지만 검증하지 않고 대기합니다.
- **테이블별:** 표의 `자동 검증` 체크로 테이블마다 켜고 끕니다. 다음 검증 예정 시각과 마지막 자동 검증 결과도 표시됩니다.
- 켜고 끈 상태는 결과 DB에 저장되고, 스케줄러가 10초 안에 반영합니다. 재시작은 필요 없습니다.
- **다시 켜면 켠 이후 구간부터 검증합니다.** 꺼져 있던 동안의 구간은 이후 적재로 값이 덮어써졌을 수 있어 자동으로 따라잡지 않습니다. 필요하면 수동 실행이나 `backfill`로 확인합니다.
- **스케줄러 종료** 버튼은 프로세스를 끝냅니다(진행 중인 검증은 마치고 종료). 스케줄러는 하나만 돌 수 있고, 이미 돌고 있으면 새로 띄운 것은 바로 종료됩니다.
- 설정 파일에 `enabled: false`로 적은 테이블은 화면에서 켤 수 없습니다.
- 로그: `<결과 DB 폴더>/logs/etl_tester.log`, 시작 오류는 `scheduler_console.log`

## 테이블 등록 화면

대시보드의 **🗂️ 테이블 등록** 탭에서 테이블을 등록하고 수정합니다. 저장하면 `<설정 폴더>/tables/<테이블명>.yaml`이 생깁니다. 상시 실행 중인 `schedule`이 10초 안에 이 파일을 다시 읽어서 반영하므로 재시작할 필요가 없습니다.

1. **테이블:** 테이블명을 입력하면 두 DB에서 컬럼과 타입, PK를 읽어옵니다. 한쪽에만 있는 컬럼과 타입이 다른 컬럼도 표시합니다.
2. **비교 키와 비교 컬럼:** 키를 체크합니다. 비교 컬럼은 둘 중 하나를 고릅니다.
   - **전체 컬럼:** 적재 표시 컬럼은 빼고, 나중에 추가되는 컬럼도 자동으로 포함합니다.
   - **일부 컬럼 선택:** 신규 ETL이 일부 필드만 적재할 때 씁니다. 체크한 컬럼만 조회하고 비교합니다.
3. **인터페이스 일정**
   - 주기와 운영 시작·종료 시각을 넣으면 인터페이스 시각 목록이 쭉 나열됩니다. 실제로 도는 시각만 `사용`에 체크합니다.
   - 주기에 맞지 않는 시각은 "시각 직접 추가"에 `02:30, 14:05`처럼 입력합니다.
   - **적재 완료 시간(분):** 인터페이스 시작 시각을 포함해 몇 분 뒤까지를 이번 적재분으로 볼지 정합니다.
     예: 10:00 인터페이스에 7분이면 검증 구간은 `10:00 ≤ 적재시각 < 10:07`이고, **10:07에 검증을 실행**합니다.
   - 목록에는 시각마다 검증 구간과 실행 시각이 표시됩니다. 구간이 다음 인터페이스와 겹치면 저장되지 않습니다.
   - 자정을 넘기는 운영 시간(예: 22:00~06:00)도 됩니다.
4. **적재 판별 조건:** 템플릿을 고르거나 WHERE 절을 직접 입력합니다. 기존 DB와 신규 DB의 조건을 따로 줄 수도 있습니다.
5. **조건 미리보기:** 날짜와 인터페이스 시각을 고르면 양쪽 DB의 대상 건수와 실제 SQL을 보여 줍니다. SQL의 `:win_start`, `:win_end`, `:run_time`은 실제 값으로 바꿔 보여 주므로 그대로 복사해 SQL 도구에서 실행할 수 있습니다.
6. **저장 / 삭제:** 저장될 YAML을 미리 볼 수 있습니다. 삭제해도 검증 이력은 남습니다.

> `config.yaml`의 `tables:`에 직접 적은 테이블은 화면에서 읽기 전용입니다. 화면에서 관리하려면 파일에서 지우고 화면에서 다시 등록하세요.
> 등록 파일 하나에 오류가 있으면 그 테이블만 빠지고 나머지 검증은 계속됩니다. 오류는 대시보드 사이드바와 로그에 표시됩니다.

## 검증 방식

### 모드
| mode | 대상 | 잡아내는 것 | 용도 |
|---|---|---|---|
| `incremental` | 적재 조건에 걸린 행 (이번 주기 적재분) | 누락, 값 변경, 신규에만 존재, 키 중복, 적재 누락 | 10분~1시간 주기 테이블의 기본 검증 |
| `full` | 테이블 전체 (또는 `filter` 범위) | 위 항목 + **물리 삭제 불일치** | 일 1회 전체 점검, 마스터성 테이블 |
| `count` | 건수 | 건수 차이 | 대용량, 키 없는 로그 테이블 |

### incremental 비교 알고리즘
1. 기존 DB와 신규 DB에서 각각 `load_condition`(예: `IF_DATE`가 윈도우 안)에 해당하는 행을 조회합니다.
2. 한쪽 윈도우에만 나타난 키는 상대 DB에서 **적재 조건 없이 키로 다시 조회**합니다.
   그래서 덮어쓰기(upsert)로 적재 시각이 조금 어긋나도 값 비교는 정확합니다.
3. 키 기준으로 판정합니다.

| 판정 | 의미 | 결과 |
|---|---|---|
| `MISSING_IN_NEW` | 기존에는 있는데 신규에 없음 | ❌ FAIL |
| `EXTRA_IN_NEW` | 신규에만 있음 (delete & insert 때 삭제 누락 등) | ❌ FAIL |
| `VALUE_DIFF` | 양쪽에 있지만 값이 다름 (컬럼 단위로 기존 값/신규 값 기록) | ❌ FAIL |
| `DUP_KEY` | 한쪽에 같은 키가 2건 이상 | ❌ FAIL |
| `SCHEMA_DIFF` | 한쪽에만 있는 컬럼 | ❌ FAIL |
| `LOAD_ONLY_LEGACY` / `LOAD_ONLY_NEW` | 값은 같지만 이번 주기에 한쪽만 적재(갱신)함 | ⚠️ WARN |

- 적재 방식(덮어쓰기, 신규 삽입, delete & insert)과 상관없이 **결과 상태**를 비교하므로 세 경우 모두 같은 로직으로 처리됩니다.
- `IF_FLAG`, `IF_DATE`, `INTERFACE_DATE`처럼 ETL마다 당연히 다른 컬럼은 `exclude_columns`로 비교에서 뺍니다.
- **기본은 엄격 비교입니다.** 앞뒤/내부 공백, `''`과 NULL, 소수점 끝자리, 마이크로초, 대소문자가 하나라도 다르면 `VALUE_DIFF`입니다.
  - 값 불일치에는 원인 설명이 붙습니다: `뒤 공백 차이`, `소수점 차이 (+0.001)`, `빈문자열('') ↔ NULL`, `시간 차이`, `타입 차이` 등.
  - 대시보드는 공백을 `␣`, 탭을 `⇥`, 개행을 `↵`로 보여 줍니다. CSV는 원본 값 그대로 내려받습니다.
  - Oracle NUMBER는 float가 아닌 Decimal로 읽어서 소수점 끝자리 손실 없이 비교합니다.
  - 합의된 예외가 있는 테이블만 `normalize`로 완화합니다 (`strip_strings`, `empty_string_as_null`, `float_precision`, `datetime_precision`, `case_insensitive`).
  - 숫자는 값으로 비교합니다. NUMBER 컬럼의 `1.5`와 `1.50`은 같은 값입니다. 문자 컬럼의 `'1.5'`와 `'1.50'`은 다른 값입니다.

### 적재 판별 조건 커스터마이징
`load_condition`에는 WHERE 절 조각을 그대로 쓰며, 바인드 변수 `:win_start`, `:win_end`, `:run_time`을 쓸 수 있습니다.
- 템플릿 이름 (`if_date`, `if_flag` …) 또는 직접 쓴 SQL
- 두 DB의 표시 방식이 다르면 `load_condition: {legacy: "...", new: "..."}`
- `filter`: 양쪽 공통 범위 제한 (예: 최근 7일 파티션만 full 비교)

### 윈도우와 스케줄 (`:win_start`, `:win_end`)
- 주기는 `anchor` 시각을 기준으로 `interval_minutes` 단위로 나뉩니다. 예: 10분 주기면 10:00, 10:10, 10:20 …
- **`load_minutes`(적재 완료 시간)를 지정하면** 구간은 `[주기 시작, 주기 시작 + load_minutes)`이고, 적재가 끝난 직후 **다음 적재가 시작되기 전에** 검증합니다.
  ```
  10분 주기, load_minutes: 7
  10:00 ──적재── 10:07 ──검증(조용한 구간)── 10:10 다음 적재 시작
  :win_start = 10:00, :win_end = 10:07
  ```
  - 다음 적재가 돌기 시작하면 덮어쓰기 때문에 값이 바뀌거나 한쪽만 먼저 반영돼 거짓 불일치가 생깁니다. 이를 피하기 위한 설정입니다.
  - `lag_minutes`는 적재 완료 후 추가로 기다리는 시간이고 기본값은 0입니다. `load_minutes + lag_minutes`가 주기 이상이면 설정 오류로 막습니다.
  - 검증이 다음 적재 시작 이후에 끝나면, 즉 늦게 시작했거나 조회가 오래 걸리면 결과 메시지에 "다음 적재 영향 가능"이 표시됩니다.
- **`times`(인터페이스 시각 목록):** 등록 화면에서 저장하면 이 형식이 됩니다. 나열한 시각마다 `[시각, 시각 + load_minutes)` 구간을 검증합니다. 이때 `load_minutes`는 꼭 있어야 합니다.
  ```yaml
  times: ['10:00', '10:10', '10:20', '14:05']
  load_minutes: 7
  ```
- `load_minutes`가 없으면 구간은 주기 전체이고, 끝나고 `lag_minutes`(기본 5분)가 지나면 검증합니다. 일배치처럼 다음 적재까지 여유가 큰 테이블에 씁니다.
- `schedule`은 놓친 윈도우를 테이블당 최대 3개까지 따라잡습니다. 결과는 `trigger=schedule`로 기록됩니다.

## 주의사항 (검증 결과 해석)
- **지난 윈도우 재검증의 한계:** 덮어쓰기 방식은 `IF_DATE`가 최신 시각으로 바뀝니다.
  그래서 몇 시간 뒤 `backfill`로 과거 윈도우를 다시 보면, 그 사이 한쪽만 다시 적재된 행이 `LOAD_ONLY_*` 경고로 보일 수 있습니다.
  실시간(schedule) 검증 결과가 기준입니다.
- **경계 시각:** 기존은 10:09:59에, 신규는 10:10:01에 적재하면 서로 다른 윈도우에 들어갑니다.
  값 비교는 2단계 재조회 덕분에 정상이지만 `LOAD_ONLY_*` 경고가 날 수 있습니다. 이런 경고가 반복되는 테이블은 `lag_minutes`와 `anchor`를 조정합니다.
- **물리 삭제:** 삭제된 행은 적재 조건에 걸리지 않으므로 incremental 모드로는 보이지 않습니다. `full_interval_minutes`로 주기적인 full 검증을 함께 켭니다.
- **대용량 full 비교:** 양쪽 데이터를 메모리에 올립니다. 수천만 건 테이블은 `filter`로 범위를 나누거나 `compare_columns`로 컬럼을 줄입니다.

## 구성
```
etl_tester/      config.py (설정) · db.py (DB 조회) · compare.py (비교/판정) · runner.py (실행·스케줄) · store.py (결과 저장)
dashboard/app.py Streamlit 대시보드 (현황 · 상태맵 · 추이 · 실행 이력/상세 diff · 실행 쿼리 · CSV 다운로드 · 수동 실행)
config/          config.example.yaml (Oracle 예시)
demo/            샘플 DB 생성기와 데모 설정
```
