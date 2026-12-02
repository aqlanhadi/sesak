"""Build the toy networks in bundle/toy/ and their SUMO reference runs.

Each toy is specified once here. The build goes spec -> SUMO plain XML ->
netconvert -> .net.xml, and then exports the engine-facing CSVs *from the
.net.xml*, so the sesak engine and SUMO see exactly the same lanes, lengths,
movements and signal plans.

Conventions (shared with the region bundle):
  * Left-hand traffic (Malaysia): netconvert --lefthand. Lane index 0 is the
    kerb lane, the highest index is next to the median.
  * Units: metres, seconds, m/s, vehicles per hour.
  * No internal junction links (--no-internal-links): vehicles cross a
    junction in zero length, which matches a link-based mesoscopic model.

Usage:  uv run python tools/toys.py [--no-sumo]
"""

from __future__ import annotations

import argparse
import csv
import gzip
import json
import random
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOY = ROOT / "bundle" / "toy"
SIM_END = 7200  # every toy runs two simulated hours so queues can clear


@dataclass
class Edge:
    id: str
    frm: str
    to: str
    lanes: int = 1
    speed: float = 13.89  # 50 km/h
    priority: int = 1
    allow: dict[int, str] = field(default_factory=dict)  # lane index -> vClasses


@dataclass
class Flow:
    id: str
    frm: str
    to: str
    vph: float
    begin: float = 0
    end: float = 3600
    vtype: str = "car"


@dataclass
class Toy:
    name: str
    purpose: str
    nodes: dict[str, tuple[float, float, str]]  # id -> (x, y, type)
    edges: list[Edge]
    flows: list[Flow] = field(default_factory=list)
    trips: list[tuple[str, float, str, str, str]] = field(default_factory=list)  # id, depart, from, to, type
    tll: str | None = None  # extra <tlLogic> XML
    analytic: dict | None = None  # link cost functions + known answers
    netconvert_args: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------
# Toy definitions


def bottleneck() -> Toy:
    return Toy(
        name="bottleneck",
        purpose="Lane drop 2->1. Queue forms upstream, then discharges at the bottleneck's capacity. "
        "Checks queue growth and discharge, the capacity drop and vehicle conservation.",
        nodes={"n0": (0, 0, "priority"), "n1": (2000, 0, "priority"), "n2": (2500, 0, "priority"), "n3": (4500, 0, "priority")},
        edges=[
            Edge("up", "n0", "n1", lanes=2, speed=27.78),
            Edge("neck", "n1", "n2", lanes=1, speed=27.78),
            Edge("down", "n2", "n3", lanes=2, speed=27.78),
        ],
        flows=[Flow("f", "up", "down", 2600, 0, 1800)],
    )


def merge() -> Toy:
    return Toy(
        name="merge",
        purpose="On-ramp merge onto a 2-lane expressway; the ramp yields. Checks merge capacity sharing "
        "and queueing on the minor approach.",
        nodes={"m0": (0, 0, "priority"), "r0": (1500, -400, "priority"), "mj": (2000, 0, "priority"), "m1": (4000, 0, "priority")},
        edges=[
            Edge("main_up", "m0", "mj", lanes=2, speed=27.78, priority=3),
            Edge("ramp", "r0", "mj", lanes=1, speed=16.67, priority=1),
            Edge("main_down", "mj", "m1", lanes=2, speed=27.78, priority=3),
        ],
        flows=[Flow("main", "main_up", "main_down", 2800), Flow("ramp", "ramp", "main_down", 900)],
    )


