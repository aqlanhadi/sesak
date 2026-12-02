"""Compare WorldPop totals inside each admin area with DOSM's official district totals.

Usage:  uv run python tools/check_population.py [region] [year]
"""

import csv
import json
import sys
from pathlib import Path

import numpy as np
import rasterio
import rasterio.features
import shapely
from shapely.geometry import shape

ROOT = Path(__file__).resolve().parents[1]
region = sys.argv[1] if len(sys.argv) > 1 else "klang_valley"
year = sys.argv[2] if len(sys.argv) > 2 else "2025"
d = ROOT / "bundle" / "regions" / region

# OSM admin names -> DOSM district names
NAME = {"Kuala Lumpur": "W.P. Kuala Lumpur", "Putrajaya": "W.P. Putrajaya", "Hulu Langat": "Ulu Langat", "Hulu Selangor": "Ulu Selangor"}

official = {}
with open(d / "control_totals.csv") as fh:
    for r in csv.DictReader(fh):
        if r["year"] == year and r["sex"] == "both" and r["age"] == "overall" and r["ethnicity"] == "overall":
            official[r["district"]] = float(r["population_thousands"]) * 1000

with rasterio.open(d / "population.tif") as src:
    pop, tr = src.read(1), src.transform
feats = json.loads((d / "boundaries.geojson").read_text())["features"]
region_f = [f for f in feats if f["properties"].get("kind") in ("region", "clip_bbox")]
bbox = shape(region_f[0]["geometry"]) if region_f else shapely.box(*json.loads((d / "stats.json").read_text())["bbox_lon_lat"])

rows = []
for f in json.loads((d / "boundaries.geojson").read_text())["features"]:
    p = f["properties"]
    if p.get("kind") != "admin" or p["admin_level"] not in (4, 6):
        continue
    district = NAME.get(p["name"], p["name"])
    if district not in official:
        continue
    g = shape(f["geometry"])
    mask = rasterio.features.geometry_mask([g], pop.shape, tr, invert=True)
    covered = g.intersection(bbox).area / g.area
    wp = float(pop[mask].sum())
    rows.append((district, covered, wp, official[district]))

print(f"{'district':20} {'in area':>8} {'WorldPop':>10} {'DOSM ' + year:>10} {'ratio':>6}")
for name, cov, wp, off in sorted(rows):
    note = "" if cov > 0.98 else "  (partly outside region, ratio not comparable)"
    print(f"{name:20} {cov:8.0%} {wp:10,.0f} {off:10,.0f} {wp / off:6.2f}{note}")
full = [(wp, off) for _, cov, wp, off in rows if cov > 0.98]
if full:
    print(f"{'fully inside, total':20} {'':8} {sum(w for w, _ in full):10,.0f} {sum(o for _, o in full):10,.0f} "
          f"{sum(w for w, _ in full) / sum(o for _, o in full):6.2f}")
