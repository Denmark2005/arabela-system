"""Missed pick-up, cancellation by how early the booking was made, no-show, coming late (free), gown not returned, and what customers and staff
then see (reservations/pickup_rules.py, not_returned.py, marks.py; arabela_admin/pickup_views.py; gowns/terms_document.py).

Times are fixed by patching the one clock the rules read, so the money never depends on when the tests run."""
import json
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import UserProfile
from arabela_admin import rental_history
from arabela_admin.notifications import build_items
from gowns.models import Gown
from reservations import ledger, marks, not_returned, payments, pickup_rules, reminders
from reservations.models import Deduction, Payment, Reservation, ReservationItem

User = get_user_model()
Stage = ReservationItem.Stage


def at(day, hour, minute=0):
    return timezone.make_aware(datetime.combine(day, time(hour, minute)))


class Base(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = User.objects.create_user("rules_staff", password="x", is_staff=True, first_name="Maria", last_name="Cruz")
        UserProfile.objects.update_or_create(user=cls.staff, defaults={"role": UserProfile.Role.MANAGER})
        cls.owner = User.objects.create_superuser("rules_owner", "rules_owner@gmail.com", "x")
        cls.customer = User.objects.create_user("rules_customer", email="rules@gmail.com", password="x")
        UserProfile.objects.update_or_create(user=cls.customer, defaults={"display_name": "Rules Customer", "terms_accepted_at": timezone.now() + timedelta(days=1)})

    def setUp(self):
        self.today = timezone.localdate()
        self.client.force_login(self.staff)
        self.number = 0

    def gown(self):
        self.number += 1
        return Gown.objects.create(gown_id=f"RULE-{self.number:04d}", name=f"Rule Gown {self.number}", category=Gown.Category.WEDDING_GOWN,
                                   color_name="White", color_code="WH", size=Gown.Size.MEDIUM, rental_price=Decimal("5000"),
                                   status=Gown.Status.RESERVED)

    def booking(self, *, pickup=0, booked_before=3, gowns=1, stage=Stage.PICKUP, paid=True, back=None):
        """An approved booking: pick-up `pickup` days from today (negative: passed), made `booked_before` days before that pick-up, the deposit
        (and rental) paid. Returns (reservation, items)."""
        first = self.today + timedelta(days=pickup)
        reservation = Reservation.objects.create(
            customer=self.customer, customer_name="Rules Customer", phone="09171234567", status=Reservation.Status.CONFIRMED, channel=Reservation.Channel.WALK_IN,
            security_deposit=Decimal(2000 * gowns), rental_subtotal=Decimal(5000 * gowns), total_amount=Decimal(7000 * gowns), late_fee_per_day=200,
            reviewed_at=timezone.now())
        Reservation.objects.filter(pk=reservation.pk).update(created_at=at(first - timedelta(days=booked_before), 9))
        items = []
        for _ in range(gowns):
            gown = self.gown()
            items.append(ReservationItem.objects.create(
                reservation=reservation, gown=gown, gown_name=gown.name, stage=stage, rental_price=Decimal("5000"), rental_date=first,
                original_rental_date=first, return_date=first + timedelta(days=back or 4), original_return_date=first + timedelta(days=back or 4),
                picked_up_on=first if stage != Stage.PICKUP else None))
        reservation.refresh_from_db()
        if paid:
            payments.record_payment(reservation_id=reservation.pk, purpose=Payment.Purpose.DEPOSIT, amount=Decimal(2000 * gowns),
                                    method=Payment.Method.CASH, user=self.staff)
            payments.record_payment(reservation_id=reservation.pk, purpose=Payment.Purpose.BALANCE, amount=Decimal(5000 * gowns),
                                    method=Payment.Method.CASH, user=self.staff)
        return self.fresh(reservation), items

    def fresh(self, reservation):
        return (Reservation.objects.prefetch_related("items", "payments", "deductions", "receipt_records").get(pk=reservation.pk))

    def post(self, name, args, body=None, user=None):
        if user:
            self.client.force_login(user)
        return self.client.post(reverse(name, args=args), data=json.dumps(body or {}), content_type="application/json")


class RuleArithmeticTests(Base):
    def test_a_day_is_missed_only_once_pick_up_time_ends_at_seven(self):
        _, [item] = self.booking(paid=False)
        self.assertEqual(pickup_rules.missed_days(item, at(self.today, 17, 1)), 0)                   # 5:01 PM is still on time
        self.assertEqual(pickup_rules.missed_days(item, at(self.today, 18, 59)), 0)
        self.assertEqual(pickup_rules.missed_days(item, at(self.today, 19, 0)), 1)
        self.assertEqual(pickup_rules.missed_days(item, at(self.today + timedelta(days=1), 9)), 1)
        self.assertEqual(pickup_rules.missed_days(item, at(self.today + timedelta(days=1), 20)), 2)

    def outcome(self, reservation, items, now, reason="customer_asked"):
        result = pickup_rules.cancel_outcome(reservation, items, items, reason=reason, available=Decimal("2000"), now=now)
        return result["rule"], result["kept"], result["back"]

    def test_booked_ten_days_before_keeps_the_deposit_and_nine_gives_it_back(self):
        far, far_items = self.booking(pickup=10, booked_before=10, paid=False)
        near, near_items = self.booking(pickup=9, booked_before=9, paid=False)
        now = at(self.today + timedelta(days=3), 10)
        self.assertEqual(self.outcome(far, far_items, now), ("long_notice", Decimal("2000"), Decimal("0")))
        self.assertEqual(self.outcome(near, near_items, now), ("early", Decimal("0"), Decimal("2000")))

    def test_the_first_24_hours_are_free_until_pick_up_time_ends(self):
        reservation, items = self.booking(pickup=12, booked_before=12, paid=False)
        booked = timezone.localtime(reservation.created_at)
        self.assertEqual(self.outcome(reservation, items, booked + timedelta(hours=23))[0], "day_one")
        self.assertEqual(self.outcome(reservation, items, booked + timedelta(hours=25))[0], "long_notice")

    def test_short_notice_from_the_pick_up_day_keeps_the_fee_for_each_day(self):
        reservation, items = self.booking(pickup=0, booked_before=5, paid=False)
        self.assertEqual(self.outcome(reservation, items, at(self.today, 10)), ("daily", Decimal("200"), Decimal("1800")))
        self.assertEqual(self.outcome(reservation, items, at(self.today + timedelta(days=2), 20)), ("daily", Decimal("600"), Decimal("1400")))
        self.assertEqual(self.outcome(reservation, items, at(self.today + timedelta(days=30), 20))[1], Decimal("2000"))      # never above the deposit
        self.assertEqual(self.outcome(reservation, items, at(self.today, 10), reason="shop"), ("shop", Decimal("0"), Decimal("2000")))

    def test_every_booked_extra_and_late_day_is_charged_exactly_once_and_coming_late_adds_nothing(self):
        """Every mix of dates a booking can have, picked up on any day up to the return date and brought back that same day: only the days booked beyond
        the free days are charged (an older booking: the days after the return date first booked), none twice, none left out, whenever it was picked up."""
        def day(offset):
            return self.today + timedelta(days=offset)

        def days(first, after):                                                              # the days first .. after-1
            return {day(n) for n in range(first, after)}

        reservation = Reservation(status=Reservation.Status.CONFIRMED, late_fee_per_day=200)
        cases = []
        # Free days -2 .. 2 around the event: picked up as booked from day -5 to 0, return booked from day 2 to 7 (as first booked, or moved later).
        for pickup in range(-5, 1):
            for back in range(2, 8):
                for booked_back in {2, back}:
                    for taken in range(pickup, back + 1):
                        cases.append((pickup, back, booked_back, True, taken, days(pickup, -2) | days(3, back + 1)))
        for booked_back in range(0, 5):                                                      # an older booking (no free days)
            for back in (booked_back, booked_back + 3):
                for taken in range(0, back + 1):
                    cases.append((0, back, booked_back, False, taken, days(booked_back + 1, taken + 1)))
        wrong = []
        for pickup, back, booked_back, free, taken, expected in cases:
            item = ReservationItem(
                reservation=reservation, stage=Stage.RETURNED, rental_date=day(pickup), return_date=day(back), original_rental_date=day(pickup),
                original_return_date=day(booked_back), free_pickup_date=day(-2) if free else None, free_return_date=day(2) if free else None,
                picked_up_on=day(taken), returned_on=day(taken))
            charged = sum(ledger.fee_days(item, day(taken)).values())
            if charged != len(expected):
                wrong.append(f"free={free} pick-up {pickup}, return {back} (first {booked_back}), taken {taken}: charged {charged}, should be {len(expected)}")
        self.assertGreater(len(cases), 300)
        self.assertEqual(wrong, [], f"{len(wrong)} of {len(cases)} wrong")


class CancelAndNoShowTests(Base):
    def test_a_customer_who_booked_close_to_pick_up_gets_everything_back(self):
        reservation, [item] = self.booking(pickup=5, booked_before=7)
        self.client.force_login(self.customer)
        response = self.post("gowns:reservation_item_cancel", [item.pk], {"reason": "event_cancelled"})
        self.assertEqual(response.status_code, 200, response.content)
        reservation = self.fresh(reservation)
        statement = ledger.statement(reservation)
        self.assertEqual((reservation.deposit_rule_back, statement.deposit_return, statement.refund_available),
                         (Decimal("2000"), Decimal("2000"), Decimal("7000")))
        self.assertEqual(reservation.cancel_record.rule, "early")

    def test_a_customer_who_booked_long_before_loses_the_deposit_but_not_the_rental(self):
        reservation, [item] = self.booking(pickup=8, booked_before=20)
        self.client.force_login(self.customer)
        self.assertEqual(self.post("gowns:reservation_item_cancel", [item.pk], {"reason": "event_cancelled"}).status_code, 200)
        statement = ledger.statement(self.fresh(reservation))
        self.assertEqual((statement.deposit_return, statement.refund_available), (Decimal("0"), Decimal("5000")))

    def test_no_show_shows_the_money_first_and_then_saves_it(self):
        reservation, [item] = self.booking(pickup=-3, booked_before=5)
        preview = self.client.get(reverse("arabela_admin:reservation_no_show", args=[reservation.pk])).json()
        self.assertEqual(preview["gowns"][0]["id"], item.pk)
        kept = preview["keep"]
        response = self.post("arabela_admin:reservation_no_show", [reservation.pk], {"items": [item.pk], "note": "Called twice"})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["keep"], kept)
        reservation = self.fresh(reservation)
        item.refresh_from_db()
        statement = ledger.statement(reservation)
        days = pickup_rules.missed_days(ReservationItem(rental_date=item.rental_date))
        self.assertTrue(item.no_show)
        self.assertEqual(reservation.status, Reservation.Status.CANCELLED)
        self.assertEqual(statement.deposit_return, Decimal(2000 - 200 * days))
        self.assertEqual(statement.refund_available, Decimal(7000 - 200 * days))
        self.assertEqual(rental_history.status_of(item, self.today), "No-show")
        self.assertIn("No-show: 1 time", marks.marks_of(self.customer.pk, "")[0])

    def test_a_no_show_of_a_booking_made_long_before_keeps_the_whole_deposit(self):
        reservation, [item] = self.booking(pickup=-1, booked_before=15)
        self.assertEqual(self.post("arabela_admin:reservation_no_show", [reservation.pk], {"items": [item.pk]}).status_code, 200)
        statement = ledger.statement(self.fresh(reservation))
        self.assertEqual((statement.deposit_return, statement.refund_available), (Decimal("0"), Decimal("5000")))

    def test_a_pick_up_that_was_not_missed_cannot_be_a_no_show(self):
        reservation, [item] = self.booking(pickup=2)
        response = self.post("arabela_admin:reservation_no_show", [reservation.pk], {"items": [item.pk]})
        self.assertEqual(response.status_code, 409, response.content)

    def test_staff_without_the_permission_cannot_mark_a_no_show(self):
        reservation, [item] = self.booking(pickup=-3)
        plain = User.objects.create_user("rules_plain", password="x", is_staff=True)
        response = self.post("arabela_admin:reservation_no_show", [reservation.pk], {"items": [item.pk]}, user=plain)
        self.assertEqual(response.status_code, 403)

    def ready(self, item):
        response = self.post("arabela_admin:reservation_item_ready", [item.pk])                 # a late gown can still be marked ready
        self.assertEqual(response.status_code, 200, response.content)

    def test_picking_up_late_costs_nothing(self):
        reservation, [item] = self.booking(pickup=-2)
        self.ready(item)
        self.assertNotContains(self.client.get(reverse("arabela_admin:active_reservations")), "data-ended=")
        response = self.post("arabela_admin:reservation_item_mark_picked_up", [item.pk])
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(sorted(response.json()), ["picked_up_on", "stage", "success"])
        self.assertFalse(Deduction.objects.filter(item=item).exists())
        statement = ledger.statement(self.fresh(reservation))
        self.assertEqual((statement.deductions_total, statement.late_fee, statement.balance_due), (Decimal("0"), Decimal("0"), Decimal("0")))
        self.assertEqual(self.post("arabela_admin:reservation_item_undo_pickup", [item.pk]).status_code, 200)

    def test_picking_up_late_still_charges_the_booked_extra_days_and_only_those(self):
        reservation, [item] = self.booking(pickup=-7, back=8)
        ReservationItem.objects.filter(pk=item.pk).update(
            free_pickup_date=self.today - timedelta(days=7), free_return_date=self.today - timedelta(days=3))
        self.ready(item)
        self.assertEqual(self.post("arabela_admin:reservation_item_mark_picked_up", [item.pk]).status_code, 200)
        self.assertEqual(self.post("arabela_admin:reservation_item_mark_returned", [item.pk], {"condition": "Good"}).status_code, 200)
        statement = ledger.statement(self.fresh(reservation))
        # 4 booked extra days (800) come out of the 2,000 deposit; the 7 days it waited cost nothing.
        self.assertEqual((statement.later_fee, statement.deductions_total, statement.balance_due, statement.refund_available),
                         (Decimal("800"), Decimal("0"), Decimal("0"), Decimal("1200")))

    def test_after_the_return_date_the_gown_is_released_only_with_a_new_return_date(self):
        reservation, [item] = self.booking(pickup=-6)                                        # due back 2 days ago
        page = self.client.get(reverse("arabela_admin:active_reservations"))
        self.assertContains(page, "data-ended=")
        response = self.post("arabela_admin:reservation_item_mark_picked_up", [item.pk])
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("has passed. Set a new return date first", response.json()["error"])
        item.refresh_from_db()
        self.assertEqual((item.stage, item.picked_up_on), (Stage.PICKUP, None))
        changed = self.post("arabela_admin:reservation_item_change_return", [item.pk], {"date": self.today.isoformat()})
        self.assertEqual(changed.status_code, 200, changed.content)
        self.ready(item)
        response = self.post("arabela_admin:reservation_item_mark_picked_up", [item.pk])
        self.assertEqual(response.status_code, 200, response.content)
        # the two days the return moved are charged as a date change; nothing for coming late
        statement = ledger.statement(self.fresh(reservation))
        self.assertEqual((statement.deductions_total, statement.late_fee), (Decimal("0"), Decimal("400")))

    def test_on_the_return_date_itself_the_gown_can_still_be_taken(self):
        _, [item] = self.booking(pickup=-4)                                                  # due back today
        self.ready(item)
        self.assertEqual(self.post("arabela_admin:reservation_item_mark_picked_up", [item.pk]).status_code, 200)

    def bell(self):
        return [n for n in build_items(self.staff) if n["kind"] == "late_pickup"]

    def test_the_bell_says_remind_on_the_event_day_and_asks_for_a_new_date_after_it(self):
        reservation, [item] = self.booking(pickup=-2)
        for event, level, words, ending in (
                (1, "warning", "late for pick-up", None),
                (0, "critical", "has not picked up the gown and the event is today. Remind or call the customer", ":event"),
                (-1, "critical", "the event date passed 1 day ago. Ask for a new event date, or mark as no-show", ":decide")):
            ReservationItem.objects.filter(pk=item.pk).update(event_date=self.today + timedelta(days=event))
            [entry] = self.bell()
            self.assertEqual((entry["level"], words in entry["title"]), (level, True), entry["title"])
            if ending:
                self.assertTrue(entry["key"].endswith(ending), entry["key"])
        page = self.client.get(reverse("arabela_admin:active_reservations"))
        self.assertContains(page, "Event passed: ask for a new event date, or mark as no-show")
        ReservationItem.objects.filter(pk=item.pk).update(event_date=self.today)
        self.assertContains(self.client.get(reverse("arabela_admin:active_reservations")), "Event is today: remind the customer")

    def test_send_reminder_starts_with_words_that_fit_a_gown_still_waiting(self):
        _, [item] = self.booking(pickup=-2)
        for event, words in ((0, "Today is your event day"), (-1, "Please tell us your new event date, or if you want to cancel"), (1, "before your event on")):
            item.event_date = self.today + timedelta(days=event)
            self.assertIn(words, reminders.suggested_message(item, self.today))


