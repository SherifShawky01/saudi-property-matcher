"""
Fill in what the result pages leave out.

A search page gives price, area and location. The thing a broker actually acts
on - a phone number - is usually one page deeper, and the three portals bury it
in three different places:

    aqar.fm   an embedded JSON blob on the listing page carries
              `responsible_employee_phone_number`, the advertiser's real line.
              Measured: 11% of stored aqar rows had a phone, because the only
              source until now was whatever the advertiser typed into the ad
              body.
    wasalt.sa the list API returns `contactDetails: {}` and a `leadContactInfo`
              block that says "log in to contact" - the number is gated. The
              PUBLIC detail page still shows the ad's own description, and
              advertisers routinely write "للمزيد اتصل 05xxxxxxxx" in it. That
              text, and only that text, is what this reads. Measured: 0% of
              stored wasalt rows had a phone, because the list API never
              returned a description to extract from.
    bayut.sa  already complete - the search index returns phoneNumber
              directly, so nothing here touches it.

Deliberately NOT done: no login, no lead form, no "reveal number" endpoint is
called on any portal. A number the advertiser chose to publish in their own ad
text is public; one behind a login is not, and stays where it is.

This runs on the handful of listings actually being shown to someone, after
matching - not on the thousands that were fetched and discarded. One extra
request per reported match is affordable; one per fetched row is not.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Optional

from . import phones
from .fetching import fetch_html

log = logging.getLogger(__name__)

# aqar embeds the listing record as JSON *inside* a JSON string, so the quotes
# arrive backslash-escaped (\"key\":\"value\"). Matching only the unescaped
# form silently finds nothing on every page.
def _field(name: str, minimum: int) -> re.Pattern:
    return re.compile(rf'\\?"{name}\\?"\s*:\s*\\?"([^"\\]{{{minimum},}})')


_AQAR_PHONE_RE = _field("responsible_employee_phone_number", 7)
_AQAR_NAME_RE = _field("responsible_employee_name", 2)
_AQAR_LICENSE_RE = _field("ad_license_number", 4)

# wasalt ships the whole page state as a Next.js payload.
_NEXT_DATA_RE = re.compile(
    r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S)


def enrich(listings, session, cfg: dict, limit: int = 5) -> int:
    """
    Fill missing phone/advertiser details on up to `limit` listings.

    Returns how many were improved. Never raises: an enrichment failure must
    degrade to the listing you already had, not lose the reply.
    """
    if not cfg.get("enrich", {}).get("enabled", True):
        return 0

    stealth = bool(cfg.get("http", {}).get("stealth_fallback", False))
    improved = 0

    for listing in listings[:limit]:
        if listing.best_phone:              # already actionable
            continue

        html = fetch_html(session, listing.url, stealth_fallback=stealth)
        if not html:
            continue

        try:
            if listing.source == "aqar":
                improved += _from_aqar(listing, html)
            elif listing.source == "wasalt":
                improved += _from_wasalt(listing, html)
        except Exception as exc:                              # noqa: BLE001
            log.debug("[enrich] %s failed: %s", listing.uid, exc)

    if improved:
        log.info("[enrich] filled details on %d listing(s)", improved)
    return improved


# ----------------------------------------------------------------------


def _from_aqar(listing, html: str) -> int:
    """The advertiser's own contact record, as the page itself carries it."""
    found = 0

    # Some ads put boilerplate in this field ("مرخص عن طريق تطبيق عقار، اضغط
    # على زر الاتصال...") instead of a number. Accept only what parses as a
    # real number - prose in the phone field is worse than an empty one,
    # because it looks like a contact a broker can call.
    phone = _AQAR_PHONE_RE.search(html)
    if phone:
        cleaned = phones.first(phone.group(1))
        if cleaned:
            listing.phone = cleaned
            found = 1

    if not listing.advertiser_name:
        name = _AQAR_NAME_RE.search(html)
        if name:
            listing.advertiser_name = name.group(1).strip()

    if not listing.rega_license:
        lic = _AQAR_LICENSE_RE.search(html)
        if lic:
            listing.rega_license = lic.group(1).strip()

    return found


def _from_wasalt(listing, html: str) -> int:
    """
    Read the ad's public description and take a number only if the advertiser
    wrote one into it. Nothing is unlocked here.
    """
    text = _wasalt_description(html)
    if not text:
        return 0

    if not listing.description:
        listing.description = text[:2000]

    number = phones.first(text)
    if not number:
        return 0

    listing.phone = number
    return 1


def _wasalt_description(html: str) -> str:
    blob = _NEXT_DATA_RE.search(html)
    if not blob:
        return ""
    try:
        data = json.loads(blob.group(1))
    except (json.JSONDecodeError, TypeError):
        return ""

    best = ""
    for text in _walk_strings(data, ("description", "propertyDescription",
                                     "arDescription", "details")):
        if len(text) > len(best):
            best = text
    return re.sub(r"<[^>]+>", " ", best)


def _walk_strings(node, keys: tuple, depth: int = 0):
    """Yield string values stored under any of `keys`, at any nesting level."""
    if depth > 12:
        return
    if isinstance(node, dict):
        for key, value in node.items():
            if isinstance(value, str) and key in keys and value.strip():
                yield value
            else:
                yield from _walk_strings(value, keys, depth + 1)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_strings(item, keys, depth + 1)
