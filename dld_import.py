#!/usr/bin/env python3
"""
Turn DLD open-data CSV exports into dld_comps.json, which the notifier uses for
sales figures, completion years and developers.

Download from https://dubailand.gov.ae/en/open-data/real-estate-data :
  * Transactions tab: last 12 months, Sales (all areas is fine)
  * Project tab (optional, recommended): Area = Arjan / Jumeirah Village Circle /
    Jumeirah Village Triangle, any status, a wide date range (e.g. from 2010)
Then run, with one or more files (the type of each is detected from its columns):

    python3 dld_import.py ~/Downloads/transactions-2026-12-08.csv ~/Downloads/projects-*.csv

Standard library only. Commit dld_comps.json afterwards; the CSVs stay out of the repo.
"""
from __future__ import annotations

import csv
import json
import re
import statistics
import sys
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
SQM_TO_SQFT = 10.7639
AREAS = {  # DLD area names -> the bot's area names (transactions use community names,
           # the project register uses official district names)
    "ARJAN": "Arjan",
    "JUMEIRAH VILLAGE CIRCLE": "JVC",
    "JUMEIRAH VILLAGE TRIANGLE": "JVT",
    "AL BARSHA SOUTH THIRD": "Arjan",
    "AL BARSHA SOUTH FOURTH": "JVC",
    "AL BARSHA SOUTH FIFTH": "JVT",
}
READY_SALES = {"Sale", "Delayed Sell", "Sale On Payment Plan"}   # resales of completed units
RECENT_MONTHS = 6     # prefer the last 6 months...
MIN_RECENT = 3        # ...when there are at least this many sales, else use the whole file


def _key(h: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (h or "").lower())


def _col(row: dict, *wanted: str) -> str:
    """Value of the first column whose normalised header matches one of `wanted`."""
    keys = {_key(k): k for k in row}
    for w in wanted:
        if w in keys:
            return (row[keys[w]] or "").strip()
    return ""


