import json
import unittest

from src.enrich import _from_aqar, _from_wasalt, enrich
from src.fetching import looks_blocked
from src.models import Listing, PropertyType, Transaction


def listing(source="aqar", **kw):
    base = dict(source=source, external_id="1", url="https://x/1", title="t",
                description="", property_type=PropertyType.LAND,
                transaction=Transaction.SALE)
    base.update(kw)
    return Listing(**base)


class TestAqarExtraction(unittest.TestCase):
    def test_reads_the_escaped_json_the_page_actually_ships(self):
        """The record is JSON inside JSON, so quotes arrive backslashed."""
        html = (r'{\"responsible_employee_name\":\"عمرو المطرفى\",'
                r'\"responsible_employee_phone_number\":\"0500003333\",'
                r'\"ad_license_number\":\"7200759172\"}')
        l = listing()
        self.assertEqual(_from_aqar(l, html), 1)
        self.assertEqual(l.phone, "0500003333")
        self.assertEqual(l.advertiser_name, "عمرو المطرفى")
        self.assertEqual(l.rega_license, "7200759172")

    def test_reads_the_unescaped_form_too(self):
        html = '{"responsible_employee_phone_number":"0500003333"}'
        l = listing()
        self.assertEqual(_from_aqar(l, html), 1)
        self.assertEqual(l.phone, "0500003333")

    def test_boilerplate_is_not_stored_as_a_phone(self):
        """Some ads put prose here; prose that looks like a contact is worse
        than an empty field."""
        html = (r'\"responsible_employee_phone_number\":'
                r'\"مرخص عن طريق تطبيق عقار، اضغط على زر الاتصال\"')
        l = listing()
        self.assertEqual(_from_aqar(l, html), 0)
        self.assertEqual(l.phone, "")

    def test_existing_advertiser_is_not_overwritten(self):
        html = r'\"responsible_employee_name\":\"اسم آخر\"'
        l = listing(advertiser_name="الاسم الأصلي")
        _from_aqar(l, html)
        self.assertEqual(l.advertiser_name, "الاسم الأصلي")


class TestWasaltExtraction(unittest.TestCase):
    def _page(self, description):
        payload = {"props": {"pageProps": {"property": {
            "description": description}}}}
        return ('<script id="__NEXT_DATA__" type="application/json">'
                + json.dumps(payload, ensure_ascii=False) + "</script>")

    def test_takes_the_number_the_advertiser_published_in_the_ad(self):
        l = listing(source="wasalt")
        html = self._page("أرض 900م بحي النرجس للمزيد اتصل 0500004444")
        self.assertEqual(_from_wasalt(l, html), 1)
        self.assertEqual(l.phone, "0500004444")
        self.assertIn("النرجس", l.description)

    def test_description_without_a_number_yields_nothing(self):
        l = listing(source="wasalt")
        html = self._page("أرض 900م بحي النرجس، الاتصال عبر المنصة")
        self.assertEqual(_from_wasalt(l, html), 0)
        self.assertEqual(l.phone, "")

    def test_html_tags_are_stripped_from_the_description(self):
        l = listing(source="wasalt")
        html = self._page("<div>أرض مميزة</div><div>اتصل 0500004444</div>")
        _from_wasalt(l, html)
        self.assertNotIn("<div>", l.description)

    def test_page_without_next_data_is_handled(self):
        self.assertEqual(_from_wasalt(listing(source="wasalt"), "<html></html>"), 0)


class TestEnrichLoop(unittest.TestCase):
    def test_listings_that_already_have_a_phone_are_skipped(self):
        calls = []

        class Session:
            def get(self, url):
                calls.append(url)
                return None

        rows = [listing(phone="0501234567")]
        enrich(rows, Session(), {"enrich": {"enabled": True}})
        self.assertEqual(calls, [])

    def test_disabled_by_config(self):
        calls = []

        class Session:
            def get(self, url):
                calls.append(url)
                return None

        enrich([listing()], Session(), {"enrich": {"enabled": False}})
        self.assertEqual(calls, [])

    def test_a_failing_fetch_does_not_raise(self):
        class Session:
            def get(self, url):
                raise RuntimeError("network down")

        rows = [listing()]
        self.assertEqual(enrich(rows, Session(), {}), 0)


class TestBlockDetection(unittest.TestCase):
    def test_challenge_page_counts_as_blocked(self):
        self.assertTrue(looks_blocked("<html>" + "x" * 600 + "كلمة التحقق"))
        self.assertTrue(looks_blocked("<html>" + "y" * 600 + "Just a moment"))

    def test_empty_and_tiny_responses_count_as_blocked(self):
        self.assertTrue(looks_blocked(None))
        self.assertTrue(looks_blocked("<html></html>"))

    def test_a_real_page_does_not(self):
        self.assertFalse(looks_blocked("<html>" + "content " * 200 + "</html>"))


if __name__ == "__main__":
    unittest.main()
