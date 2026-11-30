"""Changing a gown (reservations/gown_changes.py) and what goes with it: the money (held, to pay, returned, fees), the receipts and slip, never a
double booking, who may do what, the admin and customer screens' answers, Pay online, five cancellations a day and any staff returning a
cancelled booking's money."""
import json
import random
from datetime import timedelta
from decimal import Decimal as D
from unittest.mock import patch

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import AuditLog, CustomerMessage, UserProfile
from arabela_admin import dashboard_money
from arabela_admin.test_return_window import Returns
from arabela_admin.tests import _make_gown
from gowns import availability, online_checkout
from gowns.models import COOLDOWN_DAYS, Gown, GownUnavailability
from gowns.test_xendit_checkout import SETTINGS, FakeXendit
from reservations import cancel_requests, cancellation, date_changes, gown_changes, ledger, payments
from reservations.models import (CancellationRecord, CancelRequest, DateChangeRequest, GownChange, Payment, PaymentAttempt, Reservation,
                                 ReservationItem)
from reservations.test_ledger import make_booking

P = Payment.Purpose
Stage = ReservationItem.Stage
STAFF, CUSTOMER = GownChange.By.STAFF, GownChange.By.CUSTOMER


class Changes(Returns):
    def setUp(self):
        super().setUp()
        self.next_gown = 0

    def gown(self, price="3000", **kw):
        self.next_gown += 1
        return _make_gown(self.next_gown + 100, rental_price=D(price), **kw)

    def booked(self, *, price="3000", paid="full", pickup=5, ret=9, customer=None, gowns=1, prices=None):
        """A booking with real catalog gowns, as checkout leaves it (status Reserved, a rest block after the return)."""
        prices = prices or [price] * gowns
        rental, deposit = sum(D(x) for x in prices), D(2000) * len(prices)
        booking = make_booking(gowns=len(prices), rental=str(rental), deposit=str(deposit), pickup=pickup, ret=ret, customer=customer)
        Reservation.objects.filter(pk=booking.pk).update(created_at=timezone.now() - timedelta(days=90))      # booked long before: a cancel keeps the deposit
        for item, one in zip(booking.items.order_by("pk"), prices):
            unit = self.gown(one, status=Gown.Status.RESERVED)
            ReservationItem.objects.filter(pk=item.pk).update(gown=unit, gown_name=unit.name, size=unit.size, rental_price=D(one))
            GownUnavailability.objects.create(gown=unit, start_date=item.return_date + timedelta(days=1), reason=GownUnavailability.Reason.COOLDOWN,
                                              end_date=item.return_date + timedelta(days=COOLDOWN_DAYS), auto_for_item_id=item.pk)
        if paid == "full":
            self.record(booking, P.FULL, str(rental + deposit))
        elif paid == "deposit":
            self.record(booking, P.DEPOSIT, str(deposit))
        return Reservation.objects.get(pk=booking.pk)

    def line(self, booking, n=0):
        return booking.items.order_by("pk")[n]

    def swap(self, item, gown, by=STAFF, user=None, **kw):
        return gown_changes.change(item_id=item.pk, gown_id=gown.pk, by=by, user=user or (self.staff if by == STAFF else self.customer), **kw)

    def money(self, booking):
        return ledger.statement(Reservation.objects.get(pk=booking.pk))

    def out_and_back(self, item, condition="Good", **extra):
        ReservationItem.objects.filter(pk=item.pk).update(stage=Stage.RESERVED, picked_up_on=self.today)
        response = self.give_back(item, condition, **extra)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()


