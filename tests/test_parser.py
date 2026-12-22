"""
Regression tests built from real broker messages.

Every case here is a message that actually appeared in a Saudi broker group.
Several encode bugs that were live during development - notably that
normalize() folds ى->ي, so a regex written as "الى" never fires against
normalised text.

Run:  python -m unittest discover -s tests -v
"""

import unittest

from src.models import Direction, PropertyType, Transaction
from src.normalize import (
    detect_districts,
    detect_property_type,
    detect_transaction,
    extract_area,
    extract_price,
    normalize,
    strip_prefix,
)
from src.parsing.rules import parse_message, parse_many, split_whatsapp_export


class TestNormalisation(unittest.TestCase):
    def test_ta_marbuta_folds_to_ha(self):
        self.assertEqual(normalize("الرحمانية"), normalize("الرحمانيه"))

    def test_arabic_indic_digits(self):
        self.assertEqual(normalize("٤١٠"), "410")
        self.assertEqual(normalize("٧ مليون"), "7 مليون")

    def test_alef_variants_fold(self):
        self.assertEqual(normalize("إيجار"), normalize("ايجار"))

    def test_strip_prefix(self):
        self.assertEqual(strip_prefix("حي الرحمانية"), "رحمانيه")
        self.assertEqual(strip_prefix("الرحمانية"), "رحمانيه")


class TestPropertyType(unittest.TestCase):
    def test_first_mention_wins_not_longest(self):
        # "ارض" appears before "محلات"; length-first ordering got this wrong.
        txt = "مطلوب ارض تجاريه او محلات تجاريه اجار"
        self.assertIs(detect_property_type(txt), PropertyType.LAND)

    def test_hotel(self):
        self.assertIs(detect_property_type("مطلوب فندق للبيع في مكة"),
                      PropertyType.HOTEL)

    def test_building(self):
        self.assertIs(detect_property_type("مطلوب عمارة في شمال جده"),
                      PropertyType.BUILDING)

    def test_apartment(self):
        self.assertIs(detect_property_type("مطلوب شقه 3 غرف"),
                      PropertyType.APARTMENT)


class TestTransaction(unittest.TestCase):
    def test_rent_wins_when_only_rent(self):
        self.assertIs(detect_transaction("محلات تجاريه اجار"), Transaction.RENT)

    def test_sale(self):
        self.assertIs(detect_transaction("مطلوب فندق للبيع"), Transaction.SALE)


class TestArea(unittest.TestCase):
    def test_exact(self):
        self.assertEqual(extract_area("مساحه 400 متر"), (400.0, 400.0))

    def test_range(self):
        # Regression: normalize() turns "الى" into "الي".
        self.assertEqual(extract_area("مساحه 600م الى 1200م"), (600.0, 1200.0))

    def test_minimum(self):
        lo, hi = extract_area("احتاج ارض لاتقل مساحتها عن 750م")
        self.assertEqual(lo, 750.0)
        self.assertIsNone(hi)

    def test_money_is_not_area(self):
        # Regression: "فوق ١٠٠ مليون ريال" was parsed as a 100 m2 plot.
        lo, hi = extract_area("قيمتها السوقيه فوق ١٠٠ مليون ريال")
        self.assertIsNone(lo)
        self.assertIsNone(hi)


class TestPrice(unittest.TestCase):
    def test_ceiling_with_multiplier_word(self):
        lo, hi = extract_price("الحد مليار كاش")
        self.assertIsNone(lo)
        self.assertEqual(hi, 1_000_000_000)

    def test_range_shared_multiplier(self):
        lo, hi = extract_price("حده من ستة الى ٧ مليون")
        self.assertEqual(hi, 7_000_000)

    def test_hudood_is_approximate_band(self):
        # Regression: bare "حدود" was missing from the ceiling alternation.
        lo, hi = extract_price("حدود ٤١٠ الف تكون شامل العموله")
        self.assertIsNotNone(lo)
        self.assertIsNotNone(hi)
        self.assertLess(lo, 410_000)
        self.assertGreater(hi, 410_000)

    def test_floor(self):
        lo, hi = extract_price("قيمتها السوقيه فوق ١٠٠ مليون ريال")
        self.assertEqual(lo, 100_000_000)


