#!/usr/bin/env python3
"""
Full-detail matching report.

Crawls every (type, transaction, city) combination the parsed requests imply -
including a candidate-city sweep for requests that never name a city - then
prints the top matches with every field the portals actually gave us.

    python report_full.py --pages 4 --out exports/full_report.txt
"""

from __future__ import annotations

import argparse
import logging
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml

from src.http_client import PoliteSession
from src.matching import MatchingEngine
from src.models import Direction, PropertyType, SearchFilter, Transaction
from src.parsing.rules import parse_many
from src.scrapers.aqar import AqarScraper
from src.scrapers.wasalt import WasaltScraper
from src.storage import Database

ROOT = Path(__file__).parent

# When a request names no city, sweep the majors rather than guessing one.
CANDIDATE_CITIES = ["الرياض", "جدة", "مكة المكرمة", "الدمام", "الخبر"]


def money(v) -> str:
    return f"{v:,.0f} ريال" if v else "غير مذكور"


def build_plan(requests, pages: int) -> set:
    """
    Work out which crawls the requests actually require.

    Districts matter here. A city-level crawl of Riyadh land is 4 pages out of
    ~7,100 listings, so a request for one specific حي almost never surfaces -
    the inventory exists, it is just 300 pages deep. Aqar publishes per-district
    routes, so a named district gets its own targeted crawl instead of hoping
    it appears in the first few city pages.
    """
    plan: set[tuple] = set()
    for req in requests:
        if req.direction is Direction.SUPPLY:
            continue
        if req.property_type is PropertyType.UNKNOWN:
            continue

        # An unstated transaction means both are plausible; a stated one is respected.
        txns = ([req.transaction] if req.transaction is not Transaction.UNKNOWN
                else [Transaction.SALE, Transaction.RENT])
        cities = [req.city] if req.city else CANDIDATE_CITIES
        # "" = the plain city crawl, kept so unnamed-district requests still work
        districts = [""] + (req.districts or [])
        # Narrow at the source. Widened by the matcher's tolerance so the
        # portal never discards a row the scorer would have accepted.
        filt = SearchFilter.from_requirement(req)

        for txn in txns:
            for city in cities:
                for district in districts:
                    plan.add((req.property_type, txn, city, district, filt.key()))
    return plan


