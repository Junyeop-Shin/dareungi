"""과거 대여소 대수 역산(런북 10 R5·R6 공통 입력, 2026-12-06).

왜: 동선 계산(R5)과 재생 검증(R6)에는 '그 시각 대여소마다 몇 대 있었나'가 필요한데, 2024 ~ 2025년 대수 기록은 공개 자료에 없다
    (실시간 API는 지금 값, 시간대별 운영현황은 최근 7일만. 2026-12-06 확인). 대여이력으로 자전거 한 대씩 위치를 따라가 되짚는다.
방법: 자전거마다 반납(대여소 A, 시각 r) → 다음 대여(대여소 B, 시각 s)
      - A = B: r부터 s까지 A에 있었다(확실)
      - A ≠ B(옮겨짐): r부터 싣기 시각까지 A, 내리기 시각부터 s까지 B. 싣기·내리기 = 창(r ~ s)의 24%·66% 지점
        (2026-11 실시간 급변 중앙값, 결정 로그 2026-12-05)
      - 다음 대여가 없으면(자료 끝까지) 반납한 곳에 계속 있다
      자료 첫 대여 전의 위치는 모른다 → 앞에 몇 주 여유 기간을 두고 읽는다.
검증: 2026-11-17 ~ 12-03 서버 실시간 대수(근무조 조회)와 비교(방법 확인용, 모형에는 넣지 않음).
입력: data/interim/rebal/raw_rent_1001_1204.parquet, raw_stock_1117_1203.parquet(서버에서 읽기 전용으로 내보냄)
출력: output/tables/rebal_stock_recon_check.csv(오차 요약), rebal_stock_recon_check_hour.csv(시각별)
실행: .venv/bin/python py/rebal/stock_recon.py
"""
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
R, OUT = ROOT / "data/interim/rebal", ROOT / "output/tables"
PICK_AT, DROP_AT = 0.24, 0.66
MAX_IDLE = pd.Timedelta("14D")          # 이보다 오래 쉰 자전거는 빠진 것으로 본다(결정 로그 2026-12-06)
SHIFT_H = [7, 8, 9, 13, 14, 15, 19, 20]


def presence_deltas(t, max_idle=None):
    """대여 표(bike, rent_st, rent_ts, rtn_st, rtn_ts) → 대여소별 대수 변화 사건(st, ts, d). 대수 = 사건 d의 누적합.
    max_idle(Timedelta)을 주면 그보다 오래 쉰 자전거는 반납 뒤 max_idle/2만 A에 있고, 다음 대여 전 max_idle/2부터 B에 있다고 본다
    (그 사이엔 수리·보관 등으로 빠져 있음). 다음 대여가 없으면 max_idle/2 뒤 빠진다."""
    t = t.sort_values(["bike", "rent_ts"])
    nx = t.groupby("bike")[["rent_st", "rent_ts"]].shift(-1)
    A, r, B, s = t.rtn_st.to_numpy(), t.rtn_ts.to_numpy(), nx.rent_st.to_numpy(), nx.rent_ts.to_numpy()
    has = ~pd.isna(B) & (s > r)
    w = s - r
    long_ = has & (w > max_idle.to_timedelta64()) if max_idle is not None else np.zeros(len(t), bool)
    same, moved = has & ~long_ & (A == B), has & ~long_ & (A != B)
    ev = [pd.DataFrame({"st": A, "ts": r, "d": 1}),                                     # 반납: 들어옴
          pd.DataFrame({"st": A[same], "ts": s[same], "d": -1}),                          # 같은 곳에서 다시 대여: 나감
          pd.DataFrame({"st": A[moved], "ts": r[moved] + w[moved] * PICK_AT, "d": -1}),    # 옮겨짐: A에서 실림
          pd.DataFrame({"st": B[moved], "ts": r[moved] + w[moved] * DROP_AT, "d": 1}),     # B에 내려짐
          pd.DataFrame({"st": B[moved], "ts": s[moved], "d": -1})]                        # B에서 대여: 나감
    if max_idle is not None:
        half = (max_idle / 2).to_timedelta64()
        gone = pd.isna(B)
        ev += [pd.DataFrame({"st": A[long_], "ts": r[long_] + half, "d": -1}),            # 오래 쉼: 빠짐
               pd.DataFrame({"st": B[long_], "ts": s[long_] - half, "d": 1}),             # 다음 대여 전에 다시 나타남
               pd.DataFrame({"st": B[long_], "ts": s[long_], "d": -1}),
               pd.DataFrame({"st": A[gone], "ts": r[gone] + half, "d": -1})]              # 다음 대여 없음: 빠짐
    # 다음 대여가 있는데 시각이 거꾸로(s ≤ r)인 기록은 반납만 넣고 나감을 모른다 → 개수만 센다
    print(f"대여 {len(t):,}, 같은 곳 {same.sum():,}, 옮겨짐 {moved.sum():,}, 다음 대여 없음 {pd.isna(B).sum():,}, 시각 거꾸로 {(~pd.isna(B) & ~(s > r)).sum():,}", flush=True)
    return pd.concat(ev, ignore_index=True).sort_values(["st", "ts"], kind="stable")


