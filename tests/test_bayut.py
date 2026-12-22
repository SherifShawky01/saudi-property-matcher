import unittest

from src.models import PropertyType, Transaction
from src.scrapers.bayut import BayutScraper


class TestBayutParser(unittest.TestCase):
    def test_listing_json_is_normalized(self):
        payload = {"results": [{"hits": [{
            "objectID": "123456",
            "title": "شقة للبيع في الرياض",
            "price": 950000,
            "area": "١٨٠ م2",
            "propertyType": "شقة",
            "slug": "/property/123456",
            "location": {"name": "الياسمين", "_geoloc": {"lat": 24.8, "lng": 46.6}},
            "phoneNumber": {"mobile": "+966500000000"},
        }]}]}
        rows = BayutScraper._find_listing_dicts(payload)
        item = BayutScraper._to_listing(
            rows[0], "https://www.bayut.sa/", PropertyType.APARTMENT,
            Transaction.SALE, "الرياض", ""
        )
        self.assertEqual(item.external_id, "123456")
        self.assertEqual(item.area_sqm, 180)
        self.assertEqual(item.phone, "")
        self.assertEqual(item.district, "الياسمين")

    def test_agency_index_is_ignored(self):
        payload = {"results": [{
            "index": "bayut-sa-production-agencies-ar",
            "hits": [{"objectID": "3", "name": "شركة", "stats": {"adsCount": 5}}],
        }]}
        self.assertTrue(BayutScraper._looks_like_agency_payload(payload, "https://example.test/query"))


if __name__ == "__main__":
    unittest.main()
