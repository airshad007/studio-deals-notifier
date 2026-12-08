#!/usr/bin/env python3
"""
Dubai studio deals -> Telegram cards.

Fetches Bayut studio-for-sale listings (via the RapidAPI Bayut API) for the areas in config.json, applies the hard
filters (ready only, listing <= 60 days old, price cap), scores each surviving listing
against the building table in buildings.json, and sends one Telegram card per new
listing (or per price drop). Sent listings are remembered in deal_state.json.

Usage:
  python notifier.py send                 # fetch listings and send cards
  python notifier.py send --dry-run       # fetch and print cards; nothing sent or saved
  python notifier.py probe                # check API key, location IDs, one raw listing
  python notifier.py test                 # offline: score sample_listings.json and print
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import requests

try:  # load .env for local runs; GitHub Actions passes secrets as env vars
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

HERE = Path(__file__).resolve().parent
AED_PER_USD = 3.6725
SQM_TO_SQFT = 10.7639


# --------------------------------------------------------------------------- models
@dataclass
class Listing:
    id: str
    area: str
    building: str
    price: float
    size_sqft: float
    completion_status: str          # "completed" / "under-construction" / ""
    created_at: datetime | None
    permit: str | None
    title: str = ""
    url: str = ""
    tenanted: bool | None = None
    stated_rent: float | None = None
    lat: float | None = None
    lon: float | None = None


@dataclass
class Card:
    listing: Listing
    bldg: dict | None
    discount_pct: float | None = None
    discount_bucket: str = "unverified"
    yield_gross: float | None = None
    yield_net: float | None = None
    yield_bucket: str = "unverified"
    flags: list[str] = field(default_factory=list)
    age_days: int | None = None
    comp_psf: float | None = None
    comp_note: str = ""
    yield_note: str = ""


# --------------------------------------------------------------------------- data source
# Listings come from the Bayut API on RapidAPI (uae-real-estate3, by happyendpoint),
# because bayut.com blocks GitHub's servers. Free plan: 900 requests/month.
class ApiError(RuntimeError):
    pass


API_USAGE = {"calls": 0, "remaining": None}   # filled in by api_get during a run


def api_get(cfg: dict, path: str, params: dict) -> dict | list:
    key = os.getenv("RAPIDAPI_KEY")
    if not key:
        raise ApiError("RAPIDAPI_KEY secret is missing")
    host = os.getenv("RAPIDAPI_HOST") or cfg["api"]["host"]
    for attempt in range(3):
        r = requests.get(f"https://{host}{path}", params=params, timeout=40, headers={
            "x-rapidapi-key": key, "x-rapidapi-host": host})
        API_USAGE["calls"] += 1
        left = (getattr(r, "headers", None) or {}).get("x-ratelimit-requests-remaining")
        if left is not None and str(left).isdigit():
            API_USAGE["remaining"] = int(left)
        if r.status_code == 429 and attempt < 2:      # rate limit: back off and retry
            time.sleep(5 * (attempt + 1))
            continue
        if r.status_code >= 400:
            raise ApiError(f"{path} HTTP {r.status_code}: {r.text[:200]}")
        body = r.json()
        if isinstance(body, dict) and body.get("success") is False:
            raise ApiError(f"{path}: {body.get('message') or body.get('error') or body}")
        return body
    raise ApiError(f"{path}: rate limited (HTTP 429) - monthly quota may be used up")


def api_get_any(cfg: dict, paths: list[str], params: dict, meta: dict, key: str):
    """Try candidate endpoint paths; remember the one that works in deal_state.json."""
    known = meta.get(key)
    order = [known] + [p for p in paths if p != known] if known else paths
    last = None
    for path in order:
        try:
            body = api_get(cfg, path, params)
            meta[key] = path
            return body
        except ApiError as ex:
            last = ex
            if " HTTP 404" not in str(ex):
                raise
    raise last or ApiError("no endpoint path worked")


def _text(v) -> str:
    """API text fields may be plain strings or {"en": ...} objects."""
    if isinstance(v, dict):
        return str(v.get("en") or v.get("name") or v.get("full_name")
                   or next((x for x in v.values() if isinstance(x, str)), ""))
    return str(v or "")


def _num(v) -> float:
    """Numbers may arrive as 500000, "500,000", or {"value": 500000, ...}."""
    if isinstance(v, dict):
        v = v.get("value", v.get("amount", v.get("sqft", v.get("price"))))
    if isinstance(v, str):
        v = re.sub(r"[^0-9.]", "", v)
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _first(d: dict, *keys):
    for k in keys:
        if isinstance(d, dict) and d.get(k) not in (None, "", [], {}):
            return d[k]
    return None


def _find_hits(body) -> list[dict]:
    """Locate the list of listings wherever the API nests it."""
    if isinstance(body, list):
        return [x for x in body if isinstance(x, dict)]
    if not isinstance(body, dict):
        return []
    for k in ("properties", "listings", "transactions", "records", "results", "hits", "items",
              "rows", "data"):
        v = body.get(k)
        if isinstance(v, list) and v and isinstance(v[0], dict):
            return v
        if isinstance(v, dict):
            found = _find_hits(v)
            if found:
                return found
    return []


def _total_pages(body):
    for d in (body, body.get("data") if isinstance(body, dict) else None,
              body.get("pagination") if isinstance(body, dict) else None,
              (body.get("data") or {}).get("pagination") if isinstance(body, dict)
              and isinstance(body.get("data"), dict) else None):
        if isinstance(d, dict):
            t = _first(d, "totalPages", "total_pages", "pages", "page_count")
            if t:
                return int(_num(t))
    return None


def resolve_location_ids(cfg: dict, meta: dict) -> dict:
    """Only needed for platform 'other' (Bayut-style location IDs)."""
    cache = meta.setdefault("location_ids", {})
    for area in cfg["areas"]:
        if area.get("location_id") or cache.get(area["name"]):
            continue
        body = api_get_any(cfg, cfg["api"]["autocomplete_paths"],
                           {"query": area["location"], "platform": cfg["api"]["platform"]},
                           meta, "autocomplete_path")
        locs = _find_hits(body)
        if not locs:
            raise ApiError(f"no location found for '{area['location']}'")
        best = locs[0]
        cache[area["name"]] = str(_first(best, "location_id", "externalID", "id"))
    return {a["name"]: str(a.get("location_id") or cache[a["name"]]) for a in cfg["areas"]}


def _to_dt(v) -> datetime | None:
    if v in (None, "", 0):
        return None
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v / 1000 if v > 1e12 else v, tz=timezone.utc)
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _hit_to_listing(hit: dict, cfg: dict, area: str = "") -> Listing:
    # size: sq ft preferred; tiny numbers are square metres
    size_raw = _first(hit, "size_sqft", "area_sqft", "size", "area", "builtup_area", "built_up_area")
    unit = size_raw.get("unit", "") if isinstance(size_raw, dict) else ""
    size = _num(size_raw)
    if "m" in str(unit).lower() and "ft" not in str(unit).lower() or 0 < size < 150:
        size *= SQM_TO_SQFT
    title = _text(_first(hit, "title", "name", "headline"))
    loc = _first(hit, "location", "location_tree", "address")
    loc_parts: list[str] = []
    if isinstance(loc, list):                      # Bayut style: [UAE, Dubai, Area, ..., Building]
        loc_parts = [_text(x.get("name")) if isinstance(x, dict) else _text(x) for x in loc]
        loc_parts = list(reversed(loc_parts))      # most specific first
    elif isinstance(loc, dict):                    # Property Finder style: full_name "Bldg, Area, Dubai"
        full = _text(_first(loc, "full_name", "path", "name"))
        loc_parts = [x.strip() for x in re.split(r"[,>]", full) if x.strip()]
    elif isinstance(loc, str):
        loc_parts = [x.strip() for x in re.split(r"[,>]", loc) if x.strip()]
    building = _text(_first(hit, "building", "building_name", "tower", "project_name"))
    if not building:
        known = next((p for p in loc_parts if match_building(p, cfg["buildings"])), "")
        building = known or (loc_parts[0] if len(loc_parts) >= 3 else "")
    if not building:
        b = match_building(title, cfg["buildings"])
        building = b["name"] if b else ""
    created = _to_dt(_first(hit, "listed_date", "listedDate", "added_on", "date_listed",
                            "published_at", "posted_at", "reactivatedAt", "createdAt",
                            "created_at", "updatedAt", "updated_at"))
    permit = _first(hit, "permit_number", "permitNumber", "dld_permit_number", "rera",
                    "rera_permit", "trakheesi_permit")
    if isinstance(permit, dict):
        permit = _first(permit, "number", "value", "permit_number")
    ext = str(_first(hit, "id", "listing_id", "property_id", "externalID", "reference") or "")
    url = _text(_first(hit, "share_url", "url", "link", "details_url", "property_url"))
    if url.startswith("/"):
        url = "https://www.propertyfinder.ae" + url
    if not url:
        url = (f"https://www.bayut.com/property/details-{ext}.html"
               if cfg["api"]["platform"] == "other" else "")
    status = _text(_first(hit, "completion_status", "completionStatus", "status")).lower()
    geo = _first(hit, "coordinates", "geography", "geo") or (
        (loc or {}).get("coordinates") if isinstance(loc, dict) else None) or (
        (hit.get("address") or {}).get("coordinates") if isinstance(hit.get("address"), dict) else None)
    lat = _num(_first(geo, "lat", "latitude")) if isinstance(geo, dict) else 0
    lon = _num(_first(geo, "lon", "lng", "longitude")) if isinstance(geo, dict) else 0
    l = Listing(
        id=ext, area=area or "Dubai", building=building, price=_num(_first(hit, "price", "amount")),
        size_sqft=round(size), completion_status=status, created_at=created,
        permit=str(permit) if permit else None, title=title, url=url,
        lat=lat or None, lon=lon or None,
    )
    _tenancy_from_title(l)
    return l


def _tenancy_from_title(l: Listing):
    t = l.title.lower()
    if re.search(r"\b(rented|tenanted|leased)\b", t):
        l.tenanted = True
    elif "vacant" in t:
        l.tenanted = False
    m = re.search(r"(?:rented|leased|tenanted)\s*(?:at|for|till[^\d]*)?\s*(?:aed\s*)?(\d{2,3})\s*k", t)
    if m:
        l.stated_rent = float(m.group(1)) * 1000


def search_params(cfg: dict, area: dict, page: int, loc_ids: dict | None) -> dict:
    p = {"platform": cfg["api"]["platform"], "purpose": "buy", "property_type": "apartment",
         "bedrooms": "0", "completion_status": "ready", "price_max": cfg["filters"]["price_max"],
         "sort": "newest", "page": page}
    if loc_ids:
        p["location_id"] = loc_ids[area["name"]]
    else:
        p["location"] = area["location"]
    return p


def fetch_listings(cfg: dict, now: datetime, meta: dict,
                   page_budget: int = 30) -> tuple[list[Listing], int]:
    """One search per area, newest first; stop paging at the listing-age cutoff."""
    loc_ids = resolve_location_ids(cfg, meta) if cfg["api"]["platform"] == "other" else None
    max_age = cfg["filters"]["max_listing_age_days"]
    out: dict[str, Listing] = {}
    calls = 0
    for area in cfg["areas"]:
        for page in range(1, cfg["api"].get("max_pages", 5) + 1):
            if calls >= page_budget:
                return list(out.values()), calls
            body = api_get_any(cfg, cfg["api"]["search_paths"],
                               search_params(cfg, area, page, loc_ids), meta, "search_path")
            calls += 1
            hits = _find_hits(body)
            page_listings = [_hit_to_listing(h, cfg, area["name"]) for h in hits]
            for l in page_listings:
                out.setdefault(l.id or f"{l.building}|{l.size_sqft}|{l.price}", l)
            dated = [l.created_at for l in page_listings if l.created_at]
            tp = _total_pages(body)
            if not hits or (tp and page >= tp):
                break
            if dated and all((now - d).days > max_age for d in dated):
                break                                     # this page is past the cutoff
            time.sleep(1)
    return list(out.values()), calls


# --------------------------------------------------------------------------- market data
# Registered (DLD) sales and rents per building, pulled from the API's transactions endpoint
# about once a week and cached in deal_state.json. Fills comps and rents the building
# table doesn't have yet.
def _txn_rows(cfg: dict, meta: dict, area: dict, kind: str) -> list[dict]:
    rows = []
    for page in range(1, cfg["api"].get("txn_max_pages", 3) + 1):
        params = {"platform": cfg["api"]["platform"], "transaction_type": kind,
                  "location": area["location"], "time_period": "1y", "page": page}
        body = api_get_any(cfg, cfg["api"]["transaction_paths"], params, meta, "transaction_path")
        hits = _find_hits(body)
        rows += hits
        tp = _total_pages(body)
        if not hits or not tp or page >= tp:
            break
        time.sleep(1)
    return rows


def _txn_fields(t: dict):
    price = _num(_first(t, "price", "amount", "transaction_value", "value", "rent", "annual_rent"))
    size_raw = _first(t, "size_sqft", "area_sqft", "size", "area", "built_up_area", "builtup_area")
    unit = size_raw.get("unit", "") if isinstance(size_raw, dict) else ""
    size = _num(size_raw)
    if ("m" in str(unit).lower() and "ft" not in str(unit).lower()) or 0 < size < 150:
        size *= SQM_TO_SQFT
    rooms = _first(t, "bedrooms", "rooms", "beds", "property_rooms", "unit_type")
    rooms_s = _text(rooms).lower() if rooms is not None else ""
    studio = ("studio" in rooms_s or rooms_s.strip() in ("0", "0.0")) if rooms is not None \
        else 0 < size <= 600
    bldg = _first(t, "building", "building_name", "project", "project_name", "property_name",
                  "tower", "location")
    if isinstance(bldg, dict):
        bldg = _first(bldg, "building", "name", "full_name", "path")
    if isinstance(bldg, list):
        bldg = bldg[-1].get("name") if bldg and isinstance(bldg[-1], dict) else (bldg or [""])[-1]
    bname = _text(bldg).split(",")[0].strip()
    when = _to_dt(_first(t, "date", "transaction_date", "instance_date", "registered_at",
                         "registration_date", "contract_start_date", "created_at"))
    return price, size, studio, bname, when


def refresh_market(cfg: dict, meta: dict, now: datetime, budget_left: int) -> str:
    """Refresh cached comps/rents if older than refresh_days. Returns a note for the log."""
    m = meta.setdefault("market", {})
    fetched = _to_dt(m.get("fetched"))
    if fetched and (now - fetched).days < cfg["api"].get("market_refresh_days", 7):
        return ""
    if budget_left < 20:
        return "market data not refreshed (low request budget)"
    sales: dict[str, list] = {}
    rents: dict[str, list] = {}
    for area in cfg["areas"]:
        for kind, bucket in (("sale", sales), ("rental", rents)):
            try:
                rows = _txn_rows(cfg, meta, area, kind)
            except ApiError as ex:
                return f"market data not refreshed: {ex}"
            for t in rows:
                price, size, studio, bname, when = _txn_fields(t)
                ttype = _text(_first(t, "transaction_type", "type", "category")).lower()
                if kind == "sale" and "rent" in ttype:
                    continue
                if not (studio and price and bname and when):
                    continue
                if kind == "sale" and not size:
                    continue
                bucket.setdefault(norm(bname), []).append(
                    {"v": price / size if kind == "sale" else price, "d": when.date().isoformat(),
                     "name": bname})
    def summarise(rows: dict, months: int, min_n: int) -> dict:
        out = {}
        cutoff = (now.date().toordinal() - months * 30)
        for k, lst in rows.items():
            recent = [r for r in lst if datetime.fromisoformat(r["d"]).toordinal() >= cutoff]
            pick = recent if len(recent) >= min_n else lst if len(lst) >= min_n + 1 else []
            if not pick:
                continue
            vals = sorted(r["v"] for r in pick)
            mid = vals[len(vals) // 2] if len(vals) % 2 else (vals[len(vals)//2 - 1] + vals[len(vals)//2]) / 2
            ds = sorted(r["d"] for r in pick)
            out[k] = {"name": pick[0]["name"], "value": round(mid), "n": len(pick),
                      "from": ds[0][:7], "to": ds[-1][:7]}
        return out
    m["sale_psf"] = summarise(sales, 6, 2)
    m["rent"] = summarise(rents, 12, 2)
    m["fetched"] = now.isoformat()
    return f"market data refreshed: {len(m['sale_psf'])} buildings with sale comps, {len(m['rent'])} with rents"


def market_lookup(table: dict, building: str) -> dict | None:
    n = norm(building)
    if not n or not table:
        return None
    if n in table:
        return table[n]
    best, best_len = None, 0
    for k, v in table.items():
        if len(k) >= 5 and (k in n or n in k) and len(k) > best_len:
            best, best_len = v, len(k)
    return best


# --------------------------------------------------------------------------- DLD file
# dld_comps.json is built from the official DLD transactions export by dld_import.py.
# DLD project names are spelled differently from listings ("AL JAWHARA TOWER" vs
# "Al Jawhara Residences"), so names are compared on their distinctive words.
_STOP = {"the", "at", "by", "of", "and", "in", "residence", "residences", "residency", "tower",
         "towers", "building", "bldg", "apartments", "apartment", "block", "phase", "wing",
         "jumeirah", "village", "circle", "triangle", "jvc", "jvt", "dubai", "arjan", "district",
         "ii", "iii", "iv", "i", "a", "b", "c", "d", "e", "north", "south", "side", "plot",
         # developer names that listings add but DLD project names usually don't
         "danube", "oro24", "prescott", "pantheon"}
_ROMAN = {"i": "1", "ii": "2", "iii": "3", "iv": "4", "one": "1", "two": "2", "three": "3"}


def _norm_words(name: str) -> list[str]:
    t = (name or "").lower().replace("knight bridge", "knightsbridge").replace("kensngton", "kensington")
    return re.findall(r"[a-z0-9]+", t)


def _lead(words: list[str]) -> int:
    """Index of the first meaningful word; a number word there is part of the name ("One Beverly")."""
    return next((i for i, w in enumerate(words) if w not in _STOP), -1)


def _tokens(name: str) -> set[str]:
    out = set()
    words = _norm_words(name)
    lead = _lead(words)
    for i, w in enumerate(words):
        if w in _STOP or ((w.isdigit() or w in _ROMAN) and i != lead):
            continue
        if len(w) > 4 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]                                  # greens -> green, views -> view
        out.add(w)
    return out


def _numbers(name: str) -> set[str]:
    words = _norm_words(name)
    lead = _lead(words)
    return {_ROMAN.get(w, w).lstrip("0") or "0" for i, w in enumerate(words)
            if (w.isdigit() or w in _ROMAN) and i != lead}


def load_dld(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def dld_lookup(dld: dict, area: str, *names: str) -> tuple[str, dict] | None:
    """Best DLD project for any of the given names (listing building, table name, aliases).
    Every distinctive word of the name must appear in the DLD project name (or one of its
    '&'-separated parts); a matching tower number is preferred."""
    projects = dld.get("projects") or {}
    pools = [projects.get(area, {})] + [v for k, v in projects.items() if k != area]
    for pool in pools:
        best, best_score = None, -1e9
        for proj, rec in pool.items():
            parts = [proj] + [x for x in re.split(r"[&/]| - ", proj) if x.strip() and x != proj]
            for part in parts:
                pt = _tokens(part)
                if not pt:
                    continue
                for n in names:
                    nt = _tokens(n)
                    if not nt or not nt <= pt:
                        continue
                    if nt != pt and not any(len(w) >= 4 for w in nt):
                        continue
                    pn, nn = _numbers(part), _numbers(n)
                    if nn and pn and not nn & pn:
                        continue                        # different tower numbers
                    score = 10 * len(nt) - len(pt - nt) + min(rec.get("n", 0), 50) / 100
                    if nn and pn:
                        score += 3
                    if score > best_score:
                        best, best_score = (proj, rec), score
        if best:
            return best
    return None


# --------------------------------------------------------------------------- scoring
def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def match_building(name: str, buildings: list[dict]) -> dict | None:
    n = norm(name)
    best, best_len = None, 0
    for b in buildings:
        for alias in [b["name"], *b.get("aliases", [])]:
            a = norm(alias)
            if a and (a == n or a in n) and len(a) > best_len:
                best, best_len = b, len(a)
    return best


def bucket_discount(pct: float, t: dict) -> str:
    if pct >= t["great"]:
        return "great"
    if pct >= t["good"]:
        return "good"
    if pct >= t["fair"]:
        return "fair"
    if pct >= t.get("market", 0):
        return "market"
    return "poor"


def bucket_yield(gross: float, net: float, t: dict) -> str:
    for name in ("great", "good", "fair"):
        if gross >= t[name]["gross"] and net >= t[name]["net"]:
            return name
    return "poor"


def find_building(name: str, area: str, buildings: list[dict]) -> dict | None:
    """Building-table entry for a listing: exact/contained name first, then the same
    word-based matching used for DLD names ("Jewelz by Danube" -> "Jewelz Residence")."""
    b = match_building(name, buildings)
    if b:
        return b
    pool: dict = {}
    for x in buildings:
        for alias in [x["name"], *x.get("aliases", [])]:
            pool.setdefault(x.get("area") or "_", {})[alias] = {"_entry": x}
    hit = dld_lookup({"projects": pool}, area, name)
    return hit[1]["_entry"] if hit else None


def score(l: Listing, cfg: dict, now: datetime, market: dict | None = None) -> Card:
    b = find_building(l.building, l.area, cfg["buildings"])
    c = Card(listing=l, bldg=b)
    market = market or {}
    names = [l.building] + ([b["name"], *b.get("aliases", [])] if b else [])
    dld_hit = dld_lookup(cfg.get("dld") or {}, l.area, *names)
    # Completion year / developer from DLD where the building table has none.
    info_hit = dld_lookup({"projects": (cfg.get("dld") or {}).get("buildings", {})}, l.area, *names)
    if info_hit:
        rec = info_hit[1]
        extra = {k: rec[k] for k in ("completion_year", "developer") if rec.get(k)}
        if extra:
            merged = dict(extra)
            merged.update({k: v for k, v in (b or {}).items() if v not in (None, "")})
            if "completion_year" in extra and not (b or {}).get("completion_year"):
                merged["_year_src"] = ("DLD project register"
                                       if rec.get("source") == "DLD project register"
                                       else "DLD: first ready sale")
            c.bldg = merged
    if l.created_at:
        c.age_days = (now - l.created_at).days

    # Sales comps: live DLD data from the API first, then the curated building table.
    psf = l.price / l.size_sqft if l.size_sqft else None
    auto = market_lookup(market.get("sale_psf", {}), l.building) or (
        market_lookup(market.get("sale_psf", {}), b["name"]) if b else None)
    # Developer tier from the name, when the building table doesn't give one.
    if c.bldg and c.bldg.get("developer") and not c.bldg.get("developer_tier"):
        dev = c.bldg["developer"].lower()
        for tier, keys in (cfg.get("developer_tiers") or {}).items():
            if tier.isdigit() and any(k in dev for k in keys):
                c.bldg = dict(c.bldg, developer_tier=int(tier))
                break
    if dld_hit:
        proj, rec = dld_hit
        c.comp_psf = rec["psf"]
        c.comp_note = f"{rec['n']} DLD sales {rec['from']}–{rec['to']}, {proj.title()}"
        if rec.get("hotel"):
            c.flags.append("registered as hotel units")
    elif auto:
        c.comp_psf = auto["value"]
        c.comp_note = f"{auto['n']} DLD sales {auto['from']}–{auto['to']}"
    elif (b or {}).get("dld_comp_psf"):
        c.comp_psf = b["dld_comp_psf"]
        c.comp_note = str(b.get("dld_comp_note", "building table"))
    if psf and c.comp_psf:
        c.discount_pct = (c.comp_psf - psf) / c.comp_psf * 100
        # Per-sq-ft comparisons flatter units much larger (or smaller) than the building's
        # typical studio, so when the size is off by >25% also compare total price and use
        # the less flattering of the two.
        typ = dld_hit[1].get("median_sqft") if dld_hit else None
        tol = cfg["scoring"].get("size_tolerance", 0.25)
        if typ and l.size_sqft and abs(l.size_sqft - typ) > tol * typ:
            typical_price = c.comp_psf * typ
            by_price = (typical_price - l.price) / typical_price * 100
            c.flags.append(f"size {l.size_sqft:,.0f} sq ft vs typical studio {typ:,} sq ft here: "
                           "check for terrace or a size error")
            if by_price < c.discount_pct:
                c.discount_pct = by_price
                c.comp_note += f"; size-adjusted: vs typical studio price AED {typical_price:,.0f}"
        c.discount_bucket = bucket_discount(c.discount_pct, cfg["scoring"]["discount"])

    # Yield: stated rent > live Ejari rents > building table; service charge from table or estimate.
    auto_rent = market_lookup(market.get("rent", {}), l.building) or (
        market_lookup(market.get("rent", {}), b["name"]) if b else None)
    dld_rent = dld_lookup({"projects": (cfg.get("dld") or {}).get("rents", {})}, l.area, *names)
    rent = (l.stated_rent or (dld_rent[1]["rent"] if dld_rent else None)
            or (auto_rent or {}).get("value") or (b or {}).get("studio_rent"))
    rent_src = ("listing" if l.stated_rent else
                f"DLD: {dld_rent[1]['n']} studio contracts" if dld_rent else
                f"{auto_rent['n']} rent contracts" if auto_rent else "building table")
    sc = (b or {}).get("service_charge_psf")
    sc_note = ""
    if sc is None and cfg["scoring"].get("default_service_charge_psf"):
        sc = cfg["scoring"]["default_service_charge_psf"]
        sc_note = f", service charge est. AED {sc}/sq ft"
    if rent and sc is not None and l.size_sqft:
        c.yield_gross = rent / l.price * 100
        c.yield_net = (rent - sc * l.size_sqft) / l.price * 100
        c.yield_bucket = bucket_yield(c.yield_gross, c.yield_net, cfg["scoring"]["yield"])
        c.yield_note = f"rent AED {rent:,.0f} ({rent_src}){sc_note}"
    sc = (b or {}).get("service_charge_psf")       # only real figures trigger the warning

    w = cfg["scoring"]["warnings"]
    if not l.permit and w.get("flag_missing_permit", True):
        c.flags.append("no permit number")
    if b and b.get("maintenance_complaints"):
        c.flags.append("repeated maintenance complaints")
    occ = (b or {}).get("occupancy_pct")
    if occ is not None and occ < w["min_occupancy_pct"]:
        c.flags.append(f"many empty units (~{occ}% occupied)")
    if l.size_sqft and l.size_sqft < w["small_unit_sqft"]:
        c.flags.append(f"small unit (<{w['small_unit_sqft']} sq ft)")
    if sc is not None and sc > w["max_service_charge_psf"]:
        c.flags.append(f"high service charge (AED {sc}/sq ft)")
    if b and b.get("hotel_apartment"):
        c.flags.append("hotel-apartment unit")
    yr = (b or {}).get("completion_year")
    if yr and yr < cfg["filters"]["min_completion_year"]:
        c.flags.append(f"older building ({yr})")
    if not b and not info_hit and not dld_hit:
        c.flags.append("building not in config (data unverified)")
    if dld_hit and dld_hit[1].get("n", 99) < 3:
        c.flags.append(f"thin sales data ({dld_hit[1]['n']} sales)")
    return c


def hard_filter(l: Listing, cfg: dict, now: datetime) -> str | None:
    f = cfg["filters"]
    if l.price > f["price_max"]:
        return "over price cap"
    b = find_building(l.building, l.area, cfg["buildings"])
    st = l.completion_status.replace("-", "_")
    if "off" in st or "construction" in st:
        return "off-plan"
    if b and b.get("off_plan"):
        return "off-plan (building not handed over)"
    if b and b.get("exclude_reason"):
        return f"{b['name']}: {b['exclude_reason']}"
    if f.get("exclude_hotel_apartments") and b and b.get("hotel_apartment"):
        return "hotel units (not a regular tenanted studio)"
    if b and b.get("completion_year") and b["completion_year"] < f.get("hide_before_year", 0):
        return "building too old"
    if not l.created_at:
        return "no listing date"
    if (now - l.created_at).days > f["max_listing_age_days"]:
        return "listing too old"
    return None


def nearest_mosque(cfg: dict, lat: float | None, lon: float | None):
    """Nearest listed mosque to the listing's map pin: (name, walk minutes, metres)."""
    import math
    if not lat or not lon or not cfg.get("mosques"):
        return None
    best = None
    for m in cfg["mosques"]:
        dy = (m["lat"] - lat) * 111_320
        dx = (m["lon"] - lon) * 111_320 * math.cos(math.radians(lat))
        d = math.hypot(dx, dy) * 1.2            # walking route ~20% longer than straight line
        if best is None or d < best[2]:
            best = (m["name"], max(1, round(d / 80)), round(d))
    return best


