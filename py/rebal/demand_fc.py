"""대여소별 앞으로 3시간 대여 수·반납 수 예측: 나이브 vs LightGBM(런북 10 R4, 2026-12-05).

과제: 근무조 시각(07·08·09·13·14·15·19·20시) 정각에, 대여소마다 그 시각부터 3시간 동안의 대여 수와 반납 수를 따로 맞힌다.
나이브: 같은 대여소·시각·요일 유형(평일 / 주말·공휴일)의 최근 28일 평균(그날 전까지).
모형: LightGBM 포아송. 대여소(범주), 시각, 요일, 요일 유형, 월, 나이브 값, 1시간 전 대여·반납, 어제 같은 시각 3시간 합, 날씨.
      날씨는 관측값이다(운영에서는 예보로 바꿔야 해 성능이 조금 낙관적). 날씨를 뺀 판도 같이 낸다.
구간: 학습 2024-01 ~ 2025-06, 검증 2025-07 ~ 12(2B와 같다). 2026년(테스트)은 읽지 않는다.
억눌린 수요(빈 대여소에서 못 빌린 수요)는 아직 보정하지 않았다 — [결정] 대상.
입력: data/processed/rebal/station_hour.parquet, data/interim/rebal/stations.csv, 분석 DB holidays·wx_h(읽기 전용)
출력: output/tables/rebal_demand_val_<구역>.csv(방식별 검증 오차), rebal_demand_val_hour_<구역>.csv(시각별),
      data/processed/rebal/demand_pred_<구역>.parquet(검증 구간 예측, 목표 대수 계산 입력)
실행: .venv/bin/python py/rebal/demand_fc.py N04      # 구역 하나. ALL이면 전체
"""
import sys
from pathlib import Path

import lightgbm as lgb
import duckdb
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "output/tables"
ORIGIN_H = [7, 8, 9, 13, 14, 15, 19, 20]
TRAIN = ("2024-01-01", "2025-07-01")
VAL = ("2025-07-01", "2026-01-01")
H = 3


def frame(region):
    st = pd.read_csv(ROOT / "data/interim/rebal/stations.csv")
    ids = st.station_id.tolist() if region == "ALL" else st[st.region_id == region].station_id.tolist()
    sh = pd.read_parquet(ROOT / "data/processed/rebal/station_hour.parquet", filters=[("st", "in", ids)])
    con = duckdb.connect(str(ROOT / "data/db/dareungi.duckdb"), read_only=True)
    hol = set(con.execute("SELECT date FROM holidays").df().date.dt.date)
    wx = con.execute("SELECT ts, temp, rain_mm, rain_prev3h FROM wx_h").df()
    con.close()
    hours = pd.date_range("2023-11-01", "2025-12-31 23:00", freq="h")
    g = pd.MultiIndex.from_product([sorted(sh.st.unique()), hours], names=["st", "ts"])
    d = sh.set_index(["st", "ts"]).reindex(g, fill_value=0).reset_index()
    for c in ("rentals", "returns"):
        s = d.groupby("st")[c]
        d[f"{c}_3h"] = sum(s.shift(-k) for k in range(H))          # t, t+1, t+2시
        d[f"{c}_lag1"] = s.shift(1)
    o = d[d.ts.dt.hour.isin(ORIGIN_H)].copy()
    o["date"] = o.ts.dt.normalize()
    o["hour"], o["dow"], o["month"] = o.ts.dt.hour, o.ts.dt.dayofweek, o.ts.dt.month
    o["offday"] = (o.dow >= 5) | o.date.dt.date.isin(hol)
    o = o.merge(wx, on="ts", how="left").sort_values(["st", "hour", "date"]).reset_index(drop=True)
    for c in ("rentals", "returns"):
        # 나이브: 같은 대여소·시각·요일 유형의 최근 28일(그날 제외) 평균. transform은 원래 행 순서를 지킨다
        g = o.set_index("date").groupby(["st", "hour", "offday"])[f"{c}_3h"]
        o[f"naive_{c}"] = g.transform(lambda s: s.rolling("28D", closed="left").mean()).to_numpy()
        o[f"{c}_d1"] = o.groupby(["st", "hour"])[f"{c}_3h"].shift(1)  # 어제(직전 날) 같은 시각 3시간 합
    return o.dropna(subset=["naive_rentals", "naive_returns", "rentals_3h", "returns_3h"])


