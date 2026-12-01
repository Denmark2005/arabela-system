"""The admin bell: what customers do online is announced, every entry opens the page that lists it, and a clicked one leaves the bell of the account
that clicked it (arabela_admin/notifications.py, accounts.NotificationRead)."""
import json
import re
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import ProgrammingError, connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import NotificationRead, UserProfile
from arabela_admin import notifications
from gowns.models import Gown
from gowns.test_over_deposit import OverBase
from reservations.models import (CancellationRecord, CancelRequest, DateChangeRequest, GownChange, Payment, PaymentAttempt, Reservation,
                                 ReservationItem)

User = get_user_model()
D = Decimal
BELL = re.compile(r'<div\s+id="arabela-notifier".*?<!-- Notification Menu Area -->', re.S)


def keys_of(user):
    return [n["key"] for n in notifications.build_items(user)]


def entry(user, prefix):
    found = [n for n in notifications.build_items(user) if n["key"].startswith(prefix)]
    assert len(found) == 1, (prefix, [n["key"] for n in notifications.build_items(user)])
    return found[0]


def without_the_bell(html):
    """The page itself: the bell on every page also says booking numbers."""
    stripped, found = BELL.subn("", html)
    assert found == 1, "the bell was not found on the page"
    return stripped


class Accounts:
    @classmethod
    def make_accounts(cls):
        cls.maria = User.objects.create_user("nr_maria", password="x", is_staff=True, first_name="Maria")
        UserProfile.objects.update_or_create(user=cls.maria, defaults={"role": UserProfile.Role.STAFF})
        cls.owner = User.objects.create_user("nr_owner", password="x", is_staff=True, first_name="Olive")
        UserProfile.objects.update_or_create(user=cls.owner, defaults={"role": UserProfile.Role.OWNER})

    def click(self, user, keys, client=None):
        client = client or Client()
        client.force_login(user)
        return client.post(reverse("arabela_admin:admin_notifications_read"), data=json.dumps({"keys": keys}), content_type="application/json")


