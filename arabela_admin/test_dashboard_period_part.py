"""The Dashboard's "By date" buttons ask the server for their own part only (?part=period): a few questions instead of the whole Dashboard's, the same
markup the full page draws, closed to everyone who is not staff, and showing earnings only to who may see them.

The page's script (one request at a time, the newest press wins, the wait said out loud) is checked by reading it; the live-updates file's new
setRegions is checked the same way. The browser itself was tried in the practice server."""
import re
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import UserProfile
from accounts.roles import PERMISSION_KEYS
from arabela_admin.test_dashboard_redesign import region
from reservations.models import Payment
from reservations.test_ledger import make_booking, pay

User = get_user_model()
URL = reverse("arabela_admin:dashboard")
P = Payment.Purpose
BASE = Path(settings.BASE_DIR)


def plain(markup):
    return " ".join(markup.split())


class PeriodPartTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user("pp_owner", password="x", is_staff=True, is_superuser=True)
        cls.today = timezone.localdate()

    def setUp(self):
        self.client.force_login(self.owner)
        pay(make_booking(pickup=5, ret=9), P.FULL, "5500")

    def part(self, **params):
        return self.client.get(URL, {"part": "period", **params})

    def choices(self):
        start = self.today - timedelta(days=3)
        return [{}, {"period": "all"}, {"period": "today"}, {"period": "week"}, {"period": "month"},
                {"period": "custom", "from": start.isoformat(), "to": self.today.isoformat()},
                {"period": "custom"}, {"period": "custom", "from": self.today.isoformat(), "to": start.isoformat()}]

    def test_the_small_answer_holds_exactly_what_the_full_page_draws_for_every_choice(self):
        for params in self.choices():
            with self.subTest(params=params):
                page = self.client.get(URL, params).content.decode()
                answer = self.part(**params)
                self.assertEqual((answer.status_code, answer["Content-Type"].split(";")[0]), (200, "application/json"))
                data = answer.json()
                self.assertEqual(set(data), {"figures", "transactions"})
                self.assertEqual(plain(data["figures"]), plain(region(page, "period-figures")))
                self.assertEqual(plain(data["transactions"]), plain(region(page, "latest-transactions")))

    def test_it_really_holds_the_money_and_the_payments(self):
        data = self.part(period="all").json()
        for piece in ("Rental Income", "&#8369;3,500.00", "Reservations", "Payment received", "Wedding Gown 1"):
            with self.subTest(piece=piece):
                self.assertIn(piece, data["figures"] + data["transactions"])
        self.assertIn("All dates", data["figures"])

    def test_dates_that_cannot_be_used_say_so_and_show_nothing_else(self):
        data = self.part(period="custom").json()
        self.assertIn("Pick a From date and a To date above, then press Show.", data["figures"])
        self.assertNotIn("Rental Income", data["figures"])
        self.assertNotIn("lt-card", data["transactions"])

    def test_it_asks_the_database_far_less_than_the_whole_page(self):
        with CaptureQueriesContext(connection) as page:
            self.client.get(URL, {"period": "today"})
        with CaptureQueriesContext(connection) as small:
            self.part(period="today")
        self.assertLess(len(small), len(page) / 2, (len(small), len(page)))
        self.assertLessEqual(len(small), 16)

    def test_what_the_answer_asks_does_not_grow_with_the_payments(self):
        with CaptureQueriesContext(connection) as few:
            self.part(period="all")
        for _ in range(6):
            pay(make_booking(pickup=5, ret=9), P.FULL, "5500")
        with CaptureQueriesContext(connection) as many:
            self.part(period="all")
        self.assertEqual(len(many), len(few))

    def test_staff_without_the_income_permission_get_no_earnings(self):
        staff = User.objects.create_user("pp_staff", password="x", is_staff=True)
        UserProfile.objects.update_or_create(user=staff, defaults={"role": UserProfile.Role.STAFF,
                                                                  "permissions": ",".join(k for k in PERMISSION_KEYS if k != "see_income")})
        self.client.force_login(staff)
        page = self.client.get(URL, {"period": "all"}).content.decode()
        data = self.part(period="all").json()
        self.assertNotIn("Rental Income", data["figures"])
        self.assertIn("Reservations", data["figures"])
        self.assertEqual(plain(data["figures"]), plain(region(page, "period-figures")))
        self.assertEqual(plain(data["transactions"]), plain(region(page, "latest-transactions")))

    def test_a_visitor_and_a_customer_are_turned_away_like_for_the_page(self):
        self.client.logout()
        for who in (None, User.objects.create_user("pp_customer", password="x")):
            if who is not None:
                self.client.force_login(who)
            answer = self.part(period="all")
            self.assertEqual(answer.status_code, 302, who)
            self.assertNotIn(b"figures", answer.content)

    def test_an_ordinary_visit_of_the_page_is_unchanged_by_the_new_parameter(self):
        page = self.client.get(URL, {"period": "all", "part": "other"})
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'id="db-results"', page.content)


