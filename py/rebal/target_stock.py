"""목표 대수(⑥ 못 빌리고 못 반납하는 건수 최소화)와 비교 기준 ①·④ (런북 10 R4 마지막, 2026-12-06).

⑥: 대여소·근무조 시각마다 앞으로 3시간 예측 대여 a, 반납 b(demand_fc.py, 날씨 없는 LightGBM)가 3시간 동안 무작위로 온다고
   보고(1분 단위 포아송 근사), 시작 대수 n마다 실패 대여(0대에서 빌리려 함)·실패 반납(한계 C에서 반납하려 함)의 기대 건수를
   거꾸로 계산(동적계획)한다. 한계 C = 거치대 수 × 2(결정 로그 2026-12-06). 합이 가장 작은 n이 목표.
   합이 최솟값 + TOL 안인 n 전체를 '목표 범위'로 둔다(대여가 거의 없는 곳은 몇 대든 실패가 0이라 점 하나로 정할 수 없다).
①: 거치대의 50%(비교용 가정). ④: 팀 최적화기 기준 = 3시간 예측 순유출(대여 − 반납) + 2대, 0 아래면 2.
   목표 합이 규칙마다 달라 공정하지 않으므로, 시각마다 ⑥의 총 대수에 맞춘 ①·④ 판도 같이 평가한다.
평가: (1) 모형 기준 기대 실패, (2) 그 시각부터 3시간 실제 대여·반납 기록을 순서대로 다시 돌렸을 때 실패 건수(재생).
      과거 대수 기록이 없어 '지금 대수'와 부족·과잉은 이 단계에서 내지 않는다(실시간 대수가 있는 운영·R6에서).
입력: data/processed/rebal/demand_pred_<구역>.parquet, data/interim/rebal/stations.csv, 분석 DB trips_seq(재생용, 읽기 전용)
출력: data/processed/rebal/target_<구역>.parquet, output/tables/rebal_target_eval_<구역>.csv
실행: .venv/bin/python py/rebal/target_stock.py N04 [2025-07-01]   # 날짜를 주면 그날 하루만(시험)
"""
import sys
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
P, OUT = ROOT / "data/processed/rebal", ROOT / "output/tables"
CAP_X, TOL, HALF = 2, 0.05, 0.5          # 한계 = 거치대 × 2, 목표 범위 허용 폭(건), ① 거치대 비율


def expected_fail(a, b, C):
    """행마다 시작 대수 0..C별 (실패 대여, 실패 반납) 기대 건수. C가 같은 행끼리 한 번에 계산한다."""
    M = int(max(180, np.ceil((a + b).max() * 1.5)))            # 한 칸에 사건이 둘 이상일 확률을 작게
    pa, pb = (a / M)[:, None], (b / M)[:, None]
    fr = np.zeros((len(a), C + 1)); fb = np.zeros_like(fr)
    for _ in range(M):
        dn_r = np.concatenate([1 + fr[:, :1], fr[:, :-1]], axis=1)   # 대여: n → n−1, 0이면 실패 1건
        up_r = np.concatenate([fr[:, 1:], fr[:, -1:]], axis=1)       # 반납: n → n+1, C면 그대로
        dn_b = np.concatenate([fb[:, :1], fb[:, :-1]], axis=1)
        up_b = np.concatenate([fb[:, 1:], 1 + fb[:, -1:]], axis=1)   # C에서 반납이면 실패 1건
        fr = pa * dn_r + pb * up_r + (1 - pa - pb) * fr
        fb = pa * dn_b + pb * up_b + (1 - pa - pb) * fb
    return fr, fb


def replay(starts, C, ev_t, ev_d, lo_idx, hi_idx):
    """실제 사건(+1 반납 / −1 대여)을 순서대로 돌려 실패 대여·실패 반납 수."""
    fr = np.zeros(len(starts), int); fb = np.zeros(len(starts), int)
    for i in range(len(starts)):
        n, c = starts[i], C[i]
        for d in ev_d[lo_idx[i]:hi_idx[i]]:
            if d < 0:
                if n == 0:
                    fr[i] += 1
                else:
                    n -= 1
            elif n >= c:
                fb[i] += 1
            else:
                n += 1
    return fr, fb


