"""Core data structures shared by scrapers, parser and matcher."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from enum import Enum
from typing import Optional


class Transaction(str, Enum):
    """بيع أو إيجار"""
    SALE = "sale"
    RENT = "rent"
    UNKNOWN = "unknown"


class PropertyType(str, Enum):
    """نوع العقار"""
    LAND = "land"            # أرض
    APARTMENT = "apartment"  # شقة
    VILLA = "villa"          # فيلا / دوبلكس
    BUILDING = "building"    # عمارة
    FLOOR = "floor"          # دور
    SHOP = "shop"            # محل
    OFFICE = "office"        # مكتب
    HOTEL = "hotel"          # فندق
    REST_HOUSE = "rest"      # استراحة
    FARM = "farm"            # مزرعة
    UNKNOWN = "unknown"


class Direction(str, Enum):
    """هل الرسالة طلب (يبحث) أم عرض (يبيع)؟"""
    DEMAND = "demand"   # مطلوب - someone is looking to buy/rent
    SUPPLY = "supply"   # معروض - someone is offering
    UNKNOWN = "unknown"


@dataclass
class Listing:
    """A property offer scraped from a portal."""

    source: str                       # "aqar" | "wasalt"
    external_id: str                  # the portal's own id
    url: str
    title: str = ""
    description: str = ""

    property_type: PropertyType = PropertyType.UNKNOWN
    transaction: Transaction = Transaction.UNKNOWN

    price: Optional[float] = None
    currency: str = "SAR"
    area_sqm: Optional[float] = None

    city: str = ""
    district: str = ""
    territory: str = ""               # شمال الرياض / غرب جدة
    street: str = ""

    latitude: Optional[float] = None
    longitude: Optional[float] = None

    street_width: Optional[float] = None
    facing: str = ""                  # شمالية / غربية ...
    bedrooms: Optional[int] = None

    is_commercial: bool = False

    # Advertiser identity. NOTE: neither portal exposes a phone number in its
    # payload - both gate numbers behind a login. What is published is the
    # REGA (الهيئة العامة للعقار) licensing record, which exists precisely so
    # buyers can verify who they are dealing with. Name + licence number is
    # enough to look the broker up and to contact them through the portal.
    advertiser_name: str = ""
    advertiser_role: str = ""          # وسيط مفوض / مالك ...
    advertiser_company: str = ""
    rega_license: str = ""             # regaAdvLicNo

    phone: str = ""            # number the advertiser typed into the ad text
    phone_manual: str = ""     # number a broker filled in after opening the ad

    scraped_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    @property
    def uid(self) -> str:
        """Stable dedup key across re-runs."""
        return f"{self.source}:{self.external_id}"

    @property
    def best_phone(self) -> str:
        """Manually confirmed number wins over one scraped from ad text."""
        return self.phone_manual or self.phone

    @property
    def whatsapp_url(self) -> str:
        from .phones import whatsapp_link
        return whatsapp_link(self.best_phone)

    @property
    def maps_url(self) -> str:
        """Google Maps link for the plot, when the portal gave coordinates."""
        if self.latitude is not None and self.longitude is not None:
            return f"https://maps.google.com/?q={self.latitude},{self.longitude}"
        return ""

    @property
    def price_per_sqm(self) -> Optional[float]:
        if self.price and self.area_sqm:
            return round(self.price / self.area_sqm, 2)
        return None

    def to_dict(self) -> dict:
        d = asdict(self)
        d["property_type"] = self.property_type.value
        d["transaction"] = self.transaction.value
        d["price_per_sqm"] = self.price_per_sqm
        d["maps_url"] = self.maps_url
        d["best_phone"] = self.best_phone
        d["whatsapp_url"] = self.whatsapp_url
        d["uid"] = self.uid
        return d


@dataclass
class Requirement:
    """A parsed WhatsApp request (طلب) from a broker group."""

    raw_text: str
    direction: Direction = Direction.UNKNOWN

    property_type: PropertyType = PropertyType.UNKNOWN
    transaction: Transaction = Transaction.UNKNOWN

    city: str = ""
    districts: list[str] = field(default_factory=list)

    area_min: Optional[float] = None
    area_max: Optional[float] = None
    price_min: Optional[float] = None
    price_max: Optional[float] = None
    bedrooms: Optional[int] = None

    is_commercial: bool = False
    cash_only: bool = False
    direct_only: bool = False         # "عروض مباشرة فقط"
    notes: list[str] = field(default_factory=list)

    sender: str = ""
    received_at: str = ""
    confidence: float = 0.0           # how sure the parser is (0..1)
    parsed_by: str = "rules"          # rules | llm

    @property
    def uid(self) -> str:
        return hashlib.sha1(self.raw_text.strip().encode("utf-8")).hexdigest()[:16]

    def to_dict(self) -> dict:
        d = asdict(self)
        d["direction"] = self.direction.value
        d["property_type"] = self.property_type.value
        d["transaction"] = self.transaction.value
        d["uid"] = self.uid
        return d


@dataclass
class SearchFilter:
    """
    Constraints pushed DOWN to the portal instead of filtered here.

    Riyadh has ~7,100 land listings. Asking for one 400m2 plot and paging
    through them 20 at a time is 355 requests; asking the portal for
    380-420m2 is one. Aqar supports this on its category routes; Wasalt's
    SSR route ignores filter params, so it still needs local filtering.
    """
    area_min: Optional[float] = None
    area_max: Optional[float] = None
    price_min: Optional[float] = None
    price_max: Optional[float] = None

    @classmethod
    def from_requirement(cls, req, area_tol: float = 0.25,
                         price_tol: float = 0.15) -> "SearchFilter":
        """
        Widen the request bounds by the matcher's own tolerance.

        The scorer gives partial credit outside the stated range, so querying
        the exact range would discard rows the matcher would have accepted.
        The filter must be at least as permissive as the thing downstream.
        """
        f = cls()
        if req.area_min:
            f.area_min = round(req.area_min * (1 - area_tol))
        if req.area_max:
            f.area_max = round(req.area_max * (1 + area_tol))
        if req.price_min:
            f.price_min = round(req.price_min * (1 - price_tol))
        if req.price_max:
            f.price_max = round(req.price_max * (1 + price_tol))
        return f

    def is_empty(self) -> bool:
        return not any((self.area_min, self.area_max,
                        self.price_min, self.price_max))

    def key(self) -> tuple:
        return (self.area_min, self.area_max, self.price_min, self.price_max)


@dataclass
class Match:
    """A scored pairing of a Requirement with a Listing."""

    requirement_uid: str
    listing: Listing
    score: float
    breakdown: dict = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "requirement_uid": self.requirement_uid,
            "score": round(self.score, 4),
            "breakdown": {k: round(v, 4) for k, v in self.breakdown.items()},
            "reasons": self.reasons,
            **self.listing.to_dict(),
        }
