"""과거 트럭 재배치 역산(런북 10 R3 본 작업, 2026-12-05).

왜: 부족·과잉 예측(R4)과 재생 검증(R6)의 '실제 트럭 재배치' 비교 대상을 만든다. 2026-11 실시간 대수로 검증한 방식 그대로
    (메모 09 'R3 검증'): 반납한 곳 A ≠ 다음 대여한 곳 B인 이동 중 같은 A → B를 시간 창이 겹치게 밟은 5대 이상 묶음 = 트럭 재배치
    (결정 로그 2026-12-05). 혼자 옮겨진 이동은 우연 수준이라 세지 않는다.
입력: 분석 DB data/db/dareungi.duckdb의 trips_seq(읽기 전용), data/interim/rebal/stations.csv(팀 구역 표)
      기간 2024-01 ~ 2025-12. 2026년은 테스트 구간이라 뺀다(2B와 같은 구간, 결정 로그 2026-11-01)
출력: data/processed/rebal/truck_moves.parquet(묶음 하나 = 한 행: A, B, 대수, 창, 추정 싣기·내리기 시각 pick_ts·drop_ts),
      output/tables/rebal_truck_monthly.csv, rebal_truck_hour.csv, rebal_truck_region.csv, rebal_truck_vs_team.csv
실행: .venv/bin/python py/rebal/truck_moves.py 2024-11      # 한 달 시험
      .venv/bin/python py/rebal/truck_moves.py                # 2024-01 ~ 2025-12
"""
import sys
from pathlib import Path

import duckdb
import pandas as pd

sys.path.append(str(Path(__file__).resolve().parent))
from truck_check import batches  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
OUT, PROC = ROOT / "output/tables", ROOT / "data/processed/rebal"
MIN_SIZE = 5                                     # 결정 로그 2026-12-05
START, END = "2024-01-01", "2026-01-01"          # 끝은 미포함
SHIFTS = ((7, 10), (13, 16), (19, 21))           # common.SHIFTS와 같은 근무조
TEAM_TRUCKS, TEAM_LOAD = 35, 15                  # 팀 프로젝트 가정(결정 로그 2026-11-01)
PICK_AT, DROP_AT = 0.24, 0.66                    # 싣기·내리기 시각 = 공통 창의 이 비율 지점(2026-11 실시간 급변 중앙값, 결정 로그 2026-12-05)


def load(start, end):
    con = duckdb.connect(str(ROOT / "data/db/dareungi.duckdb"), read_only=True)
    m = con.execute("""
        SELECT bike_id AS bike, prev_rtn_st AS A, prev_rtn_dt AS r, rent_st AS B, rent_dt AS s
        FROM trips_seq WHERE relocated AND rent_dt >= ? AND rent_dt < ? AND rent_dt > prev_rtn_dt""", [start, end]).df()
    n_all = con.execute("SELECT count(*) FROM trips_seq WHERE rent_dt >= ? AND rent_dt < ?", [start, end]).fetchone()[0]
    con.close()
    return m, n_all


def in_shift(h):
    return h.map(lambda x: any(a <= x < b for a, b in SHIFTS))