def main(region, day=None):
    d = pd.read_parquet(P / f"demand_pred_{region}.parquet")
    if day:
        d = d[d.ts.dt.normalize() == pd.Timestamp(day)]
    st = pd.read_csv(ROOT / "data/interim/rebal/stations.csv").set_index("station_id")
    d = d[d.st.isin(st.index)].reset_index(drop=True)
    d["docks"] = d.st.map(st.docks).fillna(st.docks.median()).clip(lower=1).astype(int)
    d["C"] = d.docks * CAP_X
    a, b = d.p_lgb_rentals.to_numpy(), d.p_lgb_returns.to_numpy()

    for col in ("t6", "t6_lo", "t6_hi", "ef6", "ef1", "ef4"):
        d[col] = np.nan
    for C, idx in d.groupby("C").groups.items():
        idx = np.asarray(idx)
        fr, fb = expected_fail(a[idx], b[idx], int(C))
        tot = fr + fb
        mn = tot.min(axis=1, keepdims=True)
        ok = tot <= mn + TOL
        d.loc[idx, "t6"] = tot.argmin(axis=1)
        d.loc[idx, "t6_lo"] = ok.argmax(axis=1)
        d.loc[idx, "t6_hi"] = C - ok[:, ::-1].argmax(axis=1)
        t1 = np.minimum(np.round(d.docks.to_numpy()[idx] * HALF).astype(int), C)
        t4 = np.minimum(np.maximum(np.round(a[idx] - b[idx]), 0).astype(int) + 2, C)
        r = np.arange(len(idx))
        d.loc[idx, "ef6"] = tot[r, tot.argmin(axis=1)]
        d.loc[idx, "ef1"] = tot[r, t1]
        d.loc[idx, "ef4"] = tot[r, t4]
        d.loc[idx, "t1"], d.loc[idx, "t4"] = t1, t4
    # 같은 총 대수로 맞춘 비교판: 시각마다 구역의 ⑥ 목표 합에 맞게 ①은 거치대 비례로, ④는 여유분(+2 대신 +k)을 늘려 맞춘다.
    # 구역 안 자전거 수는 정해져 있어, 목표 합이 다른 규칙끼리 실패 수를 그대로 견주면 대수를 많이 놓는 쪽이 이긴다
    tot6 = d.groupby("ts").t6.transform("sum")
    d["t1s"] = np.minimum(np.round(d.docks * tot6 / d.groupby("ts").docks.transform("sum")), d.C)
    base4 = np.maximum(np.round(a - b), 0)
    k = ((tot6 - pd.Series(base4).groupby(d.ts).transform("sum")) / d.groupby("ts").st.transform("size")).round()
    d["t4s"] = np.minimum(np.maximum(base4 + k, 0), d.C)
    print(f"{region}{' ' + day if day else ''}: {len(d):,}행, 목표(⑥) 중앙 {d.t6.median():.0f}대 / 범위 폭 중앙 {(d.t6_hi - d.t6_lo).median():.0f}대, "
          f"① 중앙 {d.t1.median():.0f}, ④ 중앙 {d.t4.median():.0f}", flush=True)

    # 재생: 실제 대여·반납 기록
    lo_t, hi_t = d.ts.min(), d.ts.max() + pd.Timedelta(hours=3)
    con = duckdb.connect(str(ROOT / "data/db/dareungi.duckdb"), read_only=True)
    ids = d.st.unique().tolist()
    ev = con.execute(f"""
        SELECT rent_st AS st, rent_dt AS t, -1 AS dlt FROM trips_seq WHERE rent_dt >= ? AND rent_dt < ? AND rent_st IN ({','.join(map(str, ids))})
        UNION ALL
        SELECT rtn_st, rtn_dt, 1 FROM trips_seq WHERE rtn_dt >= ? AND rtn_dt < ? AND rtn_st IN ({','.join(map(str, ids))})
        ORDER BY st, t""", [lo_t, hi_t, lo_t, hi_t]).df()
    con.close()
    ev_t, ev_d, ev_s = ev.t.to_numpy(), ev.dlt.to_numpy(), ev.st.to_numpy()
    # 대여소 블록 안에서 시각으로 찾기: (대여소, 시각) 사전순 정렬이라 대여소 시작 위치 + searchsorted
    first = pd.Series(np.arange(len(ev)), index=ev_s).groupby(level=0).agg(["min", "max"])
    s0 = d.st.map(first["min"]).fillna(-1).astype(int).to_numpy()   # 그 기간 사건이 없는 대여소는 −1
    s1 = d.st.map(first["max"]).fillna(-1).astype(int).to_numpy() + 1
    t0 = d.ts.to_numpy(); t1 = t0 + np.timedelta64(3, "h")
    lo_idx = np.zeros(len(d), int); hi_idx = np.zeros(len(d), int)
    for i in np.flatnonzero(s0 >= 0):
        blk = ev_t[s0[i]:s1[i]]
        lo_idx[i], hi_idx[i] = s0[i] + np.searchsorted(blk, t0[i]), s0[i] + np.searchsorted(blk, t1[i])
    C = d.C.to_numpy()
    res = []
    for rule, col in (("⑥ 실패 최소화", "t6"), ("① 거치대 50%", "t1"), ("④ 팀 기준(순유출 + 2)", "t4"),
                      ("① 거치대 비례, ⑥과 같은 총 대수", "t1s"), ("④ 순유출 + k, ⑥과 같은 총 대수", "t4s")):
        fr, fb = replay(d[col].to_numpy().astype(int), C, ev_t, ev_d, lo_idx, hi_idx)
        res.append(dict(rule=rule, target_median=float(d[col].median()), target_mean=round(d[col].mean(), 2),
                        exp_fail_model=round(d[{"t6": "ef6", "t1": "ef1", "t4": "ef4"}[col]].mean(), 4) if col in ("t6", "t1", "t4") else None,
                        replay_fail_rent=round(fr.mean(), 4), replay_fail_return=round(fb.mean(), 4), replay_fail=round((fr + fb).mean(), 4),
                        rows_with_fail=round(((fr + fb) > 0).mean(), 4), bikes_total=int(d[col].sum())))
    r = pd.DataFrame(res)
    sfx = f"_{day}" if day else ""
    r.to_csv(OUT / f"rebal_target_eval_{region}{sfx}.csv", index=False)
    if not day:
        d.drop(columns=["ef1", "ef4"]).to_parquet(P / f"target_{region}.parquet", index=False)
    pd.set_option("display.width", 250)
    print(r.to_string(index=False))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "N04", sys.argv[2] if len(sys.argv) > 2 else None)
