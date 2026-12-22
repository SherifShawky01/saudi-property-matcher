"""
Smart Matching Engine - محرك المطابقة الذكية

Two stages:

  1. Hard filters. A طلب for أرض must never surface a شقة, and a buyer in
     جدة must never see الرياض. These are disqualifying, not penalised -
     a broker who gets one wrong-city match stops trusting the whole feed.

  2. Weighted soft score over district / area / price / extras, each
     returning graded credit rather than a boolean, so a 380م plot still
     ranks against a 400م request instead of vanishing.

Every score carries a `reasons` list in Arabic so the broker can see *why*
something matched instead of being handed an opaque number.
"""

from __future__ import annotations

import logging
from typing import Optional

from .models import Listing, Match, PropertyType, Requirement, Transaction
from .normalize import district_similarity, normalize

log = logging.getLogger(__name__)


class MatchingEngine:
    def __init__(self, cfg: dict):
        m = cfg["matching"]
        self.hard = m["hard_filters"]
        self.w = m["weights"]
        self.area_tol = m.get("area_tolerance_pct", 25) / 100.0
        self.price_tol = m.get("price_tolerance_pct", 15) / 100.0
        self.min_score = m.get("min_score", 0.55)
        self.max_results = m.get("max_results_per_request", 10)
        self.district_floor = m.get("district_min_similarity", 0.85)

    # ------------------------------------------------------------------
    # public API
    # ------------------------------------------------------------------

    def match(self, req: Requirement, listings: list[Listing]) -> list[Match]:
        """Score a requirement against a pool of listings, best first."""
        results: list[Match] = []

        for lst in listings:
            if not self._passes_hard_filters(req, lst):
                continue

            breakdown, reasons = self._soft_score(req, lst)
            score = sum(self.w[k] * v for k, v in breakdown.items())

            if score >= self.min_score:
                results.append(Match(
                    requirement_uid=req.uid,
                    listing=lst,
                    score=score,
                    breakdown=breakdown,
                    reasons=reasons,
                ))

        results.sort(key=lambda m: m.score, reverse=True)
        return results[: self.max_results]

    # ------------------------------------------------------------------
    # stage 1 - disqualifiers
    # ------------------------------------------------------------------

    def _passes_hard_filters(self, req: Requirement, lst: Listing) -> bool:
        if self.hard.get("property_type", True):
            if (req.property_type is not PropertyType.UNKNOWN
                    and lst.property_type is not PropertyType.UNKNOWN
                    and req.property_type != lst.property_type):
                return False

        if self.hard.get("transaction", True):
            if (req.transaction is not Transaction.UNKNOWN
                    and lst.transaction is not Transaction.UNKNOWN
                    and req.transaction != lst.transaction):
                return False

        if self.hard.get("city", True) and req.city and lst.city:
            if normalize(req.city) not in normalize(lst.city) and \
               normalize(lst.city) not in normalize(req.city):
                return False

        # A hard area floor is a real constraint ("لا تقل عن 750م"), not a
        # preference - respect it strictly, with a small tolerance for
        # rounding in the source data.
        if req.area_min and lst.area_sqm and lst.area_sqm < req.area_min * 0.90:
            return False
        if req.area_max and lst.area_sqm and lst.area_sqm > req.area_max * 1.35:
            return False

        # Budget: a listing far above the stated ceiling wastes the broker's time.
        if req.price_max and lst.price and lst.price > req.price_max * (1 + self.price_tol):
            return False

        # District is effectively a hard constraint once the broker names one.
        # Location is the least substitutable attribute in real estate: a
        # correctly priced plot in the wrong حي is not a near miss, it is noise.
        #
        # The threshold is high on purpose. normalize() already folds the real
        # spelling variants (الرحمانية/الرحمانيه, الشاطئ/الشاطي) to an exact
        # 1.00, so anything scoring below ~0.85 is a genuinely different
        # district, not a typo. Measured: النهضة vs النزهة scores 0.75 - two
        # real, distinct Jeddah districts that a looser gate happily paired.
        if req.districts and lst.district:
            best = max(district_similarity(d, lst.district) for d in req.districts)
            if best < self.district_floor:
                in_territory = lst.territory and any(
                    normalize(d) in normalize(lst.territory) for d in req.districts)
                if not in_territory:
                    return False

        return True

    # ------------------------------------------------------------------
    # stage 2 - graded scoring
    # ------------------------------------------------------------------

    def _soft_score(self, req: Requirement, lst: Listing) -> tuple[dict, list[str]]:
        reasons: list[str] = []
        breakdown = {
            "district": self._score_district(req, lst, reasons),
            "area":     self._score_area(req, lst, reasons),
            "price":    self._score_price(req, lst, reasons),
            "extras":   self._score_extras(req, lst, reasons),
        }
        return breakdown, reasons

    def _score_district(self, req: Requirement, lst: Listing, reasons: list[str]) -> float:
        if not req.districts:
            return 0.6                       # no preference stated - neutral
        if not lst.district:
            return 0.3

        best, best_name = 0.0, ""
        for wanted in req.districts:
            sim = district_similarity(wanted, lst.district)
            if sim > best:
                best, best_name = sim, wanted

        # The territory field ("شمال جدة") satisfies requests phrased that way
        if best < 0.8 and lst.territory:
            for wanted in req.districts:
                if normalize(wanted) in normalize(lst.territory):
                    best, best_name = max(best, 0.75), wanted

        if best >= 0.95:
            reasons.append(f"الحي مطابق: {lst.district}")
        elif best >= 0.80:
            reasons.append(f"الحي قريب من المطلوب ({best_name} ≈ {lst.district})")
        return best

    def _score_area(self, req: Requirement, lst: Listing, reasons: list[str]) -> float:
        if lst.area_sqm is None:
            return 0.3
        if not req.area_min and not req.area_max:
            return 0.6

        lo = req.area_min or 0.0
        hi = req.area_max or float("inf")

        if lo <= lst.area_sqm <= hi:
            reasons.append(f"المساحة مطابقة: {lst.area_sqm:.0f}م²")
            return 1.0

        # Graded decay outside the band
        target = lo if lst.area_sqm < lo else hi
        if target in (0.0, float("inf")):
            return 0.6
        drift = abs(lst.area_sqm - target) / target
        if drift <= self.area_tol:
            reasons.append(f"المساحة قريبة: {lst.area_sqm:.0f}م² (المطلوب {target:.0f}م²)")
            return 1.0 - (drift / self.area_tol) * 0.5
        return max(0.0, 0.5 - (drift - self.area_tol))

    def _score_price(self, req: Requirement, lst: Listing, reasons: list[str]) -> float:
        if lst.price is None:
            return 0.3
        if not req.price_min and not req.price_max:
            return 0.6

        lo = req.price_min or 0.0
        hi = req.price_max or float("inf")

        if lo <= lst.price <= hi:
            reasons.append(f"السعر ضمن الميزانية: {lst.price:,.0f} ريال")
            return 1.0

        if lst.price < lo:
            # Under budget is a mild mismatch, not a failure
            drift = (lo - lst.price) / lo
            return max(0.55, 1.0 - drift)

        drift = (lst.price - hi) / hi
        if drift <= self.price_tol:
            reasons.append(f"السعر أعلى قليلاً من الميزانية (+{drift*100:.0f}%)")
            return 1.0 - (drift / self.price_tol) * 0.6
        return 0.0

    def _score_extras(self, req: Requirement, lst: Listing, reasons: list[str]) -> float:
        score, checks = 0.0, 0

        if req.is_commercial:
            checks += 1
            if lst.is_commercial or "تجاري" in (lst.title + lst.description):
                score += 1.0
                reasons.append("عقار تجاري")

        if req.bedrooms and lst.bedrooms:
            checks += 1
            diff = abs(req.bedrooms - lst.bedrooms)
            score += 1.0 if diff == 0 else 0.5 if diff == 1 else 0.0
            if diff == 0:
                reasons.append(f"عدد الغرف مطابق: {lst.bedrooms}")

        if req.direct_only:
            checks += 1
            text = normalize(lst.title + " " + lst.description)
            if "من المالك" in text or "مباشره" in text or "بدون سعي" in text:
                score += 1.0
                reasons.append("من المالك مباشرة")
            else:
                score += 0.5          # unknown, not disqualifying

        return (score / checks) if checks else 0.6


