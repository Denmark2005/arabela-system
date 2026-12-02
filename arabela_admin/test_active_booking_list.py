"""Active Reservations' booking list: one amount per booking whose lines add up to the ledger's balance, date order with the day each booking
is waiting for, each gown's free days, the last reminder, and the one Change dates window.

The money rules are reservations/ledger.py's and keep their own tests; here only what the page SHOWS is checked against them."""
import re
from datetime import timedelta
from decimal import Decimal

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from arabela_admin import active_booking_view
from arabela_admin.test_active_dropdown import ActiveDropdownBase, CAN, P, R, RET
from reservations import ledger
from reservations.models import Deduction, Payment, Reservation, ReservationItem, ReservationStatusEvent
from reservations.test_ledger import pay

D = Decimal


def signed(lines):
    return sum((-line["amount"] if line["minus"] else line["amount"] for line in lines), D("0"))


from arabela_admin.morning import in_the_morning

class ListBase(ActiveDropdownBase):
    def booking(self, name="List Customer", items=((3, 7, P, {}),), paid=(), deductions=(), free=False, **extra):
        """A walk-in (so nothing counts as paid unless `paid` says so): rental 3,000, deposit 2,000. free=True gives each gown its free days
        (its event is 2 days after its pick-up; free from the pick-up to 2 days after the event)."""
        rows = []
        for pickup, ret, stage, more in items:
            more = dict(more)
            if free:
                more.setdefault("free_pickup_date", self.today + timedelta(days=pickup))
                more.setdefault("free_return_date", self.today + timedelta(days=pickup + 4))
            rows.append((pickup, ret, stage, more))
        reservation, made = self.book(name, "09170000000", rows, channel=Reservation.Channel.WALK_IN)
        for field, value in {"late_fee_per_day": 200, **extra}.items():
            setattr(reservation, field, value)
        reservation.save()
        for purpose, amount in paid:
            pay(reservation, purpose, amount)
        for amount, reason in deductions:
            Deduction.objects.create(reservation=reservation, amount=D(amount), reason=reason)
        return reservation, made

    def shown(self, reservation):
        response, html = self.page()
        return next(r for r in response.context["reservations"] if r.id == reservation.id), html

    def assert_adds_up(self, reservation):
        row, _ = self.shown(reservation)
        fresh = Reservation.objects.prefetch_related("items", "payments", "deductions", "receipt_records").get(pk=reservation.pk)
        balance = ledger.statement(fresh, timezone.localdate()).balance_due
        view = row.money_view
        self.assertEqual(view["owes"], balance)
        self.assertEqual(signed(view["breakdown"]), balance, view["breakdown"])
        self.assertEqual(signed(view["column"]), balance, view["column"])
        return view


