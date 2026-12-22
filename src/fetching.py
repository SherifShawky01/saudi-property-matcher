"""
One page fetch, escalating politely.

The three portals do not agree on who they will talk to:

  * aqar.fm and wasalt.sa answer this project's identifying User-Agent.
  * bayut.sa answers it with HTTP 401 and a browser one with 200.

So a single fetch helper tries the polite path first and only escalates when
the polite path is refused:

    PoliteSession  ->  Scrapling Fetcher  ->  Scrapling StealthyFetcher

`PoliteSession` is first for a reason - it is the only layer that honours
robots.txt, the per-host rate limit, the jitter and the disk cache. Escalating
straight to a browser-shaped fetcher for every page would quietly discard all
four. The escalation exists for pages that are refused outright, not as the
default road.

StealthyFetcher is the last resort and stays off unless `http.stealth_fallback`
is set: it launches a real browser, which is slow, and nothing in this project
has needed it so far - Bayut turned out to be a User-Agent filter, not a
challenge.
"""

from __future__ import annotations

import logging
from typing import Optional

log = logging.getLogger(__name__)

# Text that means "we served you a page, but not the one you asked for".
CHALLENGE_MARKERS = (
    "كلمة التحقق", "التحقق من هويتك", "تحقق من أنك إنسان",
    "just a moment", "checking your browser", "verify you are human",
    "access denied", "captcha",
)


def looks_blocked(html: Optional[str]) -> bool:
    """A challenge page is a block that arrives with a 200 status."""
    if not html or len(html) < 500:
        return True
    low = html[:4000].lower()
    return any(marker in low for marker in CHALLENGE_MARKERS)


def fetch_html(session, url: str, *, stealth_fallback: bool = False,
               timeout: int = 30) -> Optional[str]:
    """
    Return page HTML, or None when every route was refused.

    Tries the rate-limited, robots-respecting session first; escalates to
    Scrapling only if that comes back empty or challenged.
    """
    try:
        html = session.get(url)
        if not looks_blocked(html):
            return html
        log.debug("[fetch] polite route refused %s - escalating", url)
    except Exception as exc:                                  # noqa: BLE001
        # RobotsDenied is deliberate policy, never something to escalate past.
        if type(exc).__name__ == "RobotsDenied":
            log.info("[fetch] robots.txt disallows %s", url)
            return None
        log.debug("[fetch] session error on %s: %s", url, exc)

    try:
        from scrapling.fetchers import Fetcher
    except ImportError:
        log.debug('[fetch] pip install "scrapling[fetchers]" to enable escalation')
        return None

    try:
        page = Fetcher.get(url, stealthy_headers=True, timeout=timeout)
        if page.status == 200 and not looks_blocked(page.html_content):
            return page.html_content
        log.debug("[fetch] scrapling got %s for %s", page.status, url)
    except Exception as exc:                                  # noqa: BLE001
        log.debug("[fetch] scrapling failed on %s: %s", url, exc)

    if not stealth_fallback:
        return None

    try:
        from scrapling.fetchers import StealthyFetcher
        page = StealthyFetcher.fetch(url, headless=True, timeout=timeout * 1000)
        if page.status == 200 and not looks_blocked(page.html_content):
            return page.html_content
    except Exception as exc:                                  # noqa: BLE001
        log.debug("[fetch] stealthy fetch failed on %s: %s", url, exc)

    return None
