"""데모용 legacy.db / new.db (SQLite) 생성.

실제 회사 DB 없이 검증 로직과 대시보드를 확인하기 위한 샘플이다.
의도적으로 심어둔 차이:
  TB_ORDER       누락 / 값 변경 / 신규에만 존재 / 신규 ETL 미적재(값 동일) / 공백·소수점 차이(불일치로 검출되어야 함)
  TB_CUSTOMER    IF_FLAG='Y' 방식, 등급 값 차이 1건
  TB_ORDER_ITEM  delete & insert 방식, 신규 ETL 이 삭제하지 않은 라인 1건
  TB_EVENT_LOG   키 없는 테이블, 건수 비교
"""
from __future__ import annotations

import random
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).parent
F = "%Y-%m-%d %H:%M:%S.%f"
random.seed(7)

DDL = """
CREATE TABLE TB_ORDER (ORDER_ID INTEGER, CUST_ID INTEGER, AMOUNT NUMERIC, STATUS CHAR(10),
                       ORDER_DT TEXT, IF_DATE TEXT);
CREATE TABLE TB_CUSTOMER (CUST_ID INTEGER, CUST_NM TEXT, GRADE TEXT, IF_FLAG TEXT, IF_DATE TEXT);
CREATE TABLE TB_ORDER_ITEM (ORDER_ID INTEGER, LINE_NO INTEGER, ITEM_CD TEXT, QTY INTEGER, PRICE NUMERIC,
                            INTERFACE_DATE TEXT);
CREATE TABLE TB_EVENT_LOG (EVENT_TYPE TEXT, EVENT_MSG TEXT, LOG_DT TEXT);
"""


