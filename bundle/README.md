# sesak data bundle

Static inputs for the engine, solver and population synthesiser. Nothing here is live; every file
is rebuilt from pinned sources by the scripts in `tools/`. `manifest.json` records the source URLs,
md5 checksums, the OSM snapshot time and licences.

```
bundle/
  manifest.json
  toy/                     small networks with SUMO 1.28 reference runs (step 2)
    toys.json              purpose of each toy and SUMO micro/meso summaries
    <toy>/
      nodes.csv links.csv movements.csv signals.csv demand.csv [analytic.json]
      <toy>.net.xml <toy>.rou.xml <toy>.{micro,meso}.sumocfg   (plus plain .nod/.edg/.tll XML)
      reference/{micro,meso}/{tripinfo,summary,edgedata}.xml.gz   (generated; not in the zip)
  regions/
    south_corridor/        the study area: KL + Petaling + Putrajaya + Sepang districts, 1 km cordon
    cyberjaya/             pilot cut: Cyberjaya + Putrajaya + about 2.5 km of cordon, same layout
    klang_valley/          whole valley (local only; too big for the zip)
```

## Conventions

- **Left-hand traffic.** Lane index 0 is the kerb lane (the left lane in Malaysia), the highest
  index is the median lane. SUMO nets are built with `--lefthand`, which uses the same indexing.
- Units: metres, seconds, m/s, vehicles per hour. Toy coordinates are metres; region data is
  EPSG:4326 lon/lat.
- Toy nets are built **without internal junction links**, so a vehicle crosses a junction in zero
  length, as in a link-based mesoscopic model.

## Toys

The `.net.xml` is the source of truth. The CSVs are exported from it, so the engine and SUMO share
exactly the same lanes, lengths, movements and signal plans.

| file | columns |
| --- | --- |
| `links.csv` | `id, from, to, length_m, lanes, speed_mps, priority, lane_allow` (per lane, kerb first, `all` or SUMO vClasses), `cost_a_min, cost_b_min_per_veh` (Braess only) |
| `movements.csv` | `from_link, from_lane, to_link, to_lane, dir, tl, link_index` (`link_index` indexes the signal `state` string) |
| `signals.csv` | `tl, offset_s, phase, duration_s, state` (SUMO state chars: `G` priority green, `g` permissive, `y`, `r`) |
| `demand.csv` | `id, kind (flow/trip), origin_link, dest_link, begin_s, end_s, veh_per_hour, vtype` |

| toy | tests |
| --- | --- |
| `bottleneck` | lane drop 2→1: queue growth, discharge, conservation |
| `merge` | on-ramp yields to a 2-lane expressway |
| `signal` | 4-arm fixed-time signal, opposed turns |
| `spillback` | off-ramp queue spills into the expressway kerb lane |
| `arterial_general` / `arterial_buslane` | the same arterial with and without a bus-only kerb lane |
| `braess_base` / `braess_shortcut` | `analytic.json` gives the textbook equilibria (65 → 80 min) for the solver test |
| `grid` | 6×6 signalised grid, 2,500 seeded random trips, gridlock-prone |

Reference runs use 1 s steps, seed 42, and two simulated hours. Teleporting is off
(`time-to-teleport -1`), so SUMO can't drop vehicles either. Every run currently delivers every
inserted vehicle. The meso runs enable `meso-junction-control` and `meso-lane-queue`. Without
them SUMO meso ignores signals and bus lanes, and its travel times stop matching micro. SUMO
routes each vehicle on its free-flow shortest path, which is not an equilibrium. So the SUMO
Braess runs are route-choice sandboxes, and the paradox test is `analytic.json`.

Rebuild (also regenerates `reference/`): `uv run --group ref python tools/toys.py`

## Regions

`south_corridor` is KL, the main destination, plus the southern suburb belt that commutes into it:
PJ, Subang, Shah Alam, Puchong, Cyberjaya, Putrajaya and Sepang. It contains the MEX, LDP, NPE,
KESAS, Federal Highway, SKVE and ELITE expressways and the MRT Putrajaya line. The region is the
union of those district boundaries plus 1 km.

All rasters in a region share the WorldPop grid (3 arc-seconds, about 92 m), so cell `(row, col)`
means the same place in every file. Cells outside the region polygon are 0.

| file | contents |
| --- | --- |
| `roads.osm.pbf` | `highway=*` roads incl. service roads and cycleways, rail lines, bus stops, stations, signals, toll booths, plus turn-restriction and bus/rail/bike route relations. Ways crossing the region edge are kept whole; relation members outside may dangle. Trimmed for size (see below) |
| `population.tif` | WorldPop R2025A, 2025, constrained: persons per cell (float32) |
| `landuse.tif` | dominant OSM land use per cell, uint8: 0 none, 1 residential, 2 commercial, 3 retail, 4 industrial, 5 education, 6 institutional, 7 health, 8 transport, 9 open/green |
| `buildings.tif` | OSM building footprint, whole m² per cell (uint32), assigned by centroid: band 1 residential, 2 non-residential, 3 untyped (`building=yes`) |
| `pois.tif` | count of job-like OSM POIs per cell (shops, offices, crafts, healthcare, hotels, non-trivial amenities) |
| `boundaries.geojson` | the region polygon (`kind: region`) and OSM admin areas at levels 4 (state/FT), 6 (district), 8 (e.g. Cyberjaya) touching it, simplified to about 5 m |
| `control_totals.csv` | DOSM district population 2020–2026, in thousands, by sex × age band × ethnicity |
| `stats.json` | counts, road km by class, OSM tag coverage, expressway refs, population totals |

There is no open jobs layer for Malaysia. `landuse`, `buildings` and `pois` are the raw signals
for placing jobs, and the weights belong to the synthesiser (step 4), not the bundle.

`tools/check_population.py <region>` compares WorldPop totals inside each district with DOSM.

### Road trimming

To keep the bundle small, `roads.osm.pbf` is trimmed as follows:

- Dropped: OSM metadata (versions, users, timestamps), tracks, and service roads tagged as driveways,
  parking aisles, drive-throughs, alleys or emergency access. Ordinary service roads stay.
- Tags kept: only those an engine or viewer uses (`highway`, `lanes*`, `maxspeed*`, `oneway*`,
  `junction`, access and vehicle permissions, `cycleway*`, `busway*`, `turn:lanes*`, names and refs,
  bridges and tunnels, transit and restriction tags).
- Shape points: thinned with Douglas–Peucker at 2 m. Way endpoints, nodes shared by several ways,
  tagged nodes and relation members are never removed, so the topology is unchanged. Total way length
  shrinks by under 1%; the figure is in `stats.json` under `roads.trim`.

Rebuild: download the three sources listed in `manifest.json` into `.cache/raw/`, then
`uv run python tools/regions.py [region ...]`.

## Known gaps in the OSM data (see each `stats.json`)

- `lanes` is tagged on under a fifth of drivable km and `maxspeed` on under a tenth. The
  network builder needs per-class defaults (and should log every inferred value).
- Bus lanes are effectively untagged and cycleway tags are rare. Today's bus and bike lanes have
  to be added by hand, which suits a scenario study since the conversions are what you're testing.
- No traffic counts or signal timings. Signals are positions only.

## Licences

OSM data © OpenStreetMap contributors, ODbL 1.0. Derived databases you publish must stay under
ODbL with attribution. WorldPop: CC BY 4.0. DOSM / OpenDOSM: CC BY 4.0.
