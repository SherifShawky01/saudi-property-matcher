#!/usr/bin/env python3
"""
نظام الأتمتة والمطابقة الذكية بين طلبات الواتساب والعروض العقارية
CLI entry point.

    python run.py parse   --file data/sample_requests.txt
    python run.py scrape  --city الرياض --type land --txn sale --pages 3
    python run.py match   --file data/sample_requests.txt
    python run.py auto    --file data/sample_requests.txt --pages 3
    python run.py stats
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import sys
from pathlib import Path

import yaml

from src.enrich import enrich
from src.matching import MatchingEngine, summarize
from src.models import PropertyType, Requirement, Transaction, Direction
from src.http_client import PoliteSession
from src.parsing.llm import LLMParser
from src.parsing.rules import parse_many, parse_message
from src.scrapers.aqar import AqarScraper
from src.scrapers.wasalt import WasaltScraper
from src.scrapers.bayut import BayutScraper
from src.storage import Database

ROOT = Path(__file__).parent

TYPE_ALIASES = {
    "land": PropertyType.LAND, "apartment": PropertyType.APARTMENT,
    "villa": PropertyType.VILLA, "building": PropertyType.BUILDING,
    "floor": PropertyType.FLOOR, "shop": PropertyType.SHOP,
    "office": PropertyType.OFFICE,
}


def setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)-22s %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def load_config(path: str = "config.yaml") -> dict:
    with open(ROOT / path, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def build_scrapers(cfg: dict, session: PoliteSession) -> list:
    out = []
    if cfg["sources"]["aqar"]["enabled"]:
        out.append(AqarScraper(session, cfg["sources"]["aqar"]))
    if cfg["sources"]["wasalt"]["enabled"]:
        out.append(WasaltScraper(session, cfg["sources"]["wasalt"]))
    if cfg["sources"].get("bayut", {}).get("enabled"):
        out.append(BayutScraper(session, cfg["sources"]["bayut"]))
    return out


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------

def cmd_parse(args, cfg: dict) -> None:
    """Parse WhatsApp messages into structured requirements."""
    text = Path(args.file).read_text(encoding="utf-8")
    parser = LLMParser(cfg)

    requirements: list[Requirement] = []
    for req in parse_many(text):
        if cfg["llm"]["enabled"] and req.confidence < cfg["llm"]["fallback_below_confidence"]:
            req = parser.parse(req.raw_text, req.sender, req.received_at)
        requirements.append(req)

    db = Database(str(ROOT / cfg["storage"]["db_path"]))
    for req in requirements:
        db.save_requirement(req)

    print(f"\nتم تحليل {len(requirements)} رسالة\n")
    for i, req in enumerate(requirements, 1):
        tag = "طلب" if req.direction is Direction.DEMAND else \
              "عرض" if req.direction is Direction.SUPPLY else "غير محدد"
        print(f"{i:2}. [{tag}] ثقة={req.confidence:.0%}  {req.raw_text[:70].strip()}...")
        bits = []
        if req.property_type is not PropertyType.UNKNOWN:
            bits.append(req.property_type.value)
        if req.transaction is not Transaction.UNKNOWN:
            bits.append(req.transaction.value)
        if req.city:
            bits.append(req.city)
        if req.districts:
            bits.append("/".join(req.districts))
        if req.area_min or req.area_max:
            bits.append(f"{req.area_min or '?'}-{req.area_max or '?'}م²")
        if req.price_min or req.price_max:
            bits.append(f"{req.price_min or 0:,.0f}-{req.price_max or 0:,.0f} ريال")
        print(f"     → {' | '.join(bits)}")
        if req.notes:
            print(f"     ملاحظات: {'، '.join(req.notes)}")
        print()

    if args.out:
        Path(args.out).write_text(
            json.dumps([r.to_dict() for r in requirements], ensure_ascii=False, indent=2),
            encoding="utf-8")
        print(f"حُفظ إلى {args.out}")
    db.close()


def cmd_scrape(args, cfg: dict) -> None:
    """Crawl the portals and store listings."""
    session = PoliteSession(cfg)
    db = Database(str(ROOT / cfg["storage"]["db_path"]))
    scrapers = build_scrapers(cfg, session)

    ptype = TYPE_ALIASES[args.type]
    txn = Transaction.SALE if args.txn == "sale" else Transaction.RENT

    total = 0
    for scraper in scrapers:
        listings = list(scraper.scrape(ptype, txn, args.city, args.district, args.pages))
        saved = db.save_listings(listings)
        total += saved
        print(f"[{scraper.name}] {saved} إعلان")

    print(f"\nالإجمالي: {total} إعلان محفوظ")
    print(f"HTTP: {session.report()}")

    if args.csv:
        _export_csv(db, args.csv, ptype, txn, args.city)
    db.close()


def cmd_match(args, cfg: dict) -> None:
    """Match stored requirements against stored listings."""
    text = Path(args.file).read_text(encoding="utf-8")
    parser = LLMParser(cfg)
    engine = MatchingEngine(cfg)
    db = Database(str(ROOT / cfg["storage"]["db_path"]))

    requirements = [
        parser.parse(r.raw_text, r.sender, r.received_at) if cfg["llm"]["enabled"] else r
        for r in parse_many(text)
    ]

    reports: list[str] = []
    for req in requirements:
        if req.direction is Direction.SUPPLY:
            continue                       # it is an offer, not a request
        db.save_requirement(req)
        pool = db.load_listings(req.city, req.property_type, req.transaction)
        matches = engine.match(req, pool)
        db.save_matches(matches)
        reports.append(summarize(req, matches))

    output = "\n\n".join(reports)
    print(output)

    if args.out:
        Path(args.out).write_text(output, encoding="utf-8")
        print(f"\nحُفظ التقرير إلى {args.out}")
    db.close()


def cmd_auto(args, cfg: dict) -> None:
    """Full pipeline: parse -> scrape what the requests need -> match."""
    text = Path(args.file).read_text(encoding="utf-8")
    parser = LLMParser(cfg)
    engine = MatchingEngine(cfg)
    session = PoliteSession(cfg)
    db = Database(str(ROOT / cfg["storage"]["db_path"]))
    scrapers = build_scrapers(cfg, session)

    requirements = [
        parser.parse(r.raw_text, r.sender, r.received_at) if cfg["llm"]["enabled"] else r
        for r in parse_many(text)
    ]
    demands = [r for r in requirements if r.direction is not Direction.SUPPLY]
    print(f"تم تحليل {len(requirements)} رسالة ({len(demands)} طلب)\n")

    # Only crawl the (type, transaction, city) combinations actually requested.
    queries = {
        (r.property_type, r.transaction, r.city)
        for r in demands
        if r.property_type is not PropertyType.UNKNOWN
        and r.transaction is not Transaction.UNKNOWN
        and r.city
    }
    print(f"مطلوب جلب {len(queries)} استعلام من المصادر...\n")

    for ptype, txn, city in sorted(queries, key=lambda q: (q[2], q[0].value)):
        for scraper in scrapers:
            listings = list(scraper.scrape(ptype, txn, city, max_pages=args.pages))
            saved = db.save_listings(listings)
            print(f"  [{scraper.name}] {ptype.value}/{txn.value}/{city}: {saved}")

    print(f"\nHTTP: {session.report()}\n")

    reports = []
    for req in demands:
        db.save_requirement(req)
        pool = db.load_listings(req.city, req.property_type, req.transaction)
        matches = engine.match(req, pool)
        db.save_matches(matches)
        reports.append(summarize(req, matches))

    output = "\n\n".join(reports)
    print(output)
    if args.out:
        Path(args.out).write_text(output, encoding="utf-8")
        print(f"\nحُفظ التقرير إلى {args.out}")
    db.close()


def cmd_phone(args, cfg: dict) -> None:
    """
    Record a number for one listing.

    For the handful of matches a real buyer justifies: open the ad on the
    portal, press اتصال, and paste what you see. This is the deliberate
    alternative to bulk-harvesting numbers from behind the login gate.
    """
    from src.phones import _clean
    db = Database(str(ROOT / cfg["storage"]["db_path"]))
    number = _clean(args.number) or args.number.strip()
    if db.set_phone(args.uid, number):
        print(f"✓ {args.uid} → {number}")
    else:
        print(f"✗ لا يوجد إعلان بالمعرف {args.uid}")
    db.close()


def cmd_stats(args, cfg: dict) -> None:
    db = Database(str(ROOT / cfg["storage"]["db_path"]))
    s = db.stats()
    print(json.dumps(s, ensure_ascii=False, indent=2))
    db.close()


def cmd_enrich(args, cfg: dict) -> None:
    """
    Backfill contact details on listings already stored.

    A search only enriches the handful it is about to report, so rows fetched
    before that existed - or never reported to anyone - still have gaps.
    """
    db = Database(str(ROOT / cfg["storage"]["db_path"]))
    session = PoliteSession(cfg)

    sql = "SELECT * FROM listings WHERE (phone IS NULL OR phone = '')"
    params: list = []
    if args.source:
        sql += " AND source = ?"
        params.append(args.source)
    sql += " ORDER BY scraped_at DESC LIMIT ?"
    params.append(args.limit)

    rows = [db._row_to_listing(r) for r in db.conn.execute(sql, params).fetchall()]
    if not rows:
        print("لا توجد إعلانات ناقصة")
        db.close()
        return

    print(f"جاري إكمال بيانات {len(rows)} إعلان...")
    filled = enrich(rows, session, cfg, limit=len(rows))
    db.save_listings(rows)

    print(f"اكتمل: {filled} رقم جوال جديد | {session.report()}")
    got = sum(1 for l in rows if l.best_phone)
    print(f"إجمالي الإعلانات التي أصبح لها رقم: {got}/{len(rows)}")
    db.close()


def cmd_chats(args, cfg: dict) -> None:
    """Who has talked to the bot, and what was said."""
    db = Database(str(ROOT / cfg["storage"]["db_path"]))

    if not args.contact:
        rows = db.contacts(args.limit)
        if not rows:
            print("لا توجد محادثات بعد")
        for r in rows:
            name = r["display_name"] or r["handle"] or "-"
            handle = f"@{r['handle']}" if r["handle"] else ""
            print(f"{r['contact_id']:<24} {name} {handle}".rstrip())
            print(f"    {r['message_count']} رسالة | آخر نشاط {r['last_seen']}")
        db.close()
        return

    turns = db.transcript(args.contact, args.limit)
    if not turns:
        print(f"لا توجد رسائل لـ {args.contact}")
    for t in turns:
        who = "👤" if t["role"] == "user" else "🤖"
        tag = f" [{t['kind']}]" if t["kind"] not in ("chat", None) else ""
        body = t["text"] or ""
        if args.full:
            print(f"{t['created_at']} {who}{tag}\n{body}\n")
        else:
            print(f"{t['created_at']} {who}{tag} "
                  f"{' '.join(body.split())[:140]}")

    if args.csv:
        with open(args.csv, "w", encoding="utf-8-sig", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(turns[0].keys()))
            w.writeheader()
            w.writerows(turns)
        print(f"\nصُدّر {len(turns)} رسالة إلى {args.csv}")
    db.close()


def _export_csv(db: Database, path: str, ptype, txn, city) -> None:
    rows = [l.to_dict() for l in db.load_listings(city, ptype, txn)]
    if not rows:
        print("لا توجد بيانات للتصدير")
        return
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    print(f"صُدّر {len(rows)} صف إلى {path}")


# ---------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(description="نظام المطابقة العقارية الذكي")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("-c", "--config", default="config.yaml")
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("parse", help="تحليل رسائل الواتساب")
    p.add_argument("--file", required=True)
    p.add_argument("--out")

    s = sub.add_parser("scrape", help="جلب الإعلانات من المنصات")
    s.add_argument("--city", default="")
    s.add_argument("--district", default="")
    s.add_argument("--type", default="land", choices=list(TYPE_ALIASES))
    s.add_argument("--txn", default="sale", choices=["sale", "rent"])
    s.add_argument("--pages", type=int, default=3)
    s.add_argument("--csv")

    m = sub.add_parser("match", help="مطابقة الطلبات مع المخزون")
    m.add_argument("--file", required=True)
    m.add_argument("--out")

    a = sub.add_parser("auto", help="تحليل + جلب + مطابقة")
    a.add_argument("--file", required=True)
    a.add_argument("--pages", type=int, default=3)
    a.add_argument("--out")

    ph = sub.add_parser("phone", help="إدخال رقم جوال يدوياً لإعلان")
    ph.add_argument("--uid", required=True, help='مثال: aqar:6756774')
    ph.add_argument("--number", required=True)

    sub.add_parser("stats", help="إحصائيات قاعدة البيانات")

    en = sub.add_parser("enrich", help="إكمال أرقام الجوال للإعلانات المخزنة")
    en.add_argument("--limit", type=int, default=50)
    en.add_argument("--source", choices=["aqar", "wasalt", "bayut"], default="")

    ch = sub.add_parser("chats", help="المحادثات المحفوظة مع العملاء")
    ch.add_argument("contact", nargs="?", default="",
                    help='مثال: telegram:12345 - بدونه تُعرض قائمة الجهات')
    ch.add_argument("--limit", type=int, default=50)
    ch.add_argument("--full", action="store_true", help="نص الرسائل كاملاً")
    ch.add_argument("--csv", help="تصدير المحادثة إلى CSV")

    args = ap.parse_args()
    setup_logging(args.verbose)
    cfg = load_config(args.config)

    {"parse": cmd_parse, "scrape": cmd_scrape, "match": cmd_match,
     "auto": cmd_auto, "phone": cmd_phone, "stats": cmd_stats,
     "chats": cmd_chats, "enrich": cmd_enrich}[args.command](args, cfg)


if __name__ == "__main__":
    main()