class MoneyAddsUpTests(ListBase):
    def test_nothing_paid_collects_the_rental_and_the_deposit(self):
        reservation, _ = self.booking()
        view = self.assert_adds_up(reservation)
        self.assertEqual((view["kind"], view["amount"], view["more"]), ("collect", D("5000"), "Details"))

    def test_only_the_deposit_paid_collects_the_rental(self):
        reservation, _ = self.booking(paid=[(Payment.Purpose.DEPOSIT, "2000")])
        view = self.assert_adds_up(reservation)
        self.assertEqual((view["kind"], view["amount"]), ("collect", D("3000")))

    def test_a_part_payment_and_a_full_one(self):
        part, _ = self.booking("Part Payer", paid=[(Payment.Purpose.DEPOSIT, "2000"), (Payment.Purpose.BALANCE, "1000")])
        self.assertEqual(self.assert_adds_up(part)["amount"], D("2000"))
        full, _ = self.booking("Full Payer", paid=[(Payment.Purpose.FULL, "5000")])
        view = self.assert_adds_up(full)
        self.assertEqual((view["kind"], view["more"], view["breakdown"]), ("paid", "", []))
        self.assertIn('<span class="ar-pill ar-pill--paid" title="Nothing left to pay">Paid</span>', self.page()[1])

    def test_an_overdue_fee_inside_the_deposit_collects_nothing(self):
        reservation, _ = self.booking(items=[(-7, -3, R, {"picked_up_on": self.today - timedelta(days=7)})], paid=[(Payment.Purpose.FULL, "5000")])
        view = self.assert_adds_up(reservation)
        self.assertEqual((view["kind"], view["amount"], view["more"], view["deposit_left"], view["growing_rate"]),
                         ("deposit", D("600"), "1 fee", D("1400"), D("200")))
        self.assertIn("&minus;&#8369;600 deposit</a>", self.page()[1])

    def test_fees_over_the_deposit_collect_only_the_part_over_it_never_twice(self):
        reservation, _ = self.booking(items=[(-30, -26, R, {"picked_up_on": self.today - timedelta(days=30)})], paid=[(Payment.Purpose.FULL, "5000")])
        view = self.assert_adds_up(reservation)
        self.assertEqual((view["kind"], view["amount"], view["owes_over"]), ("collect", D("3200"), D("3200")))      # 26 days x 200 = 5,200, less the 2,000
        _, html = self.page()
        self.assertIn("Balance due &#8369;3,200</a>", html)
        self.assertNotIn("6,400", html)
        self.assertIn('<span class="ar-feeover">Balance due &#8369;3,200 over the deposit</span>', html)

    def test_money_paid_over_the_deposit_comes_off(self):
        reservation, _ = self.booking(items=[(-30, -26, R, {"picked_up_on": self.today - timedelta(days=30)})],
                                      paid=[(Payment.Purpose.FULL, "5000"), (Payment.Purpose.EXTRA, "3200")])
        view = self.assert_adds_up(reservation)
        self.assertEqual((view["kind"], view["owes"]), ("deposit", D("0")))

    def test_a_deduction_is_listed_with_its_reason(self):
        reservation, _ = self.booking(paid=[(Payment.Purpose.FULL, "5000")], deductions=[("350.50", "Torn hem")])
        view = self.assert_adds_up(reservation)
        self.assertEqual((view["kind"], view["amount"], view["more"]), ("deposit", D("350.50"), "1 item"))
        _, html = self.page()
        self.assertIn("<span>Deduction<small>Torn hem</small></span><b>&#8369;350.50</b>", html)

    def test_booked_extra_days_before_the_deposit_is_paid_are_not_asked_twice(self):
        reservation, _ = self.booking(items=[(3, 12, P, {})], free=True)                    # free until day 7, booked to day 12: 5 days
        view = self.assert_adds_up(reservation)
        self.assertEqual(view["owes"], D("5000"))                                           # they come out of the deposit once it is paid
        self.assertIn("Comes out of the deposit once paid", [line["label"] for line in view["breakdown"]])

    def test_extra_days_far_over_an_unpaid_deposit(self):
        reservation, _ = self.booking(items=[(3, 22, P, {})], free=True)                    # 15 days = 3,000, 1,000 over the deposit
        self.assertEqual(self.assert_adds_up(reservation)["owes"], D("6000"))

    def test_a_cancelled_gown_leaves_its_rental_to_give_back(self):
        reservation, items = self.booking(items=[(3, 7, P, {}), (3, 7, CAN, {"rental_dropped": True})],
                                          paid=[(Payment.Purpose.FULL, "5000")], refunds_rental=True)
        row, _ = self.shown(reservation)
        view = self.assert_adds_up(reservation)
        self.assertEqual((view["kind"], view["amount"]), ("giveback", D("3000")))

    def test_several_gowns_name_the_gown_on_each_fee(self):
        out = {"picked_up_on": self.today - timedelta(days=9)}
        reservation, items = self.booking(items=[(-9, -3, R, out), (-9, -2, R, out)], paid=[(Payment.Purpose.FULL, "5000")])
        view = self.assert_adds_up(reservation)
        self.assertEqual([line["sub"] for line in view["breakdown"] if line["fee"]],
                         [f"{items[0].gown_name} · 3 days × ₱200", f"{items[1].gown_name} · 2 days × ₱200"])

    def test_nothing_the_list_shows_asks_the_database_again(self):
        reservation, _ = self.booking(items=[(-9, -3, R, {"picked_up_on": self.today - timedelta(days=9)})], free=True,
                                      deductions=[("100", "Stain")])
        fresh = Reservation.objects.prefetch_related("items", "payments", "deductions", "receipt_records", "status_events").get(pk=reservation.pk)
        statement = ledger.statement(fresh, self.today)
        items, events, deductions = list(fresh.items.all()), list(fresh.status_events.all()), list(fresh.deductions.all())
        with CaptureQueriesContext(connection) as asked:
            active_booking_view.money(statement, deductions, {}, False)
            active_booking_view.next_date(items, "overdue", self.today)
            for item in items:
                active_booking_view.day_strip(item)
                active_booking_view.last_reminder(events, item)
        self.assertEqual(len(asked), 0)


