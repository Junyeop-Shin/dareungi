"""2024 ~ 2025년 대여소별 근무조 시각 대수 역산(런북 10 R5·R6 입력, 2026-12-06).

왜: 동선 계산(R5)의 '지금 대수'와 재생 검증(R6)의 시작 대수가 필요한데 과거 대수 기록은 공개 자료에 없다.
    stock_recon.py에서 2026-11 실시간 대수로 검증한 규칙을 그대로 쓴다(1억 건이라 pandas 대신 DuckDB):
      반납(A, r) → 같은 자전거 다음 대여(B, s)
      - A = B: r ~ s 동안 A에 있음
      - A ≠ B: 창의 24% 지점에 A에서 빠지고 66% 지점에 B에 들어옴(결정 로그 2026-12-05)
      - 14일 넘게 쉼: 반납 뒤 7일만 A, 다음 대여 7일 전부터 B(그 사이는 수리·보관으로 빠짐, 결정 로그 2026-12-06)
      - 다음 대여 없음: 반납 뒤 7일에 빠짐
    대수 = 사건(+1/−1)의 누적합. 근무조 시각 H의 대수 = H까지(H 포함) 사건의 합이므로, 사건을 '올림한 정각'으로 묶어 합친 뒤 누적한다.
입력: 분석 DB data/db/dareungi.duckdb의 trips_seq(읽기 전용). 2023-07부터 읽는다(앞 6개월은 첫 위치를 잡는 여유 기간).
      2026년은 테스트 구간이라 읽지 않는다.
출력: data/processed/rebal/stock_hist.parquet(st, ts, stock, alive): 2024-01 ~ 2025-12, 근무조 시각(07·08·09·13·14·15·19·20시) 정각 대수.
      alive = 그 대여소 첫 사건 ~ 마지막 사건 사이(문 열기 전·닫은 뒤는 0대로 나오므로 R5·R6에서 거른다)
실행: .venv/bin/python py/rebal/stock_hist.py          # 파이썬 판(stock_recon)과 같은지 2026-11 자료로 먼저 확인한 뒤 전체
"""
import sys
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

sys.path.append(str(Path(__file__).resolve().parent))
import stock_recon as S  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data/processed/rebal/stock_hist.parquet"
WARM, START, END = "2023-07-01", "2024-01-01", "2026-01-01"
TMP = "/private/tmp/claude-501/s/916795602773/scratchpad/duck_tmp"


def stock_sql(src, start, end, max_idle=S.MAX_IDLE):
    """src(bike, rent_st, rent_ts, rtn_st, rtn_ts 열이 있는 SQL 관계) → 대여소 × 근무조 시각 대수를 내는 SELECT 문."""
    mx, half = int(max_idle / pd.Timedelta("1us")), int(max_idle / 2 / pd.Timedelta("1us"))
    hrs = ",".join(map(str, S.SHIFT_H))
    return f"""
    WITH t AS (
      SELECT rtn_st AS A, rtn_ts AS r, lead(rent_st) OVER w AS B, lead(rent_ts) OVER w AS s
      FROM {src} WINDOW w AS (PARTITION BY bike ORDER BY rent_ts)),
    p AS (
      SELECT *, epoch_us(s) - epoch_us(r) AS w_us,
             CASE WHEN B IS NULL THEN 'gone' WHEN r IS NULL OR s <= r THEN 'rev'
                  WHEN epoch_us(s) - epoch_us(r) > {mx} THEN 'long' WHEN A = B THEN 'same' ELSE 'moved' END AS k
      FROM t),
    ev AS (
      SELECT A AS st, r AS ts, 1 AS d FROM p                                               -- 반납: 들어옴
      UNION ALL SELECT A, s, -1 FROM p WHERE k = 'same'                                    -- 같은 곳에서 다시 대여
      UNION ALL SELECT A, r + to_microseconds(CAST(w_us * {S.PICK_AT} AS BIGINT)), -1 FROM p WHERE k = 'moved'  -- 옮겨짐: 실림
      UNION ALL SELECT B, r + to_microseconds(CAST(w_us * {S.DROP_AT} AS BIGINT)), 1 FROM p WHERE k = 'moved'   -- 내려짐
      UNION ALL SELECT B, s, -1 FROM p WHERE k IN ('moved', 'long')                        -- B에서 대여
      UNION ALL SELECT A, r + to_microseconds({half}), -1 FROM p WHERE k IN ('long', 'gone')  -- 오래 쉼·다음 대여 없음: 빠짐
      UNION ALL SELECT B, s - to_microseconds({half}), 1 FROM p WHERE k = 'long'           -- 다음 대여 전에 다시 나타남
      -- 'rev'(다음 대여 시각이 반납보다 이르거나 같음)는 파이썬 판처럼 반납만 넣는다
    ),
    hb AS (  -- 올림한 정각으로 묶기: 정각 H의 대수 = H 포함 그 전 사건의 합
      SELECT st, date_trunc('hour', ts) + CASE WHEN ts > date_trunc('hour', ts) THEN INTERVAL 1 HOUR ELSE INTERVAL 0 HOUR END AS hb,
             sum(d) AS d
      FROM ev WHERE st IS NOT NULL AND ts IS NOT NULL GROUP BY ALL),
    cs AS (SELECT st, hb, sum(d) OVER (PARTITION BY st ORDER BY hb) AS cs FROM hb),
    life AS (SELECT st, min(hb) AS t0, max(hb) AS t1 FROM hb GROUP BY st),   -- 첫 사건 ~ 마지막 사건 = 운영 중으로 본다
    g AS (
      SELECT st, ts, ts BETWEEN t0 AND t1 AS alive FROM life
      CROSS JOIN (SELECT generate_series AS ts FROM generate_series(TIMESTAMP '{start}', TIMESTAMP '{end}' - INTERVAL 1 HOUR, INTERVAL 1 HOUR))
      WHERE hour(ts) IN ({hrs}))
    SELECT g.st, g.ts, coalesce(cs.cs, 0)::INT AS stock, g.alive
    FROM g ASOF LEFT JOIN cs ON g.st = cs.st AND g.ts >= cs.hb
    """