class TestDistricts(unittest.TestCase):
    def test_definite_article_prefix(self):
        # Regression: gazetteer key is "رحمانيه" but text says "الرحمانيه";
        # the lookbehind saw the "ل" and refused to match.
        found = detect_districts("مطلوب ارض ف الرحمانيه مساحه 400 متر")
        self.assertIn("الرحمانية", found)

    def test_hyphen_separated_list(self):
        found = detect_districts("حي الشاطئ- الروضه -النعيم-الصفا")
        for expected in ("الشاطئ", "الروضة", "النعيم", "الصفا"):
            self.assertIn(expected, found, f"missing {expected} in {found}")

    def test_comma_separated_list(self):
        found = detect_districts("الأحياء : النهضة , الشاطئ , الزهراء")
        for expected in ("النهضة", "الشاطئ", "الزهراء"):
            self.assertIn(expected, found, f"missing {expected} in {found}")

    def test_city_is_not_a_district(self):
        found = detect_districts("احياء وسط جدة")
        self.assertNotIn("جدة", found)
        self.assertNotIn("وسط جده", found)


class TestWhatsAppSplitting(unittest.TestCase):
    RAW = (
        "[7:33 pm, 03/08/2026] +966 50 000 2222: مطلوب ارض ف الرحمانيه مساحه 400 متر\n"
        "[7:33 pm, 03/08/2026] +966 50 000 2222: مطلوب شقه 3 غرف بحي الشرايع مكه المكرمة\n"
        "حدود ٤١٠ الف\n"
    )

    def test_splits_messages(self):
        msgs = split_whatsapp_export(self.RAW)
        self.assertEqual(len(msgs), 2)

    def test_folds_continuation_lines(self):
        msgs = split_whatsapp_export(self.RAW)
        self.assertIn("حدود", msgs[1]["body"])

    def test_extracts_sender(self):
        msgs = split_whatsapp_export(self.RAW)
        self.assertTrue(msgs[0]["sender"].startswith("+966"))


