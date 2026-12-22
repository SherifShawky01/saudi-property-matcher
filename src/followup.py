"""
A طلب assembled over several messages.

The parser reads one message. A conversation does not work that way:

    12:44  👤  الرياض
    12:44  🤖  تمام، الرياض. وش نوع العقار المطلوب؟
    12:44  👤  شقة
    12:45  🤖  [search]  ... 3 apartments in جدة and أبها, all scoring 60%

The second message parses to `type=apartment, city=""`, the city from thirty
seconds earlier is gone, and a city-less search returns the whole country -
which is exactly how someone asking about الرياض gets offered جدة. The listings
were not wrong; the request was.

So each contact keeps the طلب they are building. A new message is merged over
it: anything the new message states wins, anything it leaves out is inherited.
That makes "شقة" after "الرياض" mean apartment-in-Riyadh, and a later "خلاص
بجدة" move the search to Jeddah rather than adding a second city.

Two guards:

  * Merged state expires (`ttl_minutes`). Someone returning tomorrow is
    starting a new search, not continuing yesterday's.
  * `ready()` refuses to search on a type with no location at all. A
    nationwide sweep is not a helpful answer, it is noise with a score
    attached - asking "في أي مدينة؟" is both cheaper and more useful.
"""

from __future__ import annotations

import copy
import logging
import time
from typing import Optional

from .models import Direction, PropertyType, Requirement, Transaction

log = logging.getLogger(__name__)

# Fields where "unset" is unambiguous, so a new message that omits them
# inherits the running value.
_SCALARS = ("area_min", "area_max", "price_min", "price_max", "bedrooms")
_FLAGS = ("is_commercial", "cash_only", "direct_only")


def merge(base: Requirement, new: Requirement) -> Requirement:
    """
    `new` wins wherever it says something; `base` fills the rest.

    Returns a new Requirement - the running state is never mutated in place,
    so a failed turn cannot leave half-merged state behind.
    """
    out = copy.deepcopy(base)

    if new.direction is not Direction.UNKNOWN:
        out.direction = new.direction
    if new.property_type is not PropertyType.UNKNOWN:
        out.property_type = new.property_type
    if new.transaction is not Transaction.UNKNOWN:
        out.transaction = new.transaction

    if new.city:
        out.city = new.city
        # A new city with no district named means the old district belonged to
        # the old city. Carrying "الرحمانية" from Riyadh into a Jeddah search
        # produces a district filter that matches nothing, or worse, matches a
        # same-named district in the wrong city.
        if not new.districts:
            out.districts = []
    if new.districts:
        out.districts = list(new.districts)

    for field in _SCALARS:
        value = getattr(new, field)
        if value is not None:
            setattr(out, field, value)

    for field in _FLAGS:
        if getattr(new, field):
            setattr(out, field, True)

    for note in new.notes:
        if note not in out.notes:
            out.notes.append(note)

    # Keep the whole ask as the request text, so the reply quotes what the
    # person actually asked for rather than the last word they typed.
    parts = [p for p in (base.raw_text.strip(), new.raw_text.strip()) if p]
    out.raw_text = " + ".join(parts)[-500:]
    out.sender = new.sender or base.sender
    out.received_at = new.received_at or base.received_at
    out.confidence = max(base.confidence, new.confidence)
    out.parsed_by = new.parsed_by
    return out


def ready(req: Requirement) -> bool:
    """
    Enough to run a search that means something.

    A property type with no city and no district is a nationwide query; the
    matcher will happily score whatever comes back, which is how a Riyadh
    request gets answered with Abha listings.
    """
    return (req.property_type is not PropertyType.UNKNOWN
            and bool(req.city or req.districts))


def missing(req: Requirement) -> list[str]:
    """What to ask for next, most useful first."""
    gaps = []
    if req.property_type is PropertyType.UNKNOWN:
        gaps.append("نوع العقار")
    if not (req.city or req.districts):
        gaps.append("المدينة")
    return gaps


class RequirementMemory:
    """Per-contact طلب being assembled, with a time-to-live."""

    def __init__(self, ttl_minutes: int = 30):
        self.ttl = ttl_minutes * 60
        self._state: dict[str, tuple[Requirement, float]] = {}

    def update(self, contact: str, new: Requirement) -> Requirement:
        """Merge `new` into what this contact was already asking for."""
        if not contact:
            return new

        previous = self._state.get(contact)
        if previous and (time.monotonic() - previous[1]) <= self.ttl:
            merged = merge(previous[0], new)
        else:
            merged = new

        self._state[contact] = (merged, time.monotonic())
        return merged

    def forget(self, contact: str) -> None:
        self._state.pop(contact, None)

    def peek(self, contact: str) -> Optional[Requirement]:
        entry = self._state.get(contact)
        if not entry or (time.monotonic() - entry[1]) > self.ttl:
            return None
        return entry[0]
