"""Active Reservations at the counter: a search looks through every booking, the date buttons can be undone, the list says when money is to be
collected, no gown leaves with money unpaid, and a day's new bookings and money can be seen there."""
import json
import re
from datetime import timedelta
from decimal import Decimal as D

from django.urls import reverse
from django.utils import timezone

from reservations.models import Payment, Reservation, ReservationItem
from reservations.test_ledger import make_booking

from arabela_admin.test_admin_flow_phase3 import Base

Stage = ReservationItem.Stage
P = Payment.Purpose


class Desk(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.staff)

    def html(self):
        return self.client.get(reverse("arabela_admin:active_reservations")).content.decode()


class SearchTests(Desk):
    def test_a_search_pauses_the_date_and_status_buttons(self):
        booking = make_booking(pickup=5, ret=9)
        html = self.html()
        for piece in ("get focusDate() { return this.words ? '' : this.dateFocus; }", "get focusState() { return this.words ? 'all' : this.stateFilter; }",
                      "Searching <b>all bookings</b>", ">Clear</button>", '@change="search = \'\'"'):
            self.assertIn(piece, html)
        row = html[html.index(f'data-booking-id="{booking.id}"'):]
        row = row[:row.index('<div class="ar-panel"')]
        self.assertIn("arabelaDF.has($el, focusDate, dateKind)", row)
        self.assertNotRegex(row, r"\bdateFocus\b")                            # everything a row shows follows the filters in use
        self.assertNotRegex(row, r"\bstateFilter\b")
        # the status buttons and the date bar: a press on the one already on only ends the search (it is not switched off); any other
        # press does its own work first and then ends the search, so the list changes once
        self.assertEqual(html.count('@click.capture="keepOn($event)" @click="resume($event)"'), 2)


class DateButtonTests(Desk):
    def test_all_dates_is_always_there_and_today_and_tomorrow_switch_off_again(self):
        # (the page, how "All dates" knows it is on, what pressing a day does, the days offered); All Bookings looks at the date booked, so it has no Tomorrow
        pages = (("active_reservations", "!dateFocus", "dateFocus = dateFocus === arabelaDF.{day} ? '' : arabelaDF.{day}", ("today()", "tomorrow()")),
                 ("reservation_records", "!bookedSpan() && !linkDates()", "isOnly(arabelaDF.{day}) ? clearDates() : pickDay(arabelaDF.{day})", ("today()",)))
        for name, nothing_chosen, press, days in pages:
            with self.subTest(page=name):
                html = self.client.get(reverse(f"arabela_admin:{name}")).content.decode()
                bar = html[html.index('class="df-quick"'):]
                bar = bar[:bar.index("</div>")]
                self.assertRegex(bar, r'<button[^>]*:class="' + re.escape(nothing_chosen) + r" && 'is-on'\"[^>]*>All dates</button>")
                for day in days:                                                        # pressed again, it goes back to every date
                    self.assertIn(f'@click="{press.format(day=day)}"', bar)
                self.assertEqual("Tomorrow</button>" in bar, "tomorrow()" in days)
                self.assertNotIn("Any date", html)
                self.assertNotIn('x-show="dateFocus" x-cloak @click', bar)


