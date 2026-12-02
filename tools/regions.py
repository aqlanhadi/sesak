"""Build the real-world region bundles in bundle/regions/<name>/.

A region is a bbox or a union of admin districts plus a cordon buffer. For each region:
  roads.osm.pbf        street and rail network, transit stops, signals, route and
                       turn-restriction relations (complete ways, members may dangle).
                       Trimmed for size: no metadata, a tag whitelist, no tracks / driveways /
                       parking aisles / alleys, and shape points thinned to 2 m (junction,
                       tagged and relation nodes are always kept)
  population.tif       WorldPop 2025 constrained, persons per 3-arc-second cell
  landuse.tif          dominant OSM land use per cell (codes in LANDUSE_CODES)
  buildings.tif        OSM footprint m2 per cell by centroid: 1 residential, 2 non-residential, 3 untyped
  pois.tif             count of job-like OSM POIs per cell (shops, offices, amenities, ...)
  boundaries.geojson   OSM admin areas (levels 4, 6, 8) touching the bbox, plus the clip box
  control_totals.csv   DOSM district population (thousands) by year, sex, age, ethnicity
  stats.json           counts and tag-coverage figures for a quick sanity check

All rasters share the WorldPop grid (EPSG:4326, about 92 m), so cell (r, c) lines up across files.
Raster cells outside the region polygon are 0.

Usage:  uv run python tools/regions.py [region ...]
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
import osmium
import rasterio
import rasterio.features
import rasterio.windows
import shapely
from shapely import wkb

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / ".cache" / "raw"
OUT = ROOT / "bundle" / "regions"
PBF = RAW / "malaysia-singapore-brunei-latest.osm.pbf"
POP = RAW / "mys_pop_2025_CN_100m_R2025A_v1.tif"
DOSM = RAW / "population_district.csv"

SOURCES = {
    "osm": {"url": "https://download.geofabrik.de/asia/malaysia-singapore-brunei-latest.osm.pbf",
            "license": "ODbL 1.0, (c) OpenStreetMap contributors", "file": PBF.name},
    "worldpop": {"url": "https://data.worldpop.org/GIS/Population/Global_2015_2030/R2025A/2025/MYS/v1/100m/constrained/"
                        "mys_pop_2025_CN_100m_R2025A_v1.tif",
                 "license": "CC BY 4.0, WorldPop (www.worldpop.org), release R2025A", "file": POP.name},
    "dosm": {"url": "https://storage.dosm.gov.my/population/population_district.csv",
             "license": "CC BY 4.0, Department of Statistics Malaysia via OpenDOSM", "file": DOSM.name},
}

KV_DISTRICTS = [("W.P. Kuala Lumpur", "W.P. Kuala Lumpur"), ("W.P. Putrajaya", "W.P. Putrajaya"),
                ("Selangor", "Petaling"), ("Selangor", "Klang"), ("Selangor", "Gombak"),
                ("Selangor", "Ulu Langat"), ("Selangor", "Sepang"), ("Selangor", "Kuala Langat")]

SOUTH_DISTRICTS = [("W.P. Kuala Lumpur", "W.P. Kuala Lumpur"), ("W.P. Putrajaya", "W.P. Putrajaya"),
                   ("Selangor", "Petaling"), ("Selangor", "Sepang")]

REGIONS = {
    # The study area: KL (the main destination) plus the southern suburb belt that feeds it
    # (PJ, Subang, Shah Alam, Puchong, Cyberjaya, Putrajaya, Sepang), with a 1 km cordon.
    "south_corridor": {"admin": ["Kuala Lumpur", "Petaling", "Putrajaya", "Sepang"], "buffer_km": 1.0,
                       "districts": SOUTH_DISTRICTS},
    # Cyberjaya (OSM rel 10043206) + Putrajaya (rel 4443881), padded about 2.5 km so the
    # MEX / SKVE / ELITE interchanges and the Dengkil and Puchong edges sit inside the cordon.
    "cyberjaya": {"bbox": (101.600, 2.855, 101.755, 3.005),
                  "districts": [("W.P. Putrajaya", "W.P. Putrajaya"), ("Selangor", "Sepang")]},
    # KL, Putrajaya, Petaling, Klang, Gombak, Hulu Langat, northern Sepang (to KLIA) and Kuala Langat.
    "klang_valley": {"bbox": (101.200, 2.700, 101.950, 3.420), "districts": KV_DISTRICTS},
}

ROAD_HW = {"motorway", "motorway_link", "trunk", "trunk_link", "primary", "primary_link", "secondary",
           "secondary_link", "tertiary", "tertiary_link", "unclassified", "residential", "living_street",
           "service", "road", "busway", "bus_guideway", "cycleway"}
DRIVE_HW = ROAD_HW - {"cycleway", "busway", "bus_guideway"}
MINOR_SERVICE = {"parking_aisle", "driveway", "drive-through", "alley", "emergency_access"}
SIMPLIFY_M = 2.0
TAG_KEYS = {"highway", "lanes", "maxspeed", "oneway", "junction", "name", "ref", "access", "motor_vehicle", "motorcar",
            "bus", "psv", "bicycle", "foot", "cycleway", "busway", "bridge", "tunnel", "layer", "toll", "railway",
            "public_transport", "route", "type", "restriction", "except", "network", "service", "barrier", "area",
            "width", "sidewalk", "crossing", "direction", "traffic_signals", "from", "to", "operator", "colour"}
TAG_PREFIXES = ("lanes:", "maxspeed:", "oneway:", "restriction:", "cycleway:", "busway:", "turn:", "bus:", "psv:",
                "access:", "name:en")
RAIL = {"rail", "subway", "light_rail", "monorail", "narrow_gauge"}
ROUTES = {"bus", "subway", "light_rail", "monorail", "train", "bicycle", "trolleybus"}

LANDUSE_CODES = {"none": 0, "residential": 1, "commercial": 2, "retail": 3, "industrial": 4, "education": 5,
                 "institutional": 6, "health": 7, "transport": 8, "open": 9}
RES_BUILDINGS = {"house", "residential", "apartments", "terrace", "detached", "semidetached_house", "bungalow",
                 "dormitory", "flats", "condominium", "hut", "stilt_house"}
NONRES_BUILDINGS = {"commercial", "office", "retail", "industrial", "warehouse", "school", "university", "college",
                    "hospital", "hotel", "mall", "supermarket", "government", "public", "civic", "kindergarten",
                    "factory", "manufacture", "shop", "shophouse", "train_station", "transportation", "data_center",
                    "clinic", "fire_station", "police", "service"}
NON_JOB_AMENITY = {"parking", "parking_space", "parking_entrance", "bench", "waste_basket", "waste_disposal",
                   "recycling", "toilets", "drinking_water", "shelter", "bicycle_parking", "motorcycle_parking",
                   "vending_machine", "atm", "telephone", "fountain", "grave_yard", "post_box", "loading_dock",
                   "water_point", "hunting_stand", "clock", "letter_box", "charging_station"}


def in_box(lon: float, lat: float, b) -> bool:
    return b[0] <= lon <= b[2] and b[1] <= lat <= b[3]


def region_geometry(cfg) -> shapely.Geometry:
    if "bbox" in cfg:
        return shapely.box(*cfg["bbox"])
    fab = osmium.geom.WKBFactory()
    parts = []
    fp = (osmium.FileProcessor(str(PBF)).with_areas(osmium.filter.TagFilter(("boundary", "administrative")))
          .with_filter(osmium.filter.EntityFilter(osmium.osm.AREA)))
    for a in fp:
        if a.tags.get("admin_level") in ("4", "6") and a.tags.get("name") in cfg["admin"] and not a.from_way():
            parts.append(wkb.loads(fab.create_multipolygon(a), hex=True))
    if len(parts) != len(cfg["admin"]):
        sys.exit(f"expected {len(cfg['admin'])} admin areas, found {len(parts)}")
    g = shapely.union_all(parts).buffer(cfg.get("buffer_km", 0) / 111.0)
    return shapely.set_precision(g.simplify(0.0002), 1e-5)


def outer_bbox(g) -> tuple[float, ...]:
    x0, y0, x1, y1 = g.bounds
    return (math.floor(x0 * 1000) / 1000, math.floor(y0 * 1000) / 1000,
            math.ceil(x1 * 1000) / 1000, math.ceil(y1 * 1000) / 1000)


def haversine_m(a, b) -> float:
    lon1, lat1, lon2, lat2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 12_742_000 * math.asin(math.sqrt(h))


def file_md5(p: Path) -> str:
    h = hashlib.md5()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# --------------------------------------------------------------------------
# OSM clipping: two passes, complete ways, relations kept if any member is kept


def clip(geom, out: Path, keep_way, keep_node, keep_rel, keys: tuple[str, ...], stats_way=None) -> dict:
    bbox = geom.bounds
    shapely.prepare(geom)
    nodes: set[int] = set()
    ways: set[int] = set()
    rels: set[int] = set()
    bad_loc = 0
    fp = (osmium.FileProcessor(str(PBF)).with_locations()
          .with_filter(osmium.filter.KeyFilter(*keys)))
    for o in fp:
        if o.is_node():
            if keep_node(o.tags) and in_box(o.location.lon, o.location.lat, bbox) \
                    and shapely.contains_xy(geom, o.location.lon, o.location.lat):
                nodes.add(o.id)
        elif o.is_way():
            if not keep_way(o.tags):
                continue
            try:
                pts = [(n.lon, n.lat) for n in o.nodes]
            except osmium.InvalidLocationError:
                bad_loc += 1
                continue
            if not any(in_box(x, y, bbox) for x, y in pts):
                continue
            inside = shapely.contains_xy(geom, *np.array(pts).T)
            if inside.any():
                ways.add(o.id)
                nodes.update(n.ref for n in o.nodes)
                if stats_way:
                    stats_way(o, pts, inside)
        elif o.is_relation():
            if keep_rel(o.tags) and any(
                (m.type == "w" and m.ref in ways) or (m.type == "n" and m.ref in nodes) for m in o.members
            ):
                rels.add(o.id)

    out.unlink(missing_ok=True)
    with osmium.SimpleWriter(str(out)) as w:
        fp = (osmium.FileProcessor(str(PBF))
              .with_filter(osmium.filter.IdFilter(nodes).enable_for(osmium.osm.NODE))
              .with_filter(osmium.filter.IdFilter(ways).enable_for(osmium.osm.WAY))
              .with_filter(osmium.filter.IdFilter(rels).enable_for(osmium.osm.RELATION)))
        for o in fp:
            w.add(o)
    return {"nodes": len(nodes), "ways": len(ways), "relations": len(rels), "ways_missing_locations": bad_loc}


def keep_tag(k: str) -> bool:
    return k in TAG_KEYS or k.startswith(TAG_PREFIXES)


def trim_roads(path: Path) -> dict:
    """Strip metadata and unused tags, and thin shape points with Douglas-Peucker at SIMPLIFY_M.
    Way endpoints, nodes shared by several ways, tagged nodes and relation members are never removed."""
    use: Counter = Counter()
    keep_nodes: set[int] = set()
    for o in osmium.FileProcessor(str(path)):
        if o.is_node():
            if any(keep_tag(t.k) for t in o.tags):
                keep_nodes.add(o.id)
        elif o.is_way():
            refs = [n.ref for n in o.nodes]
            use.update(refs)
            use[refs[0]] += 1
            use[refs[-1]] += 1
        else:
            keep_nodes.update(m.ref for m in o.members if m.type == "n")
    keep_nodes.update(r for r, c in use.items() if c > 1)

    def dp(pts, lo, hi, keep):
        if hi <= lo + 1:
            return
        (x0, y0), (x1, y1) = pts[lo], pts[hi]
        dx, dy = x1 - x0, y1 - y0
        length = math.hypot(dx, dy) or 1e-9
        best, bi = -1.0, -1
        for i in range(lo + 1, hi):
            dist = abs(dy * (pts[i][0] - x0) - dx * (pts[i][1] - y0)) / length
            if dist > best:
                best, bi = dist, i
        if best > SIMPLIFY_M:
            keep[bi] = True
            dp(pts, lo, bi, keep)
            dp(pts, bi, hi, keep)

    new_ways: dict[int, list[int]] = {}
    used: set[int] = set()
    len_before = len_after = 0.0
    fp = osmium.FileProcessor(str(path)).with_locations().with_filter(osmium.filter.EntityFilter(osmium.osm.WAY))
    for w in fp:
        refs = [n.ref for n in w.nodes]
        c = math.cos(math.radians(w.nodes[0].lat))
        pts = [(n.lon * 111_320 * c, n.lat * 110_574) for n in w.nodes]
        keep = [r in keep_nodes for r in refs]
        keep[0] = keep[-1] = True
        anchors = [i for i, k in enumerate(keep) if k]
        for a, b in zip(anchors, anchors[1:]):
            dp(pts, a, b, keep)
        new_ways[w.id] = [r for r, k in zip(refs, keep) if k]
        used.update(new_ways[w.id])
        len_before += sum(math.dist(pts[i], pts[i + 1]) for i in range(len(pts) - 1))
        kept = [p for p, k in zip(pts, keep) if k]
        len_after += sum(math.dist(kept[i], kept[i + 1]) for i in range(len(kept) - 1))

    tmp = path.with_suffix(".tmp.pbf")
    tmp.unlink(missing_ok=True)
    n_before = n_after = 0
    with osmium.SimpleWriter(osmium.io.File(str(tmp), "pbf,add_metadata=false")) as wr:
        for o in osmium.FileProcessor(str(path)):
            tags = {t.k: t.v for t in o.tags if keep_tag(t.k)}
            if o.is_node():
                n_before += 1
                if o.id in used or o.id in keep_nodes:
                    n_after += 1
                    wr.add(o.replace(tags=tags))
            elif o.is_way():
                wr.add(o.replace(tags=tags, nodes=new_ways[o.id]))
            else:
                wr.add(o.replace(tags=tags))
    tmp.replace(path)
    return {"simplify_m": SIMPLIFY_M, "nodes_before": n_before, "nodes_after": n_after,
            "way_length_change_pct": round(100 * (len_after / len_before - 1), 2)}


def build_roads(geom, d: Path) -> dict:
    km = Counter()
    tagged = Counter()
    refs: dict[str, float] = Counter()

    def stats_way(w, pts, inside):
        hw = w.tags.get("highway")
        if hw not in ROAD_HW:
            return
        length = sum(haversine_m(pts[i], pts[i + 1]) for i in range(len(pts) - 1) if inside[i]) / 1000
        km[hw] += length
        if hw in DRIVE_HW:
            km["_drive"] += length
            for k in ("lanes", "maxspeed", "oneway", "name"):
                if k in w.tags:
                    tagged[k] += length
            if any(k.startswith("busway") or k.startswith("bus:lanes") or k == "lanes:bus" for k, _ in w.tags):
                tagged["bus_lane_tags"] += length
            if any(k.startswith("cycleway") for k, _ in w.tags):
                tagged["cycleway_tags"] += length
        if hw in ("motorway", "trunk") and "ref" in w.tags:
            refs[w.tags["ref"]] += length

    def keep_way(t):
        if t.get("highway") == "service" and t.get("service") in MINOR_SERVICE:
            return False
        return t.get("highway") in ROAD_HW or t.get("railway") in RAIL

    def keep_node(t):
        return (t.get("highway") in ("bus_stop", "traffic_signals", "toll_gantry", "stop", "give_way", "mini_roundabout")
                or "public_transport" in t or t.get("railway") in ("station", "halt", "stop")
                or t.get("amenity") in ("bus_station", "parking_entrance") or t.get("barrier") == "toll_booth")

    def keep_rel(t):
        return (t.get("type") == "restriction" or (t.get("type") == "route" and t.get("route") in ROUTES)
                or t.get("type") == "route_master")

    counts = clip(geom, d / "roads.osm.pbf", keep_way, keep_node, keep_rel,
                  ("highway", "railway", "public_transport", "amenity", "barrier", "type"), stats_way)

    counts["trim"] = trim_roads(d / "roads.osm.pbf")

    # count a few things the engine will care about
    feats = Counter()
    for o in osmium.FileProcessor(str(d / "roads.osm.pbf")):
        t = o.tags
        if o.is_node():
            for k, v in (("highway", "traffic_signals"), ("highway", "bus_stop"), ("railway", "station"), ("barrier", "toll_booth")):
                if t.get(k) == v:
                    feats[f"{v}_nodes"] += 1
        elif o.is_way() and t.get("junction") in ("roundabout", "circular"):
            feats["roundabout_ways"] += 1
        elif o.is_relation():
            if t.get("type") == "restriction":
                feats["turn_restrictions"] += 1
            elif t.get("type") == "route":
                feats[f"route_{t.get('route')}"] += 1

    drive = km.pop("_drive", 0) or 1
    return {
        **counts, **dict(feats),
        "road_km_by_class": {k: round(v, 1) for k, v in km.most_common()},
        "drivable_km": round(drive, 1),
        "tag_coverage_share_of_drivable_km": {k: round(v / drive, 3) for k, v in tagged.items()},
        "expressway_refs_km": {k: round(v, 1) for k, v in refs.most_common(25)},
    }


# --------------------------------------------------------------------------
# Rasters on the WorldPop grid


def build_population(geom, d: Path):
    with rasterio.open(POP) as src:
        win = rasterio.windows.from_bounds(*outer_bbox(geom), transform=src.transform).round_offsets().round_lengths()
        arr = src.read(1, window=win, masked=True).filled(0).astype("float32")
        tr = src.window_transform(win)
        inside = rasterio.features.geometry_mask([geom], arr.shape, tr, invert=True)
        arr[~inside] = 0
        profile = {"driver": "GTiff", "height": arr.shape[0], "width": arr.shape[1], "count": 1, "dtype": "float32",
                   "crs": src.crs, "transform": tr, "compress": "deflate", "predictor": 3, "nodata": None}
    with rasterio.open(d / "population.tif", "w", **profile) as dst:
        dst.write(arr, 1)
        dst.update_tags(1, name="persons", source="WorldPop R2025A, 2025, constrained")
    return ({"cells": int(arr.size), "populated_cells": int((arr > 0).sum()), "persons": round(float(arr.sum())),
             "max_persons_per_cell": round(float(arr.max()), 1), "grid_shape": list(arr.shape),
             "cell_deg": [tr.a, -tr.e]}, tr, inside)


def landuse_class(t) -> int | None:
    lu, am, b = t.get("landuse"), t.get("amenity"), t.get("building")
    if am in ("hospital", "clinic") or t.get("healthcare"):
        return LANDUSE_CODES["health"]
    if lu == "education" or am in ("school", "university", "college", "kindergarten"):
        return LANDUSE_CODES["education"]
    if lu in ("residential",):
        return LANDUSE_CODES["residential"]
    if lu in ("commercial",) or t.get("office"):
        return LANDUSE_CODES["commercial"]
    if lu in ("retail",) or b in ("retail", "mall"):
        return LANDUSE_CODES["retail"]
    if lu in ("industrial", "port", "quarry"):
        return LANDUSE_CODES["industrial"]
    if lu in ("institutional", "government", "military", "religious") or am in ("townhall", "courthouse"):
        return LANDUSE_CODES["institutional"]
    if lu == "railway" or t.get("aeroway") == "aerodrome":
        return LANDUSE_CODES["transport"]
    if lu in ("forest", "grass", "recreation_ground", "cemetery", "farmland", "orchard", "meadow", "plantation") \
            or t.get("leisure") in ("park", "golf_course", "nature_reserve") or t.get("natural") in ("wood", "water", "wetland"):
        return LANDUSE_CODES["open"]
    return None


# order in which classes are burned in: later wins, so specific uses overwrite broad ones
BURN_ORDER = ["open", "transport", "residential", "industrial", "institutional", "commercial", "retail", "education", "health"]


def is_poi(t) -> bool:
    am = t.get("amenity")
    return bool(t.get("shop") or t.get("office") or t.get("craft") or t.get("healthcare")
                or t.get("tourism") in ("hotel", "motel", "hostel", "guest_house")
                or (am and am not in NON_JOB_AMENITY))


def build_activity(geom, d: Path, tr, inside) -> dict:
    ctx = d.parent.parent.parent / ".cache" / f"context-{d.name}.osm.pbf"
    ctx.parent.mkdir(parents=True, exist_ok=True)
    ctx_counts = clip(
        geom, ctx,
        keep_way=lambda t: True, keep_node=is_poi,
        keep_rel=lambda t: t.get("type") == "multipolygon",
        keys=("landuse", "building", "amenity", "shop", "office", "craft", "healthcare", "tourism", "leisure",
              "natural", "aeroway"),
    )
    fab = osmium.geom.WKBFactory()
    inv = ~tr
    h, w = inside.shape
    bld = np.zeros((3, h, w), dtype="float64")
    pois = np.zeros((h, w), dtype="uint16")
    shapes: dict[str, list] = defaultdict(list)
    n_bld = Counter()

    def cell(lon, lat):
        c, r = inv * (lon, lat)
        r, c = int(math.floor(r)), int(math.floor(c))
        return (r, c) if 0 <= r < h and 0 <= c < w else None

    fp = osmium.FileProcessor(str(ctx)).with_areas()
    for o in fp:
        t = o.tags
        if o.is_node():
            if is_poi(t) and (rc := cell(o.location.lon, o.location.lat)):
                pois[rc] += 1
            continue
        if not o.is_area():
            continue
        try:
            g = wkb.loads(fab.create_multipolygon(o), hex=True)
        except Exception:
            continue
        cls = landuse_class(t)
        b = t.get("building")
        if cls is not None and not b:
            shapes[next(k for k, v in LANDUSE_CODES.items() if v == cls)].append(g)
        c = g.centroid
        rc = cell(c.x, c.y)
        if rc is None:
            continue
        if b:
            m2 = g.area * (111_320 * math.cos(math.radians(c.y))) * 110_574
            band = 0 if b in RES_BUILDINGS else 1 if b in NONRES_BUILDINGS else 2
            bld[band][rc] += m2
            n_bld[("residential", "nonresidential", "untyped")[band]] += 1
        if is_poi(t):
            pois[rc] += 1

    lu = np.zeros((h, w), dtype="uint8")
    for name in BURN_ORDER:
        if shapes[name]:
            rasterio.features.rasterize(((g, LANDUSE_CODES[name]) for g in shapes[name]), out=lu, transform=tr)
    lu[~inside] = 0
    pois[~inside] = 0
    bld[:, ~inside] = 0
    bld = np.rint(bld).astype("uint32")  # whole square metres

    base = {"driver": "GTiff", "height": h, "width": w, "crs": "EPSG:4326", "transform": tr, "compress": "deflate"}
    with rasterio.open(d / "landuse.tif", "w", **base, count=1, dtype="uint8") as dst:
        dst.write(lu, 1)
        dst.update_tags(**{f"code_{v}": k for k, v in LANDUSE_CODES.items()})
    with rasterio.open(d / "buildings.tif", "w", **base, count=3, dtype="uint32", predictor=2) as dst:
        dst.write(bld)
        for i, n in enumerate(("residential_m2", "nonresidential_m2", "untyped_m2"), 1):
            dst.set_band_description(i, n)
    with rasterio.open(d / "pois.tif", "w", **base, count=1, dtype="uint16") as dst:
        dst.write(pois, 1)
        dst.set_band_description(1, "job_like_poi_count")

    ctx.unlink()  # big (all buildings); rebuildable from the country extract
    return {
        "context_clip": ctx_counts,
        "landuse_cells": {k: int((lu == v).sum()) for k, v in LANDUSE_CODES.items()},
        "buildings": dict(n_bld),
        "building_footprint_km2": {n: round(float(bld[i].sum()) / 1e6, 2)
                                   for i, n in enumerate(("residential", "nonresidential", "untyped"))},
        "pois": int(pois.sum()),
    }


# --------------------------------------------------------------------------
# Boundaries and control totals


def build_boundaries(geom, d: Path) -> dict:
    fab = osmium.geom.WKBFactory()
    box = geom
    feats = [{"type": "Feature", "properties": {"kind": "region"}, "geometry": shapely.geometry.mapping(geom)}]
    fp = (osmium.FileProcessor(str(PBF)).with_areas(osmium.filter.TagFilter(("boundary", "administrative")))
          .with_filter(osmium.filter.EntityFilter(osmium.osm.AREA)))
    for a in fp:
        lvl = a.tags.get("admin_level")
        if lvl not in ("4", "6", "8") or a.from_way():
            continue
        g = wkb.loads(fab.create_multipolygon(a), hex=True)
        if g.intersects(box):
            feats.append({"type": "Feature",
                          "properties": {"kind": "admin", "admin_level": int(lvl), "name": a.tags.get("name"),
                                         "osm_relation": a.orig_id()},
                          "geometry": shapely.geometry.mapping(shapely.set_precision(g.simplify(0.00005), 1e-5))})
    (d / "boundaries.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": feats}))
    return {f"admin_level_{k}": v for k, v in sorted(Counter(f["properties"].get("admin_level") for f in feats[1:]).items())}


def build_control_totals(districts, d: Path) -> dict:
    want = set(districts)
    n = 0
    latest = {}
    with open(DOSM, newline="") as src, open(d / "control_totals.csv", "w", newline="") as dst:
        r = csv.DictReader(src)
        w = csv.writer(dst)
        w.writerow(["state", "district", "year", "sex", "age", "ethnicity", "population_thousands"])
        for row in r:
            if (row["state"], row["district"]) in want:
                year = row["date"][:4]
                w.writerow([row["state"], row["district"], year, row["sex"], row["age"], row["ethnicity"], row["population"]])
                n += 1
                if row["sex"] == "both" and row["age"] == "overall" and row["ethnicity"] == "overall":
                    latest[row["district"]] = max(latest.get(row["district"], ("0", 0)), (year, float(row["population"])))
    return {"rows": n, "latest_total_thousands": {k: {"year": int(y), "pop": p} for k, (y, p) in latest.items()}}


# --------------------------------------------------------------------------


def osm_timestamp() -> str:
    hdr = osmium.io.Reader(str(PBF), osmium.osm.osm_entity_bits.NOTHING).header()
    return hdr.get("osmosis_replication_timestamp", "")


def main(names: list[str]) -> None:
    for p in (PBF, POP, DOSM):
        if not p.exists():
            sys.exit(f"missing {p}; see bundle/README.md for the download commands")
    manifest_path = OUT.parent / "manifest.json"
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {"regions": {}}
    manifest["sources"] = {k: {**v, "md5": file_md5(RAW / v["file"])} for k, v in SOURCES.items()}
    manifest["sources"]["osm"]["replication_timestamp"] = osm_timestamp()
    manifest["grid"] = "WorldPop 3 arc-second grid, EPSG:4326; every raster in a region shares it"
    manifest["traffic"] = "left-hand; lane index 0 is the kerb lane"

    for name in names or list(REGIONS):
        cfg = REGIONS[name]
        d = OUT / name
        d.mkdir(parents=True, exist_ok=True)
        t0 = time.time()
        geom = region_geometry(cfg)
        bbox = outer_bbox(geom)
        stats = {"bbox_lon_lat": bbox, "definition": cfg.get("admin") or "bbox", "buffer_km": cfg.get("buffer_km", 0)}
        print(f"[{name}] roads ...", flush=True)
        stats["roads"] = build_roads(geom, d)
        print(f"[{name}] population ...", flush=True)
        stats["population"], tr, inside = build_population(geom, d)
        print(f"[{name}] activity ...", flush=True)
        stats["activity"] = build_activity(geom, d, tr, inside)
        print(f"[{name}] boundaries + control totals ...", flush=True)
        stats["boundaries"] = build_boundaries(geom, d)
        stats["control_totals"] = build_control_totals(cfg["districts"], d)
        stats["files_mb"] = {p.name: round(p.stat().st_size / 1e6, 2) for p in sorted(d.iterdir()) if p.name != "stats.json"}
        stats["build_s"] = round(time.time() - t0, 1)
        (d / "stats.json").write_text(json.dumps(stats, indent=2) + "\n")
        manifest["regions"][name] = {"bbox_lon_lat": bbox, "definition": stats["definition"], "districts": cfg["districts"],
                                     "files_mb": stats["files_mb"]}
        print(f"[{name}] done in {stats['build_s']} s", flush=True)
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")


if __name__ == "__main__":
    main(sys.argv[1:])