def _date(s: str) -> datetime | None:
    s = (s or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%m/%d/%Y",
                "%d-%m-%Y %H:%M:%S", "%d/%m/%Y %H:%M:%S"):
        try:
            return datetime.strptime(s[:19] if " " in fmt else s[:10], fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(s[:19])
    except ValueError:
        return None


def _area(name: str) -> str:
    return AREAS.get((name or "").strip().upper().replace("BARSHAA", "BARSHA"), "")


def read_transactions(path: str, sales: dict, handover: dict) -> tuple[int, datetime | None]:
    kept, newest = 0, None
    with open(path, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            area = _area(r.get("AREA_EN"))
            project = (r.get("PROJECT_EN") or "").strip()
            if not area or not project or r.get("GROUP_EN") != "Sales":
                continue
            when = _date(r.get("INSTANCE_DATE", ""))
            if not when:
                continue
            # handover signal: the same project has both off-plan and ready sales in the file
            h = handover.setdefault((area, project), {"offplan": 0, "ready": 0, "first_ready": None})
            if r.get("IS_OFFPLAN_EN") == "Off-Plan":
                h["offplan"] += 1
            elif r.get("IS_OFFPLAN_EN") == "Ready":
                h["ready"] += 1
                h["first_ready"] = min(h["first_ready"] or when, when)
            # studio sale comps
            if r.get("ROOMS_EN") != "Studio" or r.get("IS_OFFPLAN_EN") != "Ready" \
                    or r.get("PROCEDURE_EN") not in READY_SALES:
                continue
            try:
                value = float(r["TRANS_VALUE"])
                sqm = float(r.get("PROCEDURE_AREA") or r.get("ACTUAL_AREA") or 0)
            except (KeyError, ValueError):
                continue
            if sqm <= 0 or value <= 0:
                continue
            sqft = sqm * SQM_TO_SQFT
            psf = value / sqft
            if not 300 <= psf <= 6000:          # drop obvious data-entry errors
                continue
            sales.setdefault((area, project), []).append({
                "d": when, "psf": psf, "sqft": sqft,
                "hotel": "hotel" in (r.get("PROP_SB_TYPE_EN") or "").lower()})
            newest = max(newest or when, when)
            kept += 1
    return kept, newest


def read_rents(path: str, rents: dict) -> int:
    """Registered rent contracts (Ejari). Bedrooms are usually blank, so studios are told
    apart by size later, using each building's studio size from the sales data."""
    kept = 0
    with open(path, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            area = _area(r.get("AREA_EN"))
            project = (r.get("PROJECT_EN") or "").strip()
            if not area or not project:
                continue
            sub = (r.get("PROP_SUB_TYPE_EN") or "").strip().lower()
            if r.get("PROP_TYPE_EN") != "Unit" or sub not in ("flat", "studio"):
                continue
            if (r.get("TOTAL_PROPERTIES") or "1").strip() not in ("", "1"):
                continue                                  # one contract covering many units
            rooms = (r.get("ROOMS") or "").strip()
            try:
                annual = float(r.get("ANNUAL_AMOUNT") or r.get("CONTRACT_AMOUNT") or 0)
                sqm = float(r.get("ACTUAL_AREA") or 0)
            except ValueError:
                continue
            when = _date(r.get("REGISTRATION_DATE", "")) or _date(r.get("START_DATE", ""))
            if annual < 15000 or annual > 400000 or sqm <= 0 or not when:
                continue
            rents.setdefault((area, project), []).append({
                "d": when, "rent": annual, "sqft": sqm * SQM_TO_SQFT,
                "studio": True if sub == "studio" or rooms in ("0", "Studio") else
                          False if rooms not in ("",) else None})
            kept += 1
    return kept


def read_projects(path: str, info: dict) -> int:
    n = 0
    with open(path, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            name = _col(r, "projectnameen", "projectname", "projecten", "project")
            area = _area(_col(r, "areanameen", "areaen", "area", "areaname")) or "other"
            if not name:
                continue
            done = _date(_col(r, "completiondate", "completeddate", "projectcompletiondate"))
            end = _date(_col(r, "enddate", "projectenddate"))
            status = _col(r, "projectstatus", "projectstatusen", "status")
            pct = _col(r, "completed", "completedpercent", "percentcompleted", "completionpercentage")
            rec = {
                "developer": _col(r, "developernameen", "developername", "developeren", "developer"),
                "status": status,
                "completion_year": done.year if done else None,
                "planned_end_year": end.year if end else None,
                "percent_complete": pct,
                "units": _col(r, "cntunit", "totalunits", "units", "noofunits"),
                "master_project": _col(r, "masterprojecten", "masterproject"),
                "source": "DLD project register",
            }
            info.setdefault(area, {})[name] = {k: v for k, v in rec.items() if v not in ("", None)}
            n += 1
    return n


def main(paths: list[str]) -> None:
    sales: dict = {}
    rents: dict = {}
    handover: dict = {}
    info: dict = {}
    newest = None
    for p in paths:
        with open(p, encoding="utf-8-sig", newline="") as f:
            header = {_key(h) for h in next(csv.reader(f), [])}
        if {"transactionnumber", "instancedate"} <= header:
            kept, nd = read_transactions(p, sales, handover)
            newest = max(filter(None, [newest, nd]), default=None)
            print(f"{Path(p).name}: transactions, {kept:,} ready studio sales in Arjan/JVC/JVT")
        elif {"registrationdate", "annualamount"} <= header:
            n = read_rents(path=p, rents=rents)
            print(f"{Path(p).name}: rent contracts, {n:,} flat contracts in Arjan/JVC/JVT")
        elif any("project" in h for h in header) and any("developer" in h for h in header):
            n = read_projects(p, info)
            print(f"{Path(p).name}: project register, {n:,} projects")
        else:
            print(f"{Path(p).name}: not recognised (expected a DLD Transactions or Project export)")

    # Load the existing file so a projects-only run keeps the sales figures, and vice versa.
    dest = HERE / "dld_comps.json"
    try:
        old = json.loads(dest.read_text())
    except (OSError, ValueError):
        old = {}

    comps = old.get("projects", {}) if not sales else {}
    if sales:
        cutoff = newest - timedelta(days=30 * RECENT_MONTHS)
        for (area, project), lst in sales.items():
            recent = [x for x in lst if x["d"] >= cutoff]
            pick = recent if len(recent) >= MIN_RECENT else lst
            if len(pick) < 2:
                continue
            ds = sorted(x["d"] for x in pick)
            comps.setdefault(area, {})[project] = {
                "psf": round(statistics.median(x["psf"] for x in pick)),
                "n": len(pick),
                "from": ds[0].strftime("%Y-%m"),
                "to": ds[-1].strftime("%Y-%m"),
                "median_sqft": round(statistics.median(x["sqft"] for x in pick)),
                "hotel": sum(x["hotel"] for x in pick) > len(pick) / 2,
            }

    # Studio rents: contracts marked studio, or (bedrooms blank) within +/-15% of the
    # building's studio size from sales data (or 300-480 sq ft when there are no sales).
    studio_size = {}
    for area, projs in comps.items():
        for proj, rec in projs.items():
            studio_size[(area, proj)] = rec.get("median_sqft")
    rent_out = old.get("rents", {}) if not rents else {}
    for (area, project), lst in rents.items():
        ref = studio_size.get((area, project))
        lo, hi = (ref * 0.85, ref * 1.15) if ref else (300, 480)
        pick = [x for x in lst if x["studio"] is True or (x["studio"] is None and lo <= x["sqft"] <= hi)]
        if len(pick) < 3:
            continue
        ds = sorted(x["d"] for x in pick)
        rent_out.setdefault(area, {})[project] = {
            "rent": round(statistics.median(x["rent"] for x in pick), -2),
            "n": len(pick),
            "from": ds[0].strftime("%Y-%m"),
            "to": ds[-1].strftime("%Y-%m"),
            "median_sqft": round(statistics.median(x["sqft"] for x in pick)),
            "size_basis": "sales studio size" if ref else "300-480 sq ft",
        }

    buildings = old.get("buildings", {})
    # Recent handovers seen in the transactions file (off-plan AND ready sales in the same file).
    for (area, project), h in handover.items():
        if h["offplan"] and h["ready"]:
            rec = buildings.setdefault(area, {}).setdefault(project, {})
            if rec.get("source") != "DLD project register":
                rec.update({"completion_year": h["first_ready"].year,
                            "source": "first ready sale after off-plan sales (transactions)"})
    # The project register is authoritative and overrides the estimate above.
    for area, projs in info.items():
        for name, rec in projs.items():
            buildings.setdefault(area, {})[name] = rec

    result = {
        "generated": datetime.now().strftime("%Y-%m-%d"),
        "data_to": newest.strftime("%Y-%m-%d") if newest else old.get("data_to"),
        "note": "projects: median AED/sq ft of ready studio resales registered with DLD "
                f"(last {RECENT_MONTHS} months when >= {MIN_RECENT} sales, else the whole file). "
                "buildings: completion year / developer from the DLD project register, or a "
                "recent-handover estimate from the transactions file.",
        "projects": comps,
        "rents": rent_out,
        "buildings": buildings,
    }
    dest.write_text(json.dumps(result, indent=1, ensure_ascii=False, sort_keys=True, default=str))
    print(f"Wrote {dest.name}: {sum(len(v) for v in comps.values())} buildings with sales figures, "
          f"{sum(len(v) for v in rent_out.values())} with studio rents, "
          f"{sum(len(v) for v in buildings.values())} with completion info.")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("usage: python3 dld_import.py <DLD transactions CSV> [DLD project CSV ...]")
    main(sys.argv[1:])
