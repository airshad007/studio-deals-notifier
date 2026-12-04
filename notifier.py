#!/usr/bin/env python3
"""
Dubai studio deals -> Telegram cards.

Scrapes Bayut studio-for-sale results for the areas in config.json, applies the hard
filters (ready only, listing <= 60 days old, price cap), scores each surviving listing
against the building table in buildings.json, and sends one Telegram card per new
listing (or per price drop). Sent listings are remembered in deal_state.json.

Usage:
  python notifier.py send                 # scrape and send cards
  python notifier.py send --dry-run       # scrape and print cards; nothing sent or saved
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
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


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


# --------------------------------------------------------------------------- scraping
def fetch(url: str) -> str:
    proxies = None
    if os.getenv("SCRAPER_PROXY"):
        proxies = {"http": os.environ["SCRAPER_PROXY"], "https": os.environ["SCRAPER_PROXY"]}
    r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "en"},
                     proxies=proxies, timeout=30)
    r.raise_for_status()
    return r.text


def _json_blobs(page: str):
    """Yield JSON objects embedded in the page (Next.js data or window.state)."""
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    if m:
        try:
            yield json.loads(m.group(1))
        except json.JSONDecodeError:
            pass
    for m in re.finditer(r"window\.state\s*=\s*(\{.*?\});?\s*</script>", page, re.S):
        try:
            yield json.loads(m.group(1))
        except json.JSONDecodeError:
            pass


def _walk_hits(obj):
    """Find listing-like dicts anywhere in a JSON tree."""
    if isinstance(obj, dict):
        if "externalID" in obj and "price" in obj:
            yield obj
            return
        for v in obj.values():
            yield from _walk_hits(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_hits(v)


def _hit_to_listing(hit: dict, area: str) -> Listing:
    area_val = float(hit.get("area") or 0)
    # Bayut's search index stores area in square metres; card pages show sq ft.
    size = area_val * SQM_TO_SQFT if 0 < area_val < 150 else area_val
    locs = hit.get("location") or []
    building = locs[-1].get("name", "") if locs and isinstance(locs[-1], dict) else ""
    created = hit.get("reactivatedAt") or hit.get("createdAt")
    created_dt = datetime.fromtimestamp(created, tz=timezone.utc) if created else None
    title = hit.get("title") or ""
    if isinstance(title, dict):
        title = title.get("en", "")
    permit = hit.get("permitNumber") or (hit.get("extraFields") or {}).get("dldPermitNumber")
    ext = str(hit["externalID"])
    l = Listing(
        id=ext, area=area, building=building, price=float(hit["price"]), size_sqft=round(size),
        completion_status=(hit.get("completionStatus") or "").lower(),
        created_at=created_dt, permit=permit or None, title=title,
        url=f"https://www.bayut.com/property/details-{ext}.html",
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


def scrape_area(area: dict, price_max: int, max_pages: int) -> list[Listing]:
    out: dict[str, Listing] = {}
    for page in range(1, max_pages + 1):
        p = "" if page == 1 else f"page-{page}/"
        url = (f"https://www.bayut.com/for-sale/apartments/dubai/{area['bayut_slug']}/{p}"
               f"?beds_in=0&price_max={price_max}&sort=date_desc")
        try:
            page_html = fetch(url)
        except requests.HTTPError as e:
            if page == 1:
                raise
            print(f"  stop at page {page}: {e}", file=sys.stderr)
            break
        found = 0
        for blob in _json_blobs(page_html):
            for hit in _walk_hits(blob):
                l = _hit_to_listing(hit, area["name"])
                out.setdefault(l.id, l)
                found += 1
        if found == 0:
            break
        time.sleep(2)
    return list(out.values())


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
    return "poor"


def bucket_yield(gross: float, net: float, t: dict) -> str:
    for name in ("great", "good", "fair"):
        if gross >= t[name]["gross"] and net >= t[name]["net"]:
            return name
    return "poor"


def score(l: Listing, cfg: dict, now: datetime) -> Card:
    b = match_building(l.building, cfg["buildings"])
    c = Card(listing=l, bldg=b)
    if l.created_at:
        c.age_days = (now - l.created_at).days

    psf = l.price / l.size_sqft if l.size_sqft else None
    comp = (b or {}).get("dld_comp_psf")
    if psf and comp:
        c.discount_pct = (comp - psf) / comp * 100
        c.discount_bucket = bucket_discount(c.discount_pct, cfg["scoring"]["discount"])

    rent = l.stated_rent or (b or {}).get("studio_rent")
    sc = (b or {}).get("service_charge_psf")
    if rent and sc is not None and l.size_sqft:
        c.yield_gross = rent / l.price * 100
        c.yield_net = (rent - sc * l.size_sqft) / l.price * 100
        c.yield_bucket = bucket_yield(c.yield_gross, c.yield_net, cfg["scoring"]["yield"])

    w = cfg["scoring"]["warnings"]
    if not l.permit:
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
    if not b:
        c.flags.append("building not in config (data unverified)")
    return c


def hard_filter(l: Listing, cfg: dict, now: datetime) -> str | None:
    f = cfg["filters"]
    if l.price > f["price_max"]:
        return "over price cap"
    b = match_building(l.building, cfg["buildings"])
    if l.completion_status and l.completion_status not in ("completed", "ready"):
        return "off-plan"
    if b and b.get("off_plan"):
        return "off-plan (building not handed over)"
    if b and b.get("completion_year") and b["completion_year"] < f.get("hide_before_year", 0):
        return "building too old"
    if not l.created_at:
        return "no listing date"
    if (now - l.created_at).days > f["max_listing_age_days"]:
        return "listing too old"
    return None


# --------------------------------------------------------------------------- cards
ICON = {"great": "🟢", "good": "🟡", "fair": "🟠", "poor": "🔴", "unverified": "⚪"}


def fmt_card(c: Card, cfg: dict, now: datetime) -> str:
    l, b = c.listing, c.bldg or {}
    e = html.escape
    psf = l.price / l.size_sqft if l.size_sqft else 0
    usd = l.price / AED_PER_USD / 1000
    yr = b.get("completion_year")
    age = f"{yr} ({now.year - yr} yrs)" if yr else "unverified"
    tier = b.get("developer_tier")
    dev = f"{e(b.get('developer', 'unknown'))} · {'Tier ' + str(tier) if tier else 'unrated'}"
    rv = b.get("review_rating")
    reviews = (f"{rv}/5 ({b.get('review_count', '?')} reviews)" if rv else "unverified")
    tenancy = {True: "Tenanted", False: "Vacant", None: "Tenancy n/a"}[l.tenanted]
    if l.stated_rent:
        tenancy += f" @ AED {l.stated_rent:,.0f}/yr"

    if c.discount_pct is not None:
        real = "real deal" if c.discount_bucket != "poor" else "not a real deal"
        disc = (f"{c.discount_pct:+.1f}% vs DLD (comps AED {b['dld_comp_psf']:,}/sq ft, "
                f"{e(str(b.get('dld_comp_note', '')))}) — {ICON[c.discount_bucket]} "
                f"<b>{c.discount_bucket.upper()}</b> · {real}")
        if c.discount_pct < 0:
            disc = disc.replace(f"{c.discount_pct:+.1f}%", f"{abs(c.discount_pct):.1f}% ABOVE")
        else:
            disc = disc.replace(f"{c.discount_pct:+.1f}%", f"{c.discount_pct:.1f}% below")
    else:
        disc = f"{ICON['unverified']} no DLD comps in config"

    if c.yield_gross is not None:
        yld = (f"{ICON[c.yield_bucket]} <b>{c.yield_bucket.upper()}</b> — gross "
               f"{c.yield_gross:.1f}% / net {c.yield_net:.1f}%")
    else:
        yld = f"{ICON['unverified']} unverified (no rent/service charge data)"

    mosque = b.get("mosque")
    mosque_s = (f"{e(mosque)} ~{b.get('mosque_walk_min', '?')} min walk" if mosque else "unverified")
    flags = (f"⚠️ <b>{len(c.flags)} warning flag{'s' * (len(c.flags) != 1)}</b>: "
             + e("; ".join(c.flags))) if c.flags else "✅ No warning flags"

    return "\n".join([
        f"🏢 <b>{e(l.building or 'Unknown building')}</b> · {e(l.area)}",
        f"💰 AED {l.price:,.0f} (USD {usd:,.1f}K) · {l.size_sqft:,.0f} sq ft · AED {psf:,.0f}/sq ft",
        f"📉 {disc}",
        f"🏗 Built: {age}",
        f"👷 Developer: {dev}",
        f"⭐ Reviews: {reviews}",
        f"🕒 Listed {c.age_days} days ago · {tenancy}",
        f"💵 Yield: {yld}",
        f"🕌 Mosque: {mosque_s}",
        flags,
        f'🔗 <a href="{e(l.url)}">Open listing</a>',
    ])


def send_telegram(text: str):
    token, chat = os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", json={
        "chat_id": chat, "text": text, "parse_mode": "HTML",
        "disable_web_page_preview": True}, timeout=30)
    r.raise_for_status()
    time.sleep(1)  # stay well under Telegram's rate limit


# --------------------------------------------------------------------------- main
RANK = {"great": 0, "good": 1, "fair": 2, "unverified": 3, "poor": 4}


def main():
    ap = argparse.ArgumentParser(description="Dubai studio deals -> Telegram")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, help_ in (("send", "scrape listings and send deal cards"),
                        ("test", "score sample_listings.json offline and print the cards")):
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
    now = (datetime.fromisoformat(args.now).replace(tzinfo=timezone.utc)
           if args.now else datetime.now(timezone.utc))
    out = ((lambda s: print(s + "\n" + "-" * 40))
           if (args.dry_run or args.print_only) else send_telegram)

    listings: list[Listing] = []
    if args.fixture:
        for raw in json.loads(Path(args.fixture).read_text()):
            raw["created_at"] = datetime.fromisoformat(raw["created_at"]).replace(tzinfo=timezone.utc)
            l = Listing(**{k: v for k, v in raw.items() if k in Listing.__dataclass_fields__})
            _tenancy_from_title(l)
            listings.append(l)
    else:
        errors = []
        for area in cfg["areas"]:
            try:
                got = scrape_area(area, cfg["filters"]["price_max"], cfg.get("max_pages", 8))
                print(f"{area['name']}: {len(got)} listings scraped", file=sys.stderr)
                if not got:
                    errors.append(f"{area['name']}: 0 listings parsed (page layout may have changed)")
                listings += got
            except Exception as ex:  # noqa: BLE001
                errors.append(f"{area['name']}: {ex}")
        if errors:
            out("🚨 <b>Studio deal tracker problem</b>\n" + html.escape("\n".join(errors)))

    state_path = Path(args.state)
    seen = json.loads(state_path.read_text()) if state_path.exists() else {}

    removed: dict[str, int] = {}
    cards: list[Card] = []
    for l in listings:
        why = hard_filter(l, cfg, now)
        if why:
            removed[why] = removed.get(why, 0) + 1
            continue
        cards.append(score(l, cfg, now))

    min_rank = RANK[cfg["notify"]["min_discount_bucket"]]
    cards = [c for c in cards if RANK[c.discount_bucket] <= min_rank
             or (c.discount_bucket == "unverified" and cfg["notify"]["include_unverified"])]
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
            if (now.date() - datetime.fromisoformat(v.get("last_seen", today)).date()).days
            <= keep_days}

    summary = (f"📊 Run {now:%Y-%m-%d %H:%M} UTC — {len(listings)} scraped, "
               f"{len(cards)} passed, {sent} new card(s). Removed: "
               + (", ".join(f"{k} {v}" for k, v in sorted(removed.items())) or "none"))
    if cfg["notify"].get("send_summary") and (sent or cfg["notify"].get("summary_when_empty")):
        out(summary)
    else:
        print(summary, file=sys.stderr)

    if not args.dry_run:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(seen, indent=1, sort_keys=True))


if __name__ == "__main__":
    main()
