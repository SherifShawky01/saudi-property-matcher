import unittest

from src.models import PropertyType, SearchFilter, Transaction
from src.scrapers.bayut_api import BayutApiScraper

CFG = {"base_url": "https://www.bayut.sa", "algolia_app_id": "APPID",
       "algolia_api_key": "0" * 32}

HIT = {
    "externalID": "10000001",
    "title": "شقة مميزة للبيع في جدة",
    "slug": "تفاصيل-10000001",
    "price": 550000.0,
    "area": 875.0,
    "rooms": 4,
    "purpose": "for-sale",
    "phoneNumber": {"whatsapp": "966500005555", "proxyMobile": "+966500006666"},
    "contactName": "Sample Agent",
    "ownerAgent": {"name": "وسيط تجريبي"},
    "agency": {"name": "مكتب تجريبي"},
    "_geoloc": {"lat": 21.591437, "lng": 39.133256},
    "location": [
        {"level": 0, "name": "السعودية"},
        {"level": 1, "name": "جدة"},
        {"level": 2, "name": "شمال جدة"},
        {"level": 3, "name": "الزهراء"},
    ],
    "category": [{"slug": "residential"}, {"slug": "apartments"}],
    "extraFields": {"brokerage_and_marketing_license_number": "1100000000",
                    "rega_location_street_name": {"ar": "حلمي كتبي"}},
}


class TestListingMapping(unittest.TestCase):
    def setUp(self):
        self.s = BayutApiScraper(session=None, cfg=CFG)

    def test_maps_every_field_a_broker_needs(self):
        l = self.s._to_listing(HIT, PropertyType.APARTMENT, Transaction.SALE)
        self.assertEqual(l.source, "bayut")
        self.assertEqual(l.external_id, "10000001")
        self.assertEqual(l.city, "جدة")
        self.assertEqual(l.district, "الزهراء")       # level 3, not level 2
        self.assertEqual(l.territory, "شمال جدة")
        self.assertEqual(l.street, "حلمي كتبي")
        self.assertEqual(l.price, 550000.0)
        self.assertEqual(l.area_sqm, 875.0)
        self.assertEqual(l.bedrooms, 4)
        self.assertEqual(l.rega_license, "1100000000")
        self.assertEqual(l.advertiser_name, "وسيط تجريبي")
        self.assertEqual(l.url, "https://www.bayut.sa/تفاصيل-10000001")
        self.assertFalse(l.is_commercial)

    def test_falls_back_to_the_proxy_number(self):
        """No `mobile` key on this hit - a reachable number still beats none."""
        l = self.s._to_listing(HIT, PropertyType.APARTMENT, Transaction.SALE)
        self.assertEqual(l.phone, "+966500006666")

    def test_district_falls_back_when_level_3_is_missing(self):
        hit = dict(HIT, location=[{"level": 1, "name": "جدة"},
                                  {"level": 2, "name": "شمال جدة"}])
        l = self.s._to_listing(hit, PropertyType.APARTMENT, Transaction.SALE)
        self.assertEqual(l.district, "شمال جدة")

    def test_row_without_an_id_is_dropped(self):
        self.assertIsNone(
            self.s._to_listing({"title": "x"}, PropertyType.LAND, Transaction.SALE))


class TestFilters(unittest.TestCase):
    def test_land_uses_the_slug_that_actually_exists(self):
        """"land"/"plots" return zero hits; the real slug is residential-lands."""
        f = BayutApiScraper._filters(PropertyType.LAND, Transaction.SALE, "", "")
        self.assertIn("category.slug:residential-lands", f)

    def test_city_and_district_both_filter_on_location_name(self):
        f = BayutApiScraper._filters(PropertyType.APARTMENT, Transaction.SALE,
                                     "الرياض", "الرحمانية")
        self.assertIn('location.name:"الرياض"', f)
        self.assertIn('location.name:"الرحمانية"', f)
        self.assertIn("purpose:for-sale", f)

    def test_blank_place_adds_no_clause(self):
        f = BayutApiScraper._filters(PropertyType.VILLA, Transaction.RENT, "", "")
        self.assertNotIn("location.name", f)
        self.assertIn("purpose:for-rent", f)

    def test_ranges_are_pushed_to_the_server(self):
        n = BayutApiScraper._numeric(
            SearchFilter(area_min=300, area_max=500, price_max=2000000))
        self.assertEqual(n, ["price<=2000000", "area>=300", "area<=500"])

    def test_no_filter_means_no_numeric_clauses(self):
        self.assertEqual(BayutApiScraper._numeric(None), [])


class TestUnsupportedType(unittest.TestCase):
    def test_unknown_type_yields_nothing_instead_of_querying(self):
        s = BayutApiScraper(session=None, cfg=CFG)
        rows = list(s.scrape(PropertyType.UNKNOWN, Transaction.SALE, "الرياض"))
        self.assertEqual(rows, [])


if __name__ == "__main__":
    unittest.main()
