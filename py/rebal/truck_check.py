"""실시간 대수 급변 ↔ 대여이력 역산 맞추기(런북 10 R3 검증, 2026-12-05).

왜: 과거 트럭 재배치는 대여이력으로만 역산한다(반납한 곳 ≠ 다음에 빌린 곳 + 여러 대가 같은 출발·도착을 함께 밟음,
    메모 09 '역산 표본'). 이 방법이 맞는지, 서버가 5분마다 받은 대여소 대수에서 대여·반납으로 설명되지 않는
    급변(트럭이 싣거나 내린 순간)과 대여소·시각이 맞는지로 확인한다.
방법:
  1. 대여소마다 연속한 두 조회 사이 대수 변화 − (그 사이 반납 − 대여) = 설명 안 되는 변화 u
  2. 자전거마다 '반납한 곳 A ≠ 다음 대여한 곳 B'인 이동, 그 사이 시간 창(반납 시각, 다음 대여 시각).
     같은 A → B를 창이 겹치게 밟은 자전거들을 한 묶음으로 본다
  3. 묶음마다 공통 창(가장 늦은 반납 ~ 가장 이른 다음 대여) 안에 A의 감소 급변과 B의 증가 급변이 있는지
  4. 거꾸로 급변마다 그 대여소·시각을 창에 품은 이동(A에서 감소 / B에서 증가)이 있는지
입력: data/interim/rebal/raw_stock_1117_1203.parquet, raw_rent_1115_1204.parquet(서버 운영 DB에서 읽기 전용으로 내보냄)
출력: output/tables/rebal_jump_dist.csv(u 분포), rebal_truck_match.csv(묶음 크기 × 급변 기준별 맞은 비율),
      rebal_jump_explained.csv(급변 기준별 설명된 비율)
실행: .venv/bin/python py/rebal/truck_check.py
"""
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
R, OUT = ROOT / "data/interim/rebal", ROOT / "output/tables"
T0, T1 = pd.Timestamp("2026-11-17"), pd.Timestamp("2026-12-04")   # 대수 자료가 있는 기간
THRESHOLDS = (2, 3, 5)                                            # 급변으로 볼 |u| 후보([결정] 대상)
SIZE_BINS = [(1, 1), (2, 4), (5, 9), (10, 999)]                    # 묶음 크기


def unexplained(rs, rr):
    """대여소 × 연속 조회 구간마다 u = 대수 변화 − (반납 − 대여)."""
    rs = rs.sort_values(["st_id", "snap_ts"]).reset_index(drop=True)
    empty = np.array([], "datetime64[ns]")
    rents = {k: np.sort(v.to_numpy()) for k, v in rr.groupby("RENT_STATION_ID").rent_ts}
    rtns = {k: np.sort(v.to_numpy()) for k, v in rr.groupby("RETURN_STATION_ID").rtn_ts}
    out = []
    for sid, g in rs.groupby("st_id", sort=False):
        t = g.snap_ts.to_numpy()
        rent, rtn = rents.get(sid, empty), rtns.get(sid, empty)
        # (t0, t1] 안의 대여·반납 수 = 누적 수의 차
        n_out = np.diff(np.searchsorted(rent, t, side="right"))
        n_in = np.diff(np.searchsorted(rtn, t, side="right"))
        out.append(pd.DataFrame({"st_id": sid, "t0": t[:-1], "t1": t[1:], "d": np.diff(g.bikes.to_numpy()), "n_in": n_in, "n_out": n_out}))
    u = pd.concat(out, ignore_index=True)
    u["u"] = u.d - (u.n_in - u.n_out)
    return u


def moves(rr):
    """자전거마다 반납 A(시각 r) → 다음 대여 B(시각 s), A ≠ B인 이동과 묶음 번호·크기."""
    b = rr.sort_values(["BIKE_ID", "rent_ts"])
    nxt = b.groupby("BIKE_ID").shift(-1)
    m = pd.DataFrame({"bike": b.BIKE_ID, "A": b.RETURN_STATION_ID, "r": b.rtn_ts, "B": nxt.RENT_STATION_ID, "s": nxt.rent_ts}).dropna()
    m = m[(m.A != m.B) & (m.s > m.r)]
    m = m[(m.r >= T0) & (m.s < T1)]                                # 창 전체가 대수 자료 기간 안
    return batches(m)


def batches(m):
    """옮겨진 이동 표(bike, A, r, B, s)에 묶음 번호 batch와 크기 size를 붙인다. R3 본 작업(truck_moves.py)도 이것을 쓴다.
    같은 A → B에서 창(r, s)이 겹치는 것끼리 한 묶음: 시작 순으로 훑어 앞 묶음의 끝보다 늦게 시작하면 새 묶음."""
    m = m.sort_values(["A", "B", "r"]).reset_index(drop=True)
    new = (m.A != m.A.shift()) | (m.B != m.B.shift()) | (m.r > m.groupby(["A", "B"]).s.cummax().shift())
    m["batch"] = new.cumsum()
    m["size"] = m.groupby("batch").bike.transform("size")
    return m