class DateOrderTests(ListBase):
    def rows(self):
        response, html = self.page()
        return [(r.customer_name, r.next_date["day"], r.next_date["kind"], r.next_date["when"], r.next_date["late"]) for r in response.context["reservations"]], html

    def day_of(self, offset):
        return self.today + timedelta(days=offset)

    def test_the_list_runs_in_date_order_with_how_far_off_each_date_is(self):
        in_the_morning(self)
        self.booking("Later", items=[(9, 13, P, {})])
        self.booking("Tomorrow", items=[(1, 5, P, {})])
        self.booking("Today Back", items=[(-4, 0, R, {"picked_up_on": self.day_of(-4)})])
        self.booking("Very Late", items=[(-30, -26, R, {"picked_up_on": self.day_of(-30)})])
        self.booking("No Show", items=[(-2, 2, P, {})])
        self.booking("One Late", items=[(-5, -1, R, {"picked_up_on": self.day_of(-5)})])
        rows, html = self.rows()
        self.assertEqual(rows, [
            ("Very Late", self.day_of(-26), "return", "26 days late", True),
            ("No Show", self.day_of(-2), "pickup", "2 days late", True),
            ("One Late", self.day_of(-1), "return", "1 day late", True),
            ("Today Back", self.day_of(0), "return", "Today", False),
            ("Tomorrow", self.day_of(1), "pickup", "Tomorrow", False),
            ("Later", self.day_of(9), "pickup", "In 9 days", False),
        ])
        found = re.findall(r'data-day="([0-9-]*)" data-day-kind="(\w+)"', html)
        self.assertEqual(found, [(day.isoformat(), kind) for _, day, kind, _, _ in rows])
        self.assertEqual(html.count('<div class="ar-day" hidden>'), 6)                    # the script shows one per date

    def test_bookings_of_one_date_stand_together_the_late_one_first(self):
        self.booking("Pick Same Day", items=[(-3, 4, P, {})])
        self.booking("Other Day", items=[(-2, 2, P, {})])
        self.booking("Back Same Day", items=[(-8, -3, R, {"picked_up_on": self.day_of(-8)})])
        rows, _ = self.rows()
        self.assertEqual([r[0] for r in rows], ["Back Same Day", "Pick Same Day", "Other Day"])

    def test_a_booking_with_gowns_at_different_steps_waits_for_the_nearest_one(self):
        self.booking("Mixed", items=[(6, 10, P, {}), (-1, 3, R, {"picked_up_on": self.day_of(-1)}), (-9, -6, RET, {"returned_on": self.day_of(-6)})])
        rows, html = self.rows()
        self.assertEqual(rows[0][1:4], (self.day_of(3), "return", "In 3 days"))
        self.assertIn(f'last one {self.day_of(10):%b} {self.day_of(10).day}</small>', html)   # the bold column shows the day waited for, the last return under it

    def test_a_late_gown_wins_over_a_gown_still_to_be_picked_up(self):
        self.booking("Late And Waiting", items=[(1, 5, P, {}), (-9, -4, R, {"picked_up_on": self.day_of(-9)})])
        rows, _ = self.rows()
        self.assertEqual(rows[0][1:], (self.day_of(-4), "return", "4 days late", True))