class CollectWhenTests(Desk):
    """"Balance due \u20b1X" says when to pay it."""

    def row(self, booking):
        html = self.html()
        part = html[html.index(f'data-booking-id="{booking.id}"'):]
        return part[:part.index('<div class="ar-panel"')], part[:part.index('<div class="ar-tl"')]

    def told(self, booking):
        response = self.client.get(reverse("arabela_admin:active_reservations"))
        return next(r for r in response.context["reservations"] if r.id == booking.id).collect_when

    def day(self, offset):
        day = self.today + timedelta(days=offset)
        return f"{day:%b} {day.day}" + (f", {day.year}" if day.year != self.today.year else "")

    def test_before_the_pick_up_day(self):
        booking = make_booking(pickup=5, ret=9)
        self.record(booking, P.DEPOSIT, "2000")
        self.assertEqual(self.told(booking), {"words": f"Pay at pick-up, {self.day(5)}", "late": False})
        line, whole = self.row(booking)
        self.assertRegex(line, r'<button type="button" class="ar-fees ar-due"[^>]*>' + f"Pay at pick-up, {self.day(5)}<svg")
        self.assertNotIn(">Details<svg", line)                                  # one button, not two
        self.assertIn(f"Pay at pick-up, {self.day(5)}</p>", whole)
        self.assertIn("<span>Balance due</span>", whole)
        self.assertNotIn("Collect", line + whole)

    def test_on_the_day_and_after_it(self):
        today_one = make_booking(pickup=0, ret=4)
        late_one = make_booking(pickup=-3, ret=1)
        self.assertEqual((self.told(today_one)["words"], self.told(today_one)["late"]), ("Pay at pick-up today", False))
        self.assertEqual((self.told(late_one)["words"], self.told(late_one)["late"]), (f"Pick-up was {self.day(-3)}: pay now", True))
        self.assertIn('class="ar-fees ar-due is-late"', self.row(late_one)[0])

    def test_a_gown_already_out_with_money_unpaid(self):
        booking = make_booking(stage=Stage.RESERVED, pickup=-1, ret=3)
        self.record(booking, P.DEPOSIT, "2000")
        self.assertEqual((self.told(booking)["words"], self.told(booking)["late"]), ("Pay now: gown is out", True))

    def test_charges_over_the_deposit_of_a_gown_that_is_out_wait_for_the_return(self):
        booking = make_booking(stage=Stage.OVERDUE, pickup=-20, ret=-15)             # 15 days x 200 = 3,000 against a 2,000 deposit
        self.record(booking, P.FULL, "5500")
        self.assertEqual((self.told(booking)["words"], self.told(booking)["late"]), ("Pay at return", False))

    def test_with_several_gowns_the_first_waiting_pick_up_counts(self):
        booking = make_booking(gowns=2, pickup=8, ret=12)
        first = ReservationItem.objects.filter(reservation=booking).order_by("id").first()
        ReservationItem.objects.filter(pk=first.pk).update(rental_date=self.today + timedelta(days=3))
        self.assertEqual(self.told(booking)["words"], f"Pay at pick-up, {self.day(3)}")

    def test_nothing_owed_says_nothing(self):
        booking = make_booking(pickup=5, ret=9)
        self.record(booking, P.FULL, "5500")
        self.assertIsNone(self.told(booking))
        self.assertNotIn("ar-due", self.row(booking)[0])


class NoPaymentNoGownTests(Desk):
    def prepare(self, booking):
        from django.db.models import F
        from django.utils import timezone
        ReservationItem.objects.filter(reservation=booking).update(ready_at=timezone.now(), ready_for=F("rental_date"))

    def pick_up(self, booking):
        item = ReservationItem.objects.filter(reservation=booking).order_by("id").first()
        return self.client.post(reverse("arabela_admin:reservation_item_mark_picked_up", args=[item.pk])), item

    def test_money_unpaid_keeps_the_gown_in_the_shop(self):
        for paid, owed in (((), "5,500.00"), ((P.DEPOSIT, "2000"), "3,500.00")):
            with self.subTest(paid=paid):
                booking = make_booking(pickup=0, ret=4)
                if paid:
                    self.record(booking, *paid)
                response, item = self.pick_up(booking)
                self.assertEqual(response.status_code, 409, response.content)
                data = response.json()
                self.assertEqual((data["balance"], data["payUrl"]), (owed, reverse("arabela_admin:payments") + f"?open={booking.pk}&pay=cash"))
                self.assertIn(f"\u20b1{owed} is still unpaid", data["error"])
                item.refresh_from_db()
                self.assertEqual((item.stage, item.picked_up_on), (Stage.PICKUP, None))
                self.assertFalse(booking.status_events.filter(label__endswith="picked up").exists())

    def test_once_paid_the_gown_goes_out(self):
        booking = make_booking(pickup=0, ret=4)
        self.record(booking, P.DEPOSIT, "2000")
        self.assertEqual(self.pick_up(booking)[0].status_code, 409)
        self.record(booking, P.BALANCE, "3499")
        self.assertEqual(self.pick_up(booking)[0].status_code, 409)                  # one peso short is still short
        self.record(booking, P.BALANCE, "1")
        self.prepare(booking)
        response, item = self.pick_up(booking)
        self.assertEqual(response.status_code, 200, response.content)
        item.refresh_from_db()
        self.assertEqual((item.stage, item.picked_up_on), (Stage.RESERVED, self.today))

    def test_the_whole_booking_must_be_paid_before_any_of_its_gowns_goes(self):
        booking = make_booking(gowns=2, pickup=0, ret=4)
        self.record(booking, P.DEPOSIT, "2000")
        self.assertEqual(self.pick_up(booking)[0].status_code, 409)

    def test_a_cancelled_receipt_makes_the_money_unpaid_again(self):
        booking = make_booking(pickup=0, ret=4)
        paid = self.record(booking, P.FULL, "5500")
        from reservations import payments
        payments.void_payment(payment_id=paid.pk, reason="typed on the wrong booking", user=self.staff)
        self.assertEqual(self.pick_up(booking)[0].status_code, 409)

    def test_too_early_is_still_said_first(self):
        response, _ = self.pick_up(make_booking(pickup=3, ret=7))
        self.assertEqual(response.status_code, 400)
        self.assertIn("not yet", response.json()["error"])

    def test_the_page_asks_for_the_payment_and_offers_no_way_around_it(self):
        booking = make_booking(pickup=0, ret=4)
        self.prepare(booking)                                                       # prepared, so the pick-up button is the one on offer
        html = self.html()
        for piece in ("Payment needed first", "Record payment", "icon: 'warn'", f'data-pay-url="{reverse("arabela_admin:payments")}?open={booking.pk}&amp;pay=cash"'):
            self.assertIn(piece, html)
        for gone in ("Pick up anyway", "paidAsked", "Record payment now"):
            self.assertNotIn(gone, html)


