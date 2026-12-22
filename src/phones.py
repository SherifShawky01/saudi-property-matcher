"""
Saudi mobile numbers that advertisers typed into their own ad text.

Scope, deliberately narrow: this reads numbers the advertiser published in the
listing body. Measured on a real crawl, 62 of 671 Aqar listings (~9%) contain
one; Wasalt strips them from its payload entirely.

It does NOT touch the login-gated numbers. Both portals hide the real contact
behind "الرقم يظهر عند الضغط على اتصال" precisely to stop bulk collection, and
that gate is respected - `phone_manual` exists so a broker can paste the number
for a listing they actually opened, one at a time, for a buyer they actually
have.

PDPL note: a number in an ad is published for enquiries about that property.
Using it to call about that property is the purpose it was published for.
Accumulating these into a marketing list is a different activity with a
different legal basis, and this module is not a licence for it.
"""

from __future__ import annotations

import re
from typing import Optional

# Arabic-Indic digits appear in ad text as often as ASCII
_DIGITS = {ord(c): str(i) for i, c in enumerate("٠١٢٣٤٥٦٧٨٩")}
_DIGITS.update({ord(c): str(i) for i, c in enumerate("۰۱۲۳۴۵۶۷۸۹")})

# Separators brokers scatter through numbers: 05 0123 4567, ٠٥٠-١٢٣-٤٥٦٧
_SEP = r"[\s\-\. ]*"
_D = rf"[0-9]{_SEP}"

_PATTERNS = [
    re.compile(rf"(?<![0-9])\+?966{_SEP}5{_SEP}(?:{_D}){{8}}"),   # +966 5x xxx xxxx
    re.compile(rf"(?<![0-9])00966{_SEP}5{_SEP}(?:{_D}){{8}}"),    # 00966 5x ...
    re.compile(rf"(?<![0-9])05{_SEP}(?:{_D}){{8}}"),              # 05x xxx xxxx
]

# Things shaped like phones that are not phones
_REDACTED = "الرقم يظهر"


def _clean(raw: str) -> Optional[str]:
    """Normalise a match to 05XXXXXXXX, or None if it is not a valid mobile."""
    digits = re.sub(r"\D", "", raw.translate(_DIGITS))

    if digits.startswith("00966"):
        digits = digits[5:]
    elif digits.startswith("966"):
        digits = digits[3:]

    if digits.startswith("5") and len(digits) == 9:
        digits = "0" + digits

    # Saudi mobile: 05 followed by 8 digits, second digit 0/3/4/5/6/7/8/9
    if re.fullmatch(r"05[0-9]{8}", digits) and digits[2] in "0345678 9".replace(" ", ""):
        return digits
    return None


def extract(text: str) -> list[str]:
    """Every distinct Saudi mobile number written into the given text."""
    if not text or _REDACTED in text:
        return []
    found: list[str] = []
    normalised = text.translate(_DIGITS)
    for pat in _PATTERNS:
        for m in pat.finditer(normalised):
            num = _clean(m.group())
            if num and num not in found:
                found.append(num)
    return found


def first(text: str) -> str:
    """The first usable number, or empty string."""
    hits = extract(text)
    return hits[0] if hits else ""


def whatsapp_link(number: str) -> str:
    """wa.me link for a normalised 05XXXXXXXX number."""
    if not re.fullmatch(r"05[0-9]{8}", number or ""):
        return ""
    return f"https://wa.me/966{number[1:]}"
