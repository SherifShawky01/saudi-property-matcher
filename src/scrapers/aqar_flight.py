"""
Aqar RSC flight-data extractor.

The JSON-LD block (aqar.py) is stable and sufficient for price/area/location,
but it omits the advertiser. Aqar's Next.js App Router additionally streams the
raw listing objects as React Server Component payload inside
`self.__next_f.push([1, "<json-string>"])` chunks, and those carry:

    user: {name, company_name, review, type}, user_id,
    street_width, direction, beds, livings, wc, specs, payment plans

Same published page, one layer deeper. No phone number here either - Aqar
gates those behind login exactly like Wasalt ("الرقم يظهر عند الضغط على اتصال").

This is best-effort by design: flight-data layout is an internal detail and can
change without notice, so every failure path degrades to "no advertiser" rather
than breaking the crawl. JSON-LD stays the source of truth for the core fields.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Optional

log = logging.getLogger(__name__)

_PUSH = re.compile(r'self\.__next_f\.push\(\[1\s*,\s*(".*?")\]\)', re.DOTALL)


def _flight_text(html: str) -> str:
    """Concatenate and unescape every RSC chunk on the page."""
    parts: list[str] = []
    for m in _PUSH.finditer(html):
        try:
            parts.append(json.loads(m.group(1)))
        except json.JSONDecodeError:
            continue
    return "".join(parts)


def _balanced_array(text: str, start: int) -> Optional[str]:
    """Return the complete JSON array beginning at `start`, respecting strings."""
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return None


def extract_listings(html: str) -> dict[str, dict]:
    """
    Map listing id -> raw Aqar listing object from the flight payload.

    Returns {} on any parse trouble; callers treat it as optional enrichment.
    """
    try:
        flight = _flight_text(html)
        if not flight:
            return {}

        best: dict[str, dict] = {}
        for m in re.finditer(r'"listings"\s*:\s*\[', flight):
            raw = _balanced_array(flight, m.end() - 1)
            if not raw:
                continue
            try:
                items = json.loads(raw)
            except json.JSONDecodeError:
                continue
            for it in items:
                if isinstance(it, dict) and it.get("id") is not None:
                    best[str(it["id"])] = it
        return best
    except Exception as exc:                              # noqa: BLE001
        log.debug("flight-data extraction failed: %s", exc)
        return {}


def advertiser_of(raw: dict) -> dict[str, str]:
    """Pull the advertiser block out of one raw listing object."""
    user = raw.get("user")
    user = user if isinstance(user, dict) else {}

    # type 1 = مكتب عقاري / broker office, 0 = individual owner
    role = ""
    if user.get("type") == 1:
        role = "مكتب عقاري"
    elif user.get("type") == 0:
        role = "مالك"

    return {
        "advertiser_name": str(user.get("name") or "").strip(),
        "advertiser_company": str(user.get("company_name") or "").strip(),
        "advertiser_role": role,
        # Aqar exposes an internal advertiser id rather than a REGA licence
        # number on the listing page; keep it, it identifies the office.
        "rega_license": str(raw.get("user_id") or "").strip(),
    }


def extras_of(raw: dict) -> dict[str, Any]:
    """Structural fields the JSON-LD block does not carry."""
    def num(v):
        try:
            return float(v) if v not in (None, "", "$undefined") else None
        except (TypeError, ValueError):
            return None

    def integer(v):
        f = num(v)
        return int(f) if f is not None else None

    # Aqar's "direction" is the city region ("شمال الرياض"), NOT the plot
    # facing - it belongs in territory. street_direction carries the compass
    # facing when present.
    return {
        "street_width": num(raw.get("street_width")),
        "territory": str(raw.get("direction") or "").strip(),
        "facing": str(raw.get("street_direction") or "").strip(),
        "bedrooms": integer(raw.get("beds")),
    }