def main() -> None:
    now = datetime.now().replace(second=0, microsecond=0)
    t0 = now.replace(minute=now.minute - now.minute % 10) - timedelta(hours=6)

    dbs = {}
    for name in ("legacy", "new"):
        p = HERE / f"{name}.db"
        p.unlink(missing_ok=True)
        c = sqlite3.connect(p)
        c.executescript(DDL)
        dbs[name] = c
    L, N = dbs["legacy"], dbs["new"]

    def both(sql, lrow, nrow=None):
        L.execute(sql, lrow)
        if nrow is not False:
            N.execute(sql, nrow if nrow is not None else lrow)

    # ---------------- TB_ORDER : 10분 주기, IF_DATE ----------------
    order_id = 1000
    orders = []
    for w in range(36):
        ws = t0 + timedelta(minutes=10 * w)
        for _ in range(random.randint(30, 60)):
            order_id += 1
            row = [order_id, random.randint(1, 300), round(random.uniform(1000, 90000), 2),
                   random.choice(["ORDERED", "PAID", "SHIPPED"]), (ws - timedelta(minutes=3)).strftime(F)]
            orders.append((w, row))
            l_if = (ws + timedelta(minutes=2, seconds=random.randint(0, 50))).strftime(F)
            n_if = (ws + timedelta(minutes=5, seconds=random.randint(0, 50))).strftime(F)
            nrow = list(row)
            if w == 30 and order_id % 7 == 0:          # 누락
                both("INSERT INTO TB_ORDER VALUES (?,?,?,?,?,?)", row + [l_if], False)
                continue
            if w in (12, 31) and order_id % 9 == 0:     # 값 변경 (금액 반올림 오류)
                nrow[2] = round(nrow[2] * 1.1, 0)
            if w == 33 and order_id % 5 == 0:           # 상태 코드 매핑 오류
                nrow[3] = "PAYED"
            if w == 20 and order_id % 6 == 0:           # 뒤 공백 (CHAR 패딩) → 불일치
                nrow[3] = nrow[3] + "   "
            if w == 21 and order_id % 6 == 0:           # 소수점 끝자리 → 불일치
                nrow[2] = round(nrow[2] + 0.001, 3)
            both("INSERT INTO TB_ORDER VALUES (?,?,?,?,?,?)", row + [l_if], nrow + [n_if])
        if w == 31:                                     # 신규에만 존재
            N.execute("INSERT INTO TB_ORDER VALUES (?,?,?,?,?,?)",
                      (999999, 1, 500, "ORDERED", ws.strftime(F), (ws + timedelta(minutes=5)).strftime(F)))
        # 갱신(upsert): 이전 주문 일부 상태변경 → 양쪽 모두 재적재
        for _, prev in random.sample(orders, 5):
            upd_l = (ws + timedelta(minutes=2)).strftime(F)
            upd_n = (ws + timedelta(minutes=5)).strftime(F)
            L.execute("UPDATE TB_ORDER SET STATUS='SHIPPED', IF_DATE=? WHERE ORDER_ID=?", (upd_l, prev[0]))
            if w == 34:   # 신규 ETL 이 이번 주기에 갱신 누락 (값은 이미 같음 → 경고)
                N.execute("UPDATE TB_ORDER SET STATUS='SHIPPED' WHERE ORDER_ID=?", (prev[0],))
            else:
                N.execute("UPDATE TB_ORDER SET STATUS='SHIPPED', IF_DATE=? WHERE ORDER_ID=?", (upd_n, prev[0]))

    # ---------------- TB_ORDER_ITEM : 1시간 주기, delete & insert ----------------
    for h in range(6):
        ws = t0 + timedelta(hours=h)
        ids = [r[0] for w, r in orders if w // 6 == h][:40]
        for oid in ids:
            lines = random.randint(1, 4)
            for ln in range(1, lines + 1):
                row = [oid, ln, f"ITM{random.randint(1, 80):03d}", random.randint(1, 5), random.choice([990, 15000, 3200])]
                both("INSERT INTO TB_ORDER_ITEM VALUES (?,?,?,?,?,?)",
                     row + [(ws + timedelta(minutes=20)).strftime(F)], row + [(ws + timedelta(minutes=25)).strftime(F)])
            if h == 4 and oid == ids[3]:
                # 원천에서 라인이 줄어든 주문: 기존은 delete&insert, 신규는 delete 누락
                L.execute("DELETE FROM TB_ORDER_ITEM WHERE ORDER_ID=? AND LINE_NO>1", (oid,))
                N.execute("INSERT INTO TB_ORDER_ITEM VALUES (?,?,?,?,?,?)",
                          (oid, 9, "ITM999", 1, 100, (ws + timedelta(minutes=25)).strftime(F)))

    # ---------------- TB_CUSTOMER : 일배치, IF_FLAG='Y' ----------------
    for cid in range(1, 301):
        grade = random.choice(["GOLD", "SILVER", "BRONZE"])
        row = [cid, f"고객{cid:04d}", grade, "Y", (t0 - timedelta(hours=3)).strftime(F)]
        nrow = list(row)
        if cid == 77:
            nrow[2] = "VIP"
        both("INSERT INTO TB_CUSTOMER VALUES (?,?,?,?,?)", row, nrow)

    # ---------------- TB_EVENT_LOG : 키 없음, 건수 비교 ----------------
    for h in range(6):
        ws = t0 + timedelta(hours=h)
        n = random.randint(200, 400)
        for i in range(n):
            row = (random.choice(["LOGIN", "VIEW", "ORDER"]), f"msg {i}", (ws + timedelta(seconds=i * 7)).strftime(F))
            both("INSERT INTO TB_EVENT_LOG VALUES (?,?,?)", row, False if (h == 2 and i < 3) else None)

    for c in dbs.values():
        c.commit()
        c.close()
    print(f"생성 완료: {HERE/'legacy.db'}, {HERE/'new.db'}  (데이터 기간 {t0:%m-%d %H:%M} ~ {now:%m-%d %H:%M})")
    print(f"BACKFILL_START={t0:%Y-%m-%d %H:%M}")


if __name__ == "__main__":
    main()