class MoneyTests(Changes):
    def test_the_plan_table(self):
        for paid, new, to_pay, back in (("full", "1500", 0, 3500), ("full", "4500", 1500, 2000), ("deposit", "1500", 1500, 2000),
                                        ("deposit", "4500", 4500, 2000)):
            with self.subTest(paid=paid, new=new):
                booking = self.booked(paid=paid)
                self.swap(self.line(booking), self.gown(new))
                s = self.money(booking)
                self.assertEqual((s.balance_due, s.deposit, s.rental), (D(to_pay), D(2000), D(new)))
                self.assertEqual(s.change_held, D(1500) if (paid, new) == ("full", "1500") else D(0))
                if to_pay:
                    self.record(booking, P.BALANCE, str(to_pay))
                self.out_and_back(self.line(booking))
                s = self.money(booking)
                self.assertEqual((s.balance_due, s.refund_available), (D(0), D(back)))

    def test_fees_take_the_deposit_first_then_the_held_money(self):
        booking = self.booked()
        item = self.line(booking)
        self.swap(item, self.gown("1500"))
        ReservationItem.objects.filter(pk=item.pk).update(stage=Stage.RESERVED, picked_up_on=self.today)
        shown = self.preview(item, 2600).json()
        self.assertEqual(self.rows(shown)["Gown change difference"], ("1,500", "plus"))
        self.assertEqual(shown["total"], {"label": "Refund to customer", "amount": "900", "tone": "back"})
        self.check_adds_up(shown)
        self.out_and_back(item, "Needs Repair", repair_charge="2600", repairs=["Tear / Rip"])
        s = self.money(booking)
        self.assertEqual((s.refund_available, s.deposit_used, s.held_used, s.balance_due), (D(900), D(2000), D(600), D(0)))
        month = dashboard_money.money_between(self.today.replace(day=1), None, self.today)
        self.assertEqual((month["income"], month["kept"]), (D(1500), D(2600)))

    def test_fees_over_both_are_owed(self):
        booking = self.booked()
        item = self.line(booking)
        self.swap(item, self.gown("1500"))
        self.out_and_back(item, "Needs Repair", repair_charge="4000", repairs=["Tear / Rip"])
        s = self.money(booking)
        self.assertEqual((s.balance_due, s.refund_available), (D(500), D(0)))

    def test_the_deposit_return_gives_the_held_money_and_the_receipt_says_so(self):
        booking = self.booked(customer=self.customer)
        item = self.line(booking)
        self.swap(item, self.gown("1500"))
        self.out_and_back(item)
        paid = payments.return_deposit(reservation_id=booking.pk, amount=D(3500), method=Payment.Method.CASH, user=self.owner)
        self.assertEqual((paid.snapshot["return"]["change_held"], paid.rental_part), ("1500.00", D(0)))
        html = self.client.get(reverse("arabela_admin:payment_receipt_print", args=[paid.pk]) + "?look=1").content.decode()
        for words in ("Gown change difference", "+&#8369;1,500", "RETURNED NOW", "3,500"):
            self.assertIn(words, html)
        s = self.money(booking)
        self.assertEqual((s.refund_available, s.state), (D(0), ledger.SETTLED))
        month = dashboard_money.money_between(self.today.replace(day=1), None, self.today)
        self.assertEqual((month["income"], month["returned_deposit"], month["returned_extra"]), (D(1500), D(2000), D(1500)))
        self.assertTrue(CustomerMessage.objects.filter(recipient=self.customer, body__contains="held from your gown change").exists())

    def test_changing_again_works_the_same_way(self):
        booking = self.booked()
        item = self.line(booking)
        for price, held, owed in (("1500", 1500, 0), ("2500", 500, 0), ("4000", 0, 1000), ("3000", 0, 0)):
            self.swap(ReservationItem.objects.get(pk=item.pk), self.gown(price))
            s = self.money(booking)
            self.assertEqual((s.change_held, s.balance_due), (D(held), D(owed)), price)
        self.assertEqual(GownChange.objects.filter(reservation=booking).count(), 4)
        numbers = list(GownChange.objects.values_list("slip_number", flat=True))
        self.assertEqual(len(set(numbers)), 4)
        self.assertTrue(all(n.startswith(f"GC-{timezone.localdate().year}-") for n in numbers))

    def test_cancelling_after_a_change_returns_all_the_rental_paid(self):
        booking = self.booked()
        self.swap(self.line(booking), self.gown("1500"))
        cancellation.cancel_by_staff(booking.pk, staff_name="Sam", reason_key="customer_asked", note="", typed_code=booking.reference_code)
        s = self.money(booking)
        self.assertEqual((s.refund_available, s.change_held, s.kept), (D(3000), D(0), D(2000)))

    def test_a_gown_cancelled_after_a_change_gives_its_rental_now_and_keeps_the_held_money_waiting(self):
        booking = self.booked(prices=["3000", "2000"])
        first, second = self.line(booking, 0), self.line(booking, 1)
        self.swap(first, self.gown("1500"))
        cancellation.cancel_gowns_by_staff(booking.pk, [second.pk], staff_name="Sam", reason_key="customer_asked", note="")
        s = self.money(booking)
        self.assertEqual((s.rental_to_return, s.change_held, s.refund_available, s.balance_due), (D(2000), D(1500), D(2000), D(0)))
        payments.return_deposit(reservation_id=booking.pk, amount=D(2000), method=Payment.Method.CASH, user=self.owner)
        s = self.money(booking)
        self.assertEqual((s.rental_to_return, s.change_held, s.refund_available), (D(0), D(1500), D(0)))
        self.out_and_back(first)
        self.assertEqual(self.money(booking).refund_available, D(4000 + 1500))

    def test_rental_already_given_back_is_not_counted_as_paid_again(self):
        booking = self.booked(prices=["3000", "2000"])
        first, second = self.line(booking, 0), self.line(booking, 1)
        cancellation.cancel_gowns_by_staff(booking.pk, [second.pk], staff_name="Sam", reason_key="customer_asked", note="")
        payments.return_deposit(reservation_id=booking.pk, amount=D(2000), method=Payment.Method.CASH, user=self.owner)
        self.swap(first, self.gown("4500"))
        s = self.money(booking)
        self.assertEqual((s.balance_due, s.rental_paid, s.change_held), (D(1500), D(3000), D(0)))
        self.record(booking, P.BALANCE, "1500")
        self.assertEqual(self.money(booking).balance_due, D(0))

    def test_the_slip_says_exactly_what_changed(self):
        booking = self.booked(customer=self.customer)
        item = self.line(booking)
        old = item.gown
        change = self.swap(item, self.gown("1500"))
        slip = change.snapshot["slip"]
        self.assertEqual((slip["old"]["code"], slip["rental_before"], slip["rental"], slip["deposit"], slip["paid"], slip["to_pay"], slip["held"]),
                         (old.gown_id, "3000.00", "1500.00", "2000.00", "5000.00", "0.00", "1500.00"))
        html = self.client.get(reverse("arabela_admin:payment_gown_slip", args=[change.pk]))
        self.assertEqual((html.status_code, html["X-Frame-Options"]), (200, "SAMEORIGIN"))
        for words in ("GOWN CHANGE SLIP", change.slip_number, "HELD FOR YOU", "GOWN BEFORE", "GOWN NOW", "Print slip"):
            self.assertIn(words, html.content.decode())
        listed = self.client.get(reverse("arabela_admin:receipt_list", args=[booking.pk])).json()["receipts"]
        self.assertEqual([r["id"] for r in listed][0], -change.pk)
        detail = self.client.get(reverse("arabela_admin:payment_detail", args=[booking.pk])).json()
        self.assertEqual((detail["slips"][0]["number"], detail["s"]["change_held"]), (change.slip_number, "1500.00"))
        # the paper made before the change is untouched
        first = booking.payments.get()
        self.assertEqual(first.snapshot["charges"]["rental"], "3000.00")
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(reverse("gowns:gown_slip_view", args=[change.pk])).status_code, 200)
        pdf = self.client.get(reverse("gowns:gown_slip_download", args=[change.pk]))
        self.assertEqual((pdf.status_code, pdf["Content-Type"], pdf.content[:4]), (200, "application/pdf", b"%PDF"))
        self.client.force_login(self.staff)
        stranger = self.client_class()
        stranger.force_login(self.owner)
        self.assertEqual(stranger.get(reverse("gowns:gown_slip_view", args=[change.pk])).status_code, 404)