def main(month=None):
    start, end = (month + "-01", str((pd.Period(month) + 1).start_time.date())) if month else (START, END)
    m, n_all = load(start, end)
    m = batches(m)
    reg = pd.read_csv(ROOT / "data/interim/rebal/stations.csv").set_index("station_id").region_id
    bt = m.groupby("batch").agg(A=("A", "first"), B=("B", "first"), size=("size", "first"),
                                lo=("r", "max"), hi=("s", "min"), first_rtn=("r", "min"), last_rent=("s", "max")).reset_index(drop=True)
    bt["window_h"] = (bt.hi - bt.lo).dt.total_seconds() / 3600
    bt["region_A"], bt["region_B"] = bt.A.map(reg), bt.B.map(reg)
    truck = bt[(bt["size"] >= MIN_SIZE) & (bt.lo < bt.hi)].copy()     # 공통 창이 없으면 한 번에 옮겼다고 볼 수 없다
    truck["month"] = truck.hi.dt.to_period("M").astype(str)
    truck["pick_ts"] = truck.lo + (truck.hi - truck.lo) * PICK_AT
    truck["drop_ts"] = truck.lo + (truck.hi - truck.lo) * DROP_AT
    print(f"{start} ~ {end}: 대여 {n_all:,}, 옮겨진 이동 {len(m):,}, 묶음 {len(bt):,}, 트럭 재배치(5대 이상·공통 창) {len(truck):,}건 "
          f"{truck['size'].sum():,}대(옮겨진 이동의 {truck['size'].sum() / len(m):.1%}), 공통 창 없는 5대 이상 {((bt['size'] >= MIN_SIZE) & (bt.lo >= bt.hi)).sum():,}", flush=True)

    if not month:
        PROC.mkdir(parents=True, exist_ok=True)
        truck.to_parquet(PROC / "truck_moves.parquet", index=False)
    sfx = f"_{month}" if month else ""
    days = (pd.Timestamp(end) - pd.Timestamp(start)).days

    m["month"] = m.s.dt.to_period("M").astype(str)
    mon = truck.groupby("month").agg(moves=("size", "size"), bikes=("size", "sum"), size_median=("size", "median"),
                                     window_h_median=("window_h", "median"))
    mon["relocated_bikes"] = m.groupby("month").size()
    mon["truck_share"] = (mon.bikes / mon.relocated_bikes).round(3)
    mon["bikes_per_day"] = (mon.bikes / mon.index.map(lambda p: pd.Period(p).days_in_month)).round(0)
    mon.round(2).to_csv(OUT / f"rebal_truck_monthly{sfx}.csv")

    # 시각: 싣고 내린 정확한 시각은 창(lo ~ hi) 안 어딘가라 모른다 → 창의 시작(lo, 마지막 반납)과 끝(hi, 첫 대여)을 따로 센다
    hr = pd.DataFrame({"hour": range(24)})
    hr["by_lo"] = hr.hour.map(truck.lo.dt.hour.value_counts(normalize=True)).fillna(0).round(4)
    hr["by_hi"] = hr.hour.map(truck.hi.dt.hour.value_counts(normalize=True)).fillna(0).round(4)
    hr["shift"] = in_shift(hr.hour)
    hr.to_csv(OUT / f"rebal_truck_hour{sfx}.csv", index=False)

    rg = truck.groupby("region_A").agg(moves=("size", "size"), bikes=("size", "sum"))
    rg["same_region_share"] = truck.assign(same=truck.region_A == truck.region_B).groupby("region_A").same.mean().round(3)
    rg["bikes_per_day"] = (rg.bikes / days).round(1)
    rg.to_csv(OUT / f"rebal_truck_region{sfx}.csv")

    vs = pd.DataFrame([
        dict(item="하루 트럭 재배치 자전거(대)", ours=round(truck["size"].sum() / days), team=None),
        dict(item="묶음 크기 중앙값(대)", ours=float(truck["size"].median()), team=TEAM_LOAD),
        dict(item="하루 묶음 수", ours=round(len(truck) / days), team=None),
        dict(item="트럭 1대 하루 옮긴 대수(트럭 35대 가정)", ours=round(truck["size"].sum() / days / TEAM_TRUCKS, 1), team=None),
        dict(item="창 시작이 근무조 안인 비율", ours=round(in_shift(truck.lo.dt.hour).mean(), 3), team=None),
        dict(item="창 끝이 근무조 안인 비율", ours=round(in_shift(truck.hi.dt.hour).mean(), 3), team=None),
    ])
    vs.to_csv(OUT / f"rebal_truck_vs_team{sfx}.csv", index=False)
    pd.set_option("display.width", 250)
    print(mon.round(2).to_string()); print(vs.to_string(index=False))
    print(rg.sort_values("bikes", ascending=False).head(17).to_string())
    print("근무조 시각 분포(창 시작/끝):", hr[hr.by_lo + hr.by_hi > 0.06][["hour", "by_lo", "by_hi"]].to_dict("records"))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else None)
