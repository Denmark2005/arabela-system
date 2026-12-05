"""The ring look (templates/arabela_admin/partials/ring_loading.html): when a list is asked for again in the same page, it hides, a ring turns where it was, and the new list
fades in. Used by the Dashboard's date buttons and the All receipts / Online payments tabs. These tests read the files (the real behaviour is checked in a browser)."""
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

BASE = Path(__file__).resolve().parent.parent
TEMPLATES = BASE / "templates" / "arabela_admin"
RING = (TEMPLATES / "partials" / "ring_loading.html").read_text(encoding="utf-8")


class TheSharedRingTests(SimpleTestCase):
    def test_the_ring_is_up_for_at_least_four_tenths_of_a_second_and_the_page_is_never_left_on_it(self):
        self.assertIn("var MIN_MS = 400;", RING)
        self.assertIn("Math.max(0, MIN_MS - (Date.now() - (shownAt.get(area) || 0)))", RING)
        # the drawing may fail; the ring and the height still go, and the page can be asked again
        self.assertIn("try { done(); } catch (e) {", RING)
        self.assertLess(RING.index("try { done(); }"), RING.index("area.removeAttribute('aria-busy');"))
        self.assertIn("area.style.removeProperty('--ar-ring-h');", RING)

    def test_a_second_press_keeps_the_first_ones_time_and_height_and_cancels_a_draw_that_was_waiting(self):
        begin = RING.split("begin: function", 1)[1].split("end: function", 1)[0]
        self.assertIn("cancelWaiting(area);", begin)
        self.assertIn("if (area.getAttribute('aria-busy') === 'true') { return; }", begin)
        self.assertLess(begin.index("cancelWaiting(area);"), begin.index("if (area.getAttribute('aria-busy') === 'true') { return; }"))

    def test_the_place_keeps_the_height_of_the_list_it_replaced_between_260_and_400_px_so_the_ring_stays_near_the_buttons(self):
        self.assertIn("Math.min(400, Math.max(260, height))", RING)
        self.assertIn("min-height: var(--ar-ring-h, 280px);", RING)

    def test_the_ring_is_the_catalogs_grey_ring_in_light_and_dark_and_is_announced(self):
        for needle in ("width: 2.5rem; height: 2.5rem;", "border: 4px solid #d0d5dd; border-top-color: transparent;", ".dark .ar-ring::before { border-color: #475467;",
                       "animation: ar-ring-spin 1s linear infinite;", "@keyframes ar-ring-in"):
            with self.subTest(needle=needle):
                self.assertIn(needle, RING)

    def test_nothing_dims_a_list_while_it_loads_any_more(self):
        pages = [TEMPLATES / "dashboard.html", TEMPLATES / "payments.html", *(TEMPLATES / "partials").glob("*.html")]
        for path in pages:
            text = path.read_text(encoding="utf-8")
            with self.subTest(file=path.name):
                self.assertNotRegex(text, r'\[aria-busy="true"\][^{]*\{[^}]*opacity')
        # and no other page's way of loading was touched: only these three pages use the ring (the Dashboard, Payments and ID Checks)
        users = sorted(p.name for p in TEMPLATES.rglob("*.html") if '{% include "arabela_admin/partials/ring_loading.html" %}' in p.read_text(encoding="utf-8"))
        self.assertEqual(users, ["dashboard.html", "id-checks.html", "payments.html"])


class ThePagesUseTheRingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create_superuser("ring_owner", "ring.owner@gmail.com", "x")

    def setUp(self):
        self.client.force_login(self.owner)

    def test_the_payments_lists_have_one_ring_after_their_list_inside_the_same_box(self):
        for tab in ("payment_receipts", "payment_online"):
            html = self.client.get(reverse(f"arabela_admin:{tab}")).content.decode()
            with self.subTest(tab=tab):
                self.assertEqual(html.count('<div class="ar-ring" role="status">'), 1)
                self.assertEqual(html.count('<div class="pl-list">'), 1)
                self.assertLess(html.index('<div class="pl-list">'), html.index('<div class="ar-ring"'))
                self.assertIn("window.arabelaRing = {", html)                                                  # the shared helper is on the page, before the script that uses it
                self.assertLess(html.index("window.arabelaRing = {"), html.index("ring = window.arabelaRing"))
                answer = self.client.get(reverse(f"arabela_admin:{tab}"), {"part": "list"}).json()["html"]
                self.assertEqual(answer.count('class="ar-ring"'), 1)                                              # drawn again with the list, still hidden until the next press
                self.assertNotIn("<script", answer)

    def test_the_bookings_tab_and_the_other_pages_do_not_load_the_ring(self):
        for name in ("payments", "reservation_records", "rental_history", "active_reservations", "gown_catalog"):
            html = self.client.get(reverse(f"arabela_admin:{name}")).content.decode()
            with self.subTest(page=name):
                self.assertNotIn("window.arabelaRing", html)

    def test_the_dashboard_has_the_ring_inside_its_results_and_the_helper_before_its_script(self):
        html = self.client.get(reverse("arabela_admin:dashboard")).content.decode()
        self.assertEqual(html.count('<div class="ar-ring" role="status">'), 1)
        results = html.split('id="db-results"', 1)[1].split('<div class="col-span-12">', 1)[0]
        self.assertIn('<div class="ar-ring" role="status">', results)
        self.assertLess(html.index("window.arabelaRing = {"), html.index("ring = window.arabelaRing"))