class SafetyTests(Changes):
    def test_the_old_gown_is_freed_with_its_rest_days_and_the_new_one_is_held(self):
        booking = self.booked()
        item = self.line(booking)
        old, new = item.gown, self.gown("3000")
        self.swap(item, new)
        old.refresh_from_db()
        new.refresh_from_db()
        item.refresh_from_db()
        self.assertEqual((old.status, new.status, item.gown_id, item.gown_name), (Gown.Status.AVAILABLE, Gown.Status.RESERVED, new.pk, new.name))
        self.assertFalse(GownUnavailability.objects.filter(gown=old).exists())
        block = GownUnavailability.objects.get(gown=new)
        self.assertEqual((block.start_date, block.end_date, block.auto_for_item_id),
                         (item.return_date + timedelta(days=1), item.return_date + timedelta(days=COOLDOWN_DAYS), item.pk))
        event = item.return_date - timedelta(days=2)
        self.assertTrue(availability.check_unit(old, event)["ok"])
        self.assertFalse(availability.check_unit(new, event)["ok"])

    def test_a_taken_gown_can_never_be_given(self):
        booking, other = self.booked(), self.booked(pickup=6, ret=8)
        wanted = self.line(other).gown
        for by, user in ((STAFF, self.staff), (CUSTOMER, self.customer)):
            Reservation.objects.filter(pk=booking.pk).update(customer=self.customer)
            with self.subTest(by=by), self.assertRaises(gown_changes.ChangeError) as caught:
                self.swap(self.line(booking), wanted, by=by, user=user)
            self.assertEqual(caught.exception.status, 409)
        self.assertEqual(GownChange.objects.count(), 0)
        self.assertEqual(self.line(booking).gown.status, Gown.Status.RESERVED)

    def test_the_rest_days_blocks_held_days_and_out_of_stock_all_count(self):
        booking = self.booked(pickup=5, ret=9)
        item = self.line(booking)
        late = self.gown()
        later = make_booking(pickup=9 + COOLDOWN_DAYS, ret=20)                      # starts inside the rest days
        ReservationItem.objects.filter(reservation=later).update(gown=late)
        blocked = self.gown()
        GownUnavailability.objects.create(gown=blocked, start_date=self.today + timedelta(days=6), end_date=self.today + timedelta(days=6),
                                          reason=GownUnavailability.Reason.REPAIR)
        gone = self.gown(status=Gown.Status.OUT_OF_STOCK)
        held = self.gown()
        DateChangeRequest.objects.create(reservation=later, item=later.items.get(), gown=held, hold_start=self.today + timedelta(days=7),
                                         hold_end=self.today + timedelta(days=8), from_pickup=self.today, from_return=self.today, amount=D(100),
                                         expires_at=timezone.now() + timedelta(hours=2))
        for unit in (late, blocked, gone, held):
            with self.subTest(unit=unit.gown_id), self.assertRaises(gown_changes.ChangeError):
                self.swap(item, unit)
        free = self.gown()
        far = make_booking(pickup=10 + COOLDOWN_DAYS, ret=22)                       # the day after the rest days: fine
        ReservationItem.objects.filter(reservation=far).update(gown=free)
        self.swap(item, free)

    def test_the_quick_list_answers_like_the_date_change_rule(self):
        rng = random.Random(9)
        booking = self.booked(pickup=10, ret=14)
        item = self.line(booking)
        units = [self.gown() for _ in range(60)]
        for unit in units:
            for _ in range(rng.choice([0, 1, 1, 2])):
                start = rng.randint(0, 25)
                end = start + rng.randint(0, 4)
                if rng.random() < .6:
                    other = make_booking(pickup=start, ret=end, status=rng.choice(["Confirmed", "Confirmed", "Cancelled"]))
                    ReservationItem.objects.filter(reservation=other).update(gown=unit, stage=rng.choice([Stage.PICKUP, Stage.PICKUP, Stage.RETURNED]))
                else:
                    GownUnavailability.objects.create(gown=unit, start_date=self.today + timedelta(days=start), end_date=self.today + timedelta(days=end),
                                                      reason=GownUnavailability.Reason.CLEANING)
        fresh = ReservationItem.objects.get(pk=item.pk)
        quick = gown_changes.taken(fresh, [u.pk for u in units])
        seen = {True: 0, False: 0}
        for unit in units:
            probe = ReservationItem.objects.get(pk=item.pk)
            probe.gown = unit
            slow = date_changes.schedule_conflict(probe, probe.rental_date, probe.return_date, rest_days=COOLDOWN_DAYS)
            self.assertEqual(unit.pk in quick, slow is not None, (unit.gown_id, quick.get(unit.pk), slow))
            seen[slow is not None] += 1
        self.assertTrue(seen[True] > 10 and seen[False] > 10, seen)

    def test_rules_that_stop_a_change(self):
        picked = self.booked()
        ReservationItem.objects.filter(reservation=picked).update(stage=Stage.RESERVED)
        passed = self.booked(pickup=-8, ret=-1, paid="deposit")
        asked = self.booked()
        CancelRequest.objects.create(reservation=asked, requested_by=self.staff, requested_by_name="Sam", reason_key="customer_asked")
        waiting = self.booked()
        DateChangeRequest.objects.create(reservation=waiting, item=self.line(waiting), gown=self.line(waiting).gown, hold_start=self.today,
                                         hold_end=self.today, from_pickup=self.today, from_return=self.today, amount=D(100),
                                         expires_at=timezone.now() + timedelta(hours=2))
        for booking, words in ((picked, "picked up"), (passed, "Change the dates first"), (asked, "cancel request"), (waiting, "date change")):
            with self.subTest(words=words), self.assertRaisesRegex(gown_changes.ChangeError, words):
                self.swap(self.line(booking), self.gown())
        self.assertEqual(GownChange.objects.count(), 0)

    def test_the_customer_limits(self):
        booking = self.booked(customer=self.customer, pickup=8, ret=12)
        item = self.line(booking)
        for _ in range(2):
            self.swap(ReservationItem.objects.get(pk=item.pk), self.gown(), by=CUSTOMER)
        with self.assertRaisesRegex(gown_changes.ChangeError, "used your 2"):
            self.swap(ReservationItem.objects.get(pk=item.pk), self.gown(), by=CUSTOMER)
        self.swap(ReservationItem.objects.get(pk=item.pk), self.gown())                       # staff still can
        soon = self.booked(customer=self.customer, pickup=2, ret=6)
        with self.assertRaisesRegex(gown_changes.ChangeError, "3 days before"):
            self.swap(self.line(soon), self.gown(), by=CUSTOMER)
        edge = self.booked(customer=self.customer, pickup=3, ret=6)
        self.swap(self.line(edge), self.gown(), by=CUSTOMER)
        with self.assertRaises(gown_changes.ChangeError) as caught:
            self.swap(self.line(self.booked()), self.gown(), by=CUSTOMER)                    # not their booking
        self.assertEqual(caught.exception.status, 404)
        reservations = list(Reservation.objects.filter(customer=self.customer).prefetch_related("items"))
        quick = gown_changes.open_to_customer(reservations)
        for reservation in reservations:
            for line in reservation.items.all():
                self.assertEqual(line.pk in quick, gown_changes.blocked_reason(reservation, line, customer=True) == "", line.pk)

    def test_a_price_changed_since_a_double_press_and_the_same_gown(self):
        booking = self.booked()
        item = self.line(booking)
        new = self.gown("4000")
        with self.assertRaisesRegex(gown_changes.ChangeError, "price"):
            self.swap(item, new, expected_price=D("3500"))
        with self.assertRaisesRegex(gown_changes.ChangeError, "already booked"):
            self.swap(item, item.gown)
        first = self.swap(item, new, expected_price=D("4000"), request_id="gc-press-0001")
        again = self.swap(item, new, expected_price=D("4000"), request_id="gc-press-0001")
        self.assertEqual((first.pk, GownChange.objects.count()), (again.pk, 1))

    def test_an_old_booking_with_no_payment_rows_keeps_its_money(self):
        booking = make_booking(pickup=5, ret=9, channel=Reservation.Channel.ONLINE)       # an old online booking: its deposit is derived
        unit = self.gown()
        ReservationItem.objects.filter(reservation=booking).update(gown=unit)
        before = self.money(booking)
        self.swap(booking.items.get(), self.gown("4500"))
        after = self.money(booking)
        self.assertEqual((after.deposit_paid, after.balance_due), (before.deposit_paid, D(4500)))


