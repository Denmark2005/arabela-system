"""The customer pages keep the search list of all gowns in the server's memory for a short while (gowns/catalog_memory.py) instead of reading every
gown from the database on every page.

Checked here: the second page is built without reading the gowns; a saved, deleted or Out-of-Stock gown, and a removed category, show on the very next
page; an old copy is not kept past its time; a copy that was being built while a gown was saved is thrown away; with the setting at 0 (the tests'
own setting) nothing is kept; and the admin pages draw none of it."""
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from gowns import catalog_memory
from gowns.models import Gown, HiddenCategory

User = get_user_model()


def make_gown(name, number, *, category=Gown.Category.WEDDING_GOWN, **extra):
    return Gown.objects.create(gown_id=f"CM-{number:03d}", name=name, category=category, color_name="White", color_code="WH",
                               size=Gown.Size.MEDIUM, rental_price=Decimal("1000"), status=Gown.Status.AVAILABLE, **extra)


def titles(response):
    return [row["title"] for row in response.context["search_overlay_catalog"]]


def gown_reads(queries):
    """How many questions read gown rows (not counts)."""
    return sum(1 for q in queries if 'FROM "gowns_gown"' in q["sql"] and "COUNT(" not in q["sql"])


class CatalogMemoryUnitTests(SimpleTestCase):
    def setUp(self):
        catalog_memory.forget()
        self.addCleanup(catalog_memory.forget)

    @override_settings(SEARCH_CATALOG_CACHE_SECONDS=60)
    def test_the_same_list_comes_back_while_it_is_fresh_and_for_the_same_categories(self):
        built = []
        first = catalog_memory.remembered(("a",), lambda: built.append(1) or [1])
        again = catalog_memory.remembered(("a",), lambda: built.append(1) or [2])
        self.assertEqual((first, again, len(built)), ([1], [1], 1))
        self.assertIs(first, again)

    @override_settings(SEARCH_CATALOG_CACHE_SECONDS=60)
    def test_other_categories_build_it_again(self):
        catalog_memory.remembered(("a",), lambda: [1])
        self.assertEqual(catalog_memory.remembered(("a", "b"), lambda: [2]), [2])

    @override_settings(SEARCH_CATALOG_CACHE_SECONDS=60)
    def test_forgetting_builds_it_again_and_an_old_copy_is_not_kept(self):
        catalog_memory.remembered(("a",), lambda: [1])
        catalog_memory.forget()
        self.assertEqual(catalog_memory.remembered(("a",), lambda: [2]), [2])
        now = catalog_memory.time.monotonic()
        with mock.patch("gowns.catalog_memory.time.monotonic", return_value=now + 30):
            self.assertEqual(catalog_memory.remembered(("a",), lambda: [9]), [2])      # 30 seconds on: still fresh
        with mock.patch("gowns.catalog_memory.time.monotonic", return_value=now + 61):
            self.assertEqual(catalog_memory.remembered(("a",), lambda: [3]), [3])      # more than the 60 seconds: built again

    @override_settings(SEARCH_CATALOG_CACHE_SECONDS=60)
    def test_a_copy_built_while_a_gown_was_saved_is_not_kept(self):
        def build():
            catalog_memory.forget()                      # a gown is saved while the list is being read
            return ["read before the save"]
        self.assertEqual(catalog_memory.remembered(("a",), build), ["read before the save"])
        self.assertEqual(catalog_memory.remembered(("a",), lambda: ["read after the save"]), ["read after the save"])

    @override_settings(SEARCH_CATALOG_CACHE_SECONDS=0)
    def test_with_the_setting_at_zero_nothing_is_kept(self):
        self.assertEqual(catalog_memory.remembered(("a",), lambda: [1]), [1])
        self.assertEqual(catalog_memory.remembered(("a",), lambda: [2]), [2])


