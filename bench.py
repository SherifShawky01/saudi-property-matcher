#!/usr/bin/env python3
"""
Per-request timing benchmark.

Runs the targeted search path once per message and reports wall clock, HTTP
requests and matches for each, so the cost of a single طلب is visible rather
than hidden inside a batch total.

    python bench.py --pages 3            # cold cache
    python bench.py --pages 3 --warm     # reuse the disk cache
"""

from __future__ import annotations

import argparse
import logging
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
import time
from pathlib import Path

import yaml

from src.http_client import PoliteSession
from src.matching import MatchingEngine
from src.models import Direction, PropertyType, SearchFilter, Transaction
from src.parsing.rules import parse_many
from src.scrapers.aqar import AqarScraper
from src.scrapers.wasalt_api import WasaltApiScraper
from src.storage import Database

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))
from search import plan_locations  # noqa: E402


def run_one(req, cfg, db, engine, pages):
    """
    Execute one targeted search; return per-portal timing.

    Each scraper gets its OWN PoliteSession so the request counters are
    attributable. They hit different hosts and the rate limiter is keyed per
    host, so splitting the session changes nothing about the load either
    portal sees.
    """
    s_aqar, s_wasalt = PoliteSession(cfg), PoliteSession(cfg)
    aqar = AqarScraper(s_aqar, cfg["sources"]["aqar"])
    wasalt = WasaltApiScraper(s_wasalt, cfg["sources"]["wasalt"])
    timing = {"aqar": 0.0, "wasalt": 0.0, "geo": 0.0}

    t0 = time.time()
    fetched = 0
    pairs = []

    geo_reqs = 0
    if req.property_type is not PropertyType.UNKNOWN:
        filt = SearchFilter.from_requirement(req)
        txns = ([req.transaction] if req.transaction is not Transaction.UNKNOWN
                else [Transaction.SALE, Transaction.RENT])
        # Geocoding is a Wasalt call but serves BOTH portals, so it is timed
        # separately rather than charged to either one.
        g0 = time.time()
        pairs, _ = plan_locations(wasalt, req)
        timing["geo"] = time.time() - g0
        geo_reqs = s_wasalt.stats["requests"]

        def fetch_aqar():
            _t = time.time()
            out = []
            for txn in txns:
                for city, district, _c, _d in pairs:
                    try:
                        depth = 2 if district else pages
                        out.extend(aqar.scrape(req.property_type, txn, city,
                                               district, depth, filt))
                    except Exception as exc:                  # noqa: BLE001
                        logging.debug("aqar failed: %s", exc)
            timing["aqar"] = time.time() - _t
            return out

        def fetch_wasalt():
            _t = time.time()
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
                    except Exception as exc:                  # noqa: BLE001
                        logging.debug("wasalt failed: %s", exc)
            timing["wasalt"] = time.time() - _t
            return out

        with ThreadPoolExecutor(max_workers=2) as pool_ex:
            for got in pool_ex.map(lambda f: f(), (fetch_aqar, fetch_wasalt)):
                fetched += db.save_listings(got)

    pool = db.load_listings(req.city, req.property_type, req.transaction)
    matches = engine.match(req, pool)
    elapsed = time.time() - t0

    return {
        "seconds": elapsed,
        "t_aqar": timing["aqar"], "t_wasalt": timing["wasalt"], "t_geo": timing["geo"],
        "r_aqar": s_aqar.stats["requests"],
        "r_wasalt": max(s_wasalt.stats["requests"] - geo_reqs, 0) if pairs else 0,
        "r_geo": geo_reqs if pairs else 0,
        "requests": s_aqar.stats["requests"] + s_wasalt.stats["requests"],
        "cache_hits": s_aqar.stats["cache_hits"] + s_wasalt.stats["cache_hits"],
        "fetched": fetched,
        "pool": len(pool),
        "matches": len(matches),
        "top": matches[0].score if matches else 0.0,
        "queries": len(pairs) * (1 if req.transaction is not Transaction.UNKNOWN else 2),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", default="data/sample_requests.txt")
    ap.add_argument("--pages", type=int, default=3)
    ap.add_argument("--warm", action="store_true", help="keep the disk cache")
    args = ap.parse_args()

    logging.basicConfig(level=logging.ERROR, stream=sys.stdout, format="%(message)s")

    cfg = yaml.safe_load(open(ROOT / "config.yaml", encoding="utf-8"))
    if not args.warm:
        shutil.rmtree(ROOT / cfg["http"].get("cache_dir", ".cache"), ignore_errors=True)
        (ROOT / cfg["storage"]["db_path"]).unlink(missing_ok=True)

    db = Database(str(ROOT / cfg["storage"]["db_path"]))
    engine = MatchingEngine(cfg)
    requests = parse_many(Path(args.file).read_text(encoding="utf-8"))

    print(f"{'#':<3} {'الطلب':<30} | {'عقار ث':>7} {'ع.طلب':>6} | "
          f"{'وصلت ث':>7} {'و.طلب':>6} | {'geo ث':>6} {'g.طلب':>6} | "
          f"{'الكلي':>6} {'مطابق':>6} {'أعلى':>5}")
    print("-" * 108)

    total_t = total_r = 0.0
    rows = []
    for i, req in enumerate(requests, 1):
        label = " ".join(req.raw_text.split())[:32]
        if req.direction is Direction.SUPPLY:
            print(f"{i:<3} {label:<30} | {'—':>7} {'—':>6} | {'—':>7} {'—':>6} | "
                  f"{'—':>6} {'—':>6} | {'—':>6} {'عرض':>6} {'—':>5}")
            continue
        st = run_one(req, cfg, db, engine, args.pages)
        rows.append((i, label, st))
        total_t += st["seconds"]
        total_r += st["requests"]
        print(f"{i:<3} {label:<30} | {st['t_aqar']:>7.1f} {st['r_aqar']:>6} | "
              f"{st['t_wasalt']:>7.1f} {st['r_wasalt']:>6} | "
              f"{st['t_geo']:>6.1f} {st['r_geo']:>6} | "
              f"{st['seconds']:>6.1f} {st['matches']:>6} {st['top']:>4.0%}")

    print("-" * 108)
    n = len(rows)
    if n:
        ta = sum(r[2]["t_aqar"] for r in rows); ra = sum(r[2]["r_aqar"] for r in rows)
        tw = sum(r[2]["t_wasalt"] for r in rows); rw = sum(r[2]["r_wasalt"] for r in rows)
        tg = sum(r[2]["t_geo"] for r in rows);   rg = sum(r[2]["r_geo"] for r in rows)
        print(f"    {'الإجمالي':<30} | {ta:>7.1f} {ra:>6} | {tw:>7.1f} {rw:>6} | "
              f"{tg:>6.1f} {rg:>6} | {total_t:>6.1f}")
        print(f"    {'المتوسط لكل طلب':<30} | {ta/n:>7.1f} {ra/n:>6.1f} | "
              f"{tw/n:>7.1f} {rw/n:>6.1f} | {tg/n:>6.1f} {rg/n:>6.1f} | {total_t/n:>6.1f}")
    db.close()


if __name__ == "__main__":
    main()