class AdminScreenTests(Changes):
    def url(self, name, item):
        return reverse(f"arabela_admin:{name}", args=[item.pk])

    def test_the_list_calendar_change_and_audit(self):
        booking = self.booked(pickup=5, ret=9)
        item = self.line(booking)
        other = self.booked(pickup=6, ret=8)
        cheap = self.gown("1500")
        options = self.client.get(self.url("gown_change_options", item)).json()
        by_id = {r["id"]: r for r in options["results"]}
        self.assertNotIn(item.gown_id, by_id)
        self.assertEqual((by_id[cheap.pk]["free"], by_id[cheap.pk]["why"], by_id[cheap.pk]["money"]["held"]), (True, "Available", "1,500.00"))
        busy = by_id[self.line(other).gown_id]
        self.assertFalse(busy["free"])
        self.assertTrue(busy["why"].startswith("Taken"))
        month = f"{item.rental_date:%Y-%m}"
        calendar = self.client.get(self.url("gown_change_calendar", item) + f"?gown={self.line(other).gown_id}&month={month}").json()
        self.assertFalse(calendar["free"])
        self.assertTrue(any(d["busy"] for d in calendar["days"]))
        calendar = self.client.get(self.url("gown_change_calendar", item) + f"?gown={cheap.pk}&month={month}").json()
        self.assertTrue(calendar["free"] and any(d["mine"] for d in calendar["days"]) and not any(d["busy"] for d in calendar["days"]))
        UserProfile.objects.filter(user=self.staff).update(permissions={})                    # daily work: every staff may
        done = self.client.post(self.url("gown_change", item), data=json.dumps({"gown": cheap.pk, "expected_price": "1500.00", "request_id": "gc-admin-001"}),
                                content_type="application/json").json()
        self.assertEqual((done["success"], done["held"], done["balance"]), (True, "1,500.00", ""))
        line = AuditLog.objects.filter(action="item.gown_change").latest("pk")
        self.assertIn("changed the gown from", line.summary)
        self.assertTrue(line.sensitive)

    def test_only_staff_and_the_page_has_the_button(self):
        booking = self.booked()
        item = self.line(booking)
        page = self.client.get(reverse("arabela_admin:active_reservations")).content.decode()
        self.assertIn("resv-change-gown-btn", page)
        self.assertEqual(page.count('id="gc-win"'), 1)
        self.client.logout()
        for name in ("gown_change_options", "gown_change_calendar"):
            self.assertEqual(self.client.get(self.url(name, item)).status_code, 401)
        self.assertEqual(self.client.post(self.url("gown_change", item), data="{}", content_type="application/json").status_code, 401)
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(self.url("gown_change_options", item)).status_code, 401)


