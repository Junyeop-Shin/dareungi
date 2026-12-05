"""지도 앱(카카오맵) 이동시간과 우리 도로 이동시간 비교 → 보정식 맞추기(런북 10 R2 후속, 2026-12-05).

왜: 우리 이동시간이 카카오보다 짧게 나와(5쌍 중앙 1.39배) 보정이 필요하다. 쌍 25개(4개 구역 + N04)를 모아
    '카카오 = a + b × 우리'를 맞추고, 배수 하나·팀 가정과 하나 빼고 맞추기(LOO)로 오차를 견준다(결정 로그 2026-12-05).
입력: data/interim/rebal/mapcheck_kakao.csv(사람이 클로드 데스크톱으로 카카오맵 '나중에 출발'에서 받은 값),
      output/tables/rebal_tt_mapcheck2_pairs.csv(6~25번 쌍), rebal_tt_pairs.csv(1~5번 쌍), 서버 도로 속도
출력: output/tables/rebal_tt_mapcheck_all.csv(쌍별 값), rebal_tt_calib.csv(방식별 오차·계수)
실행: .venv/bin/python py/rebal/tt_mapcheck.py
"""
import sys
from pathlib import Path

import numpy as np
import osmnx as ox
import pandas as pd

sys.path.append(str(Path(__file__).resolve().parent))
from road_matrix import R, ROOT, edge_speeds, load_graph, match_topis, matrix, station_nodes  # noqa: E402
from tt_by_band import TEAM_DETOUR, TEAM_KMH  # noqa: E402

OUT = ROOT / "output/tables"
HOUR = {"mon08": (False, 8), "tue19": (False, 19)}


def pairs():
    p1 = pd.read_csv(OUT / "rebal_tt_pairs.csv").assign(pair=range(1, 6), region="N04")
    p2 = pd.read_csv(OUT / "rebal_tt_mapcheck2_pairs.csv")
    return pd.concat([p1[["pair", "region", "from_name", "to_name"]], p2[["pair", "region", "from_name", "to_name"]]])


def loo(x, y, fit):
    """하나 빼고 맞춘 식으로 뺀 쌍을 예측 → 절대 오차(분)와 상대 오차."""
    pred = np.array([fit(np.delete(x, i), np.delete(y, i))(x[i]) for i in range(len(x))])
    return np.abs(pred - y), np.abs(pred - y) / y


def ratio_fit(x, y):
    b = np.median(y / x)
    return lambda v: b * v


def lin_fit(x, y):
    b, a = np.polyfit(x, y, 1)
    return lambda v: a + b * v


def main():
    k = pd.read_csv(R / "mapcheck_kakao.csv").merge(pairs(), on="pair")
    sp = pd.read_parquet(R / "raw_traffic_1117_1203.parquet")
    sp = sp[sp.snap_ts.dt.dayofweek < 5]
    G = load_graph()
    edges = ox.graph_to_gdfs(G, nodes=False)
    m = match_topis(edges)
    e_by = {d: edge_speeds(edges, m, sp=sp[sp.snap_ts.dt.hour == h].groupby("link_id", as_index=False).spd.mean())
            for d, (_, h) in HOUR.items()}

    rows = []
    for reg, g in k.groupby("region"):
        st = station_nodes(G, reg)
        need = sorted(set(g.from_name) | set(g.to_name))
        sub = st[st.name.isin(need)].drop_duplicates("name").reset_index(drop=True)
        pos = {n: i for i, n in enumerate(sub.name)}
        la, lo = np.radians(sub.lat.to_numpy()), np.radians(sub.lon.to_numpy())
        for d, e in e_by.items():
            t, dist = matrix(G, e, sub.node.to_numpy())
            for r in g[g.depart == d].itertuples():
                i, j = pos[r.from_name], pos[r.to_name]
                a = np.sin((la[i] - la[j]) / 2) ** 2 + np.cos(la[i]) * np.cos(la[j]) * np.sin((lo[i] - lo[j]) / 2) ** 2
                straight = 2 * 6_371_000 * np.arcsin(np.sqrt(a))
                rows.append(dict(pair=r.pair, depart=d, region=reg, from_name=r.from_name, to_name=r.to_name, match=r.match,
                                 kakao_min=r.kakao_min, kakao_km=r.kakao_km, ours_min=round(t[i, j] / 60, 2),
                                 ours_km=round(dist[i, j] / 1000, 2), straight_km=round(straight / 1000, 2),
                                 team_min=round(straight * TEAM_DETOUR / (TEAM_KMH / 3.6) / 60, 2), note=r.note))
    a = pd.DataFrame(rows).sort_values(["pair", "depart"])
    a.to_csv(OUT / "rebal_tt_mapcheck_all.csv", index=False)

    # 보정식은 월 08시 쌍으로 맞추고(LOO), 화 19시 5쌍은 08시 식을 그대로 써서 확인만 한다
    out = []
    for subset, q in [("전체", a.depart == "mon08"), ("지점 확인된 쌍(ok·near)", (a.depart == "mon08") & (a.match != "unconfirmed"))]:
        s = a[q]
        y = s.kakao_min.to_numpy(float)
        for name, x, fit in [("우리 × 배수", s.ours_min.to_numpy(), ratio_fit), ("우리: 고정 + 배수", s.ours_min.to_numpy(), lin_fit),
                             ("팀 가정 그대로", s.team_min.to_numpy(), lambda x_, y_: (lambda v: v)),
                             ("팀 가정 × 배수", s.team_min.to_numpy(), ratio_fit), ("팀 가정: 고정 + 배수", s.team_min.to_numpy(), lin_fit)]:
            ae, re = loo(x, y, fit)
            f = fit(x, y)
            out.append(dict(subset=subset, n=len(s), method=name, loo_mae_min=round(ae.mean(), 2), loo_mape=round(re.mean(), 3),
                            loo_median_ape=round(np.median(re), 3), fit_at_0=round(f(0.0), 2), fit_slope=round(f(1.0) - f(0.0), 3)))
    c = pd.DataFrame(out)
    # 19시 확인: 08시 전체 쌍으로 맞춘 '고정 + 배수'를 19시 우리 값에 적용
    s8, s19 = a[a.depart == "mon08"], a[a.depart == "tue19"]
    f = lin_fit(s8.ours_min.to_numpy(), s8.kakao_min.to_numpy(float))
    c19 = s19.assign(pred=f(s19.ours_min.to_numpy()))
    c.to_csv(OUT / "rebal_tt_calib.csv", index=False)
    pd.set_option("display.width", 250)
    print(a[["pair", "depart", "region", "match", "kakao_min", "ours_min", "team_min", "kakao_km", "ours_km", "straight_km"]].to_string(index=False))
    print(c.to_string(index=False))
    print("19시(08시 식 적용):", c19[["pair", "kakao_min", "ours_min", "pred"]].round(1).to_dict("records"))


if __name__ == "__main__":
    main()
