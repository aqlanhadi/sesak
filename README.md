# sesak

A mesoscopic traffic model of the Klang Valley, Malaysia. The aim is to study how the suburbs
load the road network, and what happens when expressway lanes become bus and bike lanes,
including induced demand.

Planned components:

1. A network graph and mesoscopic engine: link queues, junction capacity, spillback, bus and bike lanes.
2. Validation against SUMO 1.28 on small networks. The engine must never lose a vehicle.
3. An equilibrium route and mode assignment solver with a convergence gap. It must reproduce Braess's paradox.
4. A synthetic population of households and jobs, fitted to a density layer.
5. Lane-conversion scenarios, then a MapLibre results viewer.

**Status:** only the data bundle exists so far. The engine and solver are not written yet.

## The data bundle

`bundle/` holds static, offline inputs. Nothing in it is live data. See [`bundle/README.md`](bundle/README.md)
for file formats and conventions (left-hand traffic, lane 0 is the kerb lane).

| folder | what |
| --- | --- |
| `bundle/toy/` | 9 small test networks (bottleneck, merge, signal, spillback, bus lane, Braess, grid) as SUMO nets plus engine CSVs exported from them |
| `bundle/regions/south_corridor/` | the study area: KL + Petaling + Putrajaya + Sepang (5.9 M people). Roads, population, land use, buildings, POIs, admin boundaries, DOSM control totals |
| `bundle/regions/cyberjaya/` | a small pilot area: Cyberjaya + Putrajaya |

## Rebuilding

Requires [uv](https://docs.astral.sh/uv/).

```sh
uv sync --group ref                                # numpy, pyosmium, rasterio, shapely, eclipse-sumo 1.28
uv run --group ref python tools/toys.py            # toy nets, CSVs and SUMO reference runs (about 1 min)

mkdir -p .cache/raw && cd .cache/raw               # raw sources, about 300 MB
curl -LO https://download.geofabrik.de/asia/malaysia-singapore-brunei-latest.osm.pbf
curl -LO https://data.worldpop.org/GIS/Population/Global_2015_2030/R2025A/2025/MYS/v1/100m/constrained/mys_pop_2025_CN_100m_R2025A_v1.tif
curl -LO https://storage.dosm.gov.my/population/population_district.csv
cd ../..
uv run python tools/regions.py south_corridor cyberjaya   # add klang_valley for the whole valley (not committed, ~15 MB)
uv run python tools/check_population.py south_corridor    # WorldPop vs DOSM by district
```

OSM is a moving target, so a rebuild against a newer extract will differ slightly. `bundle/manifest.json`
records the snapshot and checksums the committed bundle was built from.

## Licence

Code: MIT, see [`LICENSE`](LICENSE). The data in `bundle/` stays under its sources' terms (see [`DATA_LICENSE.md`](DATA_LICENSE.md)):
OpenStreetMap data under ODbL 1.0 (© OpenStreetMap contributors), WorldPop and DOSM under CC BY 4.0.