class NotReturnedTests(Base):
    def overdue(self, days=10):
        reservation, [item] = self.booking(pickup=-(days + 4), booked_before=5, stage=Stage.RESERVED)
        return reservation, item

    def test_only_from_the_seventh_day_overdue(self):
        _, item = self.overdue(days=6)
        self.assertFalse(not_returned.can_report(item, self.today))
        _, item = self.overdue(days=7)
        self.assertTrue(not_returned.can_report(item, self.today))

    def test_staff_need_the_owners_tick(self):
        _, item = self.overdue()
        plain = User.objects.create_user("rules_trusted", password="x", is_staff=True)
        profile, _ = UserProfile.objects.update_or_create(user=plain, defaults={"role": UserProfile.Role.STAFF, "permissions": "cancel_bookings"})
        body = {"value": "15000", "block": False}
        response = self.post("arabela_admin:item_not_returned", [item.pk], body, user=plain)
        self.assertEqual(response.status_code, 403, response.content)
        UserProfile.objects.filter(pk=profile.pk).update(permissions="report_not_returned")
        response = self.post("arabela_admin:item_not_returned", [item.pk], body)
        self.assertEqual(response.status_code, 200, response.content)

    def test_the_report_window_shows_the_cellphone_number_to_call(self):
        _, item = self.overdue(days=9)
        self.client.force_login(self.owner)
        facts = self.client.get(reverse("arabela_admin:item_not_returned", args=[item.pk]), {"value": "9000"}).json()
        self.assertEqual((facts["phone"], "calls" in facts), ("09171234567", False))

    def test_the_replacement_takes_the_place_of_the_late_fee_and_comes_off_when_the_gown_returns(self):
        reservation, item = self.overdue(days=10)
        self.assertEqual(ledger.statement(self.fresh(reservation)).overdue_fee, Decimal("2000"))
        response = self.post("arabela_admin:item_not_returned", [item.pk],
                             {"value": "15000", "block": True, "note": "Unreachable", "request_id": "r1"}, user=self.owner)
        self.assertEqual(response.status_code, 200, response.content)
        statement = ledger.statement(self.fresh(reservation))
        item.refresh_from_db()
        self.assertTrue(item.not_returned)
        self.assertEqual((statement.overdue_fee, statement.deductions_total, statement.balance_due),
                         (Decimal("0"), Decimal("15000"), Decimal("13000")))
        self.assertEqual(item.gown.status, Gown.Status.OUT_OF_STOCK)
        self.assertEqual(rental_history.status_of(item, self.today), "Not returned")
        self.assertIsNotNone(not_returned.blocking_report(self.customer.pk))
        response = self.post("arabela_admin:item_came_back", [item.pk], {"condition": "Needs Repair"})
        self.assertEqual(response.status_code, 200, response.content)
        statement = ledger.statement(self.fresh(reservation))
        item.refresh_from_db()
        self.assertEqual((statement.deductions_total, statement.overdue_fee), (Decimal("0"), Decimal("2000")))
        self.assertEqual(rental_history.status_of(item, self.today), "Returned with repair")
        self.assertIsNone(not_returned.blocking_report(self.customer.pk))

    def test_the_late_fee_after_it_came_back_is_never_above_the_replacement(self):
        reservation, item = self.overdue(days=30)
        not_returned.report(item.pk, "1000", block=False, note="", user=self.owner)
        not_returned.came_back(item.pk, "Good", user=self.owner)
        self.assertEqual(ledger.statement(self.fresh(reservation)).overdue_fee, Decimal("1000"))

    def test_a_blocked_customer_cannot_book_online_and_only_the_owner_books_for_them(self):
        _, item = self.overdue()
        report = not_returned.report(item.pk, "9000", block=True, note="", user=self.owner)
        self.client.force_login(self.customer)
        response = self.post("gowns:reservation_submit", [], {})
        self.assertEqual(response.status_code, 403, response.content)
        self.assertTrue(response.json()["account_blocked"])
        from reservations import staff_booking
        with self.assertRaises(staff_booking.BookingError):
            staff_booking.check_not_blocked(self.customer, "", False)
        with self.assertRaises(staff_booking.BookingError):
            staff_booking.check_not_blocked(None, "0917 123 4567", False)                 # a walk-in with the same phone
        staff_booking.check_not_blocked(self.customer, "", True)                          # the owner may
        self.client.force_login(self.staff)
        hint = self.client.get(reverse("arabela_admin:booking_customer_hint"), {"name": "", "phone": "09171234567"}).json()
        self.assertTrue(hint["blocked"] and hint["marks"])
        self.assertEqual(self.post("arabela_admin:not_returned_allow", [report.pk], user=self.staff).status_code, 403)
        self.assertEqual(self.post("arabela_admin:not_returned_allow", [report.pk], user=self.owner).status_code, 200)
        self.assertIsNone(not_returned.blocking_report(self.customer.pk))

    def test_the_bell_says_it_can_be_reported(self):
        self.overdue(days=8)
        [entry] = [n for n in build_items(self.owner) if n["kind"] == "overdue"]
        self.assertTrue(entry["key"].endswith(":report"))
        self.assertIn("can be reported as not returned", entry["title"])


