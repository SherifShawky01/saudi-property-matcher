"""
Scraper for wasalt.sa (منصة وصلت).

Data source: the Next.js SSR payload. Every page ships a
`<script id="__NEXT_DATA__">` blob containing
`props.pageProps.searchResult.properties[]` - the exact objects the React
app renders from, with price, area, district, coordinates and street data
already typed. Richer and far more stable than the DOM.

robots.txt compliance (verified 2026-08-04):
  Allow: /            (explicitly permissive, AI crawlers named directly)
  Disallow: /search   -> we use the SEO category routes instead, not /search
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Optional
from urllib.parse import quote

from .. import phones
from ..models import Listing, PropertyType, SearchFilter, Transaction
from .base import BaseScraper

log = logging.getLogger(__name__)

# /sale/search propertyTypeData values (from their own filter UI)
_SEARCH_SUBTYPE: dict[PropertyType, str] = {
    PropertyType.LAND:       "residential-land",
    PropertyType.APARTMENT:  "apartment",
    PropertyType.VILLA:      "villa-townhouse",
    PropertyType.BUILDING:   "residential-building",
    PropertyType.FLOOR:      "floor",
    PropertyType.SHOP:       "shop",
    PropertyType.OFFICE:     "office",
    PropertyType.REST_HOUSE: "rest-house",
    PropertyType.FARM:       "farm",
}

_COMMERCIAL_TYPES = {PropertyType.SHOP, PropertyType.OFFICE}

_SUBTYPE_MAP = {
    "أرض":    PropertyType.LAND,
    "شقة":    PropertyType.APARTMENT,
    "فيلا":   PropertyType.VILLA,
    "عمارة":  PropertyType.BUILDING,
    "دور":    PropertyType.FLOOR,
    "محل":    PropertyType.SHOP,
    "مكتب":   PropertyType.OFFICE,
    "استراحة": PropertyType.REST_HOUSE,
    "مزرعة":  PropertyType.FARM,
    "قصر":    PropertyType.VILLA,
    "دوبلكس": PropertyType.VILLA,
    "شاليه":  PropertyType.REST_HOUSE,
}


class WasaltScraper(BaseScraper):
    name = "wasalt"

    def build_urls(self, property_type, transaction, city, district="",
                   filters=None) -> list[str]:
        """
        Use /sale/search rather than the pretty SEO route.

        The SEO routes (/اراضي-للبيع-في-الرياض) render page 1 server-side and
        then paginate purely in React - ?page=2 on them returns page 1 again,
        which silently caps every crawl at 32 rows. /{deal}/search carries the
        page number through SSR, so __NEXT_DATA__ actually advances.

        robots.txt note: the Disallow is `/search`, which matches paths
        BEGINNING with /search. `/sale/search` has a different prefix and is
        not covered - verified against our RFC 9309 matcher, not the stdlib one.

        `filters` is accepted but NOT pushed down: this SSR route ignores every
        filter param it was probed with (minArea/maxArea/areaMin/sizeRange/
        priceRange/minPrice...), because Wasalt applies filters client-side via
        its own API. pageSize is likewise capped - asking for 100 returns 16.
        Wasalt therefore still relies on local filtering in the matcher.
        """
        deal = "rent" if transaction is Transaction.RENT else "sale"
        subtype = _SEARCH_SUBTYPE.get(property_type)
        if not subtype:
            log.warning("[wasalt] no URL mapping for %s", property_type.value)
            return []

        params = [
            f"propertyFor={deal}",
            "countryId=1",
            f"propertyTypeData={subtype}",
            f"type={'commercial' if property_type in _COMMERCIAL_TYPES else 'residential'}",
        ]
        if city:
            params.append(f"cityName={quote(city)}")
        return [f"{self.base_url}/{deal}/search?" + "&".join(params)]

    def next_page_url(self, url: str, page: int) -> str:
        joiner = "&" if "?" in url else "?"
        return f"{url}{joiner}page={page}"

    def parse_page(self, html: str, url: str) -> list[Listing]:
        payload = self._next_data(html)
        if not payload:
            return []
        props = (
            payload.get("props", {})
            .get("pageProps", {})
            .get("searchResult", {})
            .get("properties", [])
        )
        out: list[Listing] = []
        for raw in props:
            listing = self._to_listing(raw)
            if listing:
                out.append(listing)
        return out

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    # Same reasoning as aqar.py: no DOM needed to reach one script tag.
    _ND_RE = re.compile(
        r"""<script[^>]+id=["']__NEXT_DATA__["'][^>]*>(.*?)</script>""",
        re.DOTALL)

    @classmethod
    def _next_data(cls, html: str) -> Optional[dict]:
        m = cls._ND_RE.search(html)
        if not m:
            return None
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError as exc:
            log.error("[wasalt] __NEXT_DATA__ parse error: %s", exc)
            return None

    def _to_listing(self, raw: Any) -> Optional[Listing]:
        # searchResult.properties[] is NOT homogeneous: Wasalt splices project
        # cards and promo blocks in as nested lists between the listing dicts.
        # One unguarded .get() on those aborts the whole page.
        if not isinstance(raw, dict):
            return None

        info = raw.get("propertyInfo") or {}
        if not isinstance(info, dict):
            return None

        ext_id = str(raw.get("id") or "")
        if not ext_id:
            return None

        slug = info.get("slug") or raw.get("slug") or ""
        for_ = (info.get("propertyFor") or "").lower()
        txn = (Transaction.RENT if for_ == "rent"
               else Transaction.SALE if for_ == "sale"
               else Transaction.UNKNOWN)

        loc = raw.get("location")
        loc = loc if isinstance(loc, dict) else {}

        owner = raw.get("propertyOwner")
        owner = owner if isinstance(owner, dict) else {}

        street = raw.get("streetInfo") or []
        first_street = street[0] if isinstance(street, list) and street and \
            isinstance(street[0], dict) else {}

        return Listing(
            source=self.name,
            external_id=ext_id,
            url=f"{self.base_url}/property/{for_ or 'sale'}/{quote(str(slug))}",
            title=info.get("title") or "",
            description=info.get("keywords") or "",
            property_type=_SUBTYPE_MAP.get(
                (info.get("propertySubType") or "").strip(), PropertyType.UNKNOWN
            ),
            transaction=txn,
            price=self._num(info.get("salePrice") or info.get("expectedRent")),
            currency="SAR",
            area_sqm=self._num(raw.get("floorSize") or self._area_from_attrs(raw)),
            city=(info.get("city") or "").strip(),
            district=(info.get("district") or info.get("zone") or "").strip(),
            territory=(info.get("territory") or "").strip(),
            street=(info.get("address") or "").strip(),
            latitude=self._num(loc.get("lat")),
            longitude=self._num(loc.get("lon")),
            street_width=self._num(first_street.get("streetWidth")),
            facing=((first_street.get("ar") or {}).get("facing") or "").strip(),
            bedrooms=self._bedrooms(raw),
            is_commercial=(info.get("propertyMainType") or "") == "تجاري",
            advertiser_name=(owner.get("resEmployee") or owner.get("managedBy") or "").strip(),
            advertiser_role=(owner.get("arUserRole") or owner.get("enUserRole") or "").strip(),
            advertiser_company=(owner.get("companyName") or "").strip(),
            rega_license=str(owner.get("regaAdvLicNo") or "").strip(),
            phone=phones.first(f"{info.get('title') or ''} {info.get('keywords') or ''}"),
        )

    @staticmethod
    def _area_from_attrs(raw: dict) -> Optional[str]:
        for attr in raw.get("attributes") or []:
            if isinstance(attr, dict) and attr.get("key") in ("carpetArea", "plotArea", "builtUpArea"):
                return attr.get("value")
        return None

    @staticmethod
    def _bedrooms(raw: dict) -> Optional[int]:
        for attr in raw.get("attributes") or []:
            if isinstance(attr, dict) and attr.get("key") in ("bedrooms", "noOfBedrooms"):
                try:
                    return int(float(attr.get("value")))
                except (TypeError, ValueError):
                    return None
        return None

    @staticmethod
    def _num(value: Any) -> Optional[float]:
        if value in (None, "", "null"):
            return None
        try:
            return float(str(value).replace(",", ""))
        except (TypeError, ValueError):
            return None