def signal() -> Toy:
    nodes = {"c": (0, 0, "traffic_light")}
    edges = []
    arms = {"n": (0, 1000), "s": (0, -1000), "e": (1000, 0), "w": (-1000, 0)}
    for a, (x, y) in arms.items():
        nodes[a] = (x, y, "priority")
        edges += [Edge(f"{a}_in", a, "c", lanes=2), Edge(f"{a}_out", "c", a, lanes=2)]
    flows = []
    opposite = {"n": "s", "s": "n", "e": "w", "w": "e"}
    left = {"n": "e", "e": "s", "s": "w", "w": "n"}  # turning toward the kerb in left-hand traffic
    right = {v: k for k, v in left.items()}
    for a in arms:
        flows += [
            Flow(f"{a}_thru", f"{a}_in", f"{opposite[a]}_out", 420),
            Flow(f"{a}_left", f"{a}_in", f"{left[a]}_out", 120),
            Flow(f"{a}_right", f"{a}_in", f"{right[a]}_out", 90),
        ]
    return Toy(
        name="signal",
        purpose="Four-arm fixed-time signal (netconvert's default program, 90 s cycle). Checks junction "
        "capacity per movement and opposed right turns.",
        nodes=nodes,
        edges=edges,
        flows=flows,
        netconvert_args=["--tls.cycle.time", "90", "--tls.default-type", "static"],
    )


def spillback() -> Toy:
    return Toy(
        name="spillback",
        purpose="An off-ramp ends at a signal with a short green (about 400 veh/h). Ramp demand exceeds "
        "that, so the ramp queue spills back into the expressway's kerb lane and delays through traffic.",
        nodes={"a": (0, 0, "priority"), "d": (2000, 0, "priority"), "b": (4000, 0, "priority"),
               "t": (2250, -250, "traffic_light"), "x": (2250, -1250, "priority")},
        edges=[
            Edge("main_up", "a", "d", lanes=2, speed=27.78, priority=3),
            Edge("main_down", "d", "b", lanes=2, speed=27.78, priority=3),
            Edge("offramp", "d", "t", lanes=1, speed=16.67, priority=1),
            Edge("local", "t", "x", lanes=1, speed=13.89),
        ],
        flows=[Flow("thru", "main_up", "main_down", 2400, 0, 2400), Flow("exit", "main_up", "local", 650, 0, 2400)],
        tll='<tlLogic id="t" type="static" programID="0" offset="0">'
        '<phase duration="22" state="G"/><phase duration="3" state="y"/><phase duration="65" state="r"/></tlLogic>',
    )


def arterial(bus_lane: bool) -> Toy:
    allow = {0: "bus"} if bus_lane else {}
    variant = "buslane" if bus_lane else "general"
    return Toy(
        name=f"arterial_{variant}",
        purpose="A 3 km, 3-lane signalised arterial. In the 'buslane' variant the kerb lane is bus-only. "
        "Compare the pair for the lane-conversion effect on cars and buses.",
        nodes={"w": (0, 0, "priority"), "s1": (1500, 0, "traffic_light"), "e": (3000, 0, "priority"),
               "s1n": (1500, 800, "priority"), "s1s": (1500, -800, "priority")},
        edges=[
            Edge("art1", "w", "s1", lanes=3, priority=3, allow=allow),
            Edge("art2", "s1", "e", lanes=3, priority=3, allow=allow),
            Edge("side_in", "s1n", "s1", lanes=1),
            Edge("side_out", "s1", "s1s", lanes=1),
        ],
        flows=[Flow("cars", "art1", "art2", 2300), Flow("side", "side_in", "side_out", 300),
               Flow("bus", "art1", "art2", 24, vtype="bus")],
        netconvert_args=["--tls.cycle.time", "90", "--tls.default-type", "static"],
    )


BRAESS_ANALYTIC = {
    "units": "cost in minutes, x in vehicles; t = a + b*x",
    "demand": {"S->E": 4000},
    "links": {"SA": [0, 0.01], "AE": [45, 0], "SB": [45, 0], "BE": [0, 0.01], "AB": [0, 0]},
    "equilibrium": {
        "base": {"flows": {"SA": 2000, "AE": 2000, "SB": 2000, "BE": 2000}, "route_cost": 65},
        "shortcut": {"flows": {"SA": 4000, "AB": 4000, "BE": 4000, "AE": 0, "SB": 0}, "route_cost": 80},
    },
    "note": "Adding the zero-cost link AB raises everyone's cost from 65 to 80 (Braess's paradox). "
    "The SUMO net is a physical stand-in for route-choice experiments; the paradox is only guaranteed "
    "under these analytic costs.",
}