class CustomerScreenTests(Changes):
    def test_the_page_offers_only_free_gowns_and_the_change_is_saved(self):
        booking = self.booked(customer=self.customer, paid="deposit")
        item = self.line(booking)
        other = self.booked(pickup=6, ret=8)
        dear = self.gown("4500")
        self.client.force_login(self.customer)
        page = self.client.get(reverse("gowns:reservation_item_detail", args=[item.pk])).content.decode()
        self.assertIn("Change Gown", page)
        self.assertIn(reverse("gowns:change_gown", args=[item.pk]), page)
        self.assertEqual(self.client.get(reverse("gowns:change_gown", args=[item.pk])).status_code, 200)
        found = self.client.get(reverse("gowns:change_gown_options", args=[item.pk])).json()
        ids = {r["id"] for r in found["results"]}
        self.assertIn(dear.pk, ids)
        self.assertNotIn(self.line(other).gown_id, ids)
        self.assertNotIn(item.gown_id, ids)
        done = self.client.post(reverse("gowns:change_gown_confirm", args=[item.pk]), content_type="application/json",
                                data=json.dumps({"gown": dear.pk, "expected_price": "4500.00", "request_id": "gk-cust-0001"})).json()
        self.assertTrue(done["success"], done)
        self.assertEqual(done["balance"], "4,500.00")
        page = self.client.get(reverse("gowns:reservation_item_detail", args=[item.pk])).content.decode()
        for words in ("Gown change slips", done["slip"], "1 of 2 changes left", dear.name):
            self.assertIn(words, page)

    def test_a_stranger_gets_nothing(self):
        item = self.line(self.booked())
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(reverse("gowns:change_gown", args=[item.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("gowns:change_gown_options", args=[item.pk])).status_code, 404)
        response = self.client.post(reverse("gowns:change_gown_confirm", args=[item.pk]), content_type="application/json",
                                    data=json.dumps({"gown": self.gown().pk, "expected_price": "3000.00"}))
        self.assertEqual(response.status_code, 404)
        self.client.logout()
        self.assertEqual(self.client.get(reverse("gowns:change_gown_options", args=[item.pk])).status_code, 401)

    def test_five_cancellations_a_day(self):
        bookings = [self.booked(customer=self.customer, paid="deposit", pickup=10 + n * 12, ret=13 + n * 12) for n in range(7)]
        staff_one = self.booked(customer=self.customer, paid="deposit", pickup=200, ret=204)
        cancellation.cancel_by_staff(staff_one.pk, staff_name="Sam", reason_key="customer_asked", note="", typed_code=staff_one.reference_code)
        self.client.force_login(self.customer)

        def cancel(booking, reason="different_gown"):
            return self.client.post(reverse("gowns:reservation_item_cancel", args=[self.line(booking).pk]), content_type="application/json",
                                    data=json.dumps({"reason": reason, "note": "", "ask_deposit": False}))

        page = self.client.get(reverse("gowns:orders")).content.decode()
        self.assertIn("Cancellations left today: 5 of 5", page)
        self.assertIn("I want a different gown", page)
        self.assertIn("data-change-url=", page)
        for booking in bookings[:5]:
            self.assertEqual(cancel(booking).status_code, 200)
        sixth = cancel(bookings[5])
        self.assertEqual((sixth.status_code, "5 cancellations today" in sixth.json()["error"]), (429, True))
        self.assertEqual(Reservation.objects.get(pk=bookings[5].pk).status, Reservation.Status.CONFIRMED)
        self.assertIn("You have used your 5 cancellations today", self.client.get(reverse("gowns:orders")).content.decode())
        CancellationRecord.objects.filter(reservation__in=bookings[:5]).update(cancelled_at=timezone.now() - timedelta(days=1))
        self.assertEqual(cancel(bookings[5], "event_cancelled").status_code, 200)
        self.assertEqual(cancellation.cancels_left(self.customer), 4)

    def test_any_staff_returns_a_cancelled_bookings_money_but_not_a_running_ones_deposit(self):
        booking = self.booked(customer=self.customer)
        cancellation.cancel_by_staff(booking.pk, staff_name="Sam", reason_key="customer_asked", note="", typed_code=booking.reference_code)
        UserProfile.objects.filter(user=self.staff).update(permissions={})
        deposits = self.client.get(reverse("arabela_admin:security_deposits")).content.decode()
        self.assertIn(booking.reference_code, deposits)
        self.assertIn('data-status="Cancelled"', deposits)
        self.assertTrue(self.client.get(reverse("arabela_admin:payment_detail", args=[booking.pk])).json()["canReturnMoney"])
        decided = self.client.post(reverse("arabela_admin:deposit_exception", args=[booking.pk]), content_type="application/json",
                                   data=json.dumps({"choice": "all", "message": "we are sorry"}))
        self.assertEqual(decided.status_code, 200, decided.content)
        back = self.client.post(reverse("arabela_admin:deposit_return", args=[booking.pk]), content_type="application/json",
                                data=json.dumps({"method": "Cash", "amount": "5000"}))
        self.assertEqual(back.status_code, 200, back.content)
        self.assertEqual(self.money(booking).refund_available, D(0))
        running = self.booked()
        self.out_and_back(self.line(running))
        refused = self.client.post(reverse("arabela_admin:deposit_return", args=[running.pk]), content_type="application/json",
                                   data=json.dumps({"method": "Cash", "amount": "2000"}))
        self.assertEqual(refused.status_code, 403)
        self.assertFalse(self.client.get(reverse("arabela_admin:payment_detail", args=[running.pk])).json()["canReturnMoney"])


@override_settings(**SETTINGS)
class PayOnlineTests(Changes):
    def setUp(self):
        super().setUp()
        self.fake = FakeXendit()
        patcher = patch("reservations.xendit._request", side_effect=self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client.force_login(self.customer)

    def press(self, item):
        return self.client.post(reverse("gowns:balance_pay_start", args=[item.pk]))

    def pay(self, attempt):
        self.fake.paid(attempt.session_id)
        PaymentAttempt.objects.filter(pk=attempt.pk).update(last_checked_at=None)
        return self.client.get(reverse("gowns:payment_status", args=[attempt.token])).json()

    def test_pays_exactly_what_is_left_once(self):
        booking = self.booked(customer=self.customer, paid="deposit")
        item = self.line(booking)
        page = self.client.get(reverse("gowns:reservation_item_detail", args=[item.pk])).content.decode()
        self.assertIn("Pay online PHP 3,000", page)
        first = self.press(item)
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(self.press(item).json()["checkout_url"], first.json()["checkout_url"])
        [attempt] = PaymentAttempt.objects.all()
        self.assertEqual((attempt.amount, attempt.purpose, attempt.reservation_id), (D(3000), PaymentAttempt.Purpose.BALANCE, booking.pk))
        state = self.pay(attempt)
        self.assertEqual((state["state"], state["left"]), ("balance_paid", ""), state)
        s = self.money(booking)
        self.assertEqual((s.balance_due, Payment.objects.filter(reservation=booking, provider="xendit").count()), (D(0), 1))
        returned = self.client.get(reverse("gowns:payment_return", args=[attempt.token]))
        self.assertIn("balance_paid", returned.content.decode())
        self.assertEqual(self.press(item).status_code, 409)

    def test_after_a_dearer_gown_and_money_no_longer_needed_goes_back(self):
        booking = self.booked(customer=self.customer)
        item = self.line(booking)
        self.swap(item, self.gown("4500"), by=CUSTOMER)
        self.assertEqual(self.press(item).status_code, 200)
        [attempt] = PaymentAttempt.objects.all()
        self.assertEqual(attempt.amount, D(1500))
        # staff take the cash while the page is open: it is closed first, so it can't be paid twice
        self.client.force_login(self.staff)
        taken = self.client.post(reverse("arabela_admin:payment_record", args=[booking.pk]), content_type="application/json",
                                 data=json.dumps({"purpose": "Balance", "amount": "1500", "method": "Cash"}))
        self.assertEqual(taken.status_code, 200, taken.content)
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, PaymentAttempt.Status.CANCELLED)
        # money that arrives for a booking that no longer needs it is sent back
        self.client.force_login(self.customer)
        other = self.booked(customer=self.customer, paid="deposit", pickup=40, ret=44)
        self.press(self.line(other))
        late = PaymentAttempt.objects.latest("pk")
        Payment.objects.create(reservation=other, direction=Payment.Direction.IN, purpose=P.BALANCE, method=Payment.Method.CASH, amount=D(3000),
                               receipt_number="PR-TEST-LATE")
        self.assertEqual(self.pay(late)["state"], "refunded")
        self.assertEqual(len(self.fake.refunds), 1)

    def test_a_change_closes_an_open_payment_page(self):
        booking = self.booked(customer=self.customer, paid="deposit")
        item = self.line(booking)
        self.press(item)
        [attempt] = PaymentAttempt.objects.all()
        self.swap(item, self.gown("1500"), by=CUSTOMER)
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, PaymentAttempt.Status.CANCELLED)

    def test_leaving_the_page_and_a_strangers_booking(self):
        booking = self.booked(customer=self.customer, paid="deposit")
        item = self.line(booking)
        self.press(item)
        [attempt] = PaymentAttempt.objects.all()
        left = self.client.get(reverse("gowns:payment_cancel", args=[attempt.token]))
        self.assertEqual(left.url, reverse("gowns:reservation_item_detail", args=[item.pk]) + "?payment=cancelled#payments")
        self.assertEqual(self.press(self.line(self.booked())).status_code, 404)
