"""Shared scraper contract."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from typing import Iterator, Optional

from ..http_client import PoliteSession, RobotsDenied
from ..models import Listing, PropertyType, SearchFilter, Transaction

log = logging.getLogger(__name__)


class BaseScraper(ABC):
    """
    Every scraper pulls from a *structured* payload (JSON-LD or the SSR JSON
    blob), never from CSS selectors. Portals restyle constantly; their
    structured data is contractually stable because search engines consume it.
    """

    name: str = "base"

    def __init__(self, session: PoliteSession, cfg: dict):
        self.session = session
        self.cfg = cfg
        self.base_url: str = cfg["base_url"]
        self.max_pages: int = cfg.get("max_pages_per_query", 20)

    @abstractmethod
    def build_urls(
        self,
        property_type: PropertyType,
        transaction: Transaction,
        city: str,
        district: str = "",
        filters: Optional[SearchFilter] = None,
    ) -> list[str]:
        """Return page-1 URLs to crawl for this query."""

    @abstractmethod
    def parse_page(self, html: str, url: str) -> list[Listing]:
        """Extract listings from one page of HTML."""

    @abstractmethod
    def next_page_url(self, url: str, page: int) -> str:
        """Build the URL for page N of a result set."""

    def scrape(
        self,
        property_type: PropertyType,
        transaction: Transaction,
        city: str,
        district: str = "",
        max_pages: Optional[int] = None,
        filters: Optional[SearchFilter] = None,
    ) -> Iterator[Listing]:
        """Crawl a query to exhaustion (or max_pages), yielding listings."""
        limit = max_pages or self.max_pages
        seen: set[str] = set()

        for start_url in self.build_urls(property_type, transaction, city,
                                         district, filters):
            for page in range(1, limit + 1):
                url = start_url if page == 1 else self.next_page_url(start_url, page)
                try:
                    html = self.session.get(url)
                except RobotsDenied as exc:
                    log.warning("[%s] %s", self.name, exc)
                    break

                if not html:
                    break

                try:
                    listings = self.parse_page(html, url)
                except Exception as exc:                       # noqa: BLE001
                    log.error("[%s] parse failure on %s: %s", self.name, url, exc)
                    break

                if not listings:
                    log.debug("[%s] no listings on page %d, stopping", self.name, page)
                    break

                fresh = 0
                for lst in listings:
                    if lst.uid in seen:
                        continue
                    seen.add(lst.uid)
                    fresh += 1
                    yield lst

                log.info("[%s] %s page %d -> %d listings (%d new)",
                         self.name, city or "all", page, len(listings), fresh)

                # Every listing already seen => pagination is looping, bail out.
                if fresh == 0:
                    break
