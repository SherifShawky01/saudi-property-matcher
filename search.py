#!/usr/bin/env python3
"""
Targeted single-request search - the fast path.

    python search.py "مطلوب ارض ف الرحمانيه مساحه 400 متر"
    python search.py --city الرياض "مطلوب ارض 400 متر في الرحمانية"

Three things make this fast, in order of how much they matter:

1. Wasalt is queried through its own JSON API rather than its HTML. One call
   resolves a district name across every city; one more returns the matching
   rows. See scrapers/wasalt_api.py.

2. That same geocoder tells us WHICH cities actually contain the named حي, so
   Aqar is only asked about those. A request that names no city used to fan out
   over five cities blindly; now "الرحمانية" resolves to Riyadh and Jeddah and
   the other three are never touched.

3. Both portals are queried concurrently, and Aqar's own per-district routes
   and ?area= filter narrow the result set server-side. The rate limiter is
   per host, so concurrency costs neither portal anything.
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml

from src.enrich import enrich
from src.http_client import PoliteSession
from src.matching import MatchingEngine
from src.models import Direction, PropertyType, SearchFilter, Transaction
from src.parsing.llm import LLMParser
from src.scrapers.aqar import AqarScraper
from src.scrapers.bayut_api import BayutApiScraper
from src.scrapers.wasalt_api import WasaltApiScraper
from src.storage import Database

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))

from report_full import render  # noqa: E402

# Only used when a request names neither a city nor a resolvable district.
FALLBACK_CITIES = ["الرياض", "جدة", "مكة المكرمة", "الدمام", "الخبر"]


def plan_locations(wasalt: WasaltApiScraper, req, explicit_city: str = "") -> tuple:
    """
    Decide which (city, district) pairs to actually query.

    Uses Wasalt's geocoder as a gazetteer for BOTH portals: it answers
    "which cities contain a حي by this name" in a single call, which is
    exactly the question that otherwise forces a blind multi-city sweep.
    """
    city = explicit_city or req.city

    if req.districts:
        pairs, unresolved = [], []
        for d in req.districts:
            hits = wasalt.resolve_district(d, city)
            if hits:
                # Cap per district. resolve_district() already dropped
                # zero-inventory locations and sorted by propertyCount, so the
                # top two carry nearly all the real supply; the tail costs a
                # request each to return almost nothing.
                for h in hits[:2]:
                    pairs.append((h.get("city") or city, d, h.get("cityId"),
                                  h.get("districtId")))
            else:
                unresolved.append(d)
        if pairs:
            return pairs, unresolved
        # Geocoder knew none of them - fall through to city-level.

    if city:
        return [(city, "", None, None)], []
    return [(c, "", None, None) for c in FALLBACK_CITIES], []


def run_search(req, aqar, wasalt, db, engine, pages: int = 3,
               explicit_city: str = "", bayut=None, cfg=None) -> tuple:
    """
    The targeted search, callable from the CLI and the ingest service alike.

    `bayut` is optional so every existing caller keeps working; pass a
    BayutApiScraper to include the third portal. `cfg` enables the enrichment
    pass that fills in missing phone numbers on the reported matches.

    Returns (matches, fetched_count).
    """
    filt = SearchFilter.from_requirement(req)
    txns = ([req.transaction] if req.transaction is not Transaction.UNKNOWN
            else [Transaction.SALE, Transaction.RENT])
    pairs, _unresolved = plan_locations(wasalt, req, explicit_city)

    def fetch_aqar():
        out = []
        for txn in txns:
            for city, district, _c, _d in pairs:
                depth = 2 if district else pages
                try:
                    out.extend(aqar.scrape(req.property_type, txn, city,
                                           district, depth, filt))
                except Exception as exc:                   # noqa: BLE001
                    logging.warning("aqar failed: %s", exc)
        return out

    def fetch_wasalt():
        out, seen = [], set()
        for txn in txns:
            for city, _d, city_id, district_id in pairs:
                key = (txn, city_id, district_id)
                if key in seen:
                    continue
                seen.add(key)
                try:
                    cid = city_id or (wasalt.resolve_city(city) if city else None)
                    out.extend(wasalt.search(req.property_type, txn, cid,
                                             [district_id] if district_id else None,
                                             2 if district_id else pages))
                except Exception as exc:                   # noqa: BLE001
                    logging.warning("wasalt failed: %s", exc)
        return out

    def fetch_bayut():
        out, seen = [], set()
        for txn in txns:
            for city, district, _c, _d in pairs:
                key = (txn, city, district)
                if key in seen:
                    continue
                seen.add(key)
                try:
                    out.extend(bayut.scrape(req.property_type, txn, city,
                                            district,
                                            2 if district else pages, filt))
                except Exception as exc:                   # noqa: BLE001
                    logging.warning("bayut failed: %s", exc)
        return out

    jobs = [fetch_aqar, fetch_wasalt] + ([fetch_bayut] if bayut else [])

    fetched = 0
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        for got in pool.map(lambda f: f(), jobs):
            fetched += db.save_listings(got)

    rows = db.load_listings(req.city, req.property_type, req.transaction)
    matches = engine.match(req, rows)
    db.save_matches(matches)

    # Only the handful about to be shown to a person. A phone number is what
    # they act on, and a listing page each is affordable here in a way that a
    # page per fetched row never would be.
    if cfg and matches:
        top = [m.listing for m in matches[:cfg.get("enrich", {}).get("limit", 5)]]
        if enrich(top, aqar.session, cfg, limit=len(top)):
            db.save_listings(top)

    return matches, fetched


def main() -> None:
    ap = argparse.ArgumentParser(description="بحث مباشر عن طلب واحد")
    ap.add_argument("message")
    ap.add_argument("--city", default="")
    ap.add_argument("--pages", type=int, default=3)
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        stream=sys.stdout, format="%(message)s")

    cfg = yaml.safe_load(open(ROOT / "config.yaml", encoding="utf-8"))
    session = PoliteSession(cfg)
    db = Database(str(ROOT / cfg["storage"]["db_path"]))
    engine = MatchingEngine(cfg)
    aqar = AqarScraper(session, cfg["sources"]["aqar"])
    wasalt = WasaltApiScraper(session, cfg["sources"]["wasalt"])
    bayut_cfg = cfg["sources"].get("bayut") or {}
    bayut = BayutApiScraper(session, bayut_cfg) if bayut_cfg.get("enabled") else None

    t0 = time.time()
    req = LLMParser(cfg).parse(args.message)
    if args.city and not req.city:
        req.city = args.city

    if req.direction is Direction.SUPPLY:
        print("⚠ هذه الرسالة عرض وليست طلباً.")
        return
    if req.property_type is PropertyType.UNKNOWN:
        print("⚠ تعذّر تحديد نوع العقار من الرسالة.")
        return

    filt = SearchFilter.from_requirement(req)
    txns = ([req.transaction] if req.transaction is not Transaction.UNKNOWN
            else [Transaction.SALE, Transaction.RENT])

    pairs, unresolved = plan_locations(wasalt, req, args.city)
    where = "، ".join(sorted({f"{c}/{d}" if d else c for c, d, _, _ in pairs}))
    print(f"البحث: {req.property_type.value} | "
          f"{'/'.join(t.value for t in txns)} | {where}"
          + (f" | مساحة {filt.area_min or '?'}-{filt.area_max or '?'}م²"
             if not filt.is_empty() else ""))
    if unresolved:
        print(f"⚠ أحياء غير معروفة: {'، '.join(unresolved)}")

    def fetch_aqar():
        out = []
        for txn in txns:
            for city, district, _, _ in pairs:
                # A district route plus the ?area= filter returns a handful of
                # rows, so deep pagination just buys empty pages. City-level
                # queries still get the full depth.
                depth = 2 if district else args.pages
                out.extend(aqar.scrape(req.property_type, txn, city, district,
                                       depth, filt))
        return out

    def fetch_wasalt():
        out = []
        for txn in txns:
            seen = set()
            for city, _, city_id, district_id in pairs:
                key = (city_id, district_id)
                if key in seen:
                    continue
                seen.add(key)
                if district_id:
                    out.extend(wasalt.search(req.property_type, txn,
                                             city_id, [district_id], 2))
                else:
                    cid = city_id or (wasalt.resolve_city(city) if city else None)
                    out.extend(wasalt.search(req.property_type, txn, cid,
                                             None, args.pages))
        return out

    def fetch_bayut():
        out, seen = [], set()
        for txn in txns:
            for city, district, _c, _d in pairs:
                key = (txn, city, district)
                if key in seen:
                    continue
                seen.add(key)
                try:
                    out.extend(bayut.scrape(req.property_type, txn, city,
                                            district,
                                            2 if district else args.pages, filt))
                except Exception as exc:                   # noqa: BLE001
                    logging.warning("bayut failed: %s", exc)
        return out

    jobs = [fetch_aqar, fetch_wasalt] + ([fetch_bayut] if bayut else [])

    fetched = 0
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        for got in pool.map(lambda f: f(), jobs):
            fetched += db.save_listings(got)

    pool_rows = db.load_listings(req.city, req.property_type, req.transaction)
    matches = engine.match(req, pool_rows)
    db.save_matches(matches)

    if matches:
        top = [m.listing for m in matches[:cfg.get("enrich", {}).get("limit", 5)]]
        if enrich(top, session, cfg, limit=len(top)):
            db.save_listings(top)

    print(render(req, matches))
    print(f"\n⏱  {time.time() - t0:.1f}s | جُلب {fetched} | "
          f"المخزون {len(pool_rows)} | {session.report()}")
    db.close()


if __name__ == "__main__":
    main()
