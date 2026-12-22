"""
Bayut via the Algolia index its own front end queries.

WHY NOT THE HTML
----------------
`bayut.py` drives a real Chromium session because Bayut refuses plain requests.
Measured 2026-08-16, that refusal is narrower than it looked: Bayut answers

    User-Agent: AqarMatcher/1.0 (educational project; ...)   -> HTTP 401
    User-Agent: Mozilla/5.0 ... Chrome/131 ...               -> HTTP 200

It is a User-Agent filter, not an anti-bot challenge. No CAPTCHA, no Cloudflare,
no browser required. The listing pages are plain server-rendered HTML with
JSON-LD, and every page ships the credentials for the Algolia index that powers
the site's own search:

    app id  LL8IZ711CS       (in the page source)
    api key <32 hex>         (a public, search-only key, in the page source)
    index   bayut-sa-production-ads-ar

Querying that index directly is how the site itself fetches results. It returns
richer data than the HTML - contactName, ownerAgent, phoneNumber, the REGA
brokerage licence, exact geo - and supports server-side numeric filters, so a
"400م أرض up to 2 million" search is answered by one request instead of paging
through HTML and discarding 95% of it locally.

WHAT THIS DOES NOT DO
---------------------
* No authentication is bypassed. The key is public and search-only.
* Detail pages (`/property/details*`) and `/search/` are Disallow in Bayut's
  robots.txt and are never fetched. Everything here comes from the search index
  or from listing pages that robots.txt allows.
* The per-host rate limiter, jitter and backoff apply exactly as they do to the
  other portals.

The one honest caveat: reaching Bayut at all means sending a browser User-Agent,
which is not the "identify yourself honestly" stance the rest of this project
takes (see `http.user_agent` in config.yaml). Bayut blocks the honest string and
admits the browser one. That is a deliberate choice to make, which is why
`sources.bayut.enabled` exists.
"""

from __future__ import annotations

import logging
import re
from typing import Iterator, Optional
from urllib.parse import urljoin

from ..models import Listing, PropertyType, SearchFilter, Transaction
from .base import BaseScraper

log = logging.getLogger(__name__)

# Verified against the live index 2026-08-16 by sampling 600 listings and
# collecting every category chain that appeared. Bayut's land slug is
# "residential-lands"; "land", "plots" and "residential-plots" all return zero,
# which is the kind of guess that silently reports an empty market.
_CATEGORY = {
    PropertyType.LAND:       ["residential-lands"],
    PropertyType.APARTMENT:  ["apartments"],
    PropertyType.VILLA:      ["villas", "townhouses"],
    PropertyType.BUILDING:   ["residential-buildings", "commercial-buildings"],
    PropertyType.FLOOR:      ["residential-floors"],
    PropertyType.SHOP:       ["showrooms"],
    PropertyType.OFFICE:     ["offices"],
    PropertyType.REST_HOUSE: ["rest-houses", "chalets"],
    PropertyType.FARM:       ["farms"],
    PropertyType.HOTEL:      ["hotels"],
}

_PURPOSE = {Transaction.SALE: "for-sale", Transaction.RENT: "for-rent"}

# A robots-allowed listing page, used only to read the public Algolia
# credentials so a key rotation does not silently break the scraper.
_CREDENTIAL_PAGE = "/للبيع/شقق/الرياض/"

_APP_ID_RE = re.compile(r"[aA]pp(?:lication)?[_ ]?[iI]d[\"']?\s*[:=]\s*[\"']([A-Z0-9]{8,12})[\"']")
_API_KEY_RE = re.compile(r"[aA]pi[_ ]?[kK]ey[\"']?\s*[:=]\s*[\"']([0-9a-f]{32})[\"']")

HITS_PER_PAGE = 50          # Algolia's practical page size; 1000 is the hard cap