class DayActivityTests(Desk):
    """"Booking" and "Paid" in the date bar."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from django.contrib.auth import get_user_model

        from accounts.models import UserProfile

        cls.boss = get_user_model().objects.create_user("desk_owner", password="x", is_staff=True, first_name="Olive")
        UserProfile.objects.update_or_create(user=cls.boss, defaults={"role": UserProfile.Role.OWNER})

    def ask(self, day=None, who=None):
        if who is not None:
            self.client.force_login(who)
        return self.client.get(reverse("arabela_admin:day_activity") + (f"?date={day}" if day is not None else ""))

    def row(self, html, booking):
        part = html[html.index(f'data-booking-id="{booking.id}"'):]
        end = part.find('class="ar-booking', 10)
        return part[:end] if end != -1 else part

    def noon(self, days_ago):
        from datetime import datetime, time

        return timezone.make_aware(datetime.combine(self.today - timedelta(days=days_ago), time(14, 15)), timezone.get_current_timezone())

    def money_of_today(self):
        """Two payments in, one handed back and one cancelled as a mistake."""
        from reservations import payments

        running = make_booking(pickup=3, ret=7)
        self.record(running, P.DEPOSIT, "2000")
        self.record(running, P.BALANCE, "1000", method=Payment.Method.GCASH, reference="1234567890123")
        finished = make_booking(stage=Stage.RETURNED, pickup=-6, ret=-2, returned_on=-2)
        self.record(finished, P.FULL, "5500")
        payments.return_deposit(reservation_id=finished.pk, amount=D("2000"), method=Payment.Method.CASH, user=self.staff)
        wrong_booking = make_booking(pickup=9, ret=12)
        wrong = self.record(wrong_booking, P.DEPOSIT, "2000")
        payments.void_payment(payment_id=wrong.pk, reason="typed on the wrong booking", user=self.staff)
        return running, finished, wrong_booking

    def test_the_date_bar_has_booking_and_paid_and_no_button_beside_new_booking(self):
        html = self.html()
        bar = html[html.index('aria-label="What the date means"'):]
        bar = bar[:bar.index('class="df-quick"')]
        for kind, words in (("booked", "Booking"), ("paid", "Paid")):                   # a press chooses what the date means, nothing else
            self.assertRegex(bar, rf"""@click="dateKind = '{kind}'"[^>]*>{words}</button>""")
        for piece in ('id="ar-dayinfo"', reverse("arabela_admin:day_activity"), "hasMoney(el) {", "function arSortRows()"):
            self.assertIn(piece, html)
        for gone in ("Today's transactions", "dm-open", "dm-win", "transactions/", "showDay", "data-df-count", 'class="df-n"', "arabelaDF.other", "Yesterday' : 'Tomorrow"):
            self.assertNotIn(gone, html)
        records = self.client.get(reverse("arabela_admin:reservation_records")).content.decode()      # All Bookings keeps its three
        self.assertNotIn(">Booking</button>", records)
        self.assertNotIn("dateKind = 'paid'", records)

    def test_every_booking_says_when_it_was_booked(self):
        booking = make_booking(pickup=3, ret=7)
        Reservation.objects.filter(pk=booking.pk).update(created_at=self.noon(4), channel=Reservation.Channel.WALK_IN)
        row = self.row(self.html(), booking)
        booked = self.today - timedelta(days=4)
        year = f", {booked.year}" if booked.year != self.today.year else ""
        self.assertIn(f'data-d-booked="{booked:%Y-%m-%d}"', row)
        self.assertIn(f"Booked {booked:%b} {booked.day}{year}<span", row)
        self.assertIn("2:15 PM &middot; Walk-in</span>", row)
        # in the opened booking, with the other dates
        self.assertIn(f'<span>Booked</span><b>{booked:%b} {booked.day}, {booked.year}<small class="ar-how">2:15 PM &middot; Walk-in</small></b>', row)

    def test_a_booking_with_several_gowns_says_it_once(self):
        booking = make_booking(pickup=3, ret=7, gowns=2)
        row = self.row(self.html(), booking)
        self.assertEqual(row.count('class="ar-bookedon"'), 1)
        self.assertNotIn("ar-row--booked", row)

    def test_each_booking_carries_the_days_it_had_money_and_what_to_say(self):
        booking = make_booking(pickup=3, ret=7)
        first = self.record(booking, P.DEPOSIT, "2000")
        second = self.record(booking, P.BALANCE, "1000", method=Payment.Method.GCASH, reference="1234567890123")
        old = self.record(booking, P.BALANCE, "500")
        mistake = self.record(booking, P.BALANCE, "100")
        from reservations import payments

        payments.void_payment(payment_id=mistake.pk, reason="typed twice by mistake", user=self.staff)
        Payment.objects.filter(pk=old.pk).update(paid_at=self.noon(2))
        Payment.objects.filter(pk=first.pk).update(paid_at=self.noon(0))
        Payment.objects.filter(pk=second.pk).update(paid_at=self.noon(0) + timedelta(minutes=1))          # after the first, whatever the hour now
        row = self.row(self.html(), booking)
        self.assertIn("&& hasMoney($el)\" data-state=", row)                                  # "Paid" with All dates lists only these
        two_ago = self.today - timedelta(days=2)
        self.assertIn(f'data-d-paid="{self.today:%Y-%m-%d} {two_ago:%Y-%m-%d} "', row)
        self.assertRegex(row, rf'data-paid-at="{self.today:%Y-%m-%d}T\d\d:\d\d:\d\d {two_ago:%Y-%m-%d}T14:15:00 "')       # the newest first, to sort by
        self.assertRegex(row, r'data-booked-at="\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d')
        today_name = f"{self.today:%b} {self.today.day}"
        self.assertIn(f'Paid {today_name} · ₱3,000<span class="ar-bookhow">Cash, GCash · 2 payments</span>', row)
        earlier = f"{two_ago:%b} {two_ago.day}" + (f", {two_ago.year}" if two_ago.year != self.today.year else "")
        self.assertIn(f'Paid {earlier} · ₱500<span class="ar-bookhow">Cash · 2:15 PM</span>', row)
        self.assertNotIn("₱100<", row)

    def test_money_handed_back_has_its_own_line(self):
        from arabela_admin import dashboard_money
        from reservations import payments

        booking = make_booking(stage=Stage.RETURNED, pickup=-6, ret=-2, returned_on=-2)
        self.record(booking, P.FULL, "5500")
        payments.return_deposit(reservation_id=booking.pk, amount=D("2000"), method=Payment.Method.CASH, user=self.staff)
        [today] = dashboard_money.booking_money_days(booking.payments.all())
        self.assertEqual([line["out"] for line in today["lines"]], [False, True])
        self.assertEqual(today["lines"][1]["text"], f"Handed back {self.today:%b} {self.today.day} · ₱2,000")
        self.assertRegex(today["lines"][1]["how"], r"^Cash · \d{1,2}:\d\d [AP]M$")

    def test_todays_money_counts_finished_bookings_and_says_they_are_elsewhere(self):
        running, finished, _ = self.money_of_today()
        response = self.ask()
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response["Cache-Control"])
        data = response.json()
        self.assertEqual((data["isToday"], data["label"], data["date"]), (True, "Today", f"{self.today:%Y-%m-%d}"))
        self.assertEqual(data["money"], {"count": 4, "received": "8,500.00", "returned": "2,000.00"})
        self.assertEqual(data["paid"], {"finished": 1, "cancelled": 0, "url": reverse("arabela_admin:payments") + f"?open={finished.pk}"})

    def test_the_numbers_are_the_dashboards_numbers(self):
        from arabela_admin import dashboard_money

        self.money_of_today()
        money = self.ask().json()["money"]
        net = D(money["received"].replace(",", "")) - D(money["returned"].replace(",", ""))
        self.assertEqual(f"{net:,.2f}", dashboard_money.today_money(self.today)["net"])

    def test_bookings_made_that_day_which_are_cancelled_or_finished(self):
        make_booking(pickup=3, ret=7)                                                       # listed on the page
        cancelled = make_booking(pickup=4, ret=8)
        Reservation.objects.filter(pk=cancelled.pk).update(status=Reservation.Status.CANCELLED)
        data = self.ask().json()["booked"]
        self.assertEqual(data, {"finished": 0, "cancelled": 1,
                                "url": reverse("arabela_admin:reservation_records") + f"?search={cancelled.reference_code}"})
        make_booking(stage=Stage.RETURNED, pickup=-6, ret=-2, returned_on=-2)
        data = self.ask().json()["booked"]
        self.assertEqual(data, {"finished": 1, "cancelled": 1, "url": reverse("arabela_admin:reservation_records")})

    def test_several_bookings_with_money_elsewhere_link_to_that_day_in_payments(self):
        for _ in range(2):
            self.record(make_booking(stage=Stage.RETURNED, pickup=-6, ret=-2, returned_on=-2), P.FULL, "5500")
        iso = f"{self.today:%Y-%m-%d}"
        self.assertEqual(self.ask().json()["paid"]["url"], reverse("arabela_admin:payments") + f"?from={iso}&to={iso}&kind=paid")

    def test_what_is_counted_elsewhere_is_what_the_page_leaves_out(self):
        running, finished, wrong_booking = self.money_of_today()
        html = self.html()
        self.assertIn(f'data-booking-id="{running.pk}"', html)
        self.assertIn(f'data-booking-id="{wrong_booking.pk}"', html)
        self.assertNotIn(f'data-booking-id="{finished.pk}"', html)
        data = self.ask().json()
        self.assertEqual(data["booked"]["finished"], 1)

    def test_staff_get_todays_total_but_other_days_need_the_income_permission(self):
        yesterday = (self.today - timedelta(days=1)).isoformat()
        booking = make_booking(pickup=3, ret=7)
        paid = self.record(booking, P.DEPOSIT, "2000")
        Payment.objects.filter(pk=paid.pk).update(paid_at=self.noon(1))
        self.assertIsNotNone(self.ask(who=self.staff).json()["money"])
        response = self.ask(yesterday)
        self.assertEqual(response.status_code, 200)                                          # the links still work for staff
        self.assertIsNone(response.json()["money"])
        self.assertNotIn("2,000", response.content.decode())
        data = self.ask(yesterday, who=self.boss).json()
        self.assertEqual((data["label"], data["money"]["received"]), ("Yesterday", "2,000.00"))

    def test_the_edge_of_the_day_follows_the_shops_clock(self):
        from datetime import datetime, time

        booking = make_booking(pickup=3, ret=7)
        paid = self.record(booking, P.DEPOSIT, "2000")
        midnight = timezone.make_aware(datetime.combine(self.today, time.min), timezone.get_current_timezone())
        Payment.objects.filter(pk=paid.pk).update(paid_at=midnight)
        self.assertEqual(self.ask().json()["money"]["count"], 1)
        Payment.objects.filter(pk=paid.pk).update(paid_at=midnight - timedelta(seconds=1))
        self.assertEqual(self.ask().json()["money"]["count"], 0)

    def test_wrong_requests_and_visitors(self):
        self.client.force_login(self.boss)
        for day in ("tomorrow", "2026-13-40", "1999-01-01", (self.today + timedelta(days=1)).isoformat()):
            with self.subTest(day=day):
                self.assertEqual(self.ask(day).status_code, 400)
        self.assertEqual(self.client.post(reverse("arabela_admin:day_activity")).status_code, 405)
        self.client.logout()
        self.assertEqual(self.ask().status_code, 401)

    def test_it_costs_the_same_questions_however_much_happened(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        def one_more():
            self.record(make_booking(pickup=3, ret=7), P.DEPOSIT, "2000")
            self.record(make_booking(stage=Stage.RETURNED, pickup=-6, ret=-2, returned_on=-2), P.FULL, "5500")

        one_more()
        self.ask()
        with CaptureQueriesContext(connection) as one:
            self.ask()
        for _ in range(5):
            one_more()
        with CaptureQueriesContext(connection) as six:
            self.ask()
        self.assertEqual(len(six.captured_queries), len(one.captured_queries))
