"""
Rule-based parser for Arabic WhatsApp property requests.

Runs first on every message. It is deterministic, free, and instant, and it
handles the shapes brokers actually write. Each extraction contributes to a
confidence score; messages that score low are the ones worth spending an LLM
call on (see llm.py).
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Optional

from ..models import Direction, PropertyType, Requirement, Transaction
from ..normalize import (
    CASH_TERMS,
    COMMERCIAL_TERMS,
    DEMAND_TERMS,
    DIRECT_TERMS,
    detect_city,
    detect_districts,
    detect_property_type,
    detect_regions,
    detect_transaction,
    extract_area,
    extract_bedrooms,
    extract_price,
    normalize,
)

log = logging.getLogger(__name__)

# WhatsApp export line: "[7:33 pm, 03/08/2026] +966 50 000 2222: message"
_WA_LINE = re.compile(
    r"^\[?(?P<time>\d{1,2}:\d{2}\s*(?:[ap]\.?m\.?)?)\s*,?\s*"
    r"(?P<date>\d{1,2}/\d{1,2}/\d{2,4})\]?\s*"
    r"(?P<sender>[^:]{3,40}?):\s*(?P<body>.*)$",
    re.IGNORECASE,
)


def split_whatsapp_export(text: str) -> list[dict]:
    """
    Turn a raw WhatsApp export into individual messages.

    Multi-line messages are folded into the message that opened them.
    """
    messages: list[dict] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        m = _WA_LINE.match(line.strip())
        if m:
            messages.append({
                "sender": m.group("sender").strip(),
                "timestamp": f"{m.group('date')} {m.group('time')}".strip(),
                "body": m.group("body").strip(),
            })
        elif messages:
            messages[-1]["body"] += "\n" + line.strip()
        else:
            messages.append({"sender": "", "timestamp": "", "body": line.strip()})
    return messages


def detect_direction(text: str) -> Direction:
    """
    طلب (someone wants to buy) vs عرض (someone is selling).

    This matters more than it looks: matching a طلب against another طلب
    produces confident nonsense. Demand markers are checked first because
    "مطلوب أرض للبيع" contains both signals and is unambiguously demand.
    """
    n = normalize(text)
    if any(normalize(t) in n for t in DEMAND_TERMS):
        return Direction.DEMAND
    # A price + "للبيع" with no demand marker reads as an offer
    if re.search(r"للبيع|معروض|للايجار", n):
        return Direction.SUPPLY
    return Direction.UNKNOWN


def parse_message(text: str, sender: str = "", received_at: str = "") -> Requirement:
    """Extract a structured Requirement from one Arabic message."""
    req = Requirement(
        raw_text=text.strip(),
        sender=sender,
        received_at=received_at or datetime.now(timezone.utc).isoformat(),
        parsed_by="rules",
    )

    req.direction = detect_direction(text)
    req.property_type = detect_property_type(text)
    req.transaction = detect_transaction(text)

    # "مطلوب ارض 400م معي المشتري" states no transaction word, but a buyer is
    # a buyer. Leaving it UNKNOWN doubles every downstream query for a case
    # brokers never mean ambiguously.
    if req.transaction is Transaction.UNKNOWN and req.direction is Direction.DEMAND:
        req.transaction = Transaction.SALE
    req.city = detect_city(text)
    req.districts = detect_districts(text, req.city)

    req.area_min, req.area_max = extract_area(text)
    req.price_min, req.price_max = extract_price(text)
    req.bedrooms = extract_bedrooms(text)

    n = normalize(text)
    req.is_commercial = any(normalize(t) in n for t in COMMERCIAL_TERMS)
    req.cash_only = any(normalize(t) in n for t in CASH_TERMS)
    req.direct_only = any(normalize(t) in n for t in DIRECT_TERMS)

    req.notes = _collect_notes(text, req)
    req.confidence = _score_confidence(req)
    return req


def _collect_notes(text: str, req: Requirement) -> list[str]:
    """Human-readable flags a broker would want surfaced."""
    n = normalize(text)
    notes: list[str] = []

    if regions := detect_regions(text):
        notes.append("مناطق: " + "، ".join(regions))
    if req.cash_only:
        notes.append("كاش")
    if req.direct_only:
        notes.append("عروض مباشرة فقط")
    if re.search(r"صك\s*واحد|صك\s*موحد", n):
        notes.append("صك واحد مطلوب")
    if re.search(r"بنك\s*مدعوم|تمويل|دعم\s*سكني", n):
        notes.append("تمويل / بنك مدعوم")
    if re.search(r"عاجل|سريع|بسرعه", n):
        notes.append("عاجل")
    if re.search(r"امام\s*الحرم|مواجه\s*للحرم|اطلاله\s*على\s*الحرم", n):
        notes.append("إطلالة/مواجهة الحرم")
    if re.search(r"محطه|محطة\s*بنزين|تصريح\s*محطه", n):
        notes.append("صالحة كمحطة وقود")
    if re.search(r"شقتين\s*في\s*كل\s*دور|كل\s*دور\s*شقتين", n):
        notes.append("شقتين في كل دور")
    if re.search(r"شامل\s*العموله|شامل\s*العمولة", n):
        notes.append("السعر شامل العمولة")
    if re.search(r"تثمين", n):
        notes.append("مطلوب تثمين حديث")
    if re.search(r"خام", n):
        notes.append("أرض خام")

    # Multi-city requests: "الشرقيه مكة جدة الرياض"
    cities_hit = [c for c in ("الرياض", "جده", "مكه", "الدمام", "الخبر") if c in n]
    if len(cities_hit) > 1:
        notes.append("طلب متعدد المدن")

    return notes


def _score_confidence(req: Requirement) -> float:
    """
    How much of the message did we actually understand?

    Weighted by how much each field matters for matching. Below the
    configured threshold, the LLM fallback is worth its cost.
    """
    score = 0.0
    if req.property_type is not PropertyType.UNKNOWN:
        score += 0.30
    if req.transaction is not Transaction.UNKNOWN:
        score += 0.20
    if req.city:
        score += 0.20
    if req.districts:
        score += 0.10
    if req.area_min or req.area_max:
        score += 0.10
    if req.price_min or req.price_max:
        score += 0.10
    return round(min(score, 1.0), 3)


def parse_many(text: str) -> list[Requirement]:
    """Parse a whole WhatsApp export into Requirements."""
    out: list[Requirement] = []
    for msg in split_whatsapp_export(text):
        body = msg["body"].strip()
        if len(body) < 12:                       # greetings, "شكرا", stickers
            continue
        req = parse_message(body, msg["sender"], msg["timestamp"])
        if req.property_type is PropertyType.UNKNOWN and req.confidence < 0.25:
            log.debug("skipping non-property message: %.50s", body)
            continue
        out.append(req)
    return out