def braess(shortcut: bool) -> Toy:
    # S-A and B-E are short single-lane streets (congestible), A-E and S-B are long fast roads.
    edges = [
        Edge("SA", "S", "A", lanes=1, speed=11.11),
        Edge("AE", "A", "E", lanes=2, speed=27.78),
        Edge("SB", "S", "B", lanes=2, speed=27.78),
        Edge("BE", "B", "E", lanes=1, speed=11.11),
    ]
    if shortcut:
        edges.append(Edge("AB", "A", "B", lanes=2, speed=27.78))
    return Toy(
        name=f"braess_{'shortcut' if shortcut else 'base'}",
        purpose="Braess network. links.csv carries the textbook linear costs (cost_a_min, cost_b_min_per_veh); "
        "analytic.json gives the equilibria the solver must reproduce.",
        nodes={"S0": (-500, 0, "priority"), "S": (0, 0, "priority"), "A": (1000, 1500, "priority"),
               "B": (3000, -1500, "priority"), "E": (4000, 0, "priority"), "E0": (4500, 0, "priority")},
        edges=[Edge("src", "S0", "S", lanes=2, speed=27.78), *edges, Edge("sink", "E", "E0", lanes=2, speed=27.78)],
        flows=[Flow("od", "src", "sink", 2400)],
        analytic=BRAESS_ANALYTIC,
    )


def grid() -> Toy:
    n, block = 6, 300.0
    nodes, edges = {}, []
    for i in range(n):
        for j in range(n):
            inner = 0 < i < n - 1 and 0 < j < n - 1
            nodes[f"g{i}_{j}"] = (i * block, j * block, "traffic_light" if inner else "priority")
    for i in range(n):
        for j in range(n):
            for di, dj in ((1, 0), (0, 1)):
                if i + di < n and j + dj < n:
                    a, b = f"g{i}_{j}", f"g{i + di}_{j + dj}"
                    edges += [Edge(f"{a}-{b}", a, b), Edge(f"{b}-{a}", b, a)]
    rng = random.Random(20261202)
    ids = [e.id for e in edges]
    trips = []
    for k in range(2500):
        o, d = rng.sample(ids, 2)
        trips.append((f"t{k}", round(rng.uniform(0, 3600), 1), o, d, "car"))
    trips.sort(key=lambda t: t[1])
    return Toy(
        name="grid",
        purpose="6x6 signalised grid, 2,500 random trips with a fixed seed. A stress test for conservation, "
        "spillback across junctions and gridlock (teleporting is off, so SUMO can lock up too).",
        nodes=nodes,
        edges=edges,
        trips=trips,
        netconvert_args=["--tls.cycle.time", "60", "--tls.default-type", "static"],
    )


TOYS = [bottleneck, merge, signal, spillback, lambda: arterial(False), lambda: arterial(True),
        lambda: braess(False), lambda: braess(True), grid]


# --------------------------------------------------------------------------
# Writers


def sumo_bin(name: str) -> str:
    exe = shutil.which(name, path=str(Path(sys.executable).parent))
    if not exe:
        sys.exit(f"{name} not found; run `uv sync --group ref` for eclipse-sumo")
    return exe


def write_plain(t: Toy, d: Path) -> None:
    nod = ET.Element("nodes")
    for nid, (x, y, typ) in t.nodes.items():
        ET.SubElement(nod, "node", id=nid, x=str(x), y=str(y), type=typ)
    ET.ElementTree(nod).write(d / f"{t.name}.nod.xml", xml_declaration=True, encoding="utf-8")

    edg = ET.Element("edges")
    for e in t.edges:
        x0, y0, _ = t.nodes[e.frm]
        x1, y1, _ = t.nodes[e.to]
        length = ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5
        el = ET.SubElement(edg, "edge", id=e.id, attrib={"from": e.frm, "to": e.to, "numLanes": str(e.lanes),
                           "speed": f"{e.speed:.2f}", "priority": str(e.priority), "length": f"{length:.2f}"})
        for idx, vc in e.allow.items():
            ET.SubElement(el, "lane", index=str(idx), allow=vc)
    ET.ElementTree(edg).write(d / f"{t.name}.edg.xml", xml_declaration=True, encoding="utf-8")

    if t.tll:
        (d / f"{t.name}.tll.xml").write_text(f'<?xml version="1.0" encoding="utf-8"?>\n<tlLogics>{t.tll}</tlLogics>\n')