def self_check():
    """2026-11 자료로 SQL 판 = 파이썬 판(presence_deltas + stock_at)인지 확인. 정각 질의에서 거의 다 같아야 한다."""
    files = [S.R / "raw_rent_0629_0930.parquet", S.R / "raw_rent_1001_1204.parquet"]
    rr = pd.concat([pd.read_parquet(f) for f in files]).drop_duplicates(["BIKE_ID", "RENT_DT"])
    t = pd.DataFrame({"bike": rr.BIKE_ID, "rent_st": rr.RENT_STATION_ID, "rent_ts": pd.to_datetime(rr.RENT_DT),
                      "rtn_st": rr.RETURN_STATION_ID, "rtn_ts": pd.to_datetime(rr.RTN_DT)})
    con = duckdb.connect()
    con.register("tt", t)
    q = con.execute(stock_sql("tt", "2026-11-17", "2026-11-28")).df()
    con.close()
    q = q.sort_values(["st", "ts"]).reset_index(drop=True)
    q["py"] = S.stock_at(S.presence_deltas(t, S.MAX_IDLE), q[["st", "ts"]])
    diff = (q.stock - q.py.fillna(0)).abs()
    print(f"자체 확인: {len(q):,}칸, 다른 칸 {(diff > 0).mean():.4%}, 최대 차이 {diff.max():.0f}대", flush=True)
    assert (diff > 0).mean() < 0.001 and diff.max() <= 1, "SQL 판과 파이썬 판이 다르다"


def main():
    self_check()
    Path(TMP).mkdir(parents=True, exist_ok=True)
    con = duckdb.connect()
    con.execute(f"SET temp_directory = '{TMP}'; SET memory_limit = '10GB'; SET preserve_insertion_order = false")
    con.execute(f"ATTACH '{(ROOT / 'data/db/dareungi.duckdb').as_posix()}' AS db (READ_ONLY)")
    con.execute(f"""CREATE TEMP VIEW src AS SELECT bike_id AS bike, rent_st, rent_dt AS rent_ts, rtn_st, rtn_dt AS rtn_ts
                    FROM db.trips_seq WHERE rent_dt >= '{WARM}' AND rent_dt < '{END}'""")
    # shortcut: 2026년을 읽지 않아, 2025-12 말에 반납돼 2026-01에 다음 대여된 자전거는 '다음 대여 없음'(7일 뒤 빠짐)으로 처리된다.
    #           12월 마지막 주 대수가 조금 적게 나올 수 있다. 테스트 구간을 열 때 같이 다시 돌린다.
    con.execute(f"COPY ({stock_sql('src', START, END)} ORDER BY st, ts) TO '{OUT.as_posix()}' (FORMAT parquet)")
    s = con.execute(f"""SELECT count(*), count(DISTINCT st), min(ts), max(ts), avg(stock), median(stock),
                               avg((stock <= 0)::INT), min(stock), avg(alive::INT), avg(CASE WHEN alive THEN (stock <= 0)::INT END)
                        FROM '{OUT.as_posix()}'""").fetchone()
    print("행, 대여소, 처음, 끝, 평균, 중앙, 0 이하 비율, 최소, 운영 중 비율, 운영 중 0 이하 비율:", s)
    by = con.execute(f"""SELECT strftime(ts, '%Y-%m') AS m, round(avg(stock), 2) AS mean, round(avg((stock <= 0)::INT), 3) AS zero,
                                round(sum(stock) / count(DISTINCT ts)) AS total, count(DISTINCT st) AS stations
                         FROM '{OUT.as_posix()}' WHERE alive GROUP BY 1 ORDER BY 1""").df()
    print(by.to_string(index=False))
    con.close()


if __name__ == "__main__":
    main()