# --------------------------------------------------------------------------- cards
ICON = {"great": "🟢", "good": "🟡", "fair": "🟠", "market": "🔵", "poor": "🔴", "unverified": "⚪"}


def fmt_card(c: Card, cfg: dict, now: datetime) -> str:
    l, b = c.listing, c.bldg or {}
    e = html.escape
    psf = l.price / l.size_sqft if l.size_sqft else 0
    usd = l.price / AED_PER_USD / 1000
    yr = b.get("completion_year")
    age = (f"{yr} ({now.year - yr} yrs)" + (f" · {b['_year_src']}" if b.get("_year_src") else "")
           if yr else "")
    tier = b.get("developer_tier")
    dev = (f"{e(b['developer'])}" + (f" · Tier {tier}" if tier else "")) if b.get("developer") else ""
    rv = b.get("review_rating")
    reviews = (f"{rv}/5 ({b.get('review_count', '?')} reviews)"
               + (" · repeated maintenance complaints" if b.get("maintenance_complaints") else "")
               if rv else "")
    occ = b.get("occupancy_pct")
    tenancy = {True: "Tenanted", False: "Vacant", None: "Tenancy n/a"}[l.tenanted]
    if l.stated_rent:
        tenancy += f" @ AED {l.stated_rent:,.0f}/yr"

    if c.discount_pct is not None:
        real = {"market": "at market, not a discount", "poor": "above market"}.get(
            c.discount_bucket, "real deal")
        rel = (f"{c.discount_pct:.1f}% below" if c.discount_pct >= 0
               else f"{abs(c.discount_pct):.1f}% ABOVE")
        disc = (f"{rel} DLD comps (AED {c.comp_psf:,.0f}/sq ft, "
                f"{e(c.comp_note)}) — {ICON[c.discount_bucket]} "
                f"<b>{'AT MARKET' if c.discount_bucket == 'market' else c.discount_bucket.upper()}</b>"
                f" · {real}")
    else:
        disc = f"{ICON['unverified']} no DLD comps in config"

    if c.yield_gross is not None:
        yld = (f"{ICON[c.yield_bucket]} <b>{c.yield_bucket.upper()}</b> — gross "
               f"{c.yield_gross:.1f}% / net {c.yield_net:.1f}% · {e(c.yield_note)}")
    else:
        yld = f"{ICON['unverified']} unverified (no rent/service charge data)"

    near = nearest_mosque(cfg, l.lat, l.lon)
    mosque = b.get("mosque")
    if near:
        mosque_s = f"{e(near[0])} ~{near[1]} min walk (~{near[2]} m, est. from map pin)"
    elif mosque:
        mosque_s = f"{e(mosque)} ~{b.get('mosque_walk_min', '?')} min walk"
    else:
        mosque_s = "unverified"
    flags = (f"⚠️ <b>{len(c.flags)} warning flag{'s' * (len(c.flags) != 1)}</b>: "
             + e("; ".join(c.flags))) if c.flags else "✅ No warning flags"

    lines = [
        f"🏢 <b>{e(l.building or 'Unknown building')}</b> · {e(l.area)}",
        f"💰 AED {l.price:,.0f} (USD {usd:,.1f}K) · {l.size_sqft:,.0f} sq ft · AED {psf:,.0f}/sq ft",
        f"📉 {disc}",
        f"🏗 Built: {age}" if age else "",
        f"👷 Developer: {dev}" if dev else "",
        f"⭐ Reviews: {reviews}" if reviews else "",
        f"🏠 Occupancy: ~{occ}%" if occ is not None else "",
        f"🕒 Listed {c.age_days} days ago · {tenancy}",
        f"💵 Yield: {yld}",
        f"🕌 Mosque: {mosque_s}",
        flags,
        f'🔗 <a href="{e(l.url)}">Open listing</a>',
    ]
    return "\n".join(x for x in lines if x)