class PeriodPartScriptTests(TestCase):
    """The script reads the new answer the way the answer is written, and a slow server can never leave the boxes grey for good."""

    @classmethod
    def setUpTestData(cls):
        cls.page = (BASE / "templates" / "arabela_admin" / "dashboard.html").read_text(encoding="utf-8")
        cls.live = (BASE / "static" / "arabela_admin" / "live-regions.js").read_text(encoding="utf-8")

    def test_one_request_at_a_time_and_the_newest_press_wins(self):
        for needle in ("if (sending || !wanted) { return; }", "part.searchParams.set('part', 'period')", "if (wanted) { send(); return; }",
                       "wanted = { url: url, key: key };", "ArabelaLive.setRegions({ 'period-figures': data.figures, 'latest-transactions': data.transactions })"):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.page)
        self.assertNotIn("refreshNow", self.page)                                        # the whole page is no longer asked for by a date button

    def test_the_wait_is_a_ring_and_a_failed_answer_is_said_and_never_left_on_the_ring(self):
        self.assertIn('id="db-wait"', self.page)                                                    # still the place for "could not be loaded"
        self.assertNotIn("say('Loading...')", self.page)                                            # no "Loading..." line any more
        self.assertIn("ring.begin(results, results);", self.page)
        self.assertIn("These dates could not be loaded just now. Press the button again.", self.page)
        # both the way out of a good answer and the way out of a failed one go through ring.end, which takes the ring away whatever happens
        self.assertEqual(self.page.count("ring.end(results, function () {"), 2)
        self.assertIn('.db-results[aria-busy="true"] > [data-live-region] { display: none; }', self.page)
        self.assertNotRegex(self.page, r'\.db-results\[aria-busy="true"\][^{]*\{[^}]*opacity')                    # the old fade-to-grey is gone
        self.assertEqual(self.page.count('<div class="ar-ring" role="status">'), 1)
        self.assertIn("setTimeout(function () { if (controller) { controller.abort(); } }, 25000)", self.page)

    def test_a_ended_session_or_an_old_script_opens_the_address_as_before(self):
        self.assertIn("if (res.redirected || res.status === 401 || res.status === 403) { return null; }", self.page)
        self.assertIn("if (data === null) { window.location.assign(now.url); return; }", self.page)
        self.assertIn("if (!drawn) { window.location.assign(now.url); return; }", self.page)
        self.assertIn("if (!window.fetch || !window.URL) { window.location.assign(url); return; }", self.page)

    def test_the_live_updates_take_a_part_handed_over_and_forget_older_checks(self):
        body = self.live[self.live.index("function setRegions("):self.live.index("// ----", self.live.index("function setRegions("))]
        for needle in ("generation += 1;", "part.kind !== 'html'", "/<script[\\s>]/i.test(markup)", "swap(name);", "holder.innerHTML = markup;"):
            with self.subTest(needle=needle):
                self.assertIn(needle, body)
        self.assertIn("setRegions: setRegions,", self.live)

    def test_the_two_boxes_come_from_the_shared_partials_on_the_page_and_in_the_answer(self):
        for name in ("period_figures", "period_transactions"):
            with self.subTest(name=name):
                self.assertIn('{% include "arabela_admin/partials/dashboard_' + name + '.html" %}', self.page)
                self.assertTrue((BASE / "templates" / "arabela_admin" / "partials" / f"dashboard_{name}.html").is_file())
        self.assertEqual(len(re.findall(r'data-live-region="(?:period-figures|latest-transactions)"', self.page)), 2)
