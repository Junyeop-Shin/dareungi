"""도로망 위 대여소 사이 이동시간 표(런북 10 R2). 트럭 동선 계산(R5)의 거리·시간 입력.

하는 일:
  1. 서울 차량 도로망(OpenStreetMap, osmnx로 받아 둔 graphml)에서 양방향으로 오갈 수 있는 가장 큰 덩어리만 남긴다
     (일방통행 막다른 길에 대여소가 붙으면 갈 수는 있어도 나올 수 없다)
  2. TOPIS 링크(road_topis.py)를 도로 간선에 겹쳐 붙인다: 간선 길이의 60% 이상이 링크 15m 안에 들고
     방향 차이가 45도 이하인 링크 가운데 가장 많이 겹치는 것. TOPIS 링크는 방향이 있어 상행·하행이 갈린다
  3. 간선 속도: TOPIS가 붙은 간선은 그 시각 TOPIS 속도, 아니면 같은 도로 등급(highway)의 TOPIS 붙은 간선 속도 중앙값,
     그것도 없는 등급(골목 등)은 MINOR_KMH. 간선 시간 = 길이 ÷ 속도. 저장하는 표는 × CALIB_X(지도 앱 대비 보정)
  4. 대여소를 가장 가까운 도로 지점(노드)에 붙이고, 구역 안 대여소끼리 최단 시간(초)과 최단 거리(m)를 낸다
입력: data/interim/rebal/seoul_drive.graphml, topis_link_geom.parquet, 운영 DB raw_traffic(그 시각 속도), 대여소·구역 표
출력: data/interim/rebal/edge_topis.parquet(간선 ↔ 링크 대응, 시각과 상관없어 한 번만), 반환값 = 이동시간 표
실행(표본): .venv/bin/python py/rebal/road_matrix.py N04 "2026-11-01 20:30"
"""
import sys
from pathlib import Path

import duckdb
import geopandas as gpd
import numpy as np
import osmnx as ox
import pandas as pd
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import dijkstra
from shapely import wkt

ROOT = Path(__file__).resolve().parents[2]
R = ROOT / "data/interim/rebal"
CRS_M = "EPSG:5179"                 # 미터 단위 평면 좌표(한국 UTM-K)
BUF_M, MIN_OVERLAP, MAX_ANGLE = 15, 0.6, 45
MINOR_KMH = 20.0                    # 임시값: TOPIS가 거의 안 붙는 골목 등급의 속도. [결정] 대상
MIN_COV = 0.1                       # 임시값: 등급 중앙값을 쓸 TOPIS 붙은 길이 비율 하한
CALIB_X = 1.4                       # 지도 앱(카카오, 25쌍) 대비 보정 배수. 도로망은 회전 제한·교차로 대기를 몰라 짧게 나온다(결정 로그 2026-12-05)
STATIONS = R / "stations.csv"       # 팀 프로젝트의 대여소 → 구역 표 사본(위치는 사람이 정할 때까지 임시)


def load_graph():
    G = ox.load_graphml(R / "seoul_drive.graphml")
    G = ox.truncate.largest_component(G, strongly=True)
    return ox.project_graph(G, to_crs=CRS_M)


def bearing(line):
    (x0, y0), (x1, y1) = line.coords[0], line.coords[-1]
    return np.degrees(np.arctan2(x1 - x0, y1 - y0)) % 360


def match_topis(edges):
    """간선(u, v, key) ↔ TOPIS link_id. 결과는 시각과 상관없어 파일로 한 번만 만든다."""
    out = R / "edge_topis.parquet"
    if out.exists():
        return pd.read_parquet(out)
    L = pd.read_parquet(R / "topis_link_geom.parquet")
    L = gpd.GeoDataFrame(L[["link_id"]], geometry=L.geometry.map(wkt.loads), crs="EPSG:4326").to_crs(CRS_M)
    E = edges.reset_index()[["u", "v", "key", "geometry"]]
    cand = gpd.sjoin(E, gpd.GeoDataFrame(L[["link_id"]], geometry=L.buffer(BUF_M), crs=CRS_M), predicate="intersects")
    lines = L.set_index("link_id").geometry
    rows = []
    for r in cand.itertuples():
        g, link = r.geometry, lines[r.link_id]
        if g.length == 0:
            continue
        overlap = g.intersection(link.buffer(BUF_M)).length / g.length
        if overlap < MIN_OVERLAP:
            continue
        # 링크에서 간선 가운데와 가장 가까운 곳 앞뒤 10m의 방향과 간선 방향을 비교한다(링크는 굽어 있을 수 있다)
        s = link.project(g.interpolate(0.5, normalized=True))
        a, b = link.interpolate(max(s - 10, 0)), link.interpolate(min(s + 10, link.length))
        lb = np.degrees(np.arctan2(b.x - a.x, b.y - a.y)) % 360
        diff = abs((bearing(g) - lb + 180) % 360 - 180)
        if diff <= MAX_ANGLE:
            rows.append((r.u, r.v, r.key, r.link_id, overlap))
    m = pd.DataFrame(rows, columns=["u", "v", "key", "link_id", "overlap"])
    m = m.sort_values("overlap", ascending=False).drop_duplicates(["u", "v", "key"])
    m.to_parquet(out, index=False)
    return m