def main():
    rs = pd.read_parquet(R / "raw_stock_1117_1203.parquet")
    rr = pd.read_parquet(R / "raw_rent_1115_1204.parquet").drop_duplicates(["BIKE_ID", "RENT_DT"])
    rr["rent_ts"], rr["rtn_ts"] = pd.to_datetime(rr.RENT_DT), pd.to_datetime(rr.RTN_DT)

    u = unexplained(rs, rr)
    dist = u.u.clip(-15, 15).value_counts().sort_index().rename("n").reset_index()
    dist["share"] = (dist.n / dist.n.sum()).round(5)
    dist.to_csv(OUT / "rebal_jump_dist.csv", index=False)
    print(f"구간 {len(u):,}, u=0 {(u.u == 0).mean():.1%}, |u|=1 {(u.u.abs() == 1).mean():.1%}, " +
          ", ".join(f"|u|>={k} {(u.u.abs() >= k).mean():.2%}" for k in THRESHOLDS), flush=True)

    m = moves(rr)
    bt = m.groupby("batch").agg(A=("A", "first"), B=("B", "first"), size=("size", "first"), lo=("r", "max"), hi=("s", "min"))
    bt = bt[bt.lo < bt.hi]                                         # 공통 창이 있는 묶음만
    print(f"옮겨진 이동 {len(m):,}건, 묶음 {m.batch.nunique():,}개(공통 창 있는 것 {len(bt):,})", flush=True)

    rows, expl = [], []
    for k in THRESHOLDS:
        ev = u[u.u.abs() >= k]
        neg = ev[ev.u < 0][["st_id", "t0", "t1"]]
        pos = ev[ev.u > 0][["st_id", "t0", "t1"]]

        def hit(events, col, shift=pd.Timedelta(0)):
            # 급변 구간 (t0, t1]이 묶음의 공통 창 (lo, hi)와 겹치면 맞은 것. shift를 주면 창을 옮겨 우연히 맞는 비율(대조군)
            j = bt.reset_index()[["batch", col, "lo", "hi"]].merge(events, left_on=col, right_on="st_id")
            return set(j.batch[(j.t1 > j.lo + shift) & (j.t0 < j.hi + shift)])
        a_hit, b_hit = hit(neg, "A"), hit(pos, "B")
        # 대조군: 같은 대여소에서 창을 하루 앞으로 옮긴다(같은 시각대, 다른 날). 기간 첫날 창은 옮기면 자료 밖이라 이틀 뒤로
        a_pl = hit(neg, "A", pd.Timedelta(days=-1)) | (hit(neg, "A", pd.Timedelta(days=2)) & set(bt.index[bt.lo < T0 + pd.Timedelta(days=1)]))
        b_pl = hit(pos, "B", pd.Timedelta(days=-1)) | (hit(pos, "B", pd.Timedelta(days=2)) & set(bt.index[bt.lo < T0 + pd.Timedelta(days=1)]))
        for lo_, hi_ in SIZE_BINS:
            s = bt[(bt["size"] >= lo_) & (bt["size"] <= hi_)]
            ia, ib = s.index.isin(list(a_hit)), s.index.isin(list(b_hit))
            pa, pb = s.index.isin(list(a_pl)), s.index.isin(list(b_pl))
            rows.append(dict(threshold=k, size=f"{lo_}" if lo_ == hi_ else f"{lo_}~{hi_ if hi_ < 999 else ''}", batches=len(s),
                             bikes=int(s["size"].sum()), hit_A=round(ia.mean(), 3), hit_B=round(ib.mean(), 3), hit_both=round((ia & ib).mean(), 3),
                             placebo_both=round((pa & pb).mean(), 3),
                             window_h_median=round(((s.hi - s.lo).dt.total_seconds() / 3600).median(), 1)))
        # 거꾸로: 급변이 묶음(2대 이상) 공통 창 안에 있나
        b2 = bt[bt["size"] >= 2].reset_index()

        def explained(events, col):
            j = events.reset_index().merge(b2[[col, "lo", "hi"]], left_on="st_id", right_on=col)
            return set(j["index"][(j.t1 > j.lo) & (j.t0 < j.hi)])
        en, ep = explained(neg, "A"), explained(pos, "B")
        expl.append(dict(threshold=k, neg_events=len(neg), neg_explained=round(len(en) / max(len(neg), 1), 3),
                         pos_events=len(pos), pos_explained=round(len(ep) / max(len(pos), 1), 3),
                         events_per_day=round(len(ev) / ((T1 - T0).days), 1)))
    tm, ex = pd.DataFrame(rows), pd.DataFrame(expl)
    tm.to_csv(OUT / "rebal_truck_match.csv", index=False)
    ex.to_csv(OUT / "rebal_jump_explained.csv", index=False)
    pd.set_option("display.width", 250)
    print(tm.to_string(index=False))
    print(ex.to_string(index=False))


if __name__ == "__main__":
    main()