class OnlineNewsTests(Accounts, OverBase):
    """Bookings and payments customers make online, through the real checkout (a stand-in payment service)."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.make_accounts()

    def setUp(self):
        super().setUp()
        patcher = patch.object(notifications, "ONLINE_NEWS_SINCE", timezone.now() - timedelta(days=60))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_booking_paid_online_is_announced_and_opens_it_on_active_reservations(self):
        booking = self.booked()
        item = entry(self.maria, "newbooking:")
        self.assertEqual((item["key"], item["kind"], item["level"], item["news"], item["alert"]),
                         (f"newbooking:{booking.pk}", "reservation", "info", True, True))
        self.assertEqual((item["actor"], item["subject"], item["module"]), ("Ana Cruz", booking.reference_code, "Reservations"))
        self.assertEqual(item["text"], "booked Xendit Gown One and paid ₱2,000.00 online:")
        self.assertEqual(item["url"], reverse("arabela_admin:active_reservations") + f"?search={booking.reference_code}")
        self.client.force_login(self.maria)
        page = self.client.get(item["url"]).content.decode()
        self.assertIn(booking.reference_code, without_the_bell(page))
        self.assertEqual(keys_of(self.maria)[0], item["key"])                                    # on top

    def test_two_gowns_in_one_booking_are_one_notification(self):
        booking = self.booked([self.dated(), self.dated(self.gown2)])
        item = entry(self.maria, "newbooking:")
        self.assertEqual(item["text"], "booked Xendit Gown One and 1 more and paid ₱4,000.00 online:")
        self.assertEqual(item["key"], f"newbooking:{booking.pk}")

    def test_it_goes_after_a_week_and_nothing_older_than_the_update_is_announced(self):
        booking = self.booked()
        attempts = PaymentAttempt.objects.filter(reservation=booking)
        attempts.update(finished_at=timezone.now() - timedelta(days=6, hours=23))
        self.assertIn(f"newbooking:{booking.pk}", keys_of(self.maria))
        attempts.update(finished_at=timezone.now() - timedelta(days=7, minutes=1))
        self.assertNotIn(f"newbooking:{booking.pk}", keys_of(self.maria))
        attempts.update(finished_at=timezone.now() - timedelta(hours=2))
        with patch.object(notifications, "ONLINE_NEWS_SINCE", timezone.now() - timedelta(hours=1)):
            self.assertNotIn(f"newbooking:{booking.pk}", keys_of(self.maria))

    def test_a_booking_cancelled_since_is_told_as_the_cancellation_which_opens_all_bookings(self):
        booking = self.booked()
        response = self.client.post(reverse("gowns:reservation_item_cancel", args=[booking.items.get().pk]),
                                    data={"reason": "event_cancelled"}, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        keys = keys_of(self.maria)
        self.assertNotIn(f"newbooking:{booking.pk}", keys)
        item = entry(self.maria, "cancelled:")
        self.assertEqual(item["url"], reverse("arabela_admin:reservation_records") + f"?search={booking.reference_code}")

    def test_a_balance_paid_online_is_announced_and_opens_its_payments(self):
        booking = self.booked()
        started = self.client.post(reverse("gowns:balance_pay_start", args=[booking.items.get().pk]))
        self.assertEqual(started.status_code, 200, started.content)
        attempt = PaymentAttempt.objects.filter(payload__booking_balance=booking.pk).get()
        self.assertEqual(self.pay_and_confirm(attempt)["state"], "balance_paid")
        item = entry(self.maria, "paidonline:")
        self.assertEqual((item["key"], item["kind"], item["news"], item["text"], item["subject"]),
                         (f"paidonline:{attempt.pk}", "payment", True, "paid ₱3,500.00 online on", booking.reference_code))
        self.assertEqual(item["url"], reverse("arabela_admin:payments") + f"?open={booking.pk}")
        keys = keys_of(self.maria)
        self.assertLess(keys.index(item["key"]), keys.index(f"newbooking:{booking.pk}"))        # the newer news is above

    def test_what_staff_take_at_the_shop_is_not_announced(self):
        booking = self.booked()
        original = PaymentAttempt.objects.get(reservation=booking)
        for source in (PaymentAttempt.Source.WALKIN, PaymentAttempt.Source.SHOP):
            PaymentAttempt.objects.filter(pk=original.pk).update(source=source)
            self.assertFalse([k for k in keys_of(self.maria) if k.startswith(("newbooking:", "paidonline:"))], source)

    def test_a_payment_that_never_arrived_is_not_announced(self):
        self.started(items=[self.dated()])
        self.assertFalse([k for k in keys_of(self.maria) if k.startswith("newbooking:")])

    def test_clicked_it_is_gone_for_that_account_only(self):
        booking = self.booked()
        key = f"newbooking:{booking.pk}"
        before = len(keys_of(self.maria))
        self.assertEqual(self.click(self.maria, [key]).status_code, 200)
        self.assertNotIn(key, keys_of(self.maria))
        self.assertEqual(len(keys_of(self.maria)), before - 1)
        self.assertIn(key, keys_of(self.owner))
        self.client.force_login(self.maria)
        page = self.client.get(reverse("arabela_admin:dashboard"))                              # ... and on every page
        self.assertNotIn(key, page.context["admin_notification_keys"])
        feed = self.client.get(reverse("arabela_admin:admin_notifications_feed")).json()
        self.assertNotIn(key, [i["key"] for i in feed["items"]])
        self.assertNotIn(f'data-key="{key}"', feed["html"]["list"] + feed["html"]["modal"])


class ClickTests(Accounts, TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.make_accounts()
        cls.customer = User.objects.create_user("nr_customer", "nr.customer@gmail.com", "x", first_name="Cora")

    def setUp(self):
        self.today = timezone.localdate()

    def booking(self, *, status=Reservation.Status.CONFIRMED, stage=ReservationItem.Stage.PICKUP, pickup=3, back=7, name="Cora Cruz"):
        reservation = Reservation.objects.create(customer=self.customer, customer_name=name, status=status, channel=Reservation.Channel.ONLINE,
                                                 security_deposit=D("2000"), rental_subtotal=D("1500"), total_amount=D("3500"))
        item = ReservationItem.objects.create(reservation=reservation, gown_name="Click Gown", stage=stage,
                                              rental_date=self.today + timedelta(days=pickup), return_date=self.today + timedelta(days=back))
        return reservation, item

    def gown(self, status=Gown.Status.OUT_OF_STOCK, number=1):
        return Gown.objects.create(gown_id=f"NR-{number:03d}", name=f"Read Gown {number}", category=Gown.Category.GUEST_GOWN, color_name="Red",
                                   color_code="RD", size=Gown.Size.MEDIUM, rental_price=D("900"), status=status)

    # ---- order -------------------------------------------------------------------------------------------------
    def test_customer_news_newest_first_then_the_work_by_urgency_then_stock(self):
        self.gown()
        _, overdue = self.booking(stage=ReservationItem.Stage.RESERVED, pickup=-8, back=-3, name="Late Lara")
        older, _ = self.booking(status=Reservation.Status.PENDING, name="Older Olga")
        Reservation.objects.filter(pk=older.pk).update(created_at=timezone.now() - timedelta(days=2))
        newer, _ = self.booking(status=Reservation.Status.PENDING, name="Newer Nina")
        got = notifications.build_items(self.maria)
        self.assertEqual([n["key"].split(":")[0] for n in got], ["reservation", "reservation", "overdue", "inventory"])
        self.assertEqual([n["actor"] for n in got[:2]], ["Newer Nina", "Older Olga"])
        self.assertEqual((got[-1]["level"], got[-1]["alert"]), ("info", False))                  # staff's own doing: quiet and not urgent

    def test_an_unpaid_booking_staff_recorded_is_their_to_do_and_does_not_chime(self):
        reservation, _ = self.booking(status=Reservation.Status.PENDING)
        Reservation.objects.filter(pk=reservation.pk).update(channel=Reservation.Channel.WALK_IN, customer=None)
        item = entry(self.maria, "reservation:")
        self.assertEqual((item["news"], item["alert"]), (False, False))

    # ---- clicking ----------------------------------------------------------------------------------------------
    def test_every_entry_can_be_clicked_away_and_the_work_stays_on_its_page(self):
        reservation, _ = self.booking(stage=ReservationItem.Stage.RESERVED, pickup=-8, back=-3)
        key = entry(self.maria, "overdue:")["key"]
        self.assertEqual(self.click(self.maria, [key]).json(), {"success": True})
        self.assertEqual(keys_of(self.maria), [])
        self.client.force_login(self.maria)
        page = self.client.get(reverse("arabela_admin:active_reservations")).content.decode()
        self.assertIn(reservation.reference_code, without_the_bell(page))
        self.assertIn(key, keys_of(self.owner))

    def test_saying_it_twice_is_harmless(self):
        self.booking(status=Reservation.Status.PENDING)
        key = entry(self.maria, "reservation:")["key"]
        for _ in range(3):
            self.assertEqual(self.click(self.maria, [key, key]).status_code, 200)
        self.assertEqual(NotificationRead.objects.filter(user=self.maria).count(), 1)

    def test_mark_all_clears_the_bell_and_a_new_booking_still_arrives(self):
        self.gown()
        self.booking(status=Reservation.Status.PENDING)
        self.booking(stage=ReservationItem.Stage.RESERVED, pickup=-8, back=-3)
        everything = keys_of(self.maria)
        self.assertGreaterEqual(len(everything), 3)
        self.assertEqual(self.click(self.maria, everything).status_code, 200)
        self.client.force_login(self.maria)
        feed = self.client.get(reverse("arabela_admin:admin_notifications_feed")).json()
        self.assertEqual((feed["count"], feed["urgent"], feed["items"], feed["html"]["badge"].strip()), (0, 0, [], ""))
        self.assertIn("All caught up", feed["html"]["list"])
        fresh, _ = self.booking(status=Reservation.Status.PENDING, name="Fresh Fay")
        self.assertEqual(keys_of(self.maria), [f"reservation:{fresh.reference_code}:{fresh.pk}"])

    def test_a_long_list_is_listed_whole_so_each_click_takes_one_off_the_number(self):
        for number in range(1, 15):
            self.booking(stage=ReservationItem.Stage.RESERVED, pickup=-8, back=-3, name=f"Late {number}")
        overdue = [k for k in keys_of(self.maria) if k.startswith("overdue:")]
        self.assertEqual(len(overdue), 14)
        self.click(self.maria, overdue[:1])
        self.assertEqual(len([k for k in keys_of(self.maria) if k.startswith("overdue:")]), 13)

    # ---- it comes back only when it should ---------------------------------------------------------------------
    def test_an_overdue_gown_is_told_again_when_it_reaches_seven_days(self):
        _, item = self.booking(stage=ReservationItem.Stage.RESERVED, pickup=-10, back=-6)
        first = entry(self.maria, "overdue:")
        self.click(self.maria, [first["key"]])
        self.assertEqual(keys_of(self.maria), [])
        with patch("django.utils.timezone.localdate", return_value=self.today + timedelta(days=1)):
            again = entry(self.maria, "overdue:")
        self.assertEqual(again["key"], first["key"] + ":report")
        self.assertIn("can be reported as not returned", again["title"])

    def test_a_return_date_moved_later_and_missed_again_is_a_new_notification(self):
        _, item = self.booking(stage=ReservationItem.Stage.RESERVED, pickup=-10, back=-3)
        self.click(self.maria, [entry(self.maria, "overdue:")["key"]])
        ReservationItem.objects.filter(pk=item.pk).update(return_date=self.today - timedelta(days=1))
        self.assertEqual(entry(self.maria, "overdue:")["key"], f"overdue:{item.pk}:{self.today - timedelta(days=1):%Y-%m-%d}")

    def test_a_missed_pick_up_is_told_again_once_the_event_has_passed(self):
        reservation, item = self.booking(pickup=-1, back=5)
        ReservationItem.objects.filter(pk=item.pk).update(event_date=self.today + timedelta(days=1))
        first = entry(self.maria, "late_pickup:")
        self.click(self.maria, [first["key"]])
        self.assertEqual(keys_of(self.maria), [])
        with patch("django.utils.timezone.localdate", return_value=self.today + timedelta(days=2)):
            again = entry(self.maria, "late_pickup:")
        self.assertEqual((again["key"], again["level"]), (first["key"] + ":decide", "critical"))

    def test_a_gown_out_of_stock_again_is_told_again(self):
        gown = self.gown()
        self.click(self.maria, [entry(self.maria, "inventory:")["key"]])
        self.assertEqual(keys_of(self.maria), [])
        self.assertEqual(NotificationRead.objects.count(), 1)
        Gown.objects.filter(pk=gown.pk).update(status=Gown.Status.AVAILABLE)
        self.assertEqual(keys_of(self.maria), [])
        self.assertEqual(NotificationRead.objects.count(), 0)                                    # the click on a condition that is over is forgotten
        Gown.objects.filter(pk=gown.pk).update(status=Gown.Status.OUT_OF_STOCK)
        self.assertEqual([k.split(":")[0] for k in keys_of(self.maria)], ["inventory"])

    def test_a_customer_flagged_again_is_told_again_and_other_accounts_keep_their_own(self):
        profile, _ = UserProfile.objects.update_or_create(user=self.customer, defaults={"is_flagged": True})
        key = entry(self.maria, "customer:")["key"]
        self.click(self.maria, [key])
        self.click(self.owner, [key])
        UserProfile.objects.filter(pk=profile.pk).update(is_flagged=False)
        keys_of(self.maria)
        self.assertEqual(list(NotificationRead.objects.values_list("user__username", flat=True)), ["nr_owner"])
        UserProfile.objects.filter(pk=profile.pk).update(is_flagged=True)
        self.assertIn(key, keys_of(self.maria))
        self.assertNotIn(key, keys_of(self.owner))

    def test_a_call_reminder_read_the_day_before_comes_back_on_the_day(self):
        reservation, _ = self.booking(pickup=1, back=5)
        Reservation.objects.filter(pk=reservation.pk).update(customer=None, channel=Reservation.Channel.WALK_IN)
        first = entry(self.maria, "call:")
        self.assertEqual(first["level"], "info")
        self.click(self.maria, [first["key"]])
        self.assertEqual([k for k in keys_of(self.maria) if k.startswith("call:")], [])
        with patch("django.utils.timezone.localdate", return_value=self.today + timedelta(days=1)):
            again = entry(self.maria, "call:")
        self.assertEqual((again["key"], again["level"]), (first["key"] + ":today", "warning"))

    def test_a_date_payment_that_arrives_after_not_paid_in_time_is_told_too(self):
        reservation, item = self.booking(pickup=3, back=7)
        request = DateChangeRequest.objects.create(
            reservation=reservation, item=item, from_pickup=item.rental_date, from_return=item.return_date, hold_start=item.rental_date,
            hold_end=item.return_date, amount=D("500"), status=DateChangeRequest.Status.EXPIRED, expires_at=timezone.now(),
            finished_at=timezone.now())
        first = entry(self.maria, "datereq:")
        self.click(self.maria, [first["key"]])
        self.assertEqual([k for k in keys_of(self.maria) if k.startswith("datereq:")], [])
        payment = Payment.objects.create(reservation=reservation, purpose=Payment.Purpose.values[0], amount=D("500"), provider="xendit")
        DateChangeRequest.objects.filter(pk=request.pk).update(status=DateChangeRequest.Status.APPLIED, payment=payment)
        again = entry(self.maria, "datereq:")
        self.assertEqual((again["key"], again["news"]), (f"datereq:{request.pk}:applied", True))

    def test_an_online_payment_whose_refund_then_fails_is_told_again(self):
        attempt = PaymentAttempt.objects.create(
            token="n" * 24, source=PaymentAttempt.Source.ONLINE, status=PaymentAttempt.Status.FLAGGED, purpose="deposit", amount=D("2000"),
            paid_amount=D("2000"), customer_name="Flag Fe", paid_at=timezone.now(), expires_at=timezone.now())
        first = entry(self.maria, "online:")
        self.click(self.maria, [first["key"]])
        self.assertEqual(keys_of(self.maria), [])
        PaymentAttempt.objects.filter(pk=attempt.pk).update(status=PaymentAttempt.Status.REFUNDED, refund_status="failed")
        again = entry(self.maria, "online:")
        self.assertEqual(again["key"], first["key"] + ":refund")
        self.assertIn("refund did not go through", again["title"])

    def test_a_booking_number_used_again_after_a_data_wipe_is_still_announced(self):
        first, _ = self.booking(status=Reservation.Status.PENDING)
        code = first.reference_code
        self.click(self.maria, keys_of(self.maria))
        first.delete()
        again, _ = self.booking(status=Reservation.Status.PENDING)
        Reservation.objects.filter(pk=again.pk).update(reference_code=code)                    # the numbering started over
        self.assertEqual(keys_of(self.maria), [f"reservation:{code}:{again.pk}"])

    # ---- every link --------------------------------------------------------------------------------------------
    def test_every_entry_opens_a_page_that_lists_what_it_says(self):
        pending, _ = self.booking(status=Reservation.Status.PENDING, name="Pending Pia")
        late, _ = self.booking(stage=ReservationItem.Stage.RESERVED, pickup=-8, back=-3, name="Overdue Ora")
        missed, _ = self.booking(pickup=-2, back=3, name="Missed Mia")
        gown = self.gown(number=7)
        UserProfile.objects.update_or_create(user=self.customer, defaults={"is_flagged": True})
        expected = {f"reservation:{pending.reference_code}": ("pending_approval", pending.reference_code),
                    "overdue:": ("active_reservations", late.reference_code),
                    "late_pickup:": ("active_reservations", missed.reference_code),
                    "inventory:": ("gown_catalog", gown.gown_id),
                    "customer:": ("clients", self.customer.email)}
        self.client.force_login(self.owner)
        for prefix, (page, words) in expected.items():
            with self.subTest(prefix=prefix):
                item = entry(self.owner, prefix)
                self.assertTrue(item["url"].startswith(reverse(f"arabela_admin:{page}") + "?"), item["url"])
                response = self.client.get(item["url"])
                self.assertEqual(response.status_code, 200)
                self.assertIn(words, without_the_bell(response.content.decode()))

    # ---- safe --------------------------------------------------------------------------------------------------
    def test_only_a_signed_in_admin_can_save_a_click_and_only_by_post(self):
        url = reverse("arabela_admin:admin_notifications_read")
        body = json.dumps({"keys": ["inventory:1"]})
        visitor = Client()
        self.assertEqual(visitor.post(url, data=body, content_type="application/json").status_code, 401)
        self.assertEqual(self.click(self.customer, ["inventory:1"]).status_code, 401)
        self.client.force_login(self.maria)
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(NotificationRead.objects.count(), 0)

    def test_a_request_that_is_not_a_list_of_notification_keys_saves_nothing(self):
        self.client.force_login(self.maria)
        url = reverse("arabela_admin:admin_notifications_read")
        bad = [b"", b"not json", b"[1]", b"\"x\"", json.dumps({}), json.dumps({"keys": "inventory:1"}), json.dumps({"keys": []}),
               json.dumps({"keys": [1]}), json.dumps({"keys": ["no-colon"]}), json.dumps({"keys": ["inventory:1", "has space:2"]}),
               json.dumps({"keys": ["inventory:<script>"]}), json.dumps({"keys": ["inventory:" + "9" * 200]}),
               json.dumps({"keys": ["inventory:1"] * (notifications.READ_AT_ONCE + 1)})]
        for body in bad:
            with self.subTest(body=body[:60]):
                self.assertEqual(self.client.post(url, data=body, content_type="application/json").status_code, 400)
        self.assertEqual(NotificationRead.objects.count(), 0)

    def test_every_key_the_bell_makes_passes_the_check(self):
        self.gown()
        self.booking(status=Reservation.Status.PENDING)
        self.booking(stage=ReservationItem.Stage.RESERVED, pickup=-20, back=-12)
        self.booking(pickup=-2, back=3)
        self.booking(pickup=0, back=4)
        UserProfile.objects.update_or_create(user=self.customer, defaults={"is_flagged": True})
        made = keys_of(self.owner) + ["payment:balance:5:2026-12-01", "overback:5:1500.00", "call:pickup:5:2026-12-01", "cancelreq:3:late",
                                      "cancelreq-declined:3", "paidonline:12", "gcashcheck:RSV-2026-0001:12", "late_pickup:5:2026-11-27:decide",
                                      "datereq:3:applied", "online:4:refund", "call:return:5:2026-12-01:today"]
        self.assertEqual(notifications.valid_keys(made), list(dict.fromkeys(made)))
        self.assertEqual(len(notifications.valid_keys([f"overdue:{n}:2026-12-01:report" for n in range(2500)])), 2500)      # a very long bell

    def test_the_page_token_is_required(self):
        self.gown()
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.maria)
        url = reverse("arabela_admin:admin_notifications_read")
        body = json.dumps({"keys": [entry(self.maria, "inventory:")["key"]]})
        self.assertEqual(strict.post(url, data=body, content_type="application/json").status_code, 403)
        page = strict.get(reverse("arabela_admin:dashboard")).content.decode()
        self.assertIn(f'data-notif-read="{url}"', page)
        token = strict.cookies["csrftoken"].value
        self.assertEqual(strict.post(url, data=body, content_type="application/json", HTTP_X_CSRFTOKEN=token).status_code, 200)

    def test_before_the_database_update_nothing_breaks(self):
        self.gown()
        missing = ProgrammingError('relation "accounts_notificationread" does not exist')
        self.client.force_login(self.maria)
        with patch.object(NotificationRead.objects, "filter", side_effect=missing):
            self.assertEqual([k.split(":")[0] for k in keys_of(self.maria)], ["inventory"])
            self.assertEqual(self.client.get(reverse("arabela_admin:dashboard")).status_code, 200)
            self.assertEqual(self.client.get(reverse("arabela_admin:admin_notifications_feed")).status_code, 200)
        with patch.object(NotificationRead.objects, "bulk_create", side_effect=missing):
            response = self.click(self.maria, ["inventory:1"])
        self.assertEqual(response.status_code, 503)
        self.assertIn("database needs its update", response.json()["error"])

    def test_clicks_cost_no_extra_questions_however_many_there_are(self):
        for number in range(1, 9):
            self.gown(number=number)
        keys = keys_of(self.maria)
        self.click(self.maria, keys[:1])
        with CaptureQueriesContext(connection) as few:
            keys_of(self.maria)
        self.click(self.maria, keys[:7])
        with CaptureQueriesContext(connection) as many:
            keys_of(self.maria)
        self.assertEqual(len(few), len(many))

    def test_a_longer_bell_asks_the_database_no_more_questions(self):
        def many(count, start):
            for number in range(start, start + count):
                reservation, item = self.booking(stage=ReservationItem.Stage.RESERVED, pickup=-8, back=-3, name=f"Late {number}")
                waiting, gown_line = self.booking(pickup=3, back=7, name=f"Asked {number}")
                CancelRequest.objects.create(reservation=waiting, item_ids=str(gown_line.pk), requested_by=self.maria, requested_by_name="Maria",
                                             reason_key="customer_asked")
                cancelled, _ = self.booking(status=Reservation.Status.CANCELLED, name=f"Gone {number}")
                CancellationRecord.objects.create(reservation=cancelled, by=CancellationRecord.By.CUSTOMER, reason="event_cancelled")
                changed, line = self.booking(pickup=4, back=8, name=f"Swap {number}")
                GownChange.objects.create(reservation=changed, item=line, by=GownChange.By.CUSTOMER, old_gown_name="A", new_gown_name="B",
                                          old_price=D("900"), new_price=D("900"), slip_number=f"GC-2026-9{number:05d}")

        many(2, 1)
        notifications.build_items(self.owner)      # the very first read also creates the shop-settings row
        with CaptureQueriesContext(connection) as few:
            first = notifications.build_items(self.owner)
        many(6, 10)
        with CaptureQueriesContext(connection) as more:
            second = notifications.build_items(self.owner)
        self.assertGreater(len(second), len(first) + 15)
        self.assertEqual(len(more), len(few), [query["sql"][:120] for query in more])

    def test_clicking_changes_nothing_about_the_booking(self):
        reservation, item = self.booking(status=Reservation.Status.PENDING)
        before = (Reservation.objects.values().get(pk=reservation.pk), ReservationItem.objects.values().get(pk=item.pk))
        self.click(self.maria, keys_of(self.maria))
        after = (Reservation.objects.values().get(pk=reservation.pk), ReservationItem.objects.values().get(pk=item.pk))
        self.assertEqual(before, after)
