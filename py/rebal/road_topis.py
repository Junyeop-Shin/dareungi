"""TOPIS 도로 링크의 모양(꼭짓점 좌표)과 정보를 받아 지도 좌표로 바꾼다(런북 10 R2).

왜: 실시간 도로 속도(collect_traffic)는 링크 번호로만 온다. 그 속도를 OpenStreetMap 도로에 얹으려면 링크마다
     실제 위치와 방향이 필요하다.
입력: 운영 DB topis_links(링크 목록, collect_traffic이 만든다). API: LinkInfo(도로명·시작·끝 지점·길이),
      LinkVerInfo(꼭짓점 좌표, GRS80 TM 중부원점 = EPSG:5181)
출력: data/interim/rebal/topis_link_geom.parquet  link_id, road_name, st_node_nm, ed_node_nm, map_dist(m),
      road_div_cd, axis_dir, geometry(WKT, 경위도 EPSG:4326, 꼭짓점 순서 = 링크 방향)
실행: .venv/bin/python py/rebal/road_topis.py   (링크 5,337개 × 호출 2번, 4개씩 동시에 약 3분)
"""
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import duckdb
import pandas as pd
from pyproj import Transformer
from shapely.geometry import LineString

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parents[1] / "jobs")]
from collect_traffic import get_xml   # noqa: E402   XML 받기·재시도·키 가리기를 그대로 쓴다

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data/interim/rebal/topis_link_geom.parquet"
TM = Transformer.from_crs("EPSG:5181", "EPSG:4326", always_xy=True)


def one(link_id):
    _, info = get_xml(f"LinkInfo/1/5/{link_id}")
    _, ver = get_xml(f"LinkVerInfo/1/1000/{link_id}")
    if not info or len(ver) < 2:
        return None
    pts = sorted(ver, key=lambda r: int(r["ver_seq"]))
    xy = [TM.transform(float(p["grs80tm_x"]), float(p["grs80tm_y"])) for p in pts]
    return {**info[0], "geometry": LineString(xy).wkt}


def main():
    con = duckdb.connect(str(ROOT / "data/db/ops.duckdb"), read_only=True)
    links = con.execute("SELECT link_id, road_div_cd, axis_dir FROM topis_links").df()
    con.close()
    with ThreadPoolExecutor(4) as ex:
        rows = [r for r in ex.map(one, links.link_id.tolist()) if r]
    d = pd.DataFrame(rows)
    d["link_id"] = d.link_id.astype("int64")
    d["map_dist"] = pd.to_numeric(d.map_dist, errors="coerce")
    d = d.merge(links, on="link_id", how="left")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    d.to_parquet(OUT, index=False)
    print(f"링크 {len(d):,}/{len(links):,}개 → {OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