def summarize(req: Requirement, matches: list[Match]) -> str:
    """Broker-facing Arabic summary - the payload for the WhatsApp alert."""
    lines: list[str] = []
    lines.append("=" * 60)
    lines.append(f"الطلب: {req.raw_text.strip()[:150]}")

    meta = []
    if req.property_type is not PropertyType.UNKNOWN:
        meta.append(f"النوع={req.property_type.value}")
    if req.transaction is not Transaction.UNKNOWN:
        meta.append(f"العملية={req.transaction.value}")
    if req.city:
        meta.append(f"المدينة={req.city}")
    if req.districts:
        meta.append("الأحياء=" + "/".join(req.districts))
    if req.area_min or req.area_max:
        meta.append(f"المساحة={_range(req.area_min, req.area_max)}م²")
    if req.price_min or req.price_max:
        meta.append(f"الميزانية={_range(req.price_min, req.price_max)}")
    lines.append("  " + " | ".join(meta))
    lines.append(f"  ثقة التحليل: {req.confidence:.0%}  ({req.parsed_by})")
    if req.notes:
        lines.append("  ملاحظات: " + "، ".join(req.notes))

    if not matches:
        lines.append("  ← لا توجد عروض مطابقة حالياً")
        return "\n".join(lines)

    lines.append(f"  ← {len(matches)} عرض مطابق:")
    for i, m in enumerate(matches, 1):
        lst = m.listing
        price = f"{lst.price:,.0f} ريال" if lst.price else "السعر غير مذكور"
        area = f"{lst.area_sqm:.0f}م²" if lst.area_sqm else "?"
        ppsm = f" ({lst.price_per_sqm:,.0f}/م²)" if lst.price_per_sqm else ""
        lines.append(f"   {i}. [{m.score:.0%}] {lst.district or lst.city} - "
                     f"{area} - {price}{ppsm}  [{lst.source}]")
        if m.reasons:
            lines.append(f"      {' • '.join(m.reasons)}")
        lines.append(f"      {lst.url}")

    return "\n".join(lines)


def _range(lo: Optional[float], hi: Optional[float]) -> str:
    if lo and hi:
        return f"{lo:,.0f}-{hi:,.0f}" if lo != hi else f"{lo:,.0f}"
    if lo:
        return f"≥{lo:,.0f}"
    if hi:
        return f"≤{hi:,.0f}"
    return "?"