class TestEndToEnd(unittest.TestCase):
    def test_the_rahmaniyah_request(self):
        """The message that started this project."""
        req = parse_message("مطلوب ارض ف الرحمانيه او السعيد مساحه 400 متر معي المشتري")
        self.assertIs(req.direction, Direction.DEMAND)
        self.assertIs(req.property_type, PropertyType.LAND)
        self.assertIn("الرحمانية", req.districts)
        self.assertEqual(req.area_min, 400.0)
        self.assertEqual(req.area_max, 400.0)

    def test_hotel_request(self):
        req = parse_message(
            "مطلوب فندق للبيع بشكل عاجل في مكة المكرمه بشرط يكون امام الحرم المكي الحد مليار كاش"
        )
        self.assertIs(req.property_type, PropertyType.HOTEL)
        self.assertIs(req.transaction, Transaction.SALE)
        self.assertEqual(req.city, "مكة المكرمة")
        self.assertEqual(req.price_max, 1_000_000_000)
        self.assertTrue(req.cash_only)

    def test_offer_is_not_a_demand(self):
        req = parse_message(
            "ارض للبيع بجده حي السلامة على أربع شوارع مساحة عشرة ألاف وثلاثمائة متر"
        )
        self.assertIs(req.direction, Direction.SUPPLY)

    def test_building_request_price_range(self):
        req = parse_message(
            "مطلوب للبيع عمارة في شمال جده سكنيه شرطه يكون في كل دور شقتين "
            "حده من ستة الى ٧ مليون عروض مباشرة فقط"
        )
        self.assertIs(req.property_type, PropertyType.BUILDING)
        self.assertEqual(req.city, "جدة")
        self.assertEqual(req.price_max, 7_000_000)
        self.assertTrue(req.direct_only)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestMatchingPrecision(unittest.TestCase):
    """
    Location precision. A correctly priced plot in the wrong حي is noise,
    not a near miss, and one bad match costs the broker's trust in the feed.
    """

    def setUp(self):
        import yaml
        from src.matching import MatchingEngine
        from src.models import Listing
        with open("config.yaml", encoding="utf-8") as fh:
            self.cfg = yaml.safe_load(fh)
        self.engine = MatchingEngine(self.cfg)
        self.Listing = Listing

    def _land(self, district, area=400, price=3_000_000, city="الرياض"):
        return self.Listing(
            source="test", external_id=district + str(area), url="http://x",
            title="أرض", property_type=PropertyType.LAND,
            transaction=Transaction.SALE, price=price, area_sqm=area,
            city=city, district=district,
        )

    def test_exact_district_matches(self):
        req = parse_message("مطلوب ارض ف الرحمانيه مساحه 400 متر")
        got = self.engine.match(req, [self._land("حي الرحمانية")])
        self.assertEqual(len(got), 1)
        self.assertGreater(got[0].score, 0.8)

    def test_spelling_variant_still_matches(self):
        req = parse_message("مطلوب ارض ف الرحمانيه مساحه 400 متر")
        got = self.engine.match(req, [self._land("الرحمانيه")])
        self.assertEqual(len(got), 1)

    def test_similar_but_different_district_is_rejected(self):
        # النهضة vs النزهة scores 0.75 on fuzzy similarity but they are two
        # distinct Jeddah districts. This is the regression that matters.
        req = parse_message("مطلوب شقة للبيع الأحياء : النهضة , الشاطئ , الزهراء")
        listing = self.Listing(
            source="test", external_id="1", url="http://x", title="شقة",
            property_type=PropertyType.APARTMENT, transaction=Transaction.SALE,
            price=300_000, area_sqm=150, city="", district="النزهة",
        )
        self.assertEqual(self.engine.match(req, [listing]), [])

    def test_wrong_property_type_is_rejected(self):
        req = parse_message("مطلوب ارض ف الرحمانيه مساحه 400 متر")
        apartment = self._land("حي الرحمانية")
        apartment.property_type = PropertyType.APARTMENT
        self.assertEqual(self.engine.match(req, [apartment]), [])

    def test_over_budget_is_rejected(self):
        req = parse_message("مطلوب عمارة في جده حده من ستة الى ٧ مليون")
        over = self._land("الصفا", area=500, price=20_000_000, city="جدة")
        over.property_type = PropertyType.BUILDING
        self.assertEqual(self.engine.match(req, [over]), [])


class TestPhones(unittest.TestCase):
    """Numbers advertisers typed into their own ad text."""

    def test_plain_saudi_mobile(self):
        from src.phones import extract
        self.assertEqual(extract("للتواصل 0501234567"), ["0501234567"])

    def test_arabic_indic_digits(self):
        from src.phones import extract
        self.assertEqual(extract("جوال ٠٥٠٠٠٠١١١١ للجادين"), ["0500001111"])

    def test_international_and_spaced(self):
        from src.phones import extract
        self.assertEqual(extract("واتس +966 50 000 2222"), ["0500002222"])
        self.assertEqual(extract("اتصال 05 0123 4567"), ["0501234567"])

    def test_redaction_marker_yields_nothing(self):
        # The portals replace the number with this; it must never be mined.
        from src.phones import extract
        self.assertEqual(extract("((الرقم يظهر عند الضغط على اتصال)) 0500000000"), [])

    def test_landline_is_not_a_mobile(self):
        from src.phones import extract
        self.assertEqual(extract("رقم 0112345678 ارضي"), [])

    def test_prices_and_areas_are_not_phones(self):
        from src.phones import extract
        self.assertEqual(extract("مساحة 400 متر بسعر 3000000 ريال"), [])

    def test_whatsapp_link(self):
        from src.phones import whatsapp_link
        self.assertEqual(whatsapp_link("0501234567"), "https://wa.me/966501234567")
        self.assertEqual(whatsapp_link("not-a-number"), "")
