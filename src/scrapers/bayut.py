"""Bayut Saudi Arabia scraper driven by a normal Playwright browser session.

This module does not attempt to defeat challenges, CAPTCHAs, fingerprinting,
or access controls.  It opens Bayut's public SEO result pages as a normal user,
observes JSON that the page itself receives, and falls back to visible listing
cards when no usable listing response is exposed.

The browser profile is persistent by default.  That lets a user complete any
ordinary consent/login step manually once, without exporting cookies or putting
credentials in source code.  If Bayut refuses the browser session, the scraper
stops and reports the block rather than trying to bypass it.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Iterator, Optional
from urllib.parse import quote, urljoin

from ..models import Listing, PropertyType, SearchFilter, Transaction
from .base import BaseScraper

log = logging.getLogger(__name__)

_TYPE_SLUG = {
    PropertyType.LAND: "اراضي",
    PropertyType.APARTMENT: "شقق",
    PropertyType.VILLA: "فلل",
    PropertyType.BUILDING: "عمائر-سكنية",
    PropertyType.FLOOR: "ادوار",
    PropertyType.SHOP: "محلات-تجارية",
    PropertyType.OFFICE: "مكاتب",
    PropertyType.REST_HOUSE: "استراحات",
    PropertyType.FARM: "مزارع",
}

_TYPE_WORDS = [
    (("ارض", "أرض", "اراضي", "أراضي"), PropertyType.LAND),
    (("شقة", "شقه", "شقق", "apartment"), PropertyType.APARTMENT),
    (("فيلا", "فلل", "villa"), PropertyType.VILLA),
    (("عمارة", "عماره", "عمائر", "building"), PropertyType.BUILDING),
    (("دور", "floor"), PropertyType.FLOOR),
    (("محل", "معرض", "shop", "showroom"), PropertyType.SHOP),
    (("مكتب", "office"), PropertyType.OFFICE),
    (("استراحة", "استراحه", "rest house"), PropertyType.REST_HOUSE),
    (("مزرعة", "مزرعه", "farm"), PropertyType.FARM),
]

_ID_KEYS = ("id", "objectID", "externalID", "propertyID", "propertyId", "listingID", "listingId")
_TITLE_KEYS = ("title", "name", "headline", "shortTitle")
_PRICE_KEYS = ("price", "amount", "rent", "salePrice")
_AREA_KEYS = ("area", "size", "plotArea", "builtUpArea", "coverArea", "areaSqm")
_URL_KEYS = ("url", "slug", "link", "propertyUrl")
_DESCRIPTION_KEYS = ("description", "descriptionAr", "details", "summary")


class BayutScraper(BaseScraper):
    """Collect public Bayut result rows through a real browser session."""

    name = "bayut"

    def __init__(self, session, cfg: dict):
        # ``session`` is retained for compatibility with the project's scraper
        # factory, but Playwright owns this scraper's network lifecycle.
        super().__init__(session, cfg)
        self.headless = bool(cfg.get("headless", False))
        self.profile_dir = str(cfg.get("profile_dir", ".playwright/bayut"))
        self.timeout_ms = int(cfg.get("timeout_ms", 45_000))
        self.settle_ms = int(cfg.get("settle_ms", 4_000))
        self.raw_json_dir = str(cfg.get("raw_json_dir", "exports/bayut_raw"))
        self.save_raw_json = bool(cfg.get("save_raw_json", True))

    def build_urls(self, property_type, transaction, city, district="", filters=None) -> list[str]:
        type_slug = _TYPE_SLUG.get(property_type, "العقارات")
        txn_slug = "للايجار" if transaction is Transaction.RENT else "للبيع"
        pieces = [self.base_url.rstrip("/"), quote(txn_slug), quote(type_slug)]
        if city:
            pieces.append(quote(city.strip().replace(" ", "-")))
        if district:
            pieces.append(quote(district.strip().replace(" ", "-")))
        return ["/".join(pieces) + "/"]

    def next_page_url(self, url: str, page: int) -> str:
        # Bayut accepts a page query parameter on result routes.  Keeping this
        # isolated makes it easy to change if the public route changes.
        joiner = "&" if "?" in url else "?"
        return f"{url}{joiner}page={page}"

    def parse_page(self, html: str, url: str) -> list[Listing]:
        # Browser-driven scrape() performs extraction directly.
        return []

    def scrape(
        self,
        property_type: PropertyType,
        transaction: Transaction,
        city: str = "",
        district: str = "",
        max_pages: Optional[int] = None,
        filters: Optional[SearchFilter] = None,
    ) -> Iterator[Listing]:
        try:
            from playwright.sync_api import TimeoutError as PlaywrightTimeout
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError(
                "Bayut support needs Playwright. Run: pip install playwright && playwright install chromium"
            ) from exc

        limit = max_pages or self.max_pages
        seen: set[str] = set()
        Path(self.profile_dir).mkdir(parents=True, exist_ok=True)
        Path(self.raw_json_dir).mkdir(parents=True, exist_ok=True)

        with sync_playwright() as p:
            context = p.chromium.launch_persistent_context(
                self.profile_dir,
                headless=self.headless,
                viewport={"width": 1440, "height": 950},
                locale="ar-SA",
            )
            page = context.pages[0] if context.pages else context.new_page()
            page.set_default_timeout(self.timeout_ms)

            for start_url in self.build_urls(property_type, transaction, city, district, filters):
                for page_no in range(1, limit + 1):
                    target = start_url if page_no == 1 else self.next_page_url(start_url, page_no)
                    payloads: list[tuple[str, Any]] = []

                    def collect_response(response) -> None:
                        ctype = (response.headers.get("content-type") or "").lower()
                        if "json" not in ctype:
                            return
                        try:
                            body = response.json()
                        except Exception:  # malformed/non-JSON response
                            return
                        if self._looks_like_agency_payload(body, response.url):
                            return
                        if self._contains_listing_candidate(body):
                            payloads.append((response.url, body))

                    page.on("response", collect_response)
                    try:
                        response = page.goto(target, wait_until="domcontentloaded")
                        page.wait_for_timeout(self.settle_ms)
                    except PlaywrightTimeout:
                        log.warning("[bayut] timeout loading %s", target)
                        page.remove_listener("response", collect_response)
                        break
                    finally:
                        # Removing the handler prevents old page handlers from
                        # collecting duplicate responses on later pages.
                        try:
                            page.remove_listener("response", collect_response)
                        except Exception:
                            pass

                    status = response.status if response else 0
                    title = page.title().lower()
                    body_text = (page.locator("body").inner_text(timeout=5_000) or "")[:5_000]
                    if status in (401, 403, 429) or self._is_challenge(title, body_text):
                        log.warning(
                            "[bayut] browser session was blocked/challenged at %s; "
                            "complete any ordinary browser step manually and rerun",
                            target,
                        )
                        break

                    if self.save_raw_json:
                        self._save_payloads(payloads, page_no)

                    raw_rows: list[dict] = []
                    for _, payload in payloads:
                        raw_rows.extend(self._find_listing_dicts(payload))

                    listings = [
                        item for item in (
                            self._to_listing(raw, target, property_type, transaction, city, district)
                            for raw in raw_rows
                        ) if item is not None
                    ]

                    if not listings:
                        listings = self._visible_cards(page, target, property_type, transaction, city, district)

                    fresh = 0
                    for listing in listings:
                        if filters and not self._passes_filters(listing, filters):
                            continue
                        if listing.uid in seen:
                            continue
                        seen.add(listing.uid)
                        fresh += 1
                        yield listing

                    log.info("[bayut] page %d -> %d rows (%d new)", page_no, len(listings), fresh)
                    if not listings or fresh == 0:
                        break

            context.close()

    # Measured against the live site 2026-08-04: Bayut answers automated
    # requests with HTTP *200* and a challenge page titled "كلمة التحقق | بيوت"
    # whose body is "يرجى التحقق من هويتك".
    #
    # The original marker list missed both - it looked for the English word
    # "captcha" (absent from the Arabic page) and for "تحقق من أنك إنسان"
    # (different wording). The result was silent: the scraper reported
    # "0 rows", which reads as "Bayut has no inventory" when the truth is
    # "we never got past the door". A blocked crawl must never be
    # indistinguishable from an empty one.
    _CHALLENGE_MARKERS = (
        "captcha",
        "verify you are human",
        "access denied",
        "كلمة التحقق",          # challenge page title
        "التحقق من هويتك",      # "verify your identity"
        "تحقق من أنك إنسان",
        "تم حظر",
        "غير مصرح",
        "just a moment",
        "checking your browser",
    )

    @classmethod
    def _is_challenge(cls, title: str, body: str) -> bool:
        text = f"{title} {body}".lower()
        return any(marker.lower() in text for marker in cls._CHALLENGE_MARKERS)

    @staticmethod
    def _looks_like_agency_payload(payload: Any, url: str) -> bool:
        text = url.lower()
        if "agenc" in text or "broker" in text:
            return True
        if isinstance(payload, dict):
            index = str(payload.get("index") or "").lower()
            if "agenc" in index:
                return True
            for result in payload.get("results") or []:
                if isinstance(result, dict) and "agenc" in str(result.get("index") or "").lower():
                    return True
        return False

    @classmethod
    def _contains_listing_candidate(cls, value: Any) -> bool:
        return bool(cls._find_listing_dicts(value, stop_after=1))

    @classmethod
    def _find_listing_dicts(cls, value: Any, stop_after: int = 0) -> list[dict]:
        found: list[dict] = []

        def walk(node: Any) -> None:
            if stop_after and len(found) >= stop_after:
                return
            if isinstance(node, dict):
                keys = set(node)
                has_id = any(k in keys for k in _ID_KEYS)
                has_price = any(k in keys for k in _PRICE_KEYS)
                has_title = any(k in keys for k in _TITLE_KEYS)
                has_property_signal = any(k in keys for k in (
                    "rooms", "bedrooms", "baths", "area", "location", "category", "purpose", "propertyType"
                ))
                if has_id and has_price and (has_title or has_property_signal):
                    found.append(node)
                    if stop_after and len(found) >= stop_after:
                        return
                for child in node.values():
                    walk(child)
            elif isinstance(node, list):
                for child in node:
                    walk(child)

        walk(value)
        # JSON payloads often repeat the same row in several state branches.
        unique: dict[str, dict] = {}
        for row in found:
            rid = str(cls._first(row, _ID_KEYS) or "")
            if rid:
                unique.setdefault(rid, row)
        return list(unique.values()) if unique else found

    @classmethod
    def _to_listing(cls, raw: dict, page_url: str, ptype: PropertyType,
                    transaction: Transaction, city: str, district: str) -> Optional[Listing]:
        external_id = str(cls._first(raw, _ID_KEYS) or "").strip()
        title = str(cls._first(raw, _TITLE_KEYS) or "").strip()
        if not external_id:
            return None

        raw_url = cls._first(raw, _URL_KEYS)
        url = urljoin("https://www.bayut.sa", str(raw_url)) if raw_url else page_url
        location = raw.get("location") or raw.get("geography") or {}
        if not isinstance(location, dict):
            location = {}
        loc_name = str(location.get("name") or location.get("name_l1") or raw.get("address") or "")
        hierarchy = location.get("hierarchy") or raw.get("locations") or []
        names = [
            str(x.get("name") or x.get("name_l1") or "")
            for x in hierarchy if isinstance(x, dict)
        ]

        lat = cls._num(location.get("lat") or (location.get("_geoloc") or {}).get("lat") or raw.get("latitude"))
        lng = cls._num(location.get("lng") or (location.get("_geoloc") or {}).get("lng") or raw.get("longitude"))
        description = str(cls._first(raw, _DESCRIPTION_KEYS) or "").strip()
        inferred_type = cls._infer_type(raw, title) or ptype

        return Listing(
            source="bayut",
            external_id=external_id,
            url=url,
            title=title,
            description=description,
            property_type=inferred_type,
            transaction=transaction,
            price=cls._num(cls._first(raw, _PRICE_KEYS)),
            area_sqm=cls._area_num(cls._first(raw, _AREA_KEYS)),
            city=city or (names[-1] if names else ""),
            district=district or loc_name or (names[-2] if len(names) > 1 else ""),
            street=str(raw.get("street") or raw.get("address") or ""),
            latitude=lat,
            longitude=lng,
            bedrooms=cls._int(raw.get("bedrooms") or raw.get("rooms") or raw.get("bedroomCount")),
            advertiser_name=str(raw.get("agentName") or raw.get("advertiserName") or ""),
            advertiser_company=str(raw.get("agencyName") or raw.get("companyName") or ""),
            # Deliberately do not harvest payload phone numbers.
            phone="",
        )

    def _visible_cards(self, page, page_url: str, ptype: PropertyType,
                       transaction: Transaction, city: str, district: str) -> list[Listing]:
        """Fallback: convert visible property links/cards to structured JSON rows."""
        rows = page.locator("a[href]").evaluate_all(
            """els => els.map(a => ({
                href: a.href,
                text: (a.innerText || '').trim(),
                card: (a.closest('article, li, [role="article"]')?.innerText || '').trim()
            })).filter(x => x.href && x.card && /[0-9٠-٩]/.test(x.card))"""
        )
        out: list[Listing] = []
        for row in rows:
            href = str(row.get("href") or "")
            card = str(row.get("card") or "")
            if "bayut.sa" not in href or len(card) < 20:
                continue
            price = self._money_from_text(card)
            area = self._area_from_text(card)
            if price is None and area is None:
                continue
            external_id = self._id_from_url(href)
            if not external_id:
                continue
            title = str(row.get("text") or "").strip() or card.splitlines()[0]
            out.append(Listing(
                source="bayut", external_id=external_id, url=href,
                title=title, description=card, property_type=ptype,
                transaction=transaction, price=price, area_sqm=area,
                city=city, district=district,
            ))
        # anchor traversal can see several links inside one card
        dedup = {item.external_id: item for item in out}
        return list(dedup.values())

    @staticmethod
    def _passes_filters(item: Listing, filters: SearchFilter) -> bool:
        if filters.area_min and item.area_sqm is not None and item.area_sqm < filters.area_min:
            return False
        if filters.area_max and item.area_sqm is not None and item.area_sqm > filters.area_max:
            return False
        if filters.price_min and item.price is not None and item.price < filters.price_min:
            return False
        if filters.price_max and item.price is not None and item.price > filters.price_max:
            return False
        return True

    def _save_payloads(self, payloads: list[tuple[str, Any]], page_no: int) -> None:
        for idx, (url, payload) in enumerate(payloads, 1):
            path = Path(self.raw_json_dir) / f"page_{page_no:03d}_{idx:03d}.json"
            path.write_text(json.dumps({"url": url, "data": payload}, ensure_ascii=False, indent=2), encoding="utf-8")

    @staticmethod
    def _first(raw: dict, keys: tuple[str, ...]) -> Any:
        for key in keys:
            value = raw.get(key)
            if value not in (None, "", [], {}):
                if isinstance(value, dict):
                    for nested in ("value", "amount", "name", "url"):
                        if value.get(nested) not in (None, ""):
                            return value[nested]
                return value
        return None

    @staticmethod
    def _num(value: Any) -> Optional[float]:
        if value in (None, "", "null"):
            return None
        if isinstance(value, dict):
            value = value.get("value") or value.get("amount")
        try:
            digits = str(value).translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
            cleaned = re.sub(r"[^0-9.]", "", digits.replace(",", ""))
            return float(cleaned) if cleaned else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _area_num(value: Any) -> Optional[float]:
        if value in (None, "", "null"):
            return None
        if isinstance(value, dict):
            value = value.get("value") or value.get("amount")
        digits = str(value).translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
        match = re.search(r"[0-9][0-9,]*(?:\.[0-9]+)?", digits)
        return float(match.group(0).replace(",", "")) if match else None

    @staticmethod
    def _int(value: Any) -> Optional[int]:
        number = BayutScraper._num(value)
        return int(number) if number is not None else None

    @staticmethod
    def _infer_type(raw: dict, text: str) -> Optional[PropertyType]:
        combined = " ".join(str(raw.get(k) or "") for k in ("category", "propertyType", "type")) + " " + text
        lower = combined.lower()
        for words, ptype in _TYPE_WORDS:
            if any(word.lower() in lower for word in words):
                return ptype
        return None

    @staticmethod
    def _money_from_text(text: str) -> Optional[float]:
        m = re.search(r"(?:⃁|ريال|sar)\s*([0-9٠-٩][0-9٠-٩,]*)|([0-9٠-٩][0-9٠-٩,]*)\s*(?:⃁|ريال|sar)", text, re.I)
        return BayutScraper._num(next((g for g in m.groups() if g), None)) if m else None

    @staticmethod
    def _area_from_text(text: str) -> Optional[float]:
        m = re.search(r"([0-9٠-٩][0-9٠-٩,.]*)\s*(?:م2|م²|متر)", text)
        return BayutScraper._num(m.group(1)) if m else None

    @staticmethod
    def _id_from_url(url: str) -> str:
        # Prefer a long numeric id when present; otherwise use the final slug.
        nums = re.findall(r"(?<!\d)(\d{5,})(?!\d)", url)
        if nums:
            return nums[-1]
        tail = url.rstrip("/").rsplit("/", 1)[-1]
        return tail[:160]
