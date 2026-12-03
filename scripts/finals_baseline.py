"""Finals internal-work baseline (stage 0, 2026-12-03): times, memory and result hashes for the presentation case sites.

Every later stage (speed, maintenance) runs this again and compares: the hashes must stay the same (values unchanged),
the times should go down. Reads only: no scenario, report or plan is saved (the scenario and the report are computed
in-process with the same functions the endpoints call, without the save step).

Cases (presentation case sites, 2026-11-14; the demo plan of docs/presentation/PRESENTATION_FACTS.md 4절):
  전주 52110 (송천1동 35012650 + 기준 칸 cell_968500_1762000 = the deck's demo) · 수원 41110 (호매실동 31012660)
  · 부산 강서 26440 (명지1동 21120590)
Calls per case, each twice (first / again):
  http  GET  /api/map, /api/dashboard  per region (default grid), before the cases (added 2026-12-03 stage 1)
  http  POST /api/areas/analyze     the area screen's analysis (running api)
  http  POST /api/plans/evaluate     the 지역 시뮬레이션 bundle with the demo plan (running api, team-model on)
  proc  compute_scenario             the plan calculation of POST /api/scenarios, without saving
  proc  area_report._snapshot        the area report of POST /api/area-reports, without saving or LLM summary

Run inside a throwaway api container with this checkout (so `proc` uses the branch code and `http` the running api):
  MSYS_NO_PATHCONV=1 docker compose -p carbon-urban-dss -f compose.yaml -f compose.demo.yaml run --rm --no-deps -T \
    -v "$(pwd -W)/backend:/app" -v "$(pwd -W)/scripts:/scripts" api python /scripts/finals_baseline.py /data/tmp/finals_baseline/<label>
Compare two runs: python /scripts/finals_baseline.py --compare <dir A> <dir B>
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

API = os.getenv("BASELINE_API", "http://api:8000")
PLAN = {"target_pct": 30, "years_after": 7, "plan": {"floors": 20},
        "uses_new": [{"use": "residential", "floor_area_m2": 60000, "dwellings": 600}, {"use": "commercial", "floor_area_m2": 20000}]}
BLOCKS = ["baseline", "plan_emission", "change_model", "reduction", "district_heat", "ordinance"]
CASES = [  # (key, region, area)
    ("jeonju_songcheon1", "52110", {"type": "admin", "code": "35012650"}),
    ("jeonju_demo_cell", "52110", {"type": "grid", "grid_id": "cell_968500_1762000"}),
    ("suwon_homaesil", "41110", {"type": "admin", "code": "31012660"}),
    ("busan_myeongji1", "26440", {"type": "admin", "code": "21120590"}),
]
# (region, its default grid = the grid the scenario screen opens on, checked 2026-12-03)
VIEWS = [("52110", "cell_968500_1762000"), ("41110", "cell_950000_1919000"), ("26440", "cell_1121500_1684500")]
YEAR = 2025
# keys that change on every call (ids, clocks, timings) are left out of the hash
VOLATILE = {"id", "report_id", "scenario_id", "created_at", "generated_at", "computed_at", "collected_at", "at", "elapsed",
            "elapsed_s", "elapsed_ms", "timings", "took_ms", "duration_ms",
            # found on the first run (2026-12-03): the only fields that differ between two identical calls
            "seconds", "timing_s", "evidence_hash"}   # evidence_hash covers created_at; the content itself is hashed


def norm(v):
    if isinstance(v, float):
        return float(f"{v:.6g}")
    if isinstance(v, dict):
        return {k: norm(x) for k, x in sorted(v.items()) if k not in VOLATILE}
    if isinstance(v, list):
        if v and all(isinstance(x, dict) and "id" in x for x in v):
            # rows with an id in id order (2026-12-03 stage 1): the dashboard lists sources by collected_at, and the factors
            # row gets a new collected_at at every api start, so the same sources moved place between runs
            v = sorted(v, key=lambda x: str(x["id"]))
        return [norm(x) for x in v]
    return v


def digest(obj) -> str:
    return hashlib.sha256(json.dumps(norm(obj), ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:16]


def rss_mb() -> tuple[float | None, float | None]:
    """(current, peak) resident memory of this process in MB, from /proc (Linux)."""
    cur = peak = None
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                cur = int(line.split()[1]) / 1024
            elif line.startswith("VmHWM:"):
                peak = int(line.split()[1]) / 1024
    except OSError:
        pass
    return cur, peak


def http_post(path: str, body: dict | None):
    req = (urllib.request.Request(API + path) if body is None else
           urllib.request.Request(API + path, data=json.dumps(body).encode(), method="POST", headers={"Content-Type": "application/json"}))
    t = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=900) as r:
            return r.status, json.loads(r.read()), time.perf_counter() - t
    except urllib.error.HTTPError as e:
        return e.code, {"error": e.read().decode("utf-8", "replace")[:400]}, time.perf_counter() - t
    except Exception as e:  # noqa: BLE001 - a timeout is a result too
        return 0, {"error": repr(e)}, time.perf_counter() - t


def key_numbers(kind: str, data: dict) -> dict:
    """The few numbers the presentation and the 25 cases rely on, for a readable before → after line."""
    if not isinstance(data, dict):
        return {}
    if kind == "evaluate":
        b = data.get("blocks") or {}
        pe, cm = b.get("plan_emission") or {}, b.get("change_model") or {}
        added = pe.get("net_added_kgco2eq")
        rec = ((data.get("analysis") or {}).get("effort") or {}).get("recommended") or {}
        pv = rec.get("pv_kgco2eq")
        return {"plan_added_t": None if added is None else round(added / 1000, 1), "change_t": cm.get("change_tco2e"),
                "roof_pv_kw": rec.get("pv_kw"), "roof_pv_t": None if pv is None else round(pv / 1000, 1),
                "band_t": [cm.get("band_q10_tco2e"), cm.get("band_q90_tco2e")], "cells": [cm.get("cells_used"), cm.get("cells_total")],
                "blocks": {k: (v or {}).get("status") for k, v in b.items()}}
    if kind == "scenario":
        return {k: data.get(k) for k in ("grid_id", "gross_floor_area", "households", "carbon_per_m2", "carbon_per_household") if k in data}
    if kind == "report":
        cm = data.get("change_model") or {}
        return {"facts": len(data.get("facts") or []), "change_t": cm.get("change_tco2e")}
    return {}


def run(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    rows = []

    def record(case, kind, n, status, seconds, data):
        h = digest(data) if status in (200, 201, "ok") else None
        cur, peak = rss_mb()
        rows.append({"case": case, "call": kind, "pass": n, "status": status, "seconds": round(seconds, 2), "hash": h,
                     "proc_rss_mb": None if cur is None else round(cur), "proc_peak_mb": None if peak is None else round(peak),
                     "numbers": key_numbers(kind, data)})
        (out / f"{case}_{kind}_{n}.json").write_text(json.dumps(data, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        print(f"{case:18s} {kind:9s} #{n} {status} {seconds:7.2f}s hash {h}  rss {cur and round(cur)} MB", flush=True)

    # 1. running api (http). First the region's map and its default grid's dashboard (the practitioner flow starts there)
    for region, grid in VIEWS:
        for n in (1, 2):
            s, d, t = http_post(f"/api/map?year={YEAR}&region={region}", None)
            record(f"view_{region}", "map", n, s, t, d)
            s, d, t = http_post(f"/api/dashboard?year={YEAR}&region={region}&grid_id={grid}", None)
            record(f"view_{region}", "dashboard", n, s, t, d)
    for case, region, area in CASES:
        for n in (1, 2):
            if area["type"] == "admin" or case == "jeonju_demo_cell":
                s, d, t = http_post("/api/areas/analyze", {"region": region, "area": area})
                record(case, "analyze", n, s, t, d)
            s, d, t = http_post("/api/plans/evaluate", {"region": region, "area": area, **PLAN, "include": BLOCKS})
            record(case, "evaluate", n, s, t, d)

    # 2. in-process, this checkout (first call in this new process = cold in-memory caches; disk caches as they are)
    sys.path.insert(0, "/app")
    from app.area_report import AreaReportInput, _snapshot  # noqa: E402
    from app.db import Session  # noqa: E402
    from app.main import ScenarioInput, compute_scenario  # noqa: E402

    class NoGateway:
        headers: dict = {}

    for case, region, area in CASES:
        for n in (1, 2):
            kw = {"region": region}
            if area["type"] == "grid":
                kw["grid_id"] = area["grid_id"]
            t = time.perf_counter()
            try:
                with Session() as db:
                    res = compute_scenario(db, ScenarioInput(**kw))
                res = {k: v for k, v in res.items() if not k.startswith("_")}
                status = "ok"
            except Exception as e:  # noqa: BLE001
                res, status = {"error": repr(e)}, "error"
            record(case, "scenario", n, status, time.perf_counter() - t, res)
        for n in (1, 2):
            t = time.perf_counter()
            try:
                snap = _snapshot(AreaReportInput(region=region, area=area, **PLAN), http=NoGateway())
                status = "ok"
            except Exception as e:  # noqa: BLE001
                snap, status = {"error": repr(e)}, "error"
            record(case, "report", n, status, time.perf_counter() - t, snap)

    (out / "summary.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    print("saved", out / "summary.json")


def rehash(d: Path) -> dict:
    """summary rows keyed by (case, call, pass), with the hash computed again from the saved JSON (current VOLATILE)."""
    rows = {(r["case"], r["call"], r["pass"]): r for r in json.loads((d / "summary.json").read_text(encoding="utf-8"))}
    for (case, call, n), r in rows.items():
        f = d / f"{case}_{call}_{n}.json"
        if r.get("hash") and f.exists():
            r["hash"] = digest(json.loads(f.read_text(encoding="utf-8")))
    return rows


def compare(a: Path, b: Path) -> None:
    ra, rb = rehash(a), rehash(b)
    same = diff = 0
    for k in sorted(set(ra) | set(rb)):
        x, y = ra.get(k) or {}, rb.get(k) or {}
        eq = x.get("hash") is not None and x.get("hash") == y.get("hash")
        same += eq; diff += not eq
        print(f"{k[0]:18s} {k[1]:9s} #{k[2]} {'same' if eq else 'DIFF'} {x.get('hash')}  {x.get('seconds')}s → {y.get('seconds')}s")
    print(f"hash same {same} · different {diff}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")   # Windows console (cp949) cannot print → and ·
    if sys.argv[1] == "--compare":
        compare(Path(sys.argv[2]), Path(sys.argv[3]))
    else:
        run(Path(sys.argv[1]))