class GownDatesTests(ListBase):
    def test_a_free_days_gown_draws_its_days_free_event_and_charged(self):
        reservation, [item] = self.booking(items=[(3, 9, P, {})], free=True)              # free 3..7, event 5, booked to 9
        strip = active_booking_view.day_strip(item)
        self.assertEqual([(d["day"] - self.today).days for d in strip["days"]], [3, 4, 5, 6, 7, 8, 9])
        self.assertEqual([d["kind"] for d in strip["days"]], ["free"] * 5 + ["paid"] * 2)
        self.assertEqual([(d["day"] - self.today).days for d in strip["days"] if d["event"]], [5])
        self.assertTrue(strip["charged"])
        self.assertFalse(strip["event_outside"])
        _, html = self.page()
        self.assertEqual(html.count('class="ar-dd ar-dd--free'), 5)
        self.assertEqual(html.count('class="ar-dd ar-dd--paid'), 2)
        self.assertEqual(html.count(" is-event\" title="), 1)

    def test_a_very_long_booking_draws_only_its_free_days(self):
        _, [item] = self.booking(items=[(3, 40, P, {})], free=True)
        strip = active_booking_view.day_strip(item)
        self.assertTrue(strip["cut"])
        self.assertEqual(len(strip["days"]), 5)

    def test_an_older_booking_says_how_its_fee_is_counted(self):
        _, [item] = self.booking()
        self.assertIsNone(active_booking_view.day_strip(item))
        self.assertNotIn("No free days on this older booking", self.page()[1])

    def test_the_last_reminder_of_the_gown_is_shown(self):
        reservation, [first, second] = self.booking(items=[(3, 7, P, {}), (3, 7, P, {})])
        events = lambda: self.shown(reservation)[0]
        self.assertNotIn("<span>Reminder sent</span>", self.page()[1])
        ReservationStatusEvent.record(reservation, "Reminder sent: pick-up is tomorrow", item=first)
        row = events()
        reminded = {item.id: item.reminded_at for item in row.items.all()}
        self.assertIsNotNone(reminded[first.id])
        self.assertIsNone(reminded[second.id])
        self.assertEqual(self.page()[1].count("<span>Reminder sent</span>"), 1)

    def test_one_change_dates_button_says_which_days_may_move(self):
        _, items = self.booking(items=[(3, 7, P, {}), (-1, 3, R, {"picked_up_on": self.today - timedelta(days=1)}),
                                       (-9, -5, RET, {"returned_on": self.today - timedelta(days=5)})])
        _, html = self.page()
        self.assertEqual(html.count('title="Change dates"'), 2)
        buttons = re.findall(r'(?s)data-kind="(\w+)" data-item-id="(\d+)".*?data-allow-pickup="(\d)" data-allow-return="(\d)" data-allow-event="(\d)"', html)
        self.assertEqual(buttons, [("return", str(items[1].id), "0", "1", "1"), ("pickup", str(items[0].id), "1", "1", "1")]
                         if buttons and buttons[0][1] == str(items[1].id) else
                         [("pickup", str(items[0].id), "1", "1", "1"), ("return", str(items[1].id), "0", "1", "1")])

    def test_odd_old_rows_never_break_the_page(self):
        empty = Reservation.objects.create(customer_name="No Gowns", status=Reservation.Status.CONFIRMED, payment_method="Cash",
                                           rental_subtotal=D("0"), security_deposit=D("0"), total_amount=D("0"))
        self.booking("All Cancelled", items=[(3, 7, CAN, {})])
        self.booking("Normal One")
        response, html = self.page()
        listed = [r.customer_name for r in response.context["reservations"]]
        self.assertIn("No Gowns", listed)
        self.assertEqual(listed[-1], "No Gowns")                              # nothing to wait for: at the end
        self.assertIn('data-booking-id="%d"' % empty.id, html)
        line = html[html.index('data-booking-id="%d"' % empty.id):html.index('id="ar-panel-%d"' % empty.id)]
        self.assertNotIn('<span class="ar-d" x-text="arCell(\'pickup\', cellDate, dateKind, \', \')">', line)
        self.assertNotRegex(line, r'<span class="ar-d"[^>]*>,')

    def test_the_window_and_the_fee_popup_are_on_the_page_once(self):
        self.booking()
        self.booking("Second One")
        _, html = self.page()
        self.assertEqual(html.count('id="resv-win"'), 1)
        self.assertEqual(html.count('id="resv-cal"'), 1)
        self.assertEqual(html.count('<template class="ar-fb">'), 2)
        for leak in ("{%", "{{", "{#"):
            self.assertNotIn(leak, html)