def write_routes(t: Toy, d: Path) -> None:
    lines = ['<?xml version="1.0" encoding="utf-8"?>', "<routes>",
             '  <vType id="car" vClass="passenger" length="5" minGap="2.5" accel="2.6" decel="4.5" sigma="0.5" tau="1"/>',
             '  <vType id="bus" vClass="bus" length="12" minGap="2.5" accel="1.2" decel="4" sigma="0.5" tau="1"/>']
    for f in t.flows:
        lines.append(f'  <flow id="{f.id}" type="{f.vtype}" from="{f.frm}" to="{f.to}" begin="{f.begin}" '
                     f'end="{f.end}" vehsPerHour="{f.vph}" departLane="best" departSpeed="max"/>')
    for tid, dep, o, dd, typ in t.trips:
        lines.append(f'  <trip id="{tid}" type="{typ}" depart="{dep}" from="{o}" to="{dd}" departLane="best" departSpeed="max"/>')
    lines.append("</routes>")
    (d / f"{t.name}.rou.xml").write_text("\n".join(lines) + "\n")


def write_cfg(t: Toy, d: Path, meso: bool) -> Path:
    mode = "meso" if meso else "micro"
    out = f"reference/{mode}"
    extra = ("\n    <mesosim value=\"true\"/>\n    <meso-junction-control value=\"true\"/>"
             "\n    <meso-lane-queue value=\"true\"/>") if meso else ""
    cfg = d / f"{t.name}.{mode}.sumocfg"
    cfg.write_text(f"""<?xml version="1.0" encoding="utf-8"?>
<configuration>
  <input>
    <net-file value="{t.name}.net.xml"/>
    <route-files value="{t.name}.rou.xml"/>
    <additional-files value="{t.name}.{mode}.add.xml"/>
  </input>
  <time><begin value="0"/><end value="{SIM_END}"/><step-length value="1"/></time>
  <processing>
    <time-to-teleport value="-1"/>{extra}
  </processing>
  <random_number><seed value="42"/></random_number>
  <output>
    <tripinfo-output value="{out}/tripinfo.xml.gz"/>
    <summary-output value="{out}/summary.xml.gz"/>
  </output>
  <report><no-step-log value="true"/><no-warnings value="true"/></report>
</configuration>
""")
    (d / f"{t.name}.{mode}.add.xml").write_text(
        f'<?xml version="1.0" encoding="utf-8"?>\n<additional>\n'
        f'  <edgeData id="ed60" freq="60" file="{out}/edgedata.xml.gz" excludeEmpty="true"/>\n</additional>\n')
    return cfg


