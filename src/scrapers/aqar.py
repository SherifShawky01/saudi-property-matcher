"""
Scraper for sa.aqar.fm (تطبيق عقار).

Data source: JSON-LD. Every category page embeds a
`SearchResultsPage` block whose `mainEntity.itemListElement[]` carries
schema.org `RealEstateListing` objects with floorSize, address, geo,
price and description already parsed. That is a published machine-readable
contract, so it does not break when they restyle the cards.

robots.txt compliance (verified 2026-08-04):
  Disallow: /graphql, /auth-graphql, /search/, /regions/, /map/, /district/
  -> we use ONLY the SEO category routes, which are allowed.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Optional
from urllib.parse import quote

from .. import phones
from ..models import Listing, PropertyType, SearchFilter, Transaction
from . import aqar_flight
from .base import BaseScraper

log = logging.getLogger(__name__)

# Aqar's URL vocabulary: (property type, transaction) -> path segment
_SLUGS: dict[tuple[PropertyType, Transaction], str] = {
    (PropertyType.LAND,       Transaction.SALE): "أراضي-للبيع",
    (PropertyType.LAND,       Transaction.RENT): "أراضي-للإيجار",
    (PropertyType.APARTMENT,  Transaction.SALE): "شقق-للبيع",
    (PropertyType.APARTMENT,  Transaction.RENT): "شقق-للإيجار",
    (PropertyType.VILLA,      Transaction.SALE): "فلل-للبيع",
    (PropertyType.VILLA,      Transaction.RENT): "فلل-للإيجار",
    (PropertyType.BUILDING,   Transaction.SALE): "عمائر-للبيع",
    (PropertyType.BUILDING,   Transaction.RENT): "عمائر-للإيجار",
    (PropertyType.FLOOR,      Transaction.SALE): "دور-للبيع",
    (PropertyType.FLOOR,      Transaction.RENT): "دور-للإيجار",
    (PropertyType.SHOP,       Transaction.RENT): "محلات-للإيجار",
    (PropertyType.SHOP,       Transaction.SALE): "محلات-للبيع",
    (PropertyType.OFFICE,     Transaction.RENT): "مكتب-تجاري-للإيجار",
    (PropertyType.REST_HOUSE, Transaction.SALE): "استراحة-للبيع",
}

_TYPE_FROM_NAME = [
    ("أرض",     PropertyType.LAND),
    ("شقة",     PropertyType.APARTMENT),
    ("فيلا",    PropertyType.VILLA),
    ("عمارة",   PropertyType.BUILDING),
    ("دور",     PropertyType.FLOOR),
    ("محل",     PropertyType.SHOP),
    ("مكتب",    PropertyType.OFFICE),
    ("استراحة", PropertyType.REST_HOUSE),
    ("مزرعة",   PropertyType.FARM),
]


class AqarScraper(BaseScraper):
    name = "aqar"

    @staticmethod
    def _filter_query(filters: Optional[SearchFilter]) -> str:
        """
        Aqar's own filter syntax, read off its UI: ?area=gte,380,lte,420

        Verified server-side: on the الرحمانية land page this cuts the result
        set from 10 to 1 and the JSON-LD reflects it, so the narrowing happens
        before the page is rendered rather than in the browser.
        """
        if not filters or filters.is_empty():
            return ""
        parts = []
        for name, lo, hi in (("area", filters.area_min, filters.area_max),
                             ("price", filters.price_min, filters.price_max)):
            bounds = []
            if lo:
                bounds += ["gte", str(int(lo))]
            if hi:
                bounds += ["lte", str(int(hi))]
            if bounds:
                parts.append(f"{name}=" + ",".join(bounds))
        return ("?" + "&".join(parts)) if parts else ""

    def build_urls(self, property_type, transaction, city, district="",
                   filters=None) -> list[str]:
        slug = _SLUGS.get((property_type, transaction))
        if not slug:
            log.warning("[aqar] no URL mapping for %s/%s",
                        property_type.value, transaction.value)
            return []

        parts = [self.base_url, quote(slug)]
        if city:
            parts.append(quote(city))
        url = "/".join(parts)

        # When a district is named, query ONLY its route. Fetching the city
        # page as well doubled every district query for rows the district page
        # already contains.
        if district and city:
            d = district if district.startswith("حي") else f"حي-{district}"
            urls = [f"{url}/{quote(d.replace(' ', '-'))}"]
        else:
            urls = [url]

        q = self._filter_query(filters)
        return [u + q for u in urls]

    def next_page_url(self, url: str, page: int) -> str:
        # The page number is a path segment, so it has to go BEFORE the query.
        path, sep, query = url.partition("?")
        return f"{path.rstrip('/')}/{page}{sep}{query}"

    def parse_page(self, html: str, url: str) -> list[Listing]:
        blob = self._find_search_results(html)
        if not blob:
            return []

        items = (blob.get("mainEntity") or {}).get("itemListElement") or []

        # Optional enrichment: advertiser + structural fields the JSON-LD omits.
        flight = aqar_flight.extract_listings(html)

        out: list[Listing] = []
        for node in items:
            listing = self._to_listing(node, url)
            if not listing:
                continue
            raw = flight.get(listing.external_id)
            if raw:
                for k, v in aqar_flight.advertiser_of(raw).items():
                    setattr(listing, k, v)
                for k, v in aqar_flight.extras_of(raw).items():
                    if v not in (None, ""):
                        setattr(listing, k, v)
            out.append(listing)
        return out

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    # Pull the JSON-LD straight out of the markup. BeautifulSoup was building a
    # ~393k-element DOM of a 784 KB page to reach a single <script> tag, and
    # profiling put that at ~80% of total runtime. A regex over the two script
    # shapes we actually need is ~20x cheaper and just as reliable, because the
    # payload is JSON we parse and validate anyway.
    _LD_RE = re.compile(
        r"""<script[^>]+type=["']application/ld\+json["'][^>]*>(.*?)</script>""",
        re.DOTALL | re.IGNORECASE)

    @classmethod
    def _find_search_results(cls, html: str) -> Optional[dict]:
        for raw in cls._LD_RE.findall(html):
            try:
                data = json.loads(raw.strip())
            except (json.JSONDecodeError, TypeError):
                continue
            for candidate in (data if isinstance(data, list) else [data]):
                if not isinstance(candidate, dict):
                    continue
                types = candidate.get("@type")
                types = types if isinstance(types, list) else [types]
                if "SearchResultsPage" in types and candidate.get("mainEntity"):
                    return candidate
        return None

    def _to_listing(self, node: dict, page_url: str) -> Optional[Listing]:
        item = node.get("item") or {}
        entity = item.get("mainEntity") or {}
        if not entity:
            return None

        url = item.get("url") or entity.get("url") or ""
        ext_id = self._extract_id(item.get("@id") or url)
        if not ext_id:
            return None

        name = item.get("name") or entity.get("name") or ""
        address = entity.get("address") or {}
        geo = entity.get("geo") or {}
        floor = entity.get("floorSize") or {}

        ptype, transaction = self._classify(name, page_url)

        return Listing(
            source=self.name,
            external_id=ext_id,
            url=url,
            title=name,
            description=(entity.get("description") or "").strip(),
            property_type=ptype,
            transaction=transaction,
            price=self._num(entity.get("price")),
            currency=entity.get("priceCurrency") or "SAR",
            area_sqm=self._num(floor.get("value")),
            city=self._city_from(address, name),
            district=(address.get("addressLocality") or "").strip(),
            territory="",
            street=(address.get("streetAddress") or "").strip(),
            latitude=self._num(geo.get("latitude")),
            longitude=self._num(geo.get("longitude")),
            is_commercial="تجاري" in name or "تجاري" in (entity.get("description") or ""),
            # Advertisers routinely type their own number into the ad body.
            phone=phones.first(entity.get("description") or ""),
        )

    @staticmethod
    def _extract_id(raw: str) -> str:
        m = re.search(r"(\d{5,})", raw or "")
        return m.group(1) if m else ""

    @staticmethod
    def _num(value: Any) -> Optional[float]:
        if value in (None, ""):
            return None
        try:
            return float(str(value).replace(",", ""))
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _classify(name: str, page_url: str) -> tuple[PropertyType, Transaction]:
        ptype = PropertyType.UNKNOWN
        for token, pt in _TYPE_FROM_NAME:
            if token in name:
                ptype = pt
                break

        haystack = f"{name} {page_url}"
        if "للإيجار" in haystack or "للايجار" in haystack:
            txn = Transaction.RENT
        elif "للبيع" in haystack:
            txn = Transaction.SALE
        else:
            txn = Transaction.UNKNOWN
        return ptype, txn

    @staticmethod
    def _city_from(address: dict, name: str) -> str:
        # addressRegion holds the region ("الرياض"); the city is inside the
        # street address as "مدينة X".
        m = re.search(r"مدينة\s+([^,،]+)", name or "")
        if m:
            return m.group(1).strip()
        return (address.get("addressRegion") or "").strip()
