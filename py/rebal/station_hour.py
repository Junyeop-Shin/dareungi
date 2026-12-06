"""대여소 × 1시간 대여 수·반납 수(런북 10 R4 입력, 2026-12-05).

왜: 부족·과잉 기준 ⑥(앞으로 3시간 실패 대여·반납 최소화)을 계산하려면 대여와 반납을 따로 예측해야 한다. 그 학습 표.
입력: 분석 DB data/db/dareungi.duckdb의 trips_seq(읽기 전용). 2023-11부터 읽는다(2024-01 첫 예측에 최근 4주가 필요).
      2026년은 테스트 구간이라 읽지 않는다(2B와 같은 구간, 결정 로그 2026-11-01)
출력: data/processed/rebal/station_hour.parquet(st, ts, rentals, returns). 0인 시간은 행이 없다(쓸 때 채운다)
실행: .venv/bin/python py/rebal/station_hour.py
"""
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data/processed/rebal/station_hour.parquet"
START, END = "2023-11-01", "2026-01-01"

if __name__ == "__main__":
    OUT.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(ROOT / "data/db/dareungi.duckdb"), read_only=True)
    con.execute(f"""
    COPY (
      WITH r AS (SELECT rent_st AS st, date_trunc('hour', rent_dt) AS ts, count(*) AS rentals FROM trips_seq
                 WHERE rent_dt >= '{START}' AND rent_dt < '{END}' GROUP BY ALL),
           b AS (SELECT rtn_st AS st, date_trunc('hour', rtn_dt) AS ts, count(*) AS returns FROM trips_seq
                 WHERE rtn_dt >= '{START}' AND rtn_dt < '{END}' AND rtn_st IS NOT NULL GROUP BY ALL)
      SELECT st, ts, coalesce(rentals, 0)::INT AS rentals, coalesce(returns, 0)::INT AS returns
      FROM r FULL OUTER JOIN b USING (st, ts) ORDER BY st, ts
    ) TO '{OUT.as_posix()}' (FORMAT parquet)""")
    print(con.execute(f"SELECT count(*), count(DISTINCT st), min(ts), max(ts), sum(rentals), sum(returns) FROM '{OUT.as_posix()}'").fetchall())
    con.close()
