"""
Wasalt via its own JSON API instead of its HTML.

Discovered by hooking window.fetch in the page and driving the real filter UI,
because the SSR route ignores every query param and the endpoint paths are not
guessable (the gateway answers "service running successfully" to anything).

Two endpoints do all the work:

  POST https://api.wasalt.com/misc/v2/search/auto-suggest
       {"propertyFor":"sale","newAutoSuggest":true,
        "searchText":"الرحمانية","cityOnly":false}
    -> every location matching that name, ACROSS ALL CITIES, with
       {cityId, districtId, city, title, propertyCount}

  POST https://api.wasalt.com/misc/v6/properties/filter
       {"type":"residential","countryId":"1","propertyFor":"sale",
        "propertyTypeData":["residential-land"],
        "cityId":273,"districtId":[2070],
        "page":0,"pageSize":32,"includeProperties":true}
    -> {"data":{count, properties[], totalPages, ...}} - the same property
       objects the SSR payload carried, so the existing parser is reused.

Why this matters: "أرض 400م في الرحمانية" went from ~50 HTML page fetches
(5 candidate cities x districts x transactions x pagination) to 2 API calls -
one to resolve the name, one to fetch the 27 matching rows.

Two gotchas that cost real debugging time:
  * `page` is ZERO-indexed. Sending page=1 for a 27-row result set returns
    count=27 with an empty properties[], which reads exactly like a broken
    filter.
  * `pageSize` is capped BELOW its default. Asking for 100 returns 16 rows and
    doubles totalPages. 32 is the effective maximum; do not "optimise" it up.

robots.txt: api.wasalt.com serves no robots.txt (404), so nothing is declared
and nothing is disallowed. The same per-host rate limiting and backoff as the
HTML scrapers still applies - this is a faster route to the same public data,
not a licence to hammer it.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Iterator, Optional

from ..models import Listing, PropertyType, SearchFilter, Transaction
from .base import BaseScraper
from .wasalt import _SEARCH_SUBTYPE, _COMMERCIAL_TYPES, WasaltScraper

log = logging.getLogger(__name__)

API_ROOT = "https://api.wasalt.com"
SUGGEST_URL = f"{API_ROOT}/misc/v2/search/auto-suggest"
FILTER_URL = f"{API_ROOT}/misc/v6/properties/filter"

PAGE_SIZE = 32          # server-enforced maximum; larger values return fewer


class WasaltApiScraper(WasaltScraper):
    """Same output as WasaltScraper, a fraction of the requests."""

    name = "wasalt"

    # ------------------------------------------------------------------
    # location resolution
    # ------------------------------------------------------------------

    def resolve(self, text: str, city_only: bool = False) -> list[dict]:
        """
        Resolve a place name to {cityId, districtId, city, ...}.

        One call covers every city at once, which is what removes the blind
        five-city sweep for requests that never name a city.
        """
        body = {"propertyFor": "sale", "newAutoSuggest": True,
                "searchText": text, "cityOnly": city_only}
        raw = self.session.post_json(SUGGEST_URL, body)
        if not raw:
            return []
        data = raw.get("data") if isinstance(raw, dict) else raw
        return [d for d in (data or []) if isinstance(d, dict)]

    def resolve_district(self, district: str, city: str = "") -> list[dict]:
        """Locations matching a district name, optionally pinned to one city."""
        hits = [h for h in self.resolve(district) if h.get("locationType") == "district"]
        if city:
            from ..normalize import normalize
            want = normalize(city)
            hits = [h for h in hits if want in normalize(h.get("city", ""))
                    or normalize(h.get("city", "")) in want]
        # The geocoder reports propertyCount per location. A حي with no
        # inventory is a guaranteed-empty query, so drop it rather than spend
        # requests proving it: "الروضة" exists in a dozen towns and only a few
        # of them are actually selling anything.
        hits = [h for h in hits if (h.get("propertyCount") or 0) > 0]
        hits.sort(key=lambda h: h.get("propertyCount") or 0, reverse=True)
        return hits

    def resolve_city(self, city: str) -> Optional[int]:
        for h in self.resolve(city, city_only=True):
            if h.get("cityId"):
                return h["cityId"]
        return None

    # ------------------------------------------------------------------
    # search
    # ------------------------------------------------------------------

    def search(
        self,
        property_type: PropertyType,
        transaction: Transaction,
        city_id: Optional[int] = None,
        district_ids: Optional[list[int]] = None,
        max_pages: int = 3,
    ) -> Iterator[Listing]:
        subtype = _SEARCH_SUBTYPE.get(property_type)
        if not subtype:
            log.warning("[wasalt-api] no subtype mapping for %s", property_type.value)
            return

        body: dict[str, Any] = {
            "type": "commercial" if property_type in _COMMERCIAL_TYPES else "residential",
            "countryId": "1",
            "propertyFor": "rent" if transaction is Transaction.RENT else "sale",
            "propertyTypeData": [subtype],
            "pageSize": PAGE_SIZE,
            "includeProperties": True,
        }
        if city_id:
            body["cityId"] = city_id
        if district_ids:
            body["districtId"] = list(district_ids)

        for page in range(max_pages):          # ZERO-indexed - see module docstring
            body["page"] = page
            raw = self.session.post_json(FILTER_URL, body)
            if not raw:
                return
            data = raw.get("data") or {}
            props = [p for p in (data.get("properties") or []) if isinstance(p, dict)]
            if not props:
                return

            for p in props:
                listing = self._to_listing(p)
                if listing:
                    yield listing

            total_pages = data.get("totalPages") or 1
            if page + 1 >= total_pages:
                return

    # ------------------------------------------------------------------
    # BaseScraper contract
    # ------------------------------------------------------------------

    def scrape(
        self,
        property_type: PropertyType,
        transaction: Transaction,
        city: str = "",
        district: str = "",
        max_pages: Optional[int] = None,
        filters: Optional[SearchFilter] = None,
    ) -> Iterator[Listing]:
        """
        Resolve names to ids, then query.

        A named district resolves across every city in one call, so an
        unspecified city costs nothing extra here.
        """
        pages = max_pages or self.max_pages

        if district:
            for hit in self.resolve_district(district, city)[:5]:
                yield from self.search(property_type, transaction,
                                       hit.get("cityId"), [hit["districtId"]], pages)
            return

        city_id = self.resolve_city(city) if city else None
        if city and not city_id:
            log.warning("[wasalt-api] could not resolve city %r", city)
            return
        yield from self.search(property_type, transaction, city_id, None, pages)

    # These stay for interface compatibility; the API path bypasses both.
    def build_urls(self, property_type, transaction, city, district="",
                   filters=None) -> list[str]:
        return []

    def parse_page(self, html: str, url: str) -> list[Listing]:
        return []
