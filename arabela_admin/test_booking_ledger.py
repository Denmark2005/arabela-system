"""All Bookings as a record of transactions: one state for each booking (Ongoing, Returned, Not returned, Cancelled) with a short note, its balance in words, the day it
was booked, and a link to Rental History -- which is where the gowns themselves are followed."""
import json
import re
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from django.conf import settings
from django.test import SimpleTestCase
from django.urls import reverse
from django.utils import timezone

from arabela_admin import booking_summary
from arabela_admin.test_active_dropdown import ActiveDropdownBase, CAN, P, R, RET
from reservations.models import Reservation, ReservationItem

ADMIN = Path(settings.BASE_DIR) / "templates" / "arabela_admin"


class StateAndNoteTests(SimpleTestCase):
    def read(self, progress, stages, reason=""):
        return booking_summary.state_of(progress), [(n["text"], n["tone"]) for n in booking_summary.notes_of(progress, stages, reason)]

    def test_every_open_booking_is_ongoing_and_says_where_it_stands(self):
        cases = (
            ("Waiting for pick-up", ["Pick-up"], [("waiting for pick-up", "")]),
            ("Waiting for pick-up", ["Pick-up", "Pick-up"], [("waiting for pick-up", "")]),
            ("Out with customer", ["Reserved"], [("out with customer", "")]),
            ("Out with customer", ["Return", "Reserved"], [("out with customer", "")]),
            ("Out with customer", ["Reserved", "Pick-up"], [("1 of 2 out with customer", "")]),
            ("Partly returned", ["Returned", "Pick-up", "Pick-up"], [("1 of 3 returned", "")]),
            ("Overdue", ["Overdue"], [("overdue", "bad")]),
            ("Overdue", ["Overdue", "Overdue"], [("2 overdue", "bad")]),
            ("Overdue", ["Overdue", "Pick-up"], [("1 of 2 out with customer", ""), ("1 overdue", "bad")]),
            ("Overdue", ["Overdue", "Reserved", "Pick-up"], [("2 of 3 out with customer", ""), ("1 overdue", "bad")]),
            ("Overdue", ["Overdue", "Not returned", "Returned"], [("1 of 3 returned", ""), ("1 overdue", "bad"), ("1 not returned", "bad")]),
            ("Not picked up", ["Not picked up"], [("not picked up", "warn")]),
            ("Not picked up", ["Not picked up", "Reserved"], [("1 not picked up", "warn")]),
            ("Overdue", ["Overdue", "Returned with repair"], [("1 of 2 returned", ""), ("1 overdue", "bad"), ("1 needs repair", "warn")]),
        )
        for progress, stages, notes in cases:
            with self.subTest(progress=progress, stages=stages):
                self.assertEqual(self.read(progress, stages), ("Ongoing", notes))

    def test_a_booking_whose_gowns_all_came_back_is_returned_without_repeating_the_word(self):
        cases = (
            ("Completed", ["Returned"], []),
            ("Completed", ["Returned", "Returned"], []),
            ("Completed", ["Returned", "Cancelled"], []),                                        # the cancelled gown is not part of the rental
            ("Completed", ["Returned", "No-show"], [("1 no-show", "warn")]),
            ("Returned with repair", ["Returned with repair"], [("needs repair", "warn")]),
            ("Returned with repair", ["Returned with repair", "Returned"], [("1 needs repair", "warn")]),
            ("Returned with repair", ["Returned with repair", "Returned with repair"], [("2 need repair", "warn")]),
        )
        for progress, stages, notes in cases:
            with self.subTest(progress=progress, stages=stages):
                self.assertEqual(self.read(progress, stages), ("Returned", notes))

    def test_a_gown_that_never_came_back_is_never_called_returned(self):
        cases = (
            (["Not returned"], []),
            (["Not returned", "Returned"], [("1 of 2 gowns", "bad")]),
            (["Not returned", "Not returned", "Returned"], [("2 of 3 gowns", "bad")]),
            (["Not returned", "Returned with repair"], [("1 of 2 gowns", "bad"), ("1 needs repair", "warn")]),
        )
        for stages, notes in cases:
            with self.subTest(stages=stages):
                self.assertEqual(self.read("Not returned", stages), ("Not returned", notes))

    def test_a_booking_that_did_not_go_ahead_is_cancelled_and_says_why(self):
        self.assertEqual(self.read("Cancelled", ["Cancelled"], "Event cancelled"), ("Cancelled", [("Event cancelled", "")]))
        self.assertEqual(self.read("Cancelled", ["Cancelled"]), ("Cancelled", []))
        self.assertEqual(self.read("No-show", ["No-show"], "Customer did not come"), ("Cancelled", [("no-show", "")]))
        self.assertEqual(self.read("Rejected", ["Pick-up"]), ("Cancelled", [("not accepted", "")]))

    def test_odd_old_bookings_still_read_sensibly(self):
        self.assertEqual(self.read("Pending approval", ["Pick-up"]), ("Ongoing", [("waiting for approval", "warn")]))
        self.assertEqual(self.read("Confirmed", []), ("Ongoing", []))
        self.assertEqual(self.read("Returned", []), ("Returned", []))

    def test_the_balance_cell(self):
        def money(**extra):
            facts = {"tracked": True, "cancelled": False, "balance_due": Decimal("0"), "refund_available": Decimal("0"), "rental_to_return": Decimal("0")}
            return SimpleNamespace(**{**facts, **extra})

        self.assertEqual(booking_summary.balance_of(money(balance_due=Decimal("13000")), "Held"), ("₱13,000.00", "due"))
        self.assertEqual(booking_summary.balance_of(money(), "Held"), ("Paid", "ok"))
        self.assertEqual(booking_summary.balance_of(money(refund_available=Decimal("2000")), "Return due"), ("Paid", "ok"))      # the deposit itself
        self.assertEqual(booking_summary.balance_of(money(cancelled=True, refund_available=Decimal("2000")), "Return due"), ("₱2,000.00 to give back", "give"))
        self.assertEqual(booking_summary.balance_of(money(refund_available=Decimal("500"), rental_to_return=Decimal("500")), "Held"), ("₱500.00 to give back", "give"))
        self.assertEqual(booking_summary.balance_of(money(cancelled=True), "Paid, not refunded"), ("—", ""))
        self.assertEqual(booking_summary.balance_of(money(tracked=False), "Not held"), ("—", ""))
        self.assertEqual(booking_summary.balance_of(money(tracked=False), "Not paid", awaiting_payment=True), ("Not paid yet", "due"))