def export_engine_csv(t: Toy, d: Path) -> dict:
    """Read the compiled .net.xml and write nodes/links/movements/signals CSVs."""
    net = ET.parse(d / f"{t.name}.net.xml").getroot()
    with open(d / "nodes.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "x", "y", "type"])
        for j in net.iter("junction"):
            if j.get("type") != "internal":
                w.writerow([j.get("id"), j.get("x"), j.get("y"), j.get("type")])

    costs = (t.analytic or {}).get("links", {})
    n_links = 0
    with open(d / "links.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "from", "to", "length_m", "lanes", "speed_mps", "priority", "lane_allow", "cost_a_min", "cost_b_min_per_veh"])
        for e in net.iter("edge"):
            if e.get("function") == "internal":
                continue
            lanes = e.findall("lane")
            allow = "|".join(ln.get("allow", "all") if "allow" in ln.attrib else "all" for ln in lanes)
            a, b = costs.get(e.get("id"), ["", ""])
            w.writerow([e.get("id"), e.get("from"), e.get("to"), lanes[0].get("length"), len(lanes),
                        lanes[0].get("speed"), e.get("priority"), allow, a, b])
            n_links += 1

    with open(d / "movements.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["from_link", "from_lane", "to_link", "to_lane", "dir", "tl", "link_index"])
        for c in net.iter("connection"):
            if c.get("from", "").startswith(":"):
                continue
            w.writerow([c.get("from"), c.get("fromLane"), c.get("to"), c.get("toLane"), c.get("dir"),
                        c.get("tl", ""), c.get("linkIndex", "")])

    with open(d / "signals.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["tl", "offset_s", "phase", "duration_s", "state"])
        for tl in net.iter("tlLogic"):
            for k, p in enumerate(tl.findall("phase")):
                w.writerow([tl.get("id"), tl.get("offset"), k, p.get("duration"), p.get("state")])

    with open(d / "demand.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "kind", "origin_link", "dest_link", "begin_s", "end_s", "veh_per_hour", "vtype"])
        for f in t.flows:
            w.writerow([f.id, "flow", f.frm, f.to, f.begin, f.end, f.vph, f.vtype])
        for tid, dep, o, dd, typ in t.trips:
            w.writerow([tid, "trip", o, dd, dep, dep, "", typ])

    if t.analytic:
        (d / "analytic.json").write_text(json.dumps(t.analytic, indent=2) + "\n")
    return {"links": n_links, "flows": len(t.flows), "trips": len(t.trips)}


def summarize(d: Path, mode: str) -> dict:
    rows = ET.parse(gzip.open(d / "reference" / mode / "summary.xml.gz")).getroot().findall("step")
    last = rows[-1]
    trips = ET.parse(gzip.open(d / "reference" / mode / "tripinfo.xml.gz")).getroot().findall("tripinfo")
    dur = sorted(float(x.get("duration")) for x in trips)
    return {
        "inserted": int(last.get("inserted")), "arrived": int(last.get("ended", last.get("arrived", 0))),
        "running_at_end": int(last.get("running")), "waiting_to_insert_at_end": int(last.get("waiting")),
        "teleports": int(last.get("teleports", 0)),
        "mean_trip_s": round(sum(dur) / len(dur), 1) if dur else None,
        "p95_trip_s": dur[int(0.95 * (len(dur) - 1))] if dur else None,
    }


def build(t: Toy, run_sumo: bool) -> dict:
    d = TOY / t.name
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    write_plain(t, d)
    write_routes(t, d)
    args = [sumo_bin("netconvert"), "-n", f"{t.name}.nod.xml", "-e", f"{t.name}.edg.xml",
            "-o", f"{t.name}.net.xml", "--lefthand", "true", "--no-internal-links", "true",
            "--no-turnarounds", "true", "--offset.disable-normalization", "true", "--no-warnings", "true", *t.netconvert_args]
    if t.tll:
        args += ["--tllogic-files", f"{t.name}.tll.xml"]
    subprocess.run(args, cwd=d, check=True, stdout=subprocess.DEVNULL)
    info = {"name": t.name, "purpose": t.purpose, **export_engine_csv(t, d)}
    if run_sumo:
        for meso in (False, True):
            mode = "meso" if meso else "micro"
            (d / "reference" / mode).mkdir(parents=True)
            cfg = write_cfg(t, d, meso)
            subprocess.run([sumo_bin("sumo"), "-c", cfg.name], cwd=d, check=True, stdout=subprocess.DEVNULL)
            info[f"sumo_{mode}"] = summarize(d, mode)
    return info


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-sumo", action="store_true", help="build nets and CSVs but skip the reference runs")
    a = ap.parse_args()
    TOY.mkdir(parents=True, exist_ok=True)
    infos = [build(make(), not a.no_sumo) for make in TOYS]
    (TOY / "toys.json").write_text(json.dumps({"sumo": "1.28.0", "sim_end_s": SIM_END, "toys": infos}, indent=2) + "\n")
    for i in infos:
        print(i["name"], {k: v for k, v in i.items() if k.startswith("sumo")})


if __name__ == "__main__":
    main()