class BayutApiScraper(BaseScraper):
    """Same Listing output as the other portals, one request per page."""

    name = "bayut"

    def __init__(self, session, cfg: dict):
        super().__init__(session, cfg)
        self.index: str = cfg.get("algolia_index", "bayut-sa-production-ads-ar")
        self._app_id: str = cfg.get("algolia_app_id", "")
        self._api_key: str = cfg.get("algolia_api_key", "")

    # ------------------------------------------------------------------
    # credentials

    def credentials(self) -> tuple[str, str]:
        """
        The app id and public search key, from config or from the page.

        Discovery costs one request per process and keeps working when Bayut
        rotates the key, which is the failure mode that would otherwise look
        like "Bayut has no inventory".
        """
        if self._app_id and self._api_key:
            return self._app_id, self._api_key

        html = self._fetch_credential_page()
        if html:
            app = _APP_ID_RE.search(html)
            key = _API_KEY_RE.search(html)
            if app and key:
                self._app_id, self._api_key = app.group(1), key.group(1)
                log.info("[bayut] discovered Algolia credentials (app %s)",
                         self._app_id)
                return self._app_id, self._api_key

        raise RuntimeError(
            "could not obtain Bayut's Algolia credentials - set "
            "sources.bayut.algolia_app_id / algolia_api_key in config.yaml")

    def _fetch_credential_page(self) -> str:
        """
        Read one robots-allowed listing page with browser-like headers.

        `PoliteSession` sends this project's honest User-Agent, which Bayut
        answers with 401, so this one request goes through Scrapling's fetcher
        instead. Everything after this is ordinary rate-limited JSON.
        """
        try:
            from scrapling.fetchers import Fetcher
        except ImportError:
            log.error('[bayut] pip install "scrapling[fetchers]" to auto-discover '
                      "credentials, or set them in config.yaml")
            return ""

        url = urljoin(self.base_url, _CREDENTIAL_PAGE)
        try:
            page = Fetcher.get(url, stealthy_headers=True, timeout=30)
        except Exception as exc:                              # noqa: BLE001
            log.error("[bayut] credential page failed: %s", exc)
            return ""
        if page.status != 200:
            log.error("[bayut] credential page returned %s", page.status)
            return ""
        return page.html_content

    # ------------------------------------------------------------------
    # querying

    def _query(self, params: str) -> dict:
        app_id, api_key = self.credentials()
        url = (f"https://{app_id.lower()}-dsn.algolia.net/1/indexes/"
               f"{self.index}/query"
               f"?x-algolia-api-key={api_key}&x-algolia-application-id={app_id}")
        return self.session.post_json(url, {"params": params}) or {}

    @staticmethod
    def _filters(property_type: PropertyType, transaction: Transaction,
                 city: str, district: str) -> str:
        clauses = []
        purpose = _PURPOSE.get(transaction)
        if purpose:
            clauses.append(f"purpose:{purpose}")

        slugs = _CATEGORY.get(property_type) or []
        if slugs:
            clauses.append("(" + " OR ".join(
                f"category.slug:{s}" for s in slugs) + ")")

        # `location` is an array of levels (country > city > area > district),
        # so one attribute filter matches whichever level the name sits at.
        for place in (city, district):
            if place and place.strip():
                clauses.append(f'location.name:"{place.strip()}"')

        return " AND ".join(clauses)

    @staticmethod
    def _numeric(filters: Optional[SearchFilter]) -> list[str]:
        """Push the ranges to the server instead of discarding rows locally."""
        if not filters:
            return []
        out = []
        for attr, low, high in (("price", filters.price_min, filters.price_max),
                                ("area", filters.area_min, filters.area_max)):
            if low:
                out.append(f"{attr}>={low}")
            if high:
                out.append(f"{attr}<={high}")
        return out

    # ------------------------------------------------------------------

    def scrape(
        self,
        property_type: PropertyType,
        transaction: Transaction,
        city: str,
        district: str = "",
        max_pages: Optional[int] = None,
        filters: Optional[SearchFilter] = None,
    ) -> Iterator[Listing]:
        if property_type not in _CATEGORY:
            return

        limit = max_pages or self.max_pages
        base = self._filters(property_type, transaction, city, district)
        numeric = self._numeric(filters)
        seen: set[str] = set()

        for page in range(limit):
            params = (f"query=&hitsPerPage={HITS_PER_PAGE}&page={page}"
                      f"&filters={base}")
            if numeric:
                params += "&numericFilters=" + str(numeric).replace("'", '"')

            data = self._query(params)
            hits = data.get("hits") or []
            if not hits:
                break

            fresh = 0
            for hit in hits:
                listing = self._to_listing(hit, property_type, transaction)
                if listing is None or listing.uid in seen:
                    continue
                seen.add(listing.uid)
                fresh += 1
                yield listing

            log.info("[bayut] %s%s page %d -> %d rows (%d new, %d total)",
                     city or "-", f"/{district}" if district else "",
                     page + 1, len(hits), fresh, data.get("nbHits", 0))

            if page + 1 >= (data.get("nbPages") or 1):
                break

    # ------------------------------------------------------------------

    def _to_listing(self, hit: dict, property_type: PropertyType,
                    transaction: Transaction) -> Optional[Listing]:
        external_id = str(hit.get("externalID") or hit.get("id") or "").strip()
        if not external_id:
            return None

        # location is ordered country > city > area > district. The last level
        # is the most specific name a broker would recognise.
        levels = [l for l in (hit.get("location") or []) if isinstance(l, dict)]
        by_level = {l.get("level"): (l.get("name") or "") for l in levels}
        city = by_level.get(1, "")
        district = by_level.get(3) or by_level.get(2) or ""
        territory = by_level.get(2, "")

        geo = hit.get("_geoloc") or {}
        agent = hit.get("ownerAgent") or {}
        phones = hit.get("phoneNumber") or {}
        extra = hit.get("extraFields") or {}

        slug = str(hit.get("slug") or "").lstrip("/")
        url = urljoin(self.base_url + "/", slug) if slug else self.base_url

        street = ""
        street_field = extra.get("rega_location_street_name")
        if isinstance(street_field, dict):
            street = street_field.get("ar") or street_field.get("en") or ""

        return Listing(
            source=self.name,
            external_id=external_id,
            url=url,
            title=str(hit.get("title") or ""),
            description=str(hit.get("title_l1") or ""),
            property_type=property_type,
            transaction=transaction,
            price=_number(hit.get("price")),
            currency="SAR",
            area_sqm=_number(hit.get("area")) or _number(hit.get("plotArea")),
            city=city,
            district=district,
            territory=territory,
            street=street,
            latitude=_number(geo.get("lat")),
            longitude=_number(geo.get("lng")),
            bedrooms=_int(hit.get("rooms")),
            is_commercial=any(c.get("slug") == "commercial"
                              for c in (hit.get("category") or [])),
            advertiser_name=str(agent.get("name") or hit.get("contactName") or ""),
            advertiser_company=str((hit.get("agency") or {}).get("name") or ""),
            rega_license=str(extra.get("brokerage_and_marketing_license_number")
                             or ""),
            phone=str(phones.get("mobile") or phones.get("proxyMobile")
                      or phones.get("whatsapp") or ""),
        )

    # ------------------------------------------------------------------
    # BaseScraper's HTML contract. This scraper never fetches a result page,
    # so these exist to satisfy the interface and to fail loudly if something
    # ever calls them expecting HTML.

    def build_urls(self, property_type, transaction, city, district="",
                   filters=None) -> list[str]:
        return []

    def parse_page(self, html: str, url: str) -> list[Listing]:
        raise NotImplementedError("bayut_api reads the search index, not HTML")

    def next_page_url(self, url: str, page: int) -> str:
        raise NotImplementedError("bayut_api paginates through the index")


def _number(value) -> Optional[float]:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out or None


def _int(value) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