def edge_speeds(edges, m, ts=None, sp=None):
    """간선마다 그 시각 속도(km/h)와 출처(topis / class / minor). sp(link_id, spd)를 주면 DB 대신 그것을 쓴다(시간대 평균 등)."""
    if sp is None:
        con = duckdb.connect(str(ROOT / "data/db/ops.duckdb"), read_only=True)
        sp = con.execute("SELECT link_id, spd FROM raw_traffic WHERE snap_ts = ?", [pd.Timestamp(ts)]).df()
        con.close()
    e = edges.reset_index()[["u", "v", "key", "highway", "length"]].copy()
    e["hw"] = e.highway.map(lambda h: h[0] if isinstance(h, list) else h)
    e = e.merge(m[["u", "v", "key", "link_id"]], how="left").merge(sp, how="left")
    # 등급 중앙값은 그 등급 길이의 MIN_COV 이상에 TOPIS가 붙은 등급만 쓴다. 골목(residential 등)은 1% 남짓만 붙고
    # 그것도 큰길 옆에 잘못 붙은 간선이라 큰길 속도가 골목 전체로 번진다(2026-11-02 확인)
    cov = e[e.spd.notna()].groupby("hw").length.sum() / e.groupby("hw").length.sum()
    by_class = e[e.hw.map(cov).fillna(0) >= MIN_COV].groupby("hw").spd.median()
    e["kmh"] = e.spd.fillna(e.hw.map(by_class)).fillna(MINOR_KMH)
    e["src"] = np.where(e.spd.notna(), "topis", np.where(e.hw.map(by_class).notna(), "class", "minor"))
    e["sec"] = e.length / (e.kmh / 3.6)
    return e


def station_nodes(G, region):
    st = pd.read_csv(STATIONS)
    st = st[st.region_id == region].dropna(subset=["lat", "lon"])
    pts = gpd.GeoSeries(gpd.points_from_xy(st.lon, st.lat), crs="EPSG:4326").to_crs(CRS_M)
    st["node"], st["snap_m"] = ox.distance.nearest_nodes(G, pts.x, pts.y, return_dist=True)
    return st.reset_index(drop=True)


def matrix(G, e, nodes):
    """구역 대여소끼리 (최단 시간 초, 최단 거리 m). 거리는 따로 구한 최단거리라 최단 시간 경로의 거리와 조금 다를 수 있다."""
    idx = {n: i for i, n in enumerate(G.nodes)}
    u, v = e.u.map(idx).to_numpy(), e.v.map(idx).to_numpy()
    n = len(idx)
    # 같은 두 노드 사이 간선이 여러 개면 가장 빠른 것만(csr는 중복을 더해 버린다)
    best = e.assign(ui=u, vi=v).sort_values("sec").drop_duplicates(["ui", "vi"])
    T = csr_matrix((best.sec, (best.ui, best.vi)), shape=(n, n))
    D = csr_matrix((best.length, (best.ui, best.vi)), shape=(n, n))
    src = np.array([idx[x] for x in nodes])
    return dijkstra(T, indices=src)[:, src], dijkstra(D, indices=src)[:, src]


if __name__ == "__main__":
    region, ts = sys.argv[1], sys.argv[2]
    G = load_graph()
    edges = ox.graph_to_gdfs(G, nodes=False)
    m = match_topis(edges)
    e = edge_speeds(edges, m, ts)
    st = station_nodes(G, region)
    t, d = matrix(G, e, st.node.to_numpy())
    print(f"도로망 노드 {G.number_of_nodes():,}, 간선 {len(edges):,}, TOPIS 붙은 간선 {len(m):,}({len(m)/len(edges):.1%})")
    print("간선 속도 출처(길이 기준):", (e.groupby("src").length.sum() / e.length.sum()).round(3).to_dict())
    print(f"{region} 대여소 {len(st)}곳, 도로까지 거리 중앙값 {st.snap_m.median():.0f}m, 100m 넘음 {(st.snap_m > 100).sum()}곳")
    np.save(R / f"tt_{region}.npy", t * CALIB_X);   # 저장하는 표는 보정한 값. 보정 전 비교(tt_by_band·tt_mapcheck)는 matrix()를 그대로 쓴다
    np.save(R / f"dd_{region}.npy", d); st.to_csv(R / f"tt_{region}_stations.csv", index=False)