def render(req, matches) -> str:
    out: list[str] = ["=" * 78, "الطلب:", "  " + req.raw_text.strip().replace("\n", "\n  "), ""]

    spec = []
    if req.property_type is not PropertyType.UNKNOWN:
        spec.append(f"النوع={req.property_type.value}")
    if req.transaction is not Transaction.UNKNOWN:
        spec.append(f"العملية={req.transaction.value}")
    if req.city:
        spec.append(f"المدينة={req.city}")
    if req.districts:
        spec.append("الأحياء=" + "/".join(req.districts))
    if req.area_min or req.area_max:
        spec.append(f"المساحة={req.area_min or '?'}-{req.area_max or '?'}م²")
    if req.price_min or req.price_max:
        spec.append(f"الميزانية={money(req.price_min)}-{money(req.price_max)}")
    out.append("التحليل: " + " | ".join(spec))
    if req.notes:
        out.append("ملاحظات: " + "، ".join(req.notes))
    out.append(f"ثقة التحليل: {req.confidence:.0%}")
    out.append("")

    if not matches:
        out.append("  ✗ لا توجد عروض مطابقة في المخزون الحالي")
        out.append("")
        return "\n".join(out)

    out.append(f"  ✓ أفضل {len(matches)} عرض:")
    for i, m in enumerate(matches, 1):
        l = m.listing
        out.append("")
        out.append(f"  ── {i}. نسبة المطابقة {m.score:.0%}  [{l.source}] ──")
        out.append(f"     العنوان     : {l.title or '-'}")
        out.append(f"     المدينة/الحي: {l.city or '-'} / {l.district or '-'}"
                   + (f" ({l.territory})" if l.territory else ""))
        if l.street:
            out.append(f"     الموقع      : {l.street}")
        out.append(f"     المساحة     : {l.area_sqm:,.0f} م²" if l.area_sqm
                   else "     المساحة     : غير مذكورة")
        out.append(f"     السعر       : {money(l.price)}"
                   + (f"   ({l.price_per_sqm:,.0f} ريال/م²)" if l.price_per_sqm else ""))
        if l.street_width:
            out.append(f"     عرض الشارع  : {l.street_width:,.0f} م"
                       + (f"  |  الواجهة: {l.facing}" if l.facing else ""))
        elif l.facing:
            out.append(f"     الواجهة     : {l.facing}")
        if l.bedrooms:
            out.append(f"     غرف النوم   : {l.bedrooms}")
        if l.latitude and l.longitude:
            out.append(f"     الإحداثيات  : {l.latitude:.5f}, {l.longitude:.5f}")
        if l.advertiser_name or l.rega_license:
            who = l.advertiser_name or "-"
            if l.advertiser_role:
                who += f" ({l.advertiser_role})"
            if l.advertiser_company:
                who += f" - {l.advertiser_company}"
            out.append(f"     المعلن      : {who}")
            if l.rega_license:
                out.append(f"     رخصة فال    : {l.rega_license}")
        if l.best_phone:
            # A scraped number reaches us three ways - the ad body, the ad's
            # own contact field, and the search index - and the renderer cannot
            # tell them apart. "من الإعلان" is true of all three; claiming
            # "من نص الإعلان" for a number that came from a contact field is a
            # small lie about provenance, and provenance is the whole point of
            # marking it at all.
            src = "مُدخل يدوياً" if l.phone_manual else "من الإعلان"
            out.append(f"     الجوال      : {l.best_phone}  ({src})")
            if l.whatsapp_url:
                out.append(f"     واتساب      : {l.whatsapp_url}")
        if m.reasons:
            out.append(f"     سبب المطابقة: {' • '.join(m.reasons)}")
        bd = " ".join(f"{k}={v:.2f}" for k, v in m.breakdown.items())
        out.append(f"     التفصيل     : {bd}")
        if l.description:
            desc = " ".join(l.description.split())[:200]
            out.append(f"     الوصف       : {desc}")
        out.append(f"     رابط الإعلان: {l.url or '-'}")
        out.append(f"     رابط الخريطة: {l.maps_url or 'لا توجد إحداثيات'}")
    out.append("")
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", default="data/sample_requests.txt")
    ap.add_argument("--pages", type=int, default=4)
    ap.add_argument("--out")
    ap.add_argument("--skip-scrape", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%H:%M:%S")

    cfg = yaml.safe_load(open(ROOT / "config.yaml", encoding="utf-8"))
    session = PoliteSession(cfg)
    db = Database(str(ROOT / cfg["storage"]["db_path"]))
    engine = MatchingEngine(cfg)
    scrapers = [AqarScraper(session, cfg["sources"]["aqar"]),
                WasaltScraper(session, cfg["sources"]["wasalt"])]

    requests = parse_many(Path(args.file).read_text(encoding="utf-8"))
    demands = [r for r in requests if r.direction is not Direction.SUPPLY]

    if not args.skip_scrape:
        plan = build_plan(requests, args.pages)
        logging.info("crawl plan: %d combinations", len(plan))
        ordered = sorted(plan, key=lambda q: (q[2], q[0].value, q[1].value, q[3]))

        def crawl(sc):
            """One worker per scraper. Safe because the rate limiter is keyed
            PER HOST: running aqar and wasalt at once halves wall-clock time
            while each portal still sees the same steady 1 req/sec it saw
            before. Concurrency here buys speed without buying extra load."""
            out = []
            for ptype, txn, city, district, fkey in ordered:
                # Only Aqar has per-district routes; skip the duplicate city
                # crawl Wasalt would otherwise repeat for every district.
                if district and sc.name != "aqar":
                    continue
                try:
                    filt = SearchFilter(*fkey)
                    out.extend(sc.scrape(ptype, txn, city, district,
                                         max_pages=args.pages, filters=filt))
                except Exception as exc:                       # noqa: BLE001
                    logging.error("%s %s/%s/%s/%s failed: %s",
                                  sc.name, ptype.value, txn.value, city, district, exc)
            return out

        # SQLite writes stay on this thread; the workers only fetch and parse.
        with ThreadPoolExecutor(max_workers=len(scrapers)) as pool:
            for got in pool.map(crawl, scrapers):
                db.save_listings(got)
        logging.info("HTTP %s", session.report())
        logging.info("DB %s", db.stats())

    blocks = []
    for req in demands:
        db.save_requirement(req)
        pool = db.load_listings(req.city, req.property_type, req.transaction)
        matches = engine.match(req, pool)
        db.save_matches(matches)
        blocks.append(render(req, matches))

    report = "\n".join(blocks)
    print(report)
    if args.out:
        Path(args.out).write_text(report, encoding="utf-8")
        print(f"\nحُفظ إلى {args.out}")
    db.close()


if __name__ == "__main__":
    main()