def stock_at(ev, q):
    """사건 표와 질의(st, ts) → 그 시각 대수(그 시각까지의 사건 누적합)."""
    out = np.full(len(q), np.nan)
    grp = {k: (g.ts.to_numpy(), np.cumsum(g.d.to_numpy())) for k, g in ev.groupby("st")}
    for k, idx in q.groupby("st").groups.items():
        if k not in grp:
            continue
        ts, cs = grp[k]
        pos = np.searchsorted(ts, q.loc[idx, "ts"].to_numpy(), side="right")
        out[np.asarray([q.index.get_loc(i) for i in idx])] = np.where(pos > 0, cs[np.maximum(pos - 1, 0)], 0)
    return out


def main():
    rr = pd.read_parquet(R / "raw_rent_1001_1204.parquet").drop_duplicates(["BIKE_ID", "RENT_DT"])
    t = pd.DataFrame({"bike": rr.BIKE_ID, "rent_st": rr.RENT_STATION_ID, "rent_ts": pd.to_datetime(rr.RENT_DT),
                      "rtn_st": rr.RETURN_STATION_ID, "rtn_ts": pd.to_datetime(rr.RTN_DT)})
    ev = presence_deltas(t)
    live = pd.read_parquet(R / "raw_stock_1117_1203.parquet")
    live = live[live.snap_ts.dt.hour.isin(SHIFT_H)].rename(columns={"st_id": "st", "snap_ts": "ts"}).reset_index(drop=True)
    live["est"] = stock_at(ev, live[["st", "ts"]])
    live = live.dropna(subset=["est"])
    e = live.est - live.bikes
    summ = pd.DataFrame([dict(rows=len(live), stations=live.st.nunique(), mae=round(e.abs().mean(), 3), median_ae=float(e.abs().median()),
                              bias=round(e.mean(), 3), within_1=round((e.abs() <= 1).mean(), 3), within_2=round((e.abs() <= 2).mean(), 3),
                              within_5=round((e.abs() <= 5).mean(), 3), corr=round(np.corrcoef(live.est, live.bikes)[0, 1], 3),
                              live_zero=round((live.bikes == 0).mean(), 3), est_zero=round((live.est <= 0).mean(), 3),
                              zero_hit=round(((live.est <= 0) & (live.bikes == 0)).sum() / max((live.bikes == 0).sum(), 1), 3))])
    summ.to_csv(OUT / "rebal_stock_recon_check.csv", index=False)
    byh = live.assign(e=e).groupby(live.ts.dt.hour).agg(mae=("e", lambda x: x.abs().mean()), bias=("e", "mean"),
                                                         within_2=("e", lambda x: (x.abs() <= 2).mean())).round(3)
    byh.to_csv(OUT / "rebal_stock_recon_check_hour.csv")
    # 날이 갈수록 어긋나는지(자료에 없는 이동이 쌓이면 편향이 커진다)
    byd = live.assign(e=e).groupby(live.ts.dt.date).e.agg(["mean", lambda x: x.abs().mean()]).round(3)
    pd.set_option("display.width", 250)
    print(summ.to_string(index=False)); print(byh.to_string()); print("날짜별 (편향, MAE):", byd.values.tolist())


if __name__ == "__main__":
    main()