class CatalogMemoryPageTests(TestCase):
    def setUp(self):
        catalog_memory.forget()
        self.addCleanup(catalog_memory.forget)

    def home(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        return response

    @override_settings(SEARCH_CATALOG_CACHE_SECONDS=60)
    def test_the_second_page_does_not_read_the_gowns_again(self):
        make_gown("Memory Gown One", 1)
        with CaptureQueriesContext(connection) as first:
            self.assertIn("Memory Gown One", titles(self.home()))
        with CaptureQueriesContext(connection) as second:
            self.assertIn("Memory Gown One", titles(self.home()))
        self.assertGreaterEqual(gown_reads(first), 1)
        self.assertLess(gown_reads(second), gown_reads(first))
        self.assertLess(len(second), len(first))

    @override_settings(SEARCH_CATALOG_CACHE_SECONDS=60)
    def test_a_saved_gown_shows_on_the_very_next_page(self):
        gown = make_gown("Memory Gown Two", 2)
        self.assertIn("Memory Gown Two", titles(self.home()))
        gown.name = "Memory Gown Renamed"
        gown.save()
        names = titles(self.home())
        self.assertIn("Memory Gown Renamed", names)
        self.assertNotIn("Memory Gown Two", names)
        make_gown("Memory Gown Three", 3)
        self.assertIn("Memory Gown Three", titles(self.home()))

    @override_settings(SEARCH_CATALOG_CACHE_SECONDS=60)
    def test_a_deleted_gown_and_an_out_of_stock_gown_are_gone_on_the_very_next_page(self):
        gone = make_gown("Memory Gown Four", 4)
        out = make_gown("Memory Gown Five", 5)
        self.assertEqual({"Memory Gown Four", "Memory Gown Five"} - set(titles(self.home())), set())
        gone.delete()
        out.status = Gown.Status.OUT_OF_STOCK
        out.save()
        names = titles(self.home())
        self.assertNotIn("Memory Gown Four", names)
        self.assertNotIn("Memory Gown Five", names)

    @override_settings(SEARCH_CATALOG_CACHE_SECONDS=60)
    def test_a_removed_category_changes_the_list_on_the_very_next_page(self):
        make_gown("Memory Wedding Gown", 6, category=Gown.Category.WEDDING_GOWN)
        self.assertIn("Memory Wedding Gown", titles(self.home()))
        HiddenCategory.objects.create(name=Gown.Category.WEDDING_GOWN.label)
        self.assertNotIn("Memory Wedding Gown", titles(self.home()))

    @override_settings(SEARCH_CATALOG_CACHE_SECONDS=0)
    def test_with_the_setting_at_zero_every_page_reads_the_gowns(self):
        make_gown("Memory Gown Seven", 7)
        self.home()
        with CaptureQueriesContext(connection) as again:
            self.home()
        self.assertGreaterEqual(gown_reads(again), 1)

    def test_the_tests_run_with_the_memory_off(self):
        from django.conf import settings
        self.assertEqual(settings.SEARCH_CATALOG_CACHE_SECONDS, 0)


class AdminPagesDrawNoneOfItTests(TestCase):
    def setUp(self):
        catalog_memory.forget()
        self.addCleanup(catalog_memory.forget)
        self.owner = User.objects.create_user("cm_owner", password="x", is_staff=True, is_superuser=True)
        self.client.force_login(self.owner)
        make_gown("Admin Side Gown", 8)

    def test_an_admin_page_is_given_no_search_list_and_no_customer_badges(self):
        for name in ("arabela_admin:dashboard", "arabela_admin:gown_catalog", "arabela_admin:new_booking"):
            with self.subTest(page=name):
                response = self.client.get(reverse(name))
                self.assertEqual(response.status_code, 200)
                for key in ("search_overlay_catalog", "featured_search_items", "search_overlay_collections_meta", "gown_sizes", "category_tiles",
                            "site_category_keys"):
                    self.assertNotIn(key, response.context, key)
                self.assertEqual(response.context["active_reservations_count"], 0)
                self.assertEqual(response.context["unread_messages_count"], 0)

    def test_an_admin_page_never_reads_all_the_gowns_for_the_customer_search(self):
        with CaptureQueriesContext(connection) as queries:
            self.client.get(reverse("arabela_admin:new_booking"))
        everything = [q for q in queries if 'FROM "gowns_gown"' in q["sql"] and "ORDER BY" in q["sql"] and '"gowns_gown"."category" ASC' in q["sql"]
                      and '"gowns_gown"."color_code" ASC' in q["sql"] and 'WHERE NOT' in q["sql"]]
        self.assertEqual(everything, [])

    def test_a_mistyped_admin_address_still_gets_the_customer_site_not_found_page_with_everything(self):
        response = self.client.get("/admin-panel/no-such-page/")
        self.assertEqual(response.status_code, 404)
        self.assertIn("search_overlay_catalog", response.context)

    def test_the_customer_site_still_has_all_of_it(self):
        self.client.logout()
        response = self.client.get("/")
        for key in ("search_overlay_catalog", "featured_search_items", "search_overlay_collections_meta", "gown_sizes", "site_category_keys"):
            self.assertIn(key, response.context, key)
        self.assertIn("Admin Side Gown", titles(response))
