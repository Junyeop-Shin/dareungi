"""시간대별 대여소 사이 도로 이동시간(런북 10 R2 후속, 2026-12-04).

왜: R2 이동시간 표는 TOPIS 속도 한 번(2026-11-01 일요일 20:30)으로만 만들었다. 서버에 2.5주 쌓인 속도로
    평일 근무조 시간대에도 팀 가정(직선 거리 × 1.3 ÷ 20km/h)보다 빠른지, 시간대·날마다 얼마나 바뀌는지 본다.
    결과로 동선 계산(R5)에 쓸 속도 방식(시간대 평균 표 / 그 순간 속도)을 사람이 정한다.
입력: data/interim/rebal/raw_traffic_1117_1203.parquet(서버 운영 DB raw_traffic을 읽기 전용으로 내보낸 것),
      road_matrix.py가 쓰는 도로망·TOPIS 대응·대여소 표
출력: output/tables/rebal_tt_by_hour.csv(평일/주말 × 시각별), rebal_tt_by_day.csv(평일 근무조 날짜별),
      rebal_tt_pairs.csv(지도 앱과 비교할 대여소 쌍)
실행: .venv/bin/python py/rebal/tt_by_band.py N04
"""
import sys
from pathlib import Path

import numpy as np
import osmnx as ox
import pandas as pd

sys.path.append(str(Path(__file__).resolve().parent))
from road_matrix import R, ROOT, edge_speeds, load_graph, match_topis, matrix, station_nodes  # noqa: E402

OUT = ROOT / "output/tables"
TEAM_KMH, TEAM_DETOUR = 20.0, 1.3       # 팀 프로젝트 가정
SHIFT_H = {7, 8, 9, 13, 14, 15, 19, 20}  # 근무조 시각(common.SHIFTS)


def straight_m(st):
    """대여소끼리 직선 거리(m), 하버사인."""
    la, lo = np.radians(st.lat.to_numpy()), np.radians(st.lon.to_numpy())
    dla, dlo = la[:, None] - la[None, :], lo[:, None] - lo[None, :]
    a = np.sin(dla / 2) ** 2 + np.cos(la[:, None]) * np.cos(la[None, :]) * np.sin(dlo / 2) ** 2
    return 2 * 6_371_000 * np.arcsin(np.sqrt(a))


def summarize(t, team, off):
    """쌍(대각선 제외)의 팀 가정 대비 배수 중앙값, 평균 이동시간(분)."""
    return np.median(t[off] / team[off]), t[off].mean() / 60


def main(region):
    sp = pd.read_parquet(R / "raw_traffic_1117_1203.parquet")
    sp["wkend"] = sp.snap_ts.dt.dayofweek >= 5
    sp["hour"] = sp.snap_ts.dt.hour
    sp["day"] = sp.snap_ts.dt.date

    G = load_graph()
    edges = ox.graph_to_gdfs(G, nodes=False)
    m = match_topis(edges)
    st = station_nodes(G, region)
    nodes = st.node.to_numpy()
    team = straight_m(st) * TEAM_DETOUR / (TEAM_KMH / 3.6)
    off = ~np.eye(len(st), dtype=bool)   # 같은 도로 지점에 붙은 쌍은 시간 0이라 배수 비교에서 NaN이 된다(nan 함수로 뺀다)

    def tt(speeds):
        return matrix(G, edge_speeds(edges, m, sp=speeds), nodes)[0]

    # 1) 평일/주말 × 시각: 그 시각에 받은 모든 회차의 링크 평균 속도
    rows, mats = [], {}
    for (wk, h), g in sp.groupby(["wkend", "hour"]):
        t = tt(g.groupby("link_id", as_index=False).spd.mean())
        mats[(wk, h)] = t
        r, mins = summarize(t, team, off)
        rows.append(dict(daytype="주말" if wk else "평일", hour=h, shift=h in SHIFT_H, n_snaps=g.snap_ts.nunique(),
                         ratio_team=round(r, 3), mean_min=round(mins, 2)))
        print(rows[-1], flush=True)
    by_hour = pd.DataFrame(rows)
    # 쌍마다 평일 근무조 평균 대비 그 시각 배수(시간대 차이가 쌍마다 얼마나 다른가)
    wk_shift = np.mean([mats[(False, h)] for h in SHIFT_H], axis=0)
    by_hour["vs_wk_shift_med"] = [round(np.nanmedian(mats[k][off] / wk_shift[off]), 3) for k in mats]
    by_hour["vs_wk_shift_p90"] = [round(np.nanquantile(mats[k][off] / wk_shift[off], 0.9), 3) for k in mats]
    by_hour.to_csv(OUT / "rebal_tt_by_hour.csv", index=False)

    # 2) 평일 근무조 날짜별: 같은 시각대라도 날마다 얼마나 다른가(08시, 19시)
    rows = []
    for (d, h), g in sp[~sp.wkend & sp.hour.isin([8, 19])].groupby(["day", "hour"]):
        t = tt(g.groupby("link_id", as_index=False).spd.mean())
        r, mins = summarize(t, team, off)
        ref = mats[(False, h)]
        rows.append(dict(day=d, hour=h, ratio_team=round(r, 3), mean_min=round(mins, 2),
                         vs_hour_mean_p90=round(np.nanquantile(t[off] / ref[off], 0.9), 3)))
        print(rows[-1], flush=True)
    pd.DataFrame(rows).to_csv(OUT / "rebal_tt_by_day.csv", index=False)

    # 3) 지도 앱과 비교할 쌍 5개: 평일 08시 도로 시간의 10·30·50·70·90% 지점에서 하나씩(재현되게 고정)
    t8, i, j = mats[(False, 8)], *np.where(off)
    v = t8[i, j]
    pick = [np.argsort(v)[int(q * (len(v) - 1))] for q in (0.1, 0.3, 0.5, 0.7, 0.9)]
    pairs = pd.DataFrame([dict(from_name=st.name[i[k]], from_addr=st.address[i[k]], to_name=st.name[j[k]], to_addr=st.address[j[k]],
                               straight_m=round(straight_m(st)[i[k], j[k]]), road_min_wk08=round(v[k] / 60, 1),
                               road_min_wk19=round(mats[(False, 19)][i[k], j[k]] / 60, 1),
                               road_min_wk14=round(mats[(False, 14)][i[k], j[k]] / 60, 1),
                               team_min=round(team[i[k], j[k]] / 60, 1)) for k in pick])
    pairs.to_csv(OUT / "rebal_tt_pairs.csv", index=False)
    print(pairs.to_string())


if __name__ == "__main__":
    main(sys.argv[1])
