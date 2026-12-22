#!/usr/bin/env python3
"""Run one Bayut browser search and write normalized results to JSON."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import yaml

from src.http_client import PoliteSession
from src.models import PropertyType, Transaction
from src.scrapers.bayut import BayutScraper

TYPE_ALIASES = {
    "land": PropertyType.LAND,
    "apartment": PropertyType.APARTMENT,
    "villa": PropertyType.VILLA,
    "building": PropertyType.BUILDING,
    "floor": PropertyType.FLOOR,
    "shop": PropertyType.SHOP,
    "office": PropertyType.OFFICE,
    "rest": PropertyType.REST_HOUSE,
    "farm": PropertyType.FARM,
}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--city", default="الرياض")
    ap.add_argument("--district", default="")
    ap.add_argument("--type", choices=TYPE_ALIASES, default="apartment")
    ap.add_argument("--txn", choices=("sale", "rent"), default="sale")
    ap.add_argument("--pages", type=int, default=1)
    ap.add_argument("--out", default="exports/bayut_results.json")
    ap.add_argument("--headless", action="store_true")
    args = ap.parse_args()

    cfg = yaml.safe_load(Path("config.yaml").read_text(encoding="utf-8"))
    source_cfg = dict(cfg["sources"]["bayut"])
    source_cfg["headless"] = args.headless
    scraper = BayutScraper(PoliteSession(cfg), source_cfg)
    rows = list(scraper.scrape(
        TYPE_ALIASES[args.type],
        Transaction.SALE if args.txn == "sale" else Transaction.RENT,
        args.city,
        args.district,
        args.pages,
    ))
    output = Path(args.out)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps([x.to_dict() for x in rows], ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Saved {len(rows)} listings to {output}")


if __name__ == "__main__":
    main()