def send_telegram(text: str):
    token, chat = os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", json={
        "chat_id": chat, "text": text, "parse_mode": "HTML",
        "disable_web_page_preview": True}, timeout=30)
    r.raise_for_status()
    time.sleep(1)  # stay well under Telegram's rate limit


# --------------------------------------------------------------------------- main
RANK = {"great": 0, "good": 1, "fair": 2, "market": 3, "unverified": 4, "poor": 5}


def main():
    ap = argparse.ArgumentParser(description="Dubai studio deals -> Telegram")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, help_ in (("send", "fetch listings and send deal cards"),
                        ("test", "score sample_listings.json offline and print the cards"),
                        ("probe", "check the API key, show location IDs and one raw listing")):
        p = sub.add_parser(name, help=help_)
        p.add_argument("--config", default=str(HERE / "config.json"))
        p.add_argument("--buildings", default=str(HERE / "buildings.json"))
        p.add_argument("--state", default=str(HERE / "deal_state.json"))
        p.add_argument("--now", help="override today's date (YYYY-MM-DD)")
        p.add_argument("--print-only", action="store_true",
                       help="print cards instead of sending, but still save state")
        if name == "send":
            p.add_argument("--dry-run", action="store_true",
                           help="print cards; don't send or save state")
            p.add_argument("--fixture", help="listings JSON to use instead of scraping")
    args = ap.parse_args()
    if args.cmd == "test":
        args.fixture = str(HERE / "sample_listings.json")
        args.dry_run = not args.print_only
        args.now = args.now or "2026-12-03"

    cfg = json.loads(Path(args.config).read_text())
    cfg["buildings"] = json.loads(Path(args.buildings).read_text())
    cfg["dld"] = load_dld(HERE / "dld_comps.json")
    now = (datetime.fromisoformat(args.now).replace(tzinfo=timezone.utc)
           if args.now else datetime.now(timezone.utc))

    if args.cmd == "probe":   # uses 1-2 API requests
        meta: dict = {}
        area = cfg["areas"][0]
        loc_ids = resolve_location_ids(cfg, meta) if cfg["api"]["platform"] == "other" else None
        params = search_params(cfg, area, 1, loc_ids)
        body = api_get_any(cfg, cfg["api"]["search_paths"], params, meta, "search_path")
        hits = _find_hits(body)
        print(f"host: {cfg['api']['host']}  path: {meta.get('search_path')}  params: {params}")
        print(f"requests left on plan: {API_USAGE['remaining']}")
        top = {k: (f"<list of {len(v)}>" if isinstance(v, list) else v)
               for k, v in body.items()} if isinstance(body, dict) else type(body).__name__
        print("top-level keys:", json.dumps(top, default=str)[:1500])
        print(f"listings on page 1: {len(hits)}")
        if hits:
            print("first raw listing:\n" + json.dumps(hits[0], indent=1, ensure_ascii=False)[:6000])
            for h in hits[:8]:
                l = _hit_to_listing(h, cfg, area["name"])
                print(f"parsed: {l.building or '?'} | AED {l.price:,.0f} | {l.size_sqft} sq ft"
                      f" | status={l.completion_status or '?'} | listed={l.created_at} | {l.url}")
        for kind in ("sale", "rental"):
            try:
                rows = _txn_rows(dict(cfg, api=dict(cfg["api"], txn_max_pages=1)), meta, area, kind)
            except ApiError as ex:
                print(f"transactions ({kind}): {ex}")
                continue
            print(f"\ntransactions ({kind}) path: {meta.get('transaction_path')}, rows on page 1: {len(rows)}")
            if not rows:
                raw = api_get(cfg, meta["transaction_path"], {
                    "platform": cfg["api"]["platform"], "transaction_type": kind,
                    "location": area["location"], "time_period": "1y", "page": 1})
                print("raw response:", json.dumps(raw, ensure_ascii=False)[:1500])
            if rows:
                print("first raw row:\n" + json.dumps(rows[0], indent=1, ensure_ascii=False)[:3000])
                for t in rows[:8]:
                    price, size, studio, bname, when = _txn_fields(t)
                    print(f"parsed: {bname or '?'} | AED {price:,.0f} | {size:.0f} sq ft | "
                          f"studio={studio} | {when}")
        return
    out = ((lambda s: print(s + "\n" + "-" * 40))
           if (args.dry_run or args.print_only) else send_telegram)

    listings: list[Listing] = []
    if args.fixture:
        for raw in json.loads(Path(args.fixture).read_text()):
            raw["created_at"] = datetime.fromisoformat(raw["created_at"]).replace(tzinfo=timezone.utc)
            l = Listing(**{k: v for k, v in raw.items() if k in Listing.__dataclass_fields__})
            _tenancy_from_title(l)
            listings.append(l)
    state_path = Path(args.state)
    seen = json.loads(state_path.read_text()) if state_path.exists() else {}
    meta = seen.setdefault("_meta", {})
    usage_line = ""

    if not args.fixture:
        # Request budget: the free plan hard-stops at 900/month, so stay under a lower cap.
        month = now.strftime("%Y-%m")
        usage = meta.setdefault("usage", {})
        usage = {m: n for m, n in usage.items() if m >= (now.replace(day=1).strftime("%Y-%m"))}
        meta["usage"] = usage
        budget = cfg["api"].get("monthly_budget", 180)
        used = usage.get(month, 0)
        problem = None
        last_left = meta.get("plan_remaining", {})
        reserve = cfg["api"].get("reserve_requests", 10)
        if last_left.get("month") == month and last_left.get("left", reserve + 1) <= reserve:
            used = max(used, budget)          # plan itself nearly used up: treat as budget reached
        if used >= budget:
            if meta.get("budget_alert") != month:
                problem = (f"Monthly API budget reached ({used}/{budget} requests). "
                           "Pausing until next month. Raise api.monthly_budget in config.json "
                           "or upgrade the RapidAPI plan to resume sooner.")
                meta["budget_alert"] = month
            else:
                print(f"budget reached ({used}/{budget}); skipping run", file=sys.stderr)
        else:
            try:
                listings, calls = fetch_listings(cfg, now, meta, page_budget=budget - used)
                print(f"{len(listings)} listings fetched with {calls} search request(s)",
                      file=sys.stderr)
                market_note = refresh_market(cfg, meta, now, budget - used - API_USAGE["calls"])
                if market_note:
                    print(market_note, file=sys.stderr)
                if not listings:
                    problem = "API returned 0 listings (check location IDs / API changes)"
                elif not any(l.created_at for l in listings):
                    problem = ("API listings have no dates, so the listing-age rule drops them "
                               "all. Run `python notifier.py probe` and share the output.")
            except Exception as ex:  # noqa: BLE001
                problem = str(ex)
            usage[month] = used + API_USAGE["calls"]
            if problem and "429" in problem:     # plan quota exhausted: pause, alert once
                usage[month] = max(usage[month], budget)
                meta["budget_alert"] = month
                problem += " Pausing until next month."
            left = API_USAGE["remaining"]
            if left is not None:
                meta["plan_remaining"] = {"month": month, "left": left}
            usage_line = (f" API: {usage[month]} requests used this month"
                          + (f", {left} left on plan" if left is not None else "") + ".")
            warn_at = cfg["api"].get("warn_remaining", 100)
            if left is not None and left < warn_at and meta.get("low_quota_alert") != month:
                out(f"⚠️ <b>RapidAPI quota low</b>: {left} requests left this month. "
                    "The bot pauses automatically if it runs out.")
                meta["low_quota_alert"] = month
        if problem:
            out("🚨 <b>Studio deal tracker problem</b>\n" + html.escape(problem))

    removed: dict[str, int] = {}
    cards: list[Card] = []
    for l in listings:
        why = hard_filter(l, cfg, now)
        if why:
            removed[why] = removed.get(why, 0) + 1
            continue
        cards.append(score(l, cfg, now, meta.get("market")))

    # Which cards to send. Listings that can't be scored against registered sales are held
    # back (counted in the summary), and pre-2019 buildings only get a card when the
    # discount is Good or Great.
    min_rank = RANK[cfg["notify"]["min_discount_bucket"]]
    min_year = cfg["filters"]["min_completion_year"]
    held: dict[str, set] = {}
    required = cfg["notify"].get("require", ["sales_comps", "completion_year", "yield"])
    keep = []
    for c in cards:
        yr = (c.bldg or {}).get("completion_year")
        missing = []
        if "sales_comps" in required and c.discount_bucket == "unverified":
            missing.append("sales data")
        if "completion_year" in required and not yr:
            missing.append("completion year")
        if "yield" in required and c.yield_gross is None:
            missing.append("rent")
        if "developer" in required and not (c.bldg or {}).get("developer"):
            missing.append("developer")
        if missing and not cfg["notify"]["include_unverified"]:
            held.setdefault(c.listing.building or "unknown building", set()).update(missing)
        elif RANK[c.discount_bucket] > min_rank and c.discount_bucket != "unverified":
            removed["above market"] = removed.get("above market", 0) + 1
        elif yr and yr < min_year and RANK[c.discount_bucket] > RANK["good"]:
            removed[f"pre-{min_year} building, not a strong deal"] = removed.get(
                f"pre-{min_year} building, not a strong deal", 0) + 1
        else:
            keep.append(c)
    cards = keep
    cards.sort(key=lambda c: (RANK[c.discount_bucket], -(c.discount_pct or -99), len(c.flags)))

    # De-duplication. Two keys are tracked in deal_state.json:
    #   "id:<listing id>"         -> the same listing seen on a later run
    #   "unit:<building>|<sqft>"  -> the same unit re-posted by another agent (new ID)
    # A card is sent only for a listing never seen before, or one whose price has
    # dropped below the last price on record. Price rises are recorded silently, so
    # a later drop is measured from the higher price.
    sent = 0
    today = now.date().isoformat()
    for c in cards:
        l = c.listing
        keys = [f"id:{l.id}"]
        if norm(l.building) and l.size_sqft:
            keys.append(f"unit:{norm(l.building)}|{round(l.size_sqft)}")
        prev_prices = [seen[k]["price"] for k in keys if k in seen]
        if prev_prices and l.price >= min(prev_prices):
            for k in keys:  # record price, keep entry alive while still listed
                e = seen.setdefault(k, {"price": l.price, "first_sent": today})
                e["price"], e["last_seen"] = l.price, today
            continue
        old = seen.get(keys[0], {}).get("price")
        text = fmt_card(c, cfg, now)
        if old:
            arrow = "🔻" if l.price < old else "🔺"
            text = (f"{arrow} <b>Price changed</b>: AED {old:,.0f} → AED {l.price:,.0f} "
                    f"({(l.price - old) / old * 100:+.1f}%)\n" + text)
        out(text)
        for k in keys:
            seen[k] = {"price": l.price, "first_sent": seen.get(k, {}).get("first_sent", today),
                       "last_seen": today}
        sent += 1

    # Forget listings not seen for a while so the state file stays small.
    keep_days = cfg["notify"].get("forget_after_days", 60)
    seen = {k: v for k, v in seen.items()
            if k == "_meta"
            or (now.date() - datetime.fromisoformat(v.get("last_seen", today)).date()).days
            <= keep_days}

    held_line = ""
    if held:
        parts = [f"{k} (no {', '.join(sorted(v))})" for k, v in sorted(held.items())]
        held_line = (f" Held back until data is filled in: "
                     f"{'; '.join(parts[:8])}{'…' if len(parts) > 8 else ''}.")
        meta["held_buildings"] = {k: sorted(v) for k, v in held.items()}
    summary = (f"📊 Run {now:%Y-%m-%d %H:%M} UTC — {len(listings)} fetched, "
               f"{len(cards)} passed, {sent} new card(s). Removed: "
               + (", ".join(f"{k} {v}" for k, v in sorted(removed.items())) or "none")
               + "." + held_line + usage_line)
    if cfg["notify"].get("send_summary") and (sent or cfg["notify"].get("summary_when_empty")):
        out(summary)
    else:
        print(summary, file=sys.stderr)

    if not args.dry_run:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(seen, indent=1, sort_keys=True))


if __name__ == "__main__":
    main()
