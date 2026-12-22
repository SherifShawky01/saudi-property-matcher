import unittest

from src.followup import RequirementMemory, merge, missing, ready
from src.models import Direction, PropertyType, Requirement, Transaction


def req(text="", **kw):
    return Requirement(raw_text=text, **kw)


class TestMerge(unittest.TestCase):
    def test_the_reported_bug_city_then_type(self):
        """"الرياض" then "شقة" must search Riyadh, not the whole country."""
        merged = merge(req("الرياض", city="الرياض"),
                       req("شقة", property_type=PropertyType.APARTMENT))
        self.assertEqual(merged.city, "الرياض")
        self.assertIs(merged.property_type, PropertyType.APARTMENT)

    def test_new_value_overrides_old(self):
        merged = merge(req(city="الرياض", property_type=PropertyType.APARTMENT),
                       req(city="جدة"))
        self.assertEqual(merged.city, "جدة")
        self.assertIs(merged.property_type, PropertyType.APARTMENT)

    def test_changing_city_drops_the_old_district(self):
        """الرحمانية belonged to Riyadh; carrying it into Jeddah matches wrongly."""
        merged = merge(req(city="الرياض", districts=["الرحمانية"]),
                       req(city="جدة"))
        self.assertEqual(merged.districts, [])

    def test_changing_city_keeps_a_newly_named_district(self):
        merged = merge(req(city="الرياض", districts=["الرحمانية"]),
                       req(city="جدة", districts=["الزهراء"]))
        self.assertEqual(merged.districts, ["الزهراء"])

    def test_numbers_carry_forward_until_restated(self):
        merged = merge(req(area_min=150, area_max=150, price_max=800000),
                       req(property_type=PropertyType.APARTMENT))
        self.assertEqual(merged.area_min, 150)
        self.assertEqual(merged.price_max, 800000)

        again = merge(merged, req(area_min=300, area_max=300))
        self.assertEqual(again.area_min, 300)
        self.assertEqual(again.price_max, 800000)

    def test_unknown_enums_do_not_erase_known_ones(self):
        merged = merge(req(property_type=PropertyType.LAND,
                           transaction=Transaction.SALE,
                           direction=Direction.DEMAND),
                       req(city="جدة"))
        self.assertIs(merged.property_type, PropertyType.LAND)
        self.assertIs(merged.transaction, Transaction.SALE)
        self.assertIs(merged.direction, Direction.DEMAND)

    def test_flags_latch_on(self):
        merged = merge(req(cash_only=True), req(direct_only=True))
        self.assertTrue(merged.cash_only)
        self.assertTrue(merged.direct_only)

    def test_raw_text_keeps_the_whole_ask(self):
        merged = merge(req("الرياض"), req("شقة"))
        self.assertEqual(merged.raw_text, "الرياض + شقة")

    def test_base_is_not_mutated(self):
        base = req("الرياض", city="الرياض")
        merge(base, req("جدة", city="جدة"))
        self.assertEqual(base.city, "الرياض")


class TestReadiness(unittest.TestCase):
    def test_type_without_a_location_is_not_searchable(self):
        """This is what returned جدة and أبها for a الرياض request."""
        self.assertFalse(ready(req(property_type=PropertyType.APARTMENT)))

    def test_district_alone_is_enough(self):
        self.assertTrue(ready(req(property_type=PropertyType.LAND,
                                  districts=["الرحمانية"])))

    def test_city_without_a_type_is_not_searchable(self):
        self.assertFalse(ready(req(city="الرياض")))

    def test_missing_lists_the_gaps(self):
        self.assertEqual(missing(req()), ["نوع العقار", "المدينة"])
        self.assertEqual(missing(req(city="الرياض")), ["نوع العقار"])
        self.assertEqual(missing(req(property_type=PropertyType.VILLA)),
                         ["المدينة"])


class TestMemory(unittest.TestCase):
    def test_accumulates_per_contact(self):
        mem = RequirementMemory()
        mem.update("a", req("الرياض", city="الرياض"))
        merged = mem.update("a", req("شقة", property_type=PropertyType.APARTMENT))
        self.assertEqual(merged.city, "الرياض")

    def test_contacts_do_not_leak_into_each_other(self):
        mem = RequirementMemory()
        mem.update("a", req(city="الرياض"))
        other = mem.update("b", req("شقة", property_type=PropertyType.APARTMENT))
        self.assertEqual(other.city, "")

    def test_expired_state_starts_a_fresh_request(self):
        mem = RequirementMemory(ttl_minutes=0)
        mem.update("a", req(city="الرياض"))
        fresh = mem.update("a", req("شقة", property_type=PropertyType.APARTMENT))
        self.assertEqual(fresh.city, "")

    def test_forget_clears_it(self):
        mem = RequirementMemory()
        mem.update("a", req(city="الرياض"))
        mem.forget("a")
        self.assertIsNone(mem.peek("a"))

    def test_no_contact_id_means_no_memory(self):
        mem = RequirementMemory()
        out = mem.update("", req(city="جدة"))
        self.assertEqual(out.city, "جدة")
        self.assertEqual(mem._state, {})


if __name__ == "__main__":
    unittest.main()
