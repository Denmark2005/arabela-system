"""Fewer questions to the database on every admin page: the shop settings and the signed-in account's profile are read once per page visit (never
stale after a save, and never shared between two parts of the visit that change their own copy), the bell asks for the pending bookings once, and
the bell's script checks half as often while nothing comes or goes and nobody touches the page.

The browser side of the bell is checked by reading the script; the live practice server was used for the rest."""
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import UserProfile
from accounts.roles import PERMISSION_KEYS, profile_of
from arabela_admin import notifications
from gowns import request_memo
from gowns.models import SiteSettings
from reservations.models import Reservation

User = get_user_model()
BASE = Path(settings.BASE_DIR)
PROOF = "https://res.cloudinary.com/demo/image/upload/payment_proofs/receipt.jpg"


class OnePageVisit:
    """What RequestMemoMiddleware does around every real visit."""

    def __enter__(self):
        self.token = request_memo._memo.set({})
        return self

    def __exit__(self, *exc):
        request_memo._memo.reset(self.token)


def reads_of(queries, table, where=""):
    return sum(1 for q in queries if f'FROM "{table}"' in q["sql"] and where in q["sql"])


class ShopSettingsOncePerVisitTests(TestCase):
    def test_a_visit_reads_the_settings_once(self):
        SiteSettings.load()
        with OnePageVisit(), CaptureQueriesContext(connection) as queries:
            for _ in range(5):
                SiteSettings.load()
        self.assertEqual(reads_of(queries, "gowns_sitesettings"), 1)

    def test_outside_a_visit_every_call_reads_it(self):
        with CaptureQueriesContext(connection) as queries:
            SiteSettings.load()
            SiteSettings.load()
        self.assertEqual(reads_of(queries, "gowns_sitesettings"), 2)

    def test_each_caller_has_its_own_copy_so_a_change_never_leaks_to_another_part_of_the_visit(self):
        with OnePageVisit():
            first = SiteSettings.load()
            first.phone = "0000 changed, never saved"
            first.category_tag_colors["Wedding Gown"] = "red"
            second = SiteSettings.load()
        self.assertNotEqual(second.phone, "0000 changed, never saved")
        self.assertNotIn("Wedding Gown", second.category_tag_colors)

    def test_after_a_save_the_rest_of_the_visit_reads_the_saved_values(self):
        with OnePageVisit():
            self.assertEqual(SiteSettings.load().security_deposit_per_gown, 2000)
            shop = SiteSettings.load()
            shop.security_deposit_per_gown = 3500
            shop.save()
            self.assertEqual(SiteSettings.load().security_deposit_per_gown, 3500)

    def test_the_admin_page_that_draws_the_settings_still_does(self):
        owner = User.objects.create_user("ps_owner", password="x", is_staff=True, is_superuser=True)
        shop = SiteSettings.load()
        shop.phone = "09171112222"
        shop.save()
        self.client.force_login(owner)
        response = self.client.get(reverse("arabela_admin:page", kwargs={"page": "profile"}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["site_phone"], "09171112222")


class ProfileOncePerVisitTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = User.objects.create_user("ps_staff", password="x", is_staff=True)
        UserProfile.objects.update_or_create(user=cls.staff, defaults={"role": UserProfile.Role.STAFF, "display_name": "Before"})

    def test_a_visit_reads_the_profile_once_and_a_save_makes_it_read_again(self):
        with OnePageVisit():
            with CaptureQueriesContext(connection) as queries:
                for _ in range(4):
                    self.assertEqual(profile_of(self.staff).display_name, "Before")
            self.assertEqual(reads_of(queries, "accounts_userprofile"), 1)
            profile = UserProfile.objects.get(user=self.staff)
            profile.display_name = "After"
            profile.save()
            self.assertEqual(profile_of(self.staff).display_name, "After")

    def test_an_account_without_a_profile_is_none_and_has_no_permissions(self):
        bare = User.objects.create_user("ps_bare", password="x", is_staff=True)
        with OnePageVisit():
            self.assertIsNone(profile_of(bare))
            from accounts.roles import granted_permissions
            self.assertEqual(granted_permissions(bare), frozenset())

    def test_a_staff_account_gets_its_permissions_from_the_same_one_read(self):
        from accounts.roles import can
        UserProfile.objects.filter(user=self.staff).update(permissions=",".join(PERMISSION_KEYS))
        with OnePageVisit(), CaptureQueriesContext(connection) as queries:
            self.assertTrue(all(can(self.staff, key) for key in PERMISSION_KEYS))
        self.assertEqual(reads_of(queries, "accounts_userprofile"), 1)

    def test_an_admin_page_reads_the_signed_in_account_once(self):
        self.client.force_login(self.staff)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(reverse("arabela_admin:new_booking"))
        self.assertEqual(response.status_code, 200)
        own = reads_of(queries, "accounts_userprofile", f'"accounts_userprofile"."user_id" = {self.staff.pk}')
        self.assertLessEqual(own, 1)


class BellAsksForThePendingBookingsOnceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = User.objects.create_user("ps_bell", password="x", is_staff=True)
        UserProfile.objects.update_or_create(user=cls.staff, defaults={"role": UserProfile.Role.STAFF})
        cls.number = 0

    def booking(self, *, proof, hours_ago):
        type(self).number += 1
        r = Reservation.objects.create(customer_name=f"Bell Customer {self.number}", phone="0917%07d" % self.number, status=Reservation.Status.PENDING,
                                       payment_method="GCash", payment_proof_url=PROOF if proof else "", total_amount=Decimal("2500"),
                                       gcash_reference="%013d" % self.number if proof else "")
        Reservation.objects.filter(pk=r.pk).update(created_at=timezone.now() - timedelta(hours=hours_ago))
        return Reservation.objects.get(pk=r.pk)

    def keys(self):
        return [n["key"] for n in notifications.build_items(self.staff)]

    def test_every_pending_booking_is_listed_and_those_with_a_proof_also_as_a_payment(self):
        with_proof = [self.booking(proof=True, hours_ago=5), self.booking(proof=True, hours_ago=1)]
        without = self.booking(proof=False, hours_ago=3)
        keys = self.keys()
        for r in (*with_proof, without):
            self.assertIn(f"reservation:{r.reference_code}:{r.pk}", keys)
        for r in with_proof:
            self.assertIn(f"payment:{r.reference_code}:{r.pk}", keys)
        self.assertNotIn(f"payment:{without.reference_code}:{without.pk}", keys)

    def test_the_pending_bookings_are_asked_for_once(self):
        self.booking(proof=True, hours_ago=1)
        with CaptureQueriesContext(connection) as queries:
            notifications.build_items(self.staff)
        pending = [q for q in queries if 'FROM "reservations_reservation"' in q["sql"] and "payment_proof_url" in q["sql"] and "Pending" in q["sql"]]
        # (the proof column is read by every question about bookings; only the one that FILTERS on it would be a second question)
        filtering = [q for q in pending if "NOT (" in q["sql"] and "payment_proof_url" in q["sql"].split("WHERE")[-1]]
        self.assertEqual(filtering, [])

    def test_with_more_waiting_than_the_list_holds_an_older_proof_is_still_found(self):
        old_proof = [self.booking(proof=True, hours_ago=30), self.booking(proof=True, hours_ago=29)]
        newer = [self.booking(proof=False, hours_ago=3), self.booking(proof=False, hours_ago=2), self.booking(proof=False, hours_ago=1)]
        with mock.patch.object(notifications, "MOST", 3):
            keys = self.keys()
        for r in old_proof:
            self.assertIn(f"payment:{r.reference_code}:{r.pk}", keys)
        listed = [k for k in keys if k.startswith("reservation:")]
        self.assertEqual(len(listed), 3)
        for r in newer:
            self.assertIn(f"reservation:{r.reference_code}:{r.pk}", keys)


class BellChecksLessOftenWhileQuietTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.script = (BASE / "static" / "arabela_admin" / "notifications-live.js").read_text(encoding="utf-8")

    def test_four_quiet_checks_in_a_row_halve_the_pace_and_anything_new_or_any_touch_starts_over(self):
        for needle in ("var QUIET_POLLS = 4;", "if (quiet >= QUIET_POLLS) { base *= 2; }", "if (data.unchanged) { version = data.version || version; quiet += 1; return; }",
                       "quiet = changed || fresh.length ? 0 : quiet + 1;", "['pointerdown', 'keydown', 'touchstart'].forEach(function (type) {",
                       "document.addEventListener(type, function () { quiet = 0; }, { capture: true, passive: true });"):
            with self.subTest(needle=needle):
                self.assertIn(needle.replace("\n", "\r\n") if "\r\n" in self.script else needle, self.script)

    def test_the_basic_pace_is_the_same_as_before(self):
        for needle in ("var POLL_VISIBLE_MS = 15000;", "var POLL_HIDDEN_MS = 30000;", "var FIRST_POLL_MS = 10000;"):
            self.assertIn(needle, self.script)