def scores(y, p):
    p = np.clip(p, 1e-6, None)
    dev = 2 * np.mean(np.where(y > 0, y * np.log(np.where(y > 0, y, 1) / p), 0) - (y - p))
    return dict(mae=round(np.mean(np.abs(y - p)), 4), rmse=round(np.sqrt(np.mean((y - p) ** 2)), 4), poisson_dev=round(dev, 4),
                bias=round(np.mean(p - y), 4))


def main(region):
    o = frame(region)
    tr = o[(o.date >= TRAIN[0]) & (o.date < TRAIN[1])]
    va = o[(o.date >= VAL[0]) & (o.date < VAL[1])].copy()
    print(f"{region}: 대여소 {o.st.nunique()}, 학습 {len(tr):,}행, 검증 {len(va):,}행", flush=True)
    base = ["st", "hour", "dow", "offday", "month"]
    rows, by_hour = [], []
    for c in ("rentals", "returns"):
        y = va[f"{c}_3h"].to_numpy(float)
        rows.append(dict(target=c, method="나이브(최근 28일 평균)", **scores(y, va[f"naive_{c}"].to_numpy())))
        va[f"p_naive_{c}"] = va[f"naive_{c}"]
        lag = [f"naive_{c}", "rentals_lag1", "returns_lag1", f"{c}_d1"]
        for name, feats in (("LightGBM(날씨 없음)", base + lag), ("LightGBM(관측 날씨)", base + lag + ["temp", "rain_mm", "rain_prev3h"])):
            X = lambda f: f[feats].assign(st=f.st.astype("category"), offday=f.offday.astype(int))
            Xtr, Xva = X(tr), X(va)
            Xva["st"] = pd.Categorical(Xva.st, categories=Xtr.st.cat.categories)
            m = lgb.LGBMRegressor(objective="poisson", n_estimators=400, learning_rate=0.05, num_leaves=63,
                                  min_child_samples=50, subsample=0.8, subsample_freq=1, colsample_bytree=0.8, verbose=-1)
            m.fit(Xtr, tr[f"{c}_3h"])
            p = m.predict(Xva)
            rows.append(dict(target=c, method=name, **scores(y, p)))
            va[f"p_{'lgbw' if '관측' in name else 'lgb'}_{c}"] = p
        for h, g in va.groupby("hour"):
            yy = g[f"{c}_3h"].to_numpy(float)
            by_hour.append(dict(target=c, hour=h, mean_actual=round(yy.mean(), 3), mae_naive=scores(yy, g[f"p_naive_{c}"])["mae"],
                                mae_lgb=scores(yy, g[f"p_lgb_{c}"])["mae"], mae_lgb_wx=scores(yy, g[f"p_lgbw_{c}"])["mae"]))
    # 목표 대수(target_stock.py)가 쓰는 검증 구간 예측. 운영에서 쓸 수 있는 날씨 없는 판
    keep = va[["st", "ts", "hour", "offday", "rentals_3h", "returns_3h", "p_lgb_rentals", "p_lgb_returns", "naive_rentals", "naive_returns"]]
    keep.to_parquet(ROOT / f"data/processed/rebal/demand_pred_{region}.parquet", index=False)
    r = pd.DataFrame(rows)
    r["mae_vs_naive"] = (r.mae / r.groupby("target").mae.transform("first")).round(3)
    r.to_csv(OUT / f"rebal_demand_val_{region}.csv", index=False)
    pd.DataFrame(by_hour).to_csv(OUT / f"rebal_demand_val_hour_{region}.csv", index=False)
    pd.set_option("display.width", 250)
    print(r.to_string(index=False))
    print(pd.DataFrame(by_hour).to_string(index=False))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "N04")