class PageTests(Base):
    def page(self, name, args=()):
        response = self.client.get(reverse(name, args=args))
        self.assertEqual(response.status_code, 200, name)
        return response.content.decode()

    def test_every_list_and_customer_page_opens_with_the_new_statuses(self):
        missed, [waiting] = self.booking(pickup=-2)
        gone, [lost] = self.booking(pickup=-14, stage=Stage.RESERVED)
        not_returned.report(lost.pk, "15000", block=True, note="", user=self.owner)
        absent, [noshow] = self.booking(pickup=-4)
        self.assertEqual(self.post("arabela_admin:reservation_no_show", [absent.pk], {"items": [noshow.pk]}).status_code, 200)
        html = self.page("arabela_admin:active_reservations")
        for words in ("Missed pick-up", "Mark as no-show"):
            self.assertIn(words, html)
        self.assertNotIn("Log call", html)
        self.client.force_login(self.owner)
        history = self.page("arabela_admin:rental_history")
        for words in ("No-show", "Not returned", "Gown came back", "Allow bookings again"):
            self.assertIn(words, history)
        records = self.page("arabela_admin:reservation_records")
        self.assertIn('"progress": "No-show"', records)
        self.assertIn('"progress": "Not returned"', records)
        self.page("arabela_admin:payments")
        self.page("arabela_admin:dashboard")
        self.client.force_login(self.customer)
        mine = self.page("gowns:orders")
        for words in ("Pick-up Missed", "Not Returned", "No-show"):
            self.assertIn(words, mine)
        self.assertIn("You missed your pick-up", self.page("gowns:reservation_item_detail", [waiting.pk]))
        self.assertIn("reported as not returned", self.page("gowns:reservation_item_detail", [lost.pk]))
        self.assertIn("marked as a no-show", self.page("gowns:reservation_item_detail", [noshow.pk]))

    def test_the_agreement_says_the_rules_and_downloads_as_a_pdf(self):
        self.client.logout()
        html = self.page("gowns:terms_and_conditions")
        for words in ("1:00 PM to 7:00 PM", "Booked 10 days or more", "Booked 9 days or fewer", "Within 24 hours of booking", "no-show",
                      "seven (7) or more days overdue", reverse("gowns:terms_and_conditions_pdf"), "Download PDF"):
            self.assertIn(words, html)
        response = self.client.get(reverse("gowns:terms_and_conditions_pdf"))
        self.assertEqual((response.status_code, response["Content-Type"]), (200, "application/pdf"))
        self.assertIn('attachment; filename="Arabela-Terms-and-Conditions-', response["Content-Disposition"])
        self.assertTrue(response.content.startswith(b"%PDF"))
        self.assertEqual(self.client.post(reverse("gowns:terms_and_conditions_pdf")).status_code, 405)
