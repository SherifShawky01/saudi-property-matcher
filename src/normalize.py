"""
Arabic text normalisation + domain vocabulary.

This module is the reason matching works at all. Broker messages are written
fast and informally: حي الرحمانيه (ه instead of ة), ٤٠٠ (Arabic-Indic digits),
"٦ الى ٧ مليون" (spelled multipliers). Portals write the canonical form.
Everything must be flattened to one representation before comparison.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Optional

from rapidfuzz import fuzz, process

from .models import PropertyType, Transaction

# --------------------------------------------------------------------------
# Character-level normalisation
# --------------------------------------------------------------------------

# Arabic-Indic and Eastern Arabic-Indic digits -> ASCII
_DIGIT_MAP = {ord(c): str(i) for i, c in enumerate("٠١٢٣٤٥٦٧٨٩")}
_DIGIT_MAP.update({ord(c): str(i) for i, c in enumerate("۰۱۲۳۴۵۶۷۸۹")})

# Diacritics (tashkeel) and tatweel
_TASHKEEL = re.compile(r"[ؐ-ًؚ-ٰٟۖ-ۭـ]")

_LETTER_MAP = {
    "أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا",
    "ة": "ه",          # ta marbuta -> ha  (الرحمانية == الرحمانيه)
    "ى": "ي", "ئ": "ي",
    "ؤ": "و",
}

_EMOJI = re.compile(
    "[" "\U0001F300-\U0001FAFF" "\U00002600-\U000027BF" "\U0001F1E6-\U0001F1FF"
    "\U00002190-\U000021FF" "\U00002B00-\U00002BFF" "️" "]+",
    flags=re.UNICODE,
)


def normalize(text: str) -> str:
    """Flatten Arabic text to a comparable canonical form."""
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", text)
    text = text.translate(_DIGIT_MAP)
    text = _TASHKEEL.sub("", text)
    for src, dst in _LETTER_MAP.items():
        text = text.replace(src, dst)
    text = _EMOJI.sub(" ", text)
    text = re.sub(r"[^\w\s؀-ۿ.]", " ", text)
    return re.sub(r"\s+", " ", text).strip().lower()


def strip_prefix(name: str) -> str:
    """Drop leading حي / ال so 'حي الرحمانية' == 'الرحمانية' == 'رحمانية'."""
    n = normalize(name)
    n = re.sub(r"^(حي|ضاحيه|مخطط)\s+", "", n)
    n = re.sub(r"^ال", "", n)
    return n.strip()


# --------------------------------------------------------------------------
# Domain vocabulary
# --------------------------------------------------------------------------

PROPERTY_TYPE_TERMS: dict[PropertyType, list[str]] = {
    PropertyType.LAND:       ["ارض", "اراضي", "قطعه ارض", "خام", "بلك"],
    PropertyType.APARTMENT:  ["شقه", "شقق", "دوبلكس سكني", "ستوديو"],
    PropertyType.VILLA:      ["فيلا", "فلل", "فله", "قصر", "دوبلكس"],
    PropertyType.BUILDING:   ["عماره", "عمائر", "برج", "مجمع سكني"],
    PropertyType.FLOOR:      ["دور", "ادوار", "شقة دور"],
    PropertyType.SHOP:       ["محل", "محلات", "معرض"],
    PropertyType.OFFICE:     ["مكتب", "مكاتب", "مكتب تجاري"],
    PropertyType.HOTEL:      ["فندق", "فنادق", "شقق فندقيه"],
    PropertyType.REST_HOUSE: ["استراحه", "استراحات"],
    PropertyType.FARM:       ["مزرعه", "مزارع"],
}

# Longer terms first so "مكتب تجاري" wins over "مكتب"
_TYPE_LOOKUP: list[tuple[str, PropertyType]] = sorted(
    ((normalize(t), pt) for pt, terms in PROPERTY_TYPE_TERMS.items() for t in terms),
    key=lambda x: -len(x[0]),
)

RENT_TERMS = ["ايجار", "للايجار", "اجار", "للاجار", "تاجير", "سنوي", "شهري"]
SALE_TERMS = ["بيع", "للبيع", "شراء", "تمليك", "شراءه"]

DEMAND_TERMS = ["مطلوب", "احتاج", "ابحث", "اريد", "ابي", "طلب", "معي المشتري",
                "معي مشتري", "معي العميل", "لدي مشتري"]
SUPPLY_TERMS = ["للبيع", "معروض", "عرض", "متاح", "يوجد لدينا", "للايجار"]

COMMERCIAL_TERMS = ["تجاري", "تجاريه", "استثمار", "استثماري", "محطه", "مكتب"]
CASH_TERMS = ["كاش", "نقدا", "نقد"]
DIRECT_TERMS = ["مباشر", "مباشره", "من المالك", "بدون وسيط", "بدون سعي"]

# Saudi cities (canonical -> aliases)
CITIES: dict[str, list[str]] = {
    "الرياض":          ["الرياض", "رياض"],
    "جدة":             ["جده", "جدة"],
    "مكة المكرمة":     ["مكه", "مكة", "مكه المكرمه", "ام القرى"],
    "المدينة المنورة": ["المدينه", "المدينه المنوره", "طيبه"],
    "الدمام":          ["الدمام", "دمام"],
    "الخبر":           ["الخبر", "خبر"],
    "الظهران":         ["الظهران"],
    "الطائف":          ["الطائف", "طائف"],
    "بريدة":           ["بريده", "بريدة"],
    "عنيزة":           ["عنيزه"],
    "أبها":            ["ابها"],
    "خميس مشيط":       ["خميس مشيط", "خميس"],
    "تبوك":            ["تبوك"],
    "حائل":            ["حائل"],
    "جازان":           ["جازان", "جيزان"],
    "نجران":           ["نجران"],
    "الجبيل":          ["الجبيل"],
    "ينبع":            ["ينبع"],
    "الأحساء":         ["الاحساء", "الهفوف", "المبرز"],
    "القطيف":          ["القطيف"],
    "الخرج":           ["الخرج"],
}

# Region words that appear in messages but are not cities
REGIONS: dict[str, list[str]] = {
    "المنطقة الشرقية": ["الشرقيه", "المنطقه الشرقيه"],
    "منطقة مكة":       ["منطقه مكه"],
    "منطقة الرياض":    ["منطقه الرياض"],
}

_CITY_LOOKUP: dict[str, str] = {
    normalize(alias): canon for canon, aliases in CITIES.items() for alias in aliases
}
_REGION_LOOKUP: dict[str, str] = {
    normalize(alias): canon for canon, aliases in REGIONS.items() for alias in aliases
}

# Districts seen in real broker traffic. Used as an extraction gazetteer:
# a token that matches one of these is confidently a district.
KNOWN_DISTRICTS: dict[str, list[str]] = {
    "جدة": [
        "الرحمانية", "السلامة", "الشاطئ", "الروضة", "النعيم", "الصفا", "المروة",
        "النهضة", "الزهراء", "السامر", "المرجان", "أبحر الشمالية", "أبحر الجنوبية",
        "الصواري", "البساتين", "الحمراء", "الأندلس", "السعادة", "الفيصلية",
        "بريمان", "الواحة", "الخالدية", "المحمدية", "الشرفية", "الربوة", "البوادي",
    ],
    "الرياض": [
        "الرحمانية", "النرجس", "الياسمين", "الملقا", "القيروان", "العارض", "الصحافة",
        "حطين", "الربيع", "النخيل", "المروج", "الضباط", "العليا", "السليمانية",
        "المصيف", "الوادي", "إشبيلية", "الرمال", "قرطبة", "المونسية", "الحمراء",
        "المهدية", "ظهرة لبن", "العقيق", "الخير", "المشرق", "عريض", "الحزم",
        "السعادة", "الفيحاء", "التعاون", "الازدهار", "الملك فهد", "المعذر",
    ],
    "مكة المكرمة": [
        "الشرائع", "العزيزية", "النسيم", "الخالدية", "الششة", "العوالي",
        "الرصيفة", "بطحاء قريش", "المسفلة", "أجياد", "الزاهر", "النوارية",
    ],
    "المدينة المنورة": [
        "العزيزية", "الدفاع", "الملك فهد", "شوران", "الرانوناء", "العيون", "قباء",
    ],
    "الدمام": [
        "الفرسان", "الشاطئ", "الفيصلية", "النور", "الجامعيين", "الريان", "السيف",
    ],
    "الخبر": [
        "العليا", "الحمراء", "اللؤلؤ", "الصواري", "العقربية", "الراكة", "الثقبة",
    ],
}

_ALL_DISTRICTS: list[str] = sorted({d for ds in KNOWN_DISTRICTS.values() for d in ds})
_DISTRICT_INDEX: dict[str, str] = {strip_prefix(d): d for d in _ALL_DISTRICTS}


# --------------------------------------------------------------------------
# Extractors
# --------------------------------------------------------------------------

# NOTE: every pattern below runs against normalize()d text, so it must be
# written in the NORMALISED alphabet. normalize() folds ى->ي and ة->ه, which
# means "الى" is "الي" and "مساحة" is "مساحه" by the time a regex sees them.
# Getting this wrong fails silently and is the single easiest bug to introduce
# in this file.
_TO = r"(?:الي|إلى|الى|-|حتى|حتي|ل)"      # "to" in a range, post-normalisation


def detect_property_type(text: str) -> PropertyType:
    """
    Pick the type mentioned FIRST, not the longest match.

    "مطلوب ارض تجاريه او محلات تجاريه" is a request for land, with shops as
    the fallback. Length-first ordering would return شop and silently invert
    the broker's intent.
    """
    n = normalize(text)
    best: Optional[tuple[int, int, PropertyType]] = None
    for term, ptype in _TYPE_LOOKUP:
        m = re.search(rf"(?<![\w؀-ۿ]){re.escape(term)}", n)
        if m:
            cand = (m.start(), -len(term), ptype)
            if best is None or cand[:2] < best[:2]:
                best = cand
    return best[2] if best else PropertyType.UNKNOWN


def detect_transaction(text: str) -> Transaction:
    """
    Careful: 'مطلوب أرض للبيع' means the buyer wants to BUY a property that is
    for sale -> SALE. 'مطلوب محلات إيجار' -> RENT. Rent terms are the stronger
    signal because 'بيع' also appears generically.
    """
    n = normalize(text)
    has_rent = any(t in n for t in map(normalize, RENT_TERMS))
    has_sale = any(t in n for t in map(normalize, SALE_TERMS))
    if has_rent and not has_sale:
        return Transaction.RENT
    if has_rent and has_sale:
        # "بيع او استثمار ... اجار" -> whichever appears first wins
        first_rent = min((n.find(normalize(t)) for t in RENT_TERMS if normalize(t) in n), default=10**9)
        first_sale = min((n.find(normalize(t)) for t in SALE_TERMS if normalize(t) in n), default=10**9)
        return Transaction.RENT if first_rent < first_sale else Transaction.SALE
    if has_sale:
        return Transaction.SALE
    return Transaction.UNKNOWN


def detect_city(text: str) -> str:
    n = normalize(text)
    best, best_pos = "", 10**9
    for alias, canon in _CITY_LOOKUP.items():
        pos = n.find(alias)
        if pos != -1 and pos < best_pos:
            best, best_pos = canon, pos
    return best


def detect_regions(text: str) -> list[str]:
    n = normalize(text)
    return [canon for alias, canon in _REGION_LOOKUP.items() if alias in n]


def detect_districts(text: str, city: str = "", fuzzy_cutoff: int = 88) -> list[str]:
    """
    Pull district names out of free text.

    Two passes:
      1. explicit 'حي X' mentions  -> trusted, even if X is unknown to us
      2. gazetteer hits anywhere in the text (fuzzy, to survive typos)
    """
    n = normalize(text)
    found: list[str] = []

    # Pass 1 - explicit "حي كذا" / "احياء كذا"
    for m in re.finditer(r"(?:حي|احياء|ضاحيه)\s+([؀-ۿ]+(?:\s+[؀-ۿ]+)?)", n):
        cand = m.group(1).strip()
        canon = _resolve_district(cand, fuzzy_cutoff)
        if canon and canon not in found:
            found.append(canon)

    # Pass 2 - gazetteer scan, restricted to the city when we know it.
    # strip_prefix() removed the leading "ال", so the pattern has to allow it
    # back optionally: the text says "الرحمانيه" while the key is "رحمانيه",
    # and a bare lookbehind would see the "ل" and refuse to match.
    pool = KNOWN_DISTRICTS.get(city, _ALL_DISTRICTS) if city else _ALL_DISTRICTS
    for d in pool:
        key = strip_prefix(d)
        if len(key) < 3:
            continue
        if re.search(rf"(?<![\w؀-ۿ])(?:ال)?{re.escape(key)}(?![\w؀-ۿ])", n):
            if d not in found:
                found.append(d)

    return found


# "احياء وسط جدة" names a SIDE of a city, not a district. Left unfiltered these
# leak into districts[] and then score against every listing's real district.
_TERRITORY_WORDS = {"وسط", "شمال", "جنوب", "شرق", "غرب", "شمالي", "جنوبي",
                    "شرقي", "غربي", "اطراف", "ضواحي"}


def _resolve_district(candidate: str, cutoff: int = 88) -> Optional[str]:
    """Map a raw token to a canonical district, tolerating spelling drift."""
    key = strip_prefix(candidate)
    if len(key) < 3:
        return None

    # Reject compass/city phrases outright
    tokens = key.split()
    if tokens and tokens[0] in _TERRITORY_WORDS:
        return None
    if any(normalize(t) in _CITY_LOOKUP for t in tokens):
        return None

    if key in _DISTRICT_INDEX:
        return _DISTRICT_INDEX[key]
    hit = process.extractOne(key, list(_DISTRICT_INDEX.keys()), scorer=fuzz.WRatio,
                             score_cutoff=cutoff)
    if hit:
        return _DISTRICT_INDEX[hit[0]]
    # Unknown but explicitly flagged as a حي - keep the raw form rather than drop it
    return candidate.strip()


def district_similarity(a: str, b: str) -> float:
    """0..1 similarity between two district names."""
    if not a or not b:
        return 0.0
    ka, kb = strip_prefix(a), strip_prefix(b)
    if ka == kb:
        return 1.0
    return fuzz.WRatio(ka, kb) / 100.0


# --------------------------------------------------------------------------
# Numbers: areas and money
# --------------------------------------------------------------------------

_MULTIPLIERS = [
    (r"مليار|بليون", 1_000_000_000),
    (r"مليون|ملايين", 1_000_000),
    (r"الف|آلاف|الاف", 1_000),
]


def _apply_multiplier(value: float, tail: str) -> float:
    for pattern, mult in _MULTIPLIERS:
        if re.search(pattern, tail):
            return value * mult
    return value


def parse_number(token: str) -> Optional[float]:
    t = normalize(token).replace(",", "")
    m = re.search(r"\d+(?:\.\d+)?", t)
    return float(m.group()) if m else None


def extract_area(text: str) -> tuple[Optional[float], Optional[float]]:
    """
    Return (area_min, area_max) in sqm.

    Handles:
      "مساحه 400 متر"            -> (400, 400)
      "لا تقل مساحتها عن 750م"    -> (750, None)
      "مساحه 600م الى 1200م"      -> (600, 1200)
      "مساحة عشرة ألاف وثلاثمائة" -> best effort, may return None
    """
    n = normalize(text)

    # Strip money spans first, so "فوق 100 مليون ريال" can never be read as
    # a 100 m2 plot. Areas and prices share digit shapes; only context separates them.
    n = re.sub(r"\d[\d.]*\s*(?:مليار|مليون|الف|آلاف|الاف|ريال|ر\.?س)", " ", n)

    # Range: "600م الى 1200م" / "من 600 الى 1200"
    rng = re.search(
        rf"(\d[\d.]*)\s*(?:م|متر|م2|م²|مربع)?\s*{_TO}\s*(\d[\d.]*)\s*(?:م|متر|م2|م²|مربع)",
        n,
    )
    if rng:
        lo, hi = float(rng.group(1)), float(rng.group(2))
        return (min(lo, hi), max(lo, hi))

    # Minimum: "لا تقل عن 750" / "اكثر من 750" / "من 750 فوق"
    mn = re.search(
        r"(?:لا\s*تقل|لاتقل|اكثر\s*من|فوق|بحد\s*ادنى|ابتداء\s*من)\D{0,15}?(\d[\d.]*)\s*(?:م|متر|م2|م²)?",
        n,
    )
    if mn:
        return (float(mn.group(1)), None)

    # Maximum: "لا تزيد عن 500" / "اقل من 500"
    mx = re.search(r"(?:لا\s*تزيد|اقل\s*من|بحد\s*اقصى)\D{0,15}?(\d[\d.]*)\s*(?:م|متر|م2|م²)?", n)
    if mx:
        return (None, float(mx.group(1)))

    # Exact: "مساحه 400 متر" / "400م" / "مساحة: 400"
    ex = re.search(r"(?:مساحه|مساحتها|المساحه)\D{0,10}?(\d[\d.]*)", n)
    if not ex:
        ex = re.search(r"(\d{2,6}(?:\.\d+)?)\s*(?:م2|م²|متر\s*مربع|متر|م)(?![\w؀-ۿ])", n)
    if ex:
        v = float(ex.group(1))
        if 20 <= v <= 5_000_000:       # sanity: reject phone numbers / years
            return (v, v)

    return (None, None)


# Brokers write small quantities as words: "من ستة الى ٧ مليون".
_SPELLED = {
    "واحد": 1, "اثنين": 2, "اثنان": 2, "ثلاثه": 3, "ثلاث": 3, "اربعه": 4,
    "اربع": 4, "خمسه": 5, "خمس": 5, "سته": 6, "ست": 6, "سبعه": 7, "سبع": 7,
    "ثمانيه": 8, "ثمان": 8, "تسعه": 9, "تسع": 9, "عشره": 10, "عشر": 10,
}
_SPELLED_RE = "|".join(sorted(_SPELLED, key=len, reverse=True))

_SCALE = r"(مليار|مليون|الف|آلاف|الاف)"

# A quantity is digits or a spelled numeral, optionally scaled.
_QTY = rf"(?:(\d[\d.]*)|({_SPELLED_RE}))\s*{_SCALE}?"

# "الحد مليار" carries no number at all - the scale word IS the amount.
_QTY_BARE = rf"()(){_SCALE}"

# Try the numbered form first, then the bare-multiplier form.
_QTY_ANY = rf"(?:{_QTY}|{_QTY_BARE})"


def _qty_value(digits: Optional[str], word: Optional[str],
               scale: Optional[str], fallback_scale: str = "") -> Optional[float]:
    """Resolve one quantity match into SAR."""
    if digits:
        base = float(digits)
    elif word:
        base = float(_SPELLED[word])
    elif scale:
        base = 1.0                      # "مليار" on its own means one billion
    else:
        return None
    return _apply_multiplier(base, scale or fallback_scale)


def _qty_from(match: re.Match) -> Optional[float]:
    """Collapse the two alternative quantity forms into one value."""
    g = match.groups()
    # groups are (d1, w1, s1) from _QTY then (d2, w2, s2) from _QTY_BARE
    tail = g[-6:]
    d1, w1, s1, d2, w2, s2 = tail
    return _qty_value(d1 or d2 or None, w1 or w2 or None, s1 or s2 or None)


def extract_price(text: str) -> tuple[Optional[float], Optional[float]]:
    """
    Return (price_min, price_max) in SAR.

    Handles:
      "الحد مليار كاش"              -> (None, 1_000_000_000)
      "حده من ستة الى ٧ مليون"      -> (6_000_000, 7_000_000)
      "حدود ٤١٠ الف"                -> (369k, 451k)   'حدود' == approximately
      "قيمتها فوق ١٠٠ مليون"        -> (100_000_000, None)

    Implementation note: an earlier version used one regex with every group
    optional and a lazy \\D{0,12}? gap. That happily matched the empty string
    right after the keyword and returned None for everything. Each shape now
    gets its own anchored pattern.
    """
    n = normalize(text)

    # 1. Range: "من ستة الى ٧ مليون" - the multiplier usually sits on the
    #    second number only and applies to both.
    rng = re.search(rf"{_QTY}\s*{_TO}\s*{_QTY}", n)
    if rng:
        d1, w1, s1, d2, w2, s2 = rng.groups()
        shared = s2 or s1 or ""
        lo = _qty_value(d1, w1, s1, shared)
        hi = _qty_value(d2, w2, s2, shared)
        if lo is not None and hi is not None and max(lo, hi) >= 1000:
            return (min(lo, hi), max(lo, hi))

    # 2. Approximate: "حدود ٤١٠ الف" -> a +/-10% band, not a hard ceiling.
    approx = re.search(rf"(?:حدود|بحدود|تقريبا|حوالي)\s*{_QTY_ANY}", n)
    if approx:
        val = _qty_from(approx)
        if val and val >= 1000:
            return (val * 0.9, val * 1.1)

    # 3. Ceiling: "الحد مليار" / "حده 7 مليون" / "ميزانيه 500 الف"
    cap = re.search(
        rf"(?:الحد|حده|حدها|ميزانيه|لا\s*يتجاوز|سقف|بحد\s*اقصى)\s*(?:من\s*)?{_QTY_ANY}", n)
    if cap:
        val = _qty_from(cap)
        if val and val >= 1000:
            return (None, val)

    # 4. Floor: "فوق ١٠٠ مليون" / "اكثر من مليون"
    flr = re.search(rf"(?:فوق|اكثر\s*من|يزيد\s*عن|لا\s*تقل\s*عن)\s*{_QTY_ANY}", n)
    if flr:
        val = _qty_from(flr)
        if val and val >= 1000:
            return (val, None)

    return (None, None)


def extract_bedrooms(text: str) -> Optional[int]:
    n = normalize(text)
    m = re.search(r"(\d+)\s*(?:غرف|غرفه|غرفة|غرف\s*نوم)", n)
    if m:
        v = int(m.group(1))
        return v if 1 <= v <= 15 else None
    words = {"غرفتين": 2, "ثلاث": 3, "اربع": 4, "خمس": 5, "ست": 6}
    for w, v in words.items():
        if re.search(rf"{w}\s*غرف", n):
            return v
    return None
