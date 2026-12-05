"""서울 차량 도로망을 OpenStreetMap 한국 전체 파일에서 잘라 만든다(런북 10 R2).

왜: osmnx가 기본으로 쓰는 공용 Overpass 서버는 서울 전체 요청을 혼잡·시간 초과로 두 번 거절했다(2026-11-01).
     Geofabrik의 한국 전체 파일(.osm.pbf, 약 290MB, 매일 갱신)은 받기만 하면 되고 같은 파일로 다시 만들 수 있다.
하는 일: 서울 둘레 네모(BBOX) 안에 점이 하나라도 있는 차량 도로(DRIVE 등급, 출입 금지·사유지·주차장 통로 제외)만
     뽑아 .osm(XML)로 쓰고, osmnx로 그래프를 만들어 graphml로 저장한다. 일방통행은 osmnx가 oneway 태그로 처리한다.
     등급 목록은 osmnx의 'drive' 거르기와 같은 뜻으로 맞췄다(서비스 도로는 주차장 통로·진입로만 뺀다).
입력: data/interim/rebal/south-korea-latest.osm.pbf  (https://download.geofabrik.de/asia/south-korea-latest.osm.pbf)
출력: data/interim/rebal/seoul_roads.osm(중간 파일), seoul_drive.graphml
실행: .venv/bin/python py/rebal/road_graph.py   (몇 분)
"""
from pathlib import Path

import osmium
import osmnx as ox

ROOT = Path(__file__).resolve().parents[2]
R = ROOT / "data/interim/rebal"
BBOX = (126.76, 37.41, 127.19, 37.72)     # 경도·위도 최소, 최대. 서울 경계보다 조금 넓게(경계 근처 길로 돌아가는 경로)
DRIVE = {"motorway", "motorway_link", "trunk", "trunk_link", "primary", "primary_link", "secondary", "secondary_link",
         "tertiary", "tertiary_link", "unclassified", "residential", "living_street", "service", "road"}


def keep(tags):
    if tags.get("highway") not in DRIVE or tags.get("area") == "yes":
        return False
    if tags.get("access") in ("private", "no") or tags.get("motor_vehicle") == "no" or tags.get("motorcar") == "no":
        return False
    return not (tags.get("highway") == "service" and tags.get("service") in ("parking_aisle", "driveway", "emergency_access"))


def inside(n):
    return n.location.valid() and BBOX[0] <= n.lon <= BBOX[2] and BBOX[1] <= n.lat <= BBOX[3]


def main():
    pbf, xml = R / "south-korea-latest.osm.pbf", R / "seoul_roads.osm"
    n = 0
    # 길과 그 길이 가리키는 점을 함께 써야 osmnx가 읽을 수 있다(BackReferenceWriter가 점을 뒤에서 채운다)
    with osmium.BackReferenceWriter(str(xml), ref_src=str(pbf), overwrite=True) as w:
        # 위치 캐시는 점(node)을 읽어야 채워진다. 거르기 전에 캐시가 먼저 돈다
        fp = osmium.FileProcessor(str(pbf), osmium.osm.NODE | osmium.osm.WAY).with_locations()
        for way in fp.with_filter(osmium.filter.EntityFilter(osmium.osm.WAY)).with_filter(osmium.filter.KeyFilter("highway")):
            if keep(way.tags) and any(inside(x) for x in way.nodes):
                w.add_way(way)
                n += 1
    G = ox.graph_from_xml(xml, bidirectional=False, simplify=True, retain_all=False)
    ox.save_graphml(G, R / "seoul_drive.graphml")
    print(f"길 {n:,}개 → 노드 {G.number_of_nodes():,}, 간선 {G.number_of_edges():,}")


if __name__ == "__main__":
    main()