class LedgerPageTests(ActiveDropdownBase):
    def get(self, name="reservation_records", **query):
        response = self.client.get(reverse(f"arabela_admin:{name}"), query)
        self.assertEqual(response.status_code, 200)
        return response, response.content.decode()

    def record(self, response, reservation):
        return next(r for r in response.context["records"] if r["id"] == reservation.id)

    def test_each_booking_carries_its_state_note_day_count_prices_and_balance(self):
        mixed, _ = self.book("Mixed", "09170000091", [(-9, -4, R, {}), (-9, -4, RET, {"returned_on": self.today - timedelta(days=4)}), (-9, -4, CAN, {})])
        response, _ = self.get()
        record = self.record(response, mixed)
        self.assertEqual(record["state"], "Ongoing")
        self.assertEqual([n["text"] for n in record["notes"]], ["1 of 2 returned", "1 overdue"])
        self.assertEqual(record["gownCount"], 2)                                                  # the cancelled gown is not counted
        self.assertEqual(record["bookedDay"], timezone.localtime(mixed.created_at).date().isoformat())
        self.assertEqual([i["price"] for i in record["items"]], ["₱3,000.00"] * 3)
        self.assertEqual(record["total"], "₱5,000.00")
        from reservations import ledger
        owed = ledger.statement(Reservation.objects.get(pk=mixed.pk), self.today).balance_due        # the same figure Payments shows
        self.assertGreater(owed, 0)
        self.assertEqual((record["balanceWords"], record["balanceTone"]), (f"₱{owed:,.2f}", "due"))
        self.assertTrue(record["inHistory"])

    def test_a_balance_over_the_total_is_explained_by_the_fees_to_pay(self):
        from reservations import ledger
        late, _ = self.book("Late Fees", "09170000098", [(-20, -15, R, {})])
        Reservation.objects.filter(pk=late.pk).update(late_fee_per_day=200)
        money = ledger.statement(Reservation.objects.get(pk=late.pk), self.today)
        response, html = self.get()
        record = self.record(response, late)
        self.assertGreater(money.extra_owed, 0)                                          # 15 days at 200 a gown is more than the deposit
        self.assertEqual(record["extraOwed"], f"₱{money.extra_owed:,.2f}")
        self.assertEqual(record["balanceWords"], f"₱{money.balance_due:,.2f}")
        self.assertIn("<dt>Fees to pay</dt>", html)
        on_time, _ = self.book("On Time", "09170000099", [(3, 6, P, {})])
        self.assertEqual(self.record(self.get()[0], on_time)["extraOwed"], "")

    def test_track_gowns_is_offered_exactly_for_the_bookings_rental_history_lists(self):
        kept, _ = self.book("Kept", "09170000092", [(3, 6, P, {})])
        gone, gone_items = self.book("Gone", "09170000093", [(3, 6, P, {})])
        Reservation.objects.filter(pk=gone.pk).update(status=Reservation.Status.CANCELLED)
        ReservationItem.objects.filter(pk=gone_items[0].pk).update(stage=CAN)
        shelved, shelved_items = self.book("Shelved", "09170000094", [(3, 6, P, {})])
        ReservationItem.objects.filter(pk=shelved_items[0].pk).update(stage=CAN)
        missed, missed_items = self.book("Missed", "09170000095", [(-3, 6, P, {})])
        ReservationItem.objects.filter(pk=missed_items[0].pk).update(stage=CAN, no_show=True)
        response, _ = self.get()
        history, _ = self.get("rental_history")
        listed = {item.reservation_id for item in history.context["rental_items"]}
        for booking in (kept, gone, shelved, missed):
            with self.subTest(booking=booking.customer_name):
                self.assertEqual(self.record(response, booking)["inHistory"], booking.id in listed)
        self.assertEqual({kept.id, missed.id}, listed)
        self.assertEqual(self.record(response, gone)["state"], "Cancelled")

    def test_the_table_has_the_ledger_columns_three_states_and_one_date_bar(self):
        self.book("Table", "09170000096", [(3, 6, P, {})])
        _, html = self.get()
        main = html[html.index("<main>"):html.index("</main>")]
        head = main[main.index('<div class="ar-head rr-grid">'):main.index('<template x-for="r in visibleRecords"')]
        self.assertEqual(re.findall(r"<span[^>]*>([^<]*)</span>", head), ["Date booked", "Customer", "Gowns", "Total", "Balance", "Status", ""])
        self.assertIn("statusOptions: ['Ongoing', 'Returned', 'Not returned', 'Cancelled'],", html)
        self.assertEqual(main.count('class="df-bar"'), 1)
        self.assertEqual(main.count('type="date"'), 2)
        self.assertIn('aria-label="Booked from"', main)
        self.assertIn('aria-label="Booked to"', main)
        for words in ("All Bookings", "Booked This Week", "Booked This Month", "Cancelled", "Balance Due", "Date booked:", "Track gowns", ">Details</button>",
                      ">Receipt</button>"):
            with self.subTest(words=words):
                self.assertIn(words, main)
        for gone in ("Waiting for pick-up", "Out with customer", "Partly returned", "Not picked up", "Returned with repair", "Rental dates", "Any day",
                     "Actually picked up", "stageLabel", "Tomorrow"):
            with self.subTest(gone=gone):
                self.assertNotIn(gone, main)

    def test_the_gown_names_in_an_opened_booking_open_their_pictures_and_show_no_gown_status(self):
        text = (ADMIN / "reservation-records.html").read_text(encoding="utf8")
        opened = text[text.index('<div class="rr-open">'):text.index('<div class="rr-acts">')]
        self.assertIn(':data-gpw-side="item.photoSide" :data-gpw-back="item.photoBack"', opened)
        self.assertIn("item.price", opened)
        self.assertNotIn("stageLabel", opened)
        self.assertEqual(text.count(':data-gpw-name="item.gown"'), 2)                              # the opened line and the Details window

    def test_track_gowns_opens_rental_history_searching_the_booking_number(self):
        reservation, _ = self.book("Track", "09170000097", [(3, 6, P, {})])
        _, html = self.get()
        self.assertIn(f"return '{reverse('arabela_admin:rental_history')}?q=' + encodeURIComponent(r.reference);", html)
        history, page = self.get("rental_history", q=reservation.reference_code)
        view = json.loads(re.search(r'<script id="rh-view-data" type="application/json">(.*?)</script>', page, re.S).group(1))
        self.assertEqual((view["q"], view["period"], view["status"]), (reservation.reference_code, "all", "All"))
        line = next(i for i in history.context["rental_items"] if i.reservation_id == reservation.id)
        self.assertIn(reservation.reference_code.lower(), line.report["search"])

    def test_active_reservations_has_its_one_day_bar_as_before(self):
        _, html = self.get("active_reservations")
        bar = html[html.index('class="df-bar"'):]
        bar = bar[:bar.index("Tomorrow</button>")]
        for kept in ("On this date:", 'aria-label="Pick one exact date"', ">Pick-up</button>", ">Booking</button>", ">Paid</button>", "dateFocus"):
            self.assertIn(kept, bar)
        for other in ("Booked from", "bookedFrom", "Date booked"):
            self.assertNotIn(other, bar)
