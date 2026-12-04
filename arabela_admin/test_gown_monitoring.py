"""Gown Monitoring (Inventory Management): what to prepare for pick-up, what is coming back and what is blocked, on the days chosen; the Ready mark and
the customer's news; releasing and blocking dates and putting a gown back; the old Gown Board address; and the customer's own pages saying "Ready" only
once staff marked it.

The money and booking rules are tested where they live (Active Reservations, the ledger); here: that the page lists the right gowns under the right
status, says why a gown can't be ready, never lets a gown be marked ready wrongly, tells the customer once, and stays safe and quick."""
import json
import re
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core import mail
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import AuditLog, CustomerMessage, UserProfile
from arabela_admin import dashboard_money
from arabela_admin.monitoring import blocked_rows, coming_up_rows, gown_problems, prepare_rows, return_rows, selection_for
from arabela_admin.tests import _make_gown
from gowns.models import Gown, GownUnavailability
from reservations import not_returned, reminders
from reservations.models import Reservation, ReservationItem
from reservations.test_ledger import make_booking

User = get_user_model()
URL = reverse("arabela_admin:gown_monitoring")
S = ReservationItem.Stage
EMAILS_ON = dict(CUSTOMER_EMAILS_ENABLED=True, CUSTOMER_EMAILS_BACKGROUND=False, SITE_BASE_URL="https://arabela.example.org",
                 DEFAULT_FROM_EMAIL="Arabela <shop@gmail.com>")


def long_day(day):
    return f"{day:%A}, {day:%B} {day.day}, {day.year}"


from arabela_admin.morning import in_the_morning

class Base(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = User.objects.create_user("mo_staff", password="x", is_staff=True, first_name="Maria", last_name="Cruz")
        UserProfile.objects.update_or_create(user=cls.staff, defaults={"role": UserProfile.Role.STAFF})
        cls.customer = User.objects.create_user("mo_juan", "mo.juan@gmail.com", "x", first_name="Juan")

    def setUp(self):
        self.today = timezone.localdate()
        self.client.force_login(self.staff)
        self.n = 0

    def day(self, offset):
        return self.today + timedelta(days=offset)

    def gown(self, **kw):
        self.n += 1
        return _make_gown(self.n, **kw)

    def book(self, pickup, ret, stage=S.PICKUP, *, gown=None, name=None, customer=None, **kw):
        """One booking with one gown, dates as day offsets. Returns the gown line."""
        booking = make_booking(pickup=pickup, ret=ret, stage=stage, customer=customer, **kw)
        if name:
            Reservation.objects.filter(pk=booking.pk).update(customer_name=name)
        if gown is not None:
            ReservationItem.objects.filter(reservation=booking).update(gown=gown, gown_name=gown.name)
        return ReservationItem.objects.select_related("reservation").get(reservation=booking)

    def rest_block(self, item, start, end, reason=GownUnavailability.Reason.COOLDOWN, own=True):
        return GownUnavailability.objects.create(gown=item.gown, start_date=self.day(start), end_date=self.day(end), reason=reason,
                                                 auto_for_item=item if own else None)

    def lines(self, tab="prepare", **params):
        selection = selection_for(params, self.today)
        return prepare_rows(selection, self.today, {}) if tab == "prepare" else return_rows(selection, self.today, {})

    def ready(self, item, **kw):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse("arabela_admin:reservation_item_ready", args=[item.pk]), data="{}", content_type="application/json", **kw)

    def unready(self, item):
        return self.client.post(reverse("arabela_admin:reservation_item_unready", args=[item.pk]), data="{}", content_type="application/json")

    def page(self, query=""):
        response = self.client.get(URL + query)
        self.assertEqual(response.status_code, 200)
        return response, response.content.decode()

    def panel(self, html, key):
        """One of the four lists the page holds."""
        start = html.index(f'data-mo-panel="{key}"')
        end = html.find("data-mo-panel=", start + 10)
        return html[start:end if end != -1 else html.index("</main>", start)]

    def row_html(self, html, item):
        start = html.index(f'data-item-id="{item.pk}"')
        end = html.find('<div class="mo-row', start + 10)
        return html[start:end if end != -1 else html.index('</main>', start)]


# ------------------------------------------------------------------------------------------------------------------ the days
class SelectionTests(SimpleTestCase):
    TODAY = date(2026, 11, 26)

    def pick(self, **params):
        s = selection_for(params, self.TODAY)
        return s["mode"], s["start"], s["end"]

    def test_today_tomorrow_and_the_next_three_days(self):
        t = self.TODAY
        self.assertEqual(self.pick(), ("today", t, t))
        self.assertEqual(self.pick(when="tomorrow"), ("tomorrow", t + timedelta(1), t + timedelta(1)))
        self.assertEqual(self.pick(when="next3"), ("next3", t, t + timedelta(2)))

    def test_one_exact_day(self):
        t = self.TODAY
        self.assertEqual(self.pick(date="2026-12-05"), ("date", date(2026, 12, 5), date(2026, 12, 5)))
        self.assertEqual(self.pick(date=t.isoformat()), ("today", t, t))
        self.assertEqual(self.pick(date="2026-11-27"), ("tomorrow", t + timedelta(1), t + timedelta(1)))
        self.assertEqual(self.pick(date="2026-12-05", when="next3")[0], "date")                   # the exact day wins

    def test_a_wrong_past_or_far_away_day_shows_today(self):
        for raw in ("nonsense", "2026-13-40", "11/26/2026", "<script>", "2026-11-25", "2040-01-01", "0002-11-26", "   "):
            with self.subTest(raw=raw):
                self.assertEqual(self.pick(date=raw), ("today", self.TODAY, self.TODAY))
        self.assertEqual(self.pick(when="yesterday"), ("today", self.TODAY, self.TODAY))

    def test_the_words_the_page_says_and_what_the_links_keep(self):
        labels = {k: selection_for(p, self.TODAY) for k, p in
                  (("today", {}), ("tomorrow", {"when": "tomorrow"}), ("next3", {"when": "next3"}), ("date", {"date": "2027-01-02"}))}
        self.assertEqual(labels["today"]["label"], "Today · Thursday, November 26, 2026")
        self.assertEqual(labels["tomorrow"]["label"], "Tomorrow · Friday, November 27, 2026")
        self.assertEqual(labels["next3"]["label"], "Next 3 days · Nov 26 – Nov 28")
        self.assertEqual(labels["date"]["label"], "Saturday, January 2, 2027")
        self.assertEqual([labels[k]["words"] for k in labels], ["today", "tomorrow", "in the next 3 days", "on Jan 2, 2027"])
        self.assertEqual([labels[k]["query"] for k in labels], [{}, {"when": "tomorrow"}, {"when": "next3"}, {"date": "2027-01-02"}])


# ------------------------------------------------------------------------------------------------------------------ to prepare
class ToPrepareTests(Base):
    def test_a_gown_collected_today_is_to_prepare_and_can_be_marked(self):
        item = self.book(0, 3, gown=self.gown(), name="Ana Cruz")
        [row] = self.lines()
        self.assertEqual((row["id"], row["status"], row["status_word"], row["can_ready"], row["date_text"], row["customer"]),
                         (item.pk, "prepare", "To prepare", True, "Today", "Ana Cruz"))

    def test_only_gowns_waiting_on_a_running_booking_are_listed(self):
        self.book(0, 3, S.RESERVED)                                                           # picked up
        self.book(0, 3, S.CANCELLED)
        for status in (Reservation.Status.PENDING, Reservation.Status.REJECTED, Reservation.Status.CANCELLED):
            self.book(0, 3, status=status)
        self.assertEqual(self.lines(), [])

    def test_each_choice_of_days_lists_that_days_pick_ups(self):
        today, tomorrow, third, fourth = (self.book(n, n + 4) for n in (0, 1, 2, 3))
        ids = lambda rows: [r["id"] for r in rows]
        self.assertEqual(ids(self.lines()), [today.pk])
        self.assertEqual(ids(self.lines(when="tomorrow")), [tomorrow.pk])
        self.assertEqual(ids(self.lines(when="next3")), [today.pk, tomorrow.pk, third.pk])
        self.assertEqual(ids(self.lines(date=self.day(3).isoformat())), [fourth.pk])

    def test_a_gown_can_be_marked_from_two_days_before_its_pick_up(self):
        self.book(2, 5)
        far = self.book(3, 6)
        [near_row] = self.lines(date=self.day(2).isoformat())
        [far_row] = self.lines(date=self.day(3).isoformat())
        self.assertTrue(near_row["can_ready"])
        self.assertEqual((far_row["can_ready"], far_row["ready_from"]), (False, f"{self.day(1):%b} {self.day(1).day}" if self.day(1).year == self.today.year else far_row["ready_from"]))
        response, html = self.page(f"?date={self.day(3).isoformat()}")
        self.assertIn(f"Mark ready from {far_row['ready_from']}", self.row_html(html, far))
        self.assertNotIn("data-mo-ready", self.row_html(html, far))

    def test_a_gown_that_needs_repair_or_is_out_of_stock_is_a_problem(self):
        repair = self.book(0, 3, gown=self.gown(condition=Gown.Condition.NEEDS_REPAIR))
        gone = self.book(0, 3, gown=self.gown(status=Gown.Status.OUT_OF_STOCK))
        rows = {r["id"]: r for r in self.lines()}
        self.assertEqual((rows[repair.pk]["status"], rows[repair.pk]["detail"]), ("problem", "Needs repair"))
        self.assertEqual((rows[gone.pk]["status"], rows[gone.pk]["detail"]), ("problem", "Marked Out-of-Stock"))

    def test_a_gown_the_last_customer_has_not_returned_is_a_problem(self):
        gown = self.gown()
        self.book(-9, -2, S.RESERVED, gown=gown, name="Carlo Diaz")                            # was due 2 days ago, still out
        mine = self.book(1, 4, gown=gown)
        [row] = self.lines(when="tomorrow")
        self.assertEqual(row["id"], mine.pk)
        self.assertEqual(row["detail"], f"Not returned: Carlo Diaz was due {self.day(-2):%b} {self.day(-2).day}")

    def test_a_gown_another_customer_has_on_the_pick_up_day_is_a_problem_but_one_due_back_before_it_is_not(self):
        busy_gown, fine_gown = self.gown(), self.gown()
        self.book(-3, 2, S.RESERVED, gown=busy_gown, name="Liza Reyes")                        # still out on day 2
        self.book(-3, 1, S.RESERVED, gown=fine_gown)                                          # back (on time) before day 2
        busy = self.book(2, 5, gown=busy_gown)
        fine = self.book(2, 5, gown=fine_gown)
        rows = {r["id"]: r for r in self.lines(date=self.day(2).isoformat())}
        self.assertEqual(rows[busy.pk]["detail"], f"With Liza Reyes until {self.day(2):%b} {self.day(2).day}")
        self.assertEqual(rows[fine.pk]["status"], "prepare")

    def test_a_block_on_the_pick_up_day_is_a_problem_and_its_own_rest_days_are_not(self):
        cleaning_gown, own_gown, after_gown = self.gown(), self.gown(), self.gown()
        blocked = self.book(1, 4, gown=cleaning_gown)
        GownUnavailability.objects.create(gown=cleaning_gown, start_date=self.day(-1), end_date=self.day(2), reason=GownUnavailability.Reason.CLEANING)
        own = self.book(1, 4, gown=own_gown)
        self.rest_block(own, 0, 2)                                                           # a leftover block of this very booking never blocks it
        later = self.book(1, 4, gown=after_gown)
        GownUnavailability.objects.create(gown=after_gown, start_date=self.day(5), end_date=self.day(6), reason=GownUnavailability.Reason.REPAIR)
        rows = {r["id"]: r for r in self.lines(when="tomorrow")}
        self.assertEqual(rows[blocked.pk]["detail"], f"Being cleaned until {self.day(2):%b} {self.day(2).day}")
        self.assertEqual((rows[own.pk]["status"], rows[later.pk]["status"]), ("prepare", "prepare"))

    def test_a_booking_without_a_catalog_gown_is_simply_to_prepare(self):
        self.book(0, 3)
        self.assertEqual([r["status"] for r in self.lines()], ["prepare"])

    def test_the_earliest_day_first_then_problem_to_prepare_ready(self):
        later = self.book(1, 4, name="Zed")
        ready = self.book(0, 3, name="Bea")
        self.assertEqual(self.ready(ready).status_code, 200)
        waiting = self.book(0, 3, name="Cara")
        problem = self.book(0, 3, gown=self.gown(condition=Gown.Condition.NEEDS_REPAIR), name="Dan")
        self.assertEqual([r["id"] for r in self.lines(when="next3")], [problem.pk, waiting.pk, ready.pk, later.pk])

    def test_a_ready_gown_that_gets_a_problem_shows_the_problem(self):
        gown = self.gown()
        item = self.book(0, 3, gown=gown)
        self.assertEqual(self.ready(item).status_code, 200)
        Gown.objects.filter(pk=gown.pk).update(condition=Gown.Condition.NEEDS_REPAIR)
        [row] = self.lines()
        self.assertEqual((row["status"], row["detail"]), ("problem", "Needs repair (it was marked ready)"))

    def test_a_moved_pick_up_day_makes_it_to_prepare_again(self):
        item = self.book(0, 3, customer=self.customer)
        self.assertEqual(self.ready(item).status_code, 200)
        self.assertEqual(self.lines()[0]["status"], "ready")
        ReservationItem.objects.filter(pk=item.pk).update(rental_date=self.day(1))
        [row] = self.lines(when="tomorrow")
        self.assertEqual(row["status"], "prepare")
        self.assertFalse(ReservationItem.objects.get(pk=item.pk).is_ready_for_pickup)


# ------------------------------------------------------------------------------------------------------------------ for return
class ForReturnTests(Base):
    def test_a_late_gown_is_listed_on_every_day_with_its_days_late(self):
        item = self.book(-9, -3, S.RESERVED)
        for params in ({}, {"when": "tomorrow"}, {"date": self.day(20).isoformat()}):
            with self.subTest(params=params):
                [row] = self.lines("return", **params)
                self.assertEqual((row["id"], row["status"], row["date_note"], row["date_label"]), (item.pk, "late", "3 days overdue", "Was due"))

    def test_days_overdue_count_from_the_return_day_agreed_now(self):
        item = self.book(-9, -1, S.RESERVED, original_return=-4)                            # moved 3 days later, still not back
        self.assertEqual(self.lines("return")[0]["date_note"], "1 day overdue")
        self.assertEqual(self.lines("return")[0]["id"], item.pk)

    def test_due_back_on_the_chosen_days_only(self):
        today = self.book(-3, 0, S.RESERVED)
        tomorrow = self.book(-3, 1, S.RETURN)
        self.book(0, 1)                                                                      # not picked up yet: nothing to come back
        ids = lambda params: [(r["id"], r["status"]) for r in self.lines("return", **params)]
        self.assertEqual(ids({}), [(today.pk, "due")])
        self.assertEqual(ids({"when": "tomorrow"}), [(tomorrow.pk, "due")])
        self.assertEqual(ids({"when": "next3"}), [(today.pk, "due"), (tomorrow.pk, "due")])

    def test_gowns_that_are_back_are_not_listed_here(self):
        resting = self.book(-4, 0, S.RETURNED, gown=self.gown(), returned_on=0, name="Rest")
        self.rest_block(resting, 1, 5)
        gown = self.gown(condition=Gown.Condition.NEEDS_REPAIR, status=Gown.Status.OUT_OF_STOCK)
        broken = self.book(-5, -1, S.RETURNED, gown=gown, returned_on=-1, name="Broke")
        ReservationItem.objects.filter(pk=broken.pk).update(return_condition=ReservationItem.ReturnCondition.NEEDS_REPAIR)
        due = self.book(-3, 0, S.RESERVED, name="Due")
        late = self.book(-9, -2, S.RESERVED, name="Late")
        later = self.book(-12, -6, S.RESERVED, name="Later")
        self.assertEqual([r["id"] for r in self.lines("return")], [later.pk, late.pk, due.pk])
        self.assertEqual({r["booking_url"] for r in self.lines("return")},
                         {f'{reverse("arabela_admin:active_reservations")}?search={i.reservation.reference_code}' for i in (due, late, later)})


class BlockedBase(Base):
    def blocked(self, **params):
        return blocked_rows(selection_for(params, self.today), self.today, {})

    def coming(self, **params):
        return coming_up_rows(selection_for(params, self.today), self.today, {})

    def manual(self, gown, start, end, reason=GownUnavailability.Reason.CLEANING, note=""):
        return GownUnavailability.objects.create(gown=gown, start_date=self.day(start), end_date=self.day(end), reason=reason, note=note)

    def short(self, offset):
        day = self.day(offset)
        return f"{day:%b} {day.day}" + ("" if day.year == self.today.year else f", {day.year}")

    def damaged(self, *, status=Gown.Status.OUT_OF_STOCK, back=-1, name="Dina Broke"):
        """A gown that came back damaged: (gown, booking line)."""
        gown = self.gown(condition=Gown.Condition.NEEDS_REPAIR, status=status, last_returned_at=self.day(back))
        item = self.book(back - 4, back, S.RETURNED, gown=gown, returned_on=back, name=name)
        ReservationItem.objects.filter(pk=item.pk).update(return_condition=ReservationItem.ReturnCondition.NEEDS_REPAIR)
        return gown, item

    def lost(self):
        """A gown reported as not returned: (gown, booking line)."""
        gown = self.gown(status=Gown.Status.RESERVED)
        item = self.book(-14, -10, S.RESERVED, gown=gown, name="Lora Gone")
        not_returned.report(item.pk, Decimal("5000"), block=False, note="", user=self.staff)
        gown.refresh_from_db()
        return gown, item


class BlockedListTests(BlockedBase):
    def test_the_rest_days_of_a_gown_just_returned_are_listed_from_the_day_it_is_back(self):
        item = self.book(-4, 0, S.RETURNED, gown=self.gown(), returned_on=0, name="Rest Rita")
        block = self.rest_block(item, 1, 5)
        for params in ({}, {"when": "tomorrow"}, {"date": self.day(5).isoformat()}):
            with self.subTest(params=params):
                [row] = self.blocked(**params)
                self.assertEqual((row["key"], row["kind"], row["status_word"], row["date_text"], row["detail"]),
                                 (f"block-{block.pk}", "rest", "Resting", f"{self.short(1)} – {self.short(5)}", ""))      # "Returned ..." says it
                self.assertEqual((row["customer"], row["booking"], row["from_sub"]),
                                 ("Rest Rita", item.reservation.reference_code, f"Returned {self.short(0)}"))
                self.assertEqual(self.coming(**params), [])                                              # one line, never two
        self.assertEqual((self.blocked()[0]["date_sub"], self.blocked()[0]["date_when"]), ("5 days", "Starts tomorrow"))
        self.assertEqual(self.blocked()[0]["booking_url"], f'{reverse("arabela_admin:reservation_records")}?search={item.reservation.reference_code}')
        self.assertEqual(self.blocked(date=self.day(6).isoformat()), [])

    def test_the_rest_days_of_a_gown_still_booked_are_coming_up_until_their_day(self):
        item = self.book(3, 6, gown=self.gown(), name="Bea Booked")
        self.rest_block(item, 7, 11)
        self.assertEqual(self.blocked(), [])
        [row] = self.coming()
        self.assertEqual((row["kind"], row["date_text"], row["date_sub"], row["date_when"]),
                         ("rest", f"{self.short(7)} – {self.short(11)}", "5 days", "Starts in 7 days"))
        self.assertEqual(row["from_sub"], f"Pick-up {self.short(3)}, back {self.short(6)}")
        self.assertEqual(row["booking_url"], f'{reverse("arabela_admin:active_reservations")}?search={item.reservation.reference_code}')
        self.assertEqual([r["kind"] for r in self.blocked(date=self.day(8).isoformat())], ["rest"])
        self.assertEqual(self.coming(date=self.day(8).isoformat()), [])

    def test_a_waiting_booking_and_a_gown_still_out_say_so(self):
        waiting = self.book(2, 4, gown=self.gown(), name="Wanda Waiting")
        Reservation.objects.filter(pk=waiting.reservation_id).update(status=Reservation.Status.PENDING)
        self.rest_block(waiting, 5, 9)
        out = self.book(-3, 1, S.RESERVED, gown=self.gown(), name="Oto Out")
        self.rest_block(out, 2, 6)
        rows = {r["customer"]: r for r in self.coming()}
        self.assertTrue(rows["Wanda Waiting"]["from_sub"].endswith("(waiting for approval)"))
        self.assertIn(reverse("arabela_admin:pending_approval"), rows["Wanda Waiting"]["booking_url"])
        self.assertEqual(rows["Oto Out"]["from_sub"], f"Due back {self.short(1)}")
        self.assertEqual({r["reason"] for r in rows.values()}, {"Rest days"})                           # what the Release question calls them
        missed = self.book(-2, 1, gown=self.gown(), name="Mimi Missed")
        self.rest_block(missed, 2, 6)
        self.assertEqual(next(r for r in self.coming() if r["customer"] == "Mimi Missed")["from_sub"], f"Not picked up: pick-up was {self.short(-2)}")

    def test_staff_blocks_are_listed_with_their_reason_and_note(self):
        gown, other = self.gown(), self.gown()
        block = self.manual(gown, -1, 2, GownUnavailability.Reason.REPAIR, "Zip is broken")
        self.manual(other, 5, 6, GownUnavailability.Reason.ALTERATION)
        self.manual(self.gown(), -9, -2)                                                            # over: history
        [row] = self.blocked()
        self.assertEqual((row["key"], row["kind"], row["status_word"], row["from_title"], row["detail"], row["date_sub"], row["date_when"]),
                         (f"block-{block.pk}", "repair", "Repair", "Added by staff", "Zip is broken", "4 days", "Ends in 2 days"))
        self.assertEqual((row["release_url"], row["preview_url"]),
                         (reverse("arabela_admin:gown_block_delete", args=[block.pk]), reverse("arabela_admin:gown_block_release_preview", args=[block.pk])))
        self.assertEqual([(r["kind"], r["status_word"]) for r in self.coming()], [("alteration", "Alteration")])

    def test_a_gown_that_came_back_damaged_is_listed_once_until_it_is_repaired(self):
        gown, item = self.damaged()
        self.rest_block(item, 0, 4)                                                                 # its rest days change nothing while it is off
        for params in ({}, {"date": self.day(30).isoformat()}):
            [row] = self.blocked(**params)
            self.assertEqual((row["key"], row["kind"], row["status_word"], row["date_text"], row["date_when"], row["customer"], row["detail"]),
                             (f"gown-{gown.pk}", "needsrepair", "Needs repair", "No end date", "Until repaired", "Dina Broke", "Customers can’t book it"))
        self.assertEqual((row["from_sub"], row["back_action"], row["back_url"], row["release_url"]),
                         (f"Came back damaged {self.short(-1)}", "repaired", reverse("arabela_admin:gown_put_back", args=[gown.pk]), ""))
        self.assertEqual(self.coming(), [])

    def test_needs_repair_set_by_hand_and_out_of_stock_say_where_they_come_from(self):
        shown = self.gown(condition=Gown.Condition.NEEDS_REPAIR)                                    # still Available: the website still offers it
        out = self.gown(status=Gown.Status.OUT_OF_STOCK)
        rows = {r["gown_id"]: r for r in self.blocked()}
        self.assertEqual((rows[shown.pk]["from_title"], rows[shown.pk]["detail"], rows[shown.pk]["date_text"]),
                         ("Marked by staff", "Customers can still book it", "Not blocked"))
        self.assertEqual((rows[out.pk]["kind"], rows[out.pk]["from_title"], rows[out.pk]["back_action"], rows[out.pk]["detail"]),
                         ("out", "Marked Out-of-Stock", "available", "Customers can’t book it"))

    def test_a_gown_needing_repair_that_can_still_be_booked_keeps_showing_its_rest_days(self):
        gown, item = self.damaged(status=Gown.Status.AVAILABLE, back=0)
        self.rest_block(item, 1, 5)
        self.assertEqual([(r["kind"], r["detail"]) for r in self.blocked()],
                         [("needsrepair", "Customers can still book it"), ("rest", "")])

    def test_an_old_damaged_return_is_not_blamed_after_a_later_return(self):
        gown, _ = self.damaged(back=-30)
        Gown.objects.filter(pk=gown.pk).update(last_returned_at=self.day(-3))
        [row] = self.blocked()
        self.assertEqual((row["customer"], row["from_title"]), ("", "Marked by staff"))

    def test_a_gown_reported_not_returned_has_no_button_and_opens_rental_history(self):
        gown, item = self.lost()
        [row] = self.blocked()
        self.assertEqual((row["kind"], row["status_word"], row["customer"], row["back_url"], row["release_url"]),
                         ("lost", "Not returned", "Lora Gone", "", ""))
        self.assertEqual(row["booking_url"], f'{reverse("arabela_admin:rental_history")}?q={item.reservation.reference_code}')

    def test_the_order_is_repairs_then_staff_blocks_then_rest_days_then_off_the_website(self):
        resting = self.book(-4, 0, S.RETURNED, gown=self.gown(), returned_on=0)
        self.rest_block(resting, 1, 5)
        self.gown(status=Gown.Status.OUT_OF_STOCK)
        self.lost()
        self.manual(self.gown(), 0, 3, GownUnavailability.Reason.OTHER)
        self.manual(self.gown(), 0, 1, GownUnavailability.Reason.REPAIR)
        self.damaged()
        self.assertEqual([r["kind"] for r in self.blocked()], ["needsrepair", "repair", "other", "rest", "lost", "out"])

    def test_released_rest_days_leave_the_list(self):
        item = self.book(-4, 0, S.RETURNED, gown=self.gown(), returned_on=0)
        block = self.rest_block(item, 1, 5)
        self.assertEqual(self.client.post(reverse("arabela_admin:gown_block_delete", args=[block.pk])).status_code, 200)
        self.assertEqual((self.blocked(), self.coming()), ([], []))


class PutBackTests(BlockedBase):
    def press(self, gown, action, **kw):
        return self.client.post(reverse("arabela_admin:gown_put_back", args=[gown.pk]), data=json.dumps({"action": action}),
                                content_type="application/json", **kw)

    def state(self, gown):
        gown.refresh_from_db()
        return gown.status, gown.condition

    def test_marking_repaired_makes_it_good_and_puts_it_back_with_one_press(self):
        gown, _ = self.damaged()
        response = self.press(gown, "repaired")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.state(gown), (Gown.Status.AVAILABLE, Gown.Condition.GOOD))
        self.assertEqual(response.json()["message"], f"{gown.name} ({gown.gown_id}) is marked repaired.")
        self.assertEqual(self.blocked(), [])
        line = AuditLog.objects.get(action="gown.put_back")
        self.assertIn(f"marked as repaired gown {gown.gown_id} ({gown.name})", line.summary)
        self.assertEqual(self.press(gown, "repaired").status_code, 409)                            # a second press, or a second person
        self.assertEqual(AuditLog.objects.filter(action="gown.put_back").count(), 1)

    def test_a_booked_gown_goes_back_as_reserved_a_waiting_one_as_available(self):
        for status, expected in ((Reservation.Status.CONFIRMED, Gown.Status.RESERVED), (Reservation.Status.PENDING, Gown.Status.AVAILABLE),
                                 (Reservation.Status.CANCELLED, Gown.Status.AVAILABLE)):
            with self.subTest(booking=status):
                gown = self.gown(status=Gown.Status.OUT_OF_STOCK)
                item = self.book(5, 8, gown=gown)
                Reservation.objects.filter(pk=item.reservation_id).update(status=status)
                response = self.press(gown, "available")
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(self.state(gown)[0], expected)
                self.assertEqual("shows as Reserved" in response.json()["message"], expected == Gown.Status.RESERVED)

    def test_repairing_a_gown_that_stayed_on_the_website_changes_only_its_condition(self):
        gown = self.gown(condition=Gown.Condition.NEEDS_REPAIR)
        self.assertEqual(self.press(gown, "repaired").status_code, 200)
        self.assertEqual(self.state(gown), (Gown.Status.AVAILABLE, Gown.Condition.GOOD))

    def test_days_still_blocked_are_said_and_left_as_they_are(self):
        gown, item = self.damaged()
        block = self.rest_block(item, -1, 3)
        message = self.press(gown, "repaired").json()["message"]
        self.assertIn(f"It is still blocked until {self.short(3)} (rest days). Release those days if it is ready.", message)
        self.assertTrue(GownUnavailability.objects.filter(pk=block.pk).exists())

    def test_what_is_refused(self):
        broken, _ = self.damaged()
        lost, _ = self.lost()
        good = self.gown()
        for gown, action, code, words in ((broken, "available", 409, "needs repair"), (good, "available", 409, "no longer Out-of-Stock"),
                                          (good, "repaired", 409, "no longer marked"), (lost, "available", 409, "Gown came back"),
                                          (lost, "repaired", 409, "Gown came back"), (broken, "sell", 400, "Choose")):
            with self.subTest(gown=gown.gown_id, action=action):
                before = self.state(gown)
                response = self.press(gown, action)
                self.assertEqual(response.status_code, code, response.content)
                self.assertIn(words, response.json()["error"])
                self.assertEqual(self.state(gown), before)
        url = reverse("arabela_admin:gown_put_back", args=[broken.pk])
        for body in (b"", b"nonsense", b"[1]"):
            self.assertEqual(self.client.post(url, data=body, content_type="application/json").status_code, 400)
        self.assertEqual(self.client.post(reverse("arabela_admin:gown_put_back", args=[999999]), data='{"action": "available"}',
                                          content_type="application/json").status_code, 404)

    def test_only_staff_by_post_with_the_page_token(self):
        gown, _ = self.damaged()
        url = reverse("arabela_admin:gown_put_back", args=[gown.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        for who in (None, self.customer):
            self.client.logout()
            if who:
                self.client.force_login(who)
            self.assertEqual(self.press(gown, "repaired").status_code, 401)
        strict = self.client_class(enforce_csrf_checks=True)
        strict.force_login(self.staff)
        self.assertEqual(strict.post(url, data='{"action": "repaired"}', content_type="application/json").status_code, 403)
        self.assertEqual(self.state(gown), (Gown.Status.OUT_OF_STOCK, Gown.Condition.NEEDS_REPAIR))


class BlockOverBookingTests(BlockedBase):
    def block(self, gown, start, end, **extra):
        body = {"start_date": self.day(start).isoformat(), "end_date": self.day(end).isoformat(), "reason": "Repair", "note": "", **extra}
        return self.client.post(reverse("arabela_admin:gown_block_create", args=[gown.pk]), data=json.dumps(body), content_type="application/json")

    def test_days_a_customer_booked_are_blocked_only_after_staff_say_so(self):
        gown = self.gown(status=Gown.Status.RESERVED)
        item = self.book(3, 6, gown=gown, name="Bea Booked")
        response = self.block(gown, 5, 9)
        self.assertEqual(response.status_code, 409, response.content)
        data = response.json()
        self.assertTrue(data["needs_confirm"])
        self.assertIn(f"Bea Booked ({item.reservation.reference_code}), {self.short(3)} – {self.short(6)}", data["error"])
        self.assertIn("does not move or cancel the booking", data["error"])
        self.assertEqual((GownUnavailability.objects.count(), AuditLog.objects.filter(action="gown.block").count()), (0, 0))
        for not_yes in ("yes", 1, "true", None, False):
            self.assertEqual(self.block(gown, 5, 9, confirm_booked=not_yes).status_code, 409, not_yes)
        self.assertEqual(self.block(gown, 5, 9, confirm_booked=True).status_code, 200)
        self.assertEqual((GownUnavailability.objects.count(), AuditLog.objects.filter(action="gown.block").count()), (1, 1))
        item.refresh_from_db()
        self.assertEqual((item.rental_date, item.return_date, item.stage), (self.day(3), self.day(6), S.PICKUP))      # the booking is untouched

    def test_free_days_are_blocked_without_a_question(self):
        gown = self.gown()
        self.book(3, 6, gown=gown)
        for start, end in ((0, 2), (7, 9)):
            self.assertEqual(self.block(gown, start, end).status_code, 200)

    def test_a_gown_still_out_past_its_return_day_asks_for_days_from_today(self):
        gown = self.gown()
        self.book(-9, -2, S.RESERVED, gown=gown, name="Lia Late")
        response = self.block(gown, 0, 2)
        self.assertEqual(response.status_code, 409)
        self.assertIn("Lia Late", response.json()["error"])
        self.assertIn("not returned yet", response.json()["error"])
        self.assertEqual(self.block(gown, 10, 12).status_code, 200)                                # much later days: nothing in the way

    def test_finished_and_cancelled_bookings_are_not_asked_about(self):
        gown = self.gown()
        done = self.book(0, 3, S.RETURNED, gown=gown, returned_on=0)
        cancelled = self.book(0, 3, gown=gown)
        Reservation.objects.filter(pk=cancelled.reservation_id).update(status=Reservation.Status.CANCELLED)
        self.assertEqual(self.block(gown, 0, 3).status_code, 200, done)

    def test_many_bookings_are_summed_up_and_an_overlapping_block_still_comes_first(self):
        gown = self.gown()
        for n in range(5):
            self.book(1 + n * 3, 2 + n * 3, gown=gown, name=f"Guest {n}")
        error = self.block(gown, 0, 20).json()["error"]
        self.assertIn("Guest 2", error)
        self.assertIn("and 2 more", error)
        self.assertNotIn("Guest 3", error)
        self.manual(gown, 30, 32)
        response = self.block(gown, 0, 31)
        self.assertEqual(response.status_code, 400)
        self.assertIn("overlaps an existing block", response.json()["error"])


class ReleaseTests(BlockedBase):
    def preview(self, block):
        response = self.client.get(reverse("arabela_admin:gown_block_release_preview", args=[block.pk]))
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_releasing_rest_days_of_a_rental_not_finished_warns_first(self):
        item = self.book(-3, 1, S.RESERVED, gown=self.gown(), name="Oto Out")
        data = self.preview(self.rest_block(item, 2, 6))
        self.assertIn("Warning: this rental is not finished.", data["warning"])
        self.assertIn(f"Oto Out ({item.reservation.reference_code}) is due back on", data["warning"])
        self.assertTrue(data["message"].startswith(data["warning"] + "\n\n"))
        self.assertGreater(len(data["message"]), len(data["warning"]) + 2)                          # the usual words still follow

    def test_it_says_a_late_gown_is_not_back_and_warns_for_an_out_of_stock_gown_too(self):
        item = self.book(-9, -2, S.RESERVED, gown=self.gown(status=Gown.Status.OUT_OF_STOCK))
        data = self.preview(self.rest_block(item, -1, 3))
        self.assertIn("was due back on", data["warning"])
        self.assertIn("is not back yet", data["warning"])
        self.assertIn("Out of Stock", data["message"])

    def test_no_warning_once_the_gown_is_back_or_for_a_block_staff_added(self):
        done = self.book(-4, 0, S.RETURNED, gown=self.gown(), returned_on=0)
        for block in (self.rest_block(done, 1, 5), self.manual(self.gown(), 0, 2)):
            data = self.preview(block)
            self.assertEqual(data["warning"], "")
            self.assertNotIn("Warning:", data["message"])

    def test_the_audit_log_says_which_gown_and_days_were_released(self):
        gown = self.gown()
        block = self.manual(gown, 0, 3, GownUnavailability.Reason.REPAIR, "Hem")
        self.assertEqual(self.client.post(reverse("arabela_admin:gown_block_delete", args=[block.pk])).status_code, 200)
        line = AuditLog.objects.get(action="gown.unblock")
        first, last = self.day(0), self.day(3)
        self.assertIn(f"released the blocked dates {first:%b} {first.day}, {first.year} to {last:%b} {last.day}, {last.year} (Repair) "
                      f"on gown {gown.gown_id} ({gown.name})", line.summary)
        self.assertEqual(self.client.post(reverse("arabela_admin:gown_block_delete", args=[block.pk])).status_code, 404)
        self.assertEqual(AuditLog.objects.filter(action="gown.unblock").count(), 1)


# ------------------------------------------------------------------------------------------------------------------ the ready mark
class ReadyMarkTests(Base):
    def test_marking_ready_saves_who_and_when_and_tells_the_customer_once(self):
        item = self.book(1, 4, gown=self.gown(), customer=self.customer, name="Juan Tolentino")
        response = self.ready(item)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"success": True, "told": True, "message": f"{item.gown.name} is ready. Juan Tolentino was told."})
        item.refresh_from_db()
        self.assertEqual((item.ready_by, item.ready_for, item.ready_told_for), (self.staff, item.rental_date, item.rental_date))
        self.assertIsNotNone(item.ready_at)
        self.assertTrue(item.is_ready_for_pickup)
        [message] = CustomerMessage.objects.filter(recipient=self.customer)
        self.assertEqual(message.body, f"Good news! {item.gown.name} is ready for pick-up at Arabela on {long_day(self.day(1))} (1:00 PM to 7:00 PM only). "
                                       f"Reference: {item.reservation.reference_code}.")
        self.assertEqual((message.category, message.is_read), (CustomerMessage.Category.GENERAL, False))
        again = self.ready(item)
        self.assertEqual(again.status_code, 409)
        self.assertIn("already marked ready by Maria Cruz", again.json()["error"])
        self.assertEqual(CustomerMessage.objects.filter(recipient=self.customer).count(), 1)
        [row] = self.lines(when="tomorrow")
        self.assertEqual(row["status"], "ready")
        self.assertRegex(row["detail"], r"^by Maria Cruz, \d{1,2}:\d{2} [AP]M$")

    def test_the_gowns_of_one_booking_share_one_message_that_comes_back_unread(self):
        booking = make_booking(pickup=0, ret=3, gowns=2, customer=self.customer)
        first, second = booking.items.order_by("id")
        self.assertEqual(self.ready(first).status_code, 200)
        CustomerMessage.objects.update(is_read=True)
        self.assertEqual(self.ready(second).status_code, 200)
        [message] = CustomerMessage.objects.filter(recipient=self.customer)
        self.assertIn(f"{first.gown_name} and {second.gown_name} are ready for pick-up", message.body)
        self.assertFalse(message.is_read)

    def test_a_walk_in_without_a_website_account_is_not_messaged_and_staff_are_told_to_tell_them(self):
        item = self.book(0, 3)
        response = self.ready(item)
        self.assertEqual((response.status_code, response.json()["told"]), (200, False))
        self.assertIn("no website account, so let them know yourself", response.json()["message"])
        self.assertEqual(CustomerMessage.objects.count(), 0)
        self.assertIsNone(ReservationItem.objects.get(pk=item.pk).ready_told_for)

    def test_taking_it_back_and_marking_again_never_sends_the_news_twice(self):
        item = self.book(0, 3, customer=self.customer)
        self.ready(item)
        response = self.unready(item)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["told"])
        self.assertIn("already told it was ready, so let them know", response.json()["message"])
        item.refresh_from_db()
        self.assertEqual((item.ready_at, item.ready_by, item.ready_for, item.ready_told_for), (None, None, None, item.rental_date))
        self.assertEqual(CustomerMessage.objects.count(), 1)                                   # nothing is sent on taking it back
        again = self.ready(item)
        self.assertEqual((again.status_code, again.json()["told"]), (200, False))
        self.assertIn("already told about this pick-up", again.json()["message"])
        self.assertEqual(CustomerMessage.objects.count(), 1)

    def test_a_new_pick_up_day_sends_new_news(self):
        item = self.book(0, 3, customer=self.customer)
        self.ready(item)
        ReservationItem.objects.filter(pk=item.pk).update(rental_date=self.day(1))
        response = self.ready(item)
        self.assertEqual((response.status_code, response.json()["told"]), (200, True))
        self.assertEqual(CustomerMessage.objects.count(), 2)
        self.assertIn(long_day(self.day(1)), CustomerMessage.objects.latest("id").body)

    def test_the_marks_that_are_refused(self):
        problem = self.book(0, 3, gown=self.gown(condition=Gown.Condition.NEEDS_REPAIR))
        far = self.book(3, 6)
        past = self.book(-5, -1)                                     # its return date passed (a gown only late for pick-up can still be marked)
        out = self.book(0, 3, S.RESERVED)
        pending = self.book(0, 3, status=Reservation.Status.PENDING)
        cases = (
            (problem, 409, "It can't be marked ready yet: Needs repair."),
            (far, 400, "It can be marked ready from"),
            (past, 409, "return date has passed"),
            (out, 409, "no longer waiting for pick-up"),
            (pending, 409, "no longer waiting for pick-up"),
        )
        for item, status, words in cases:
            with self.subTest(words=words):
                response = self.ready(item)
                self.assertEqual(response.status_code, status, response.content)
                self.assertIn(words, response.json()["error"])
                self.assertIsNone(ReservationItem.objects.get(pk=item.pk).ready_at)
        missing = self.client.post(reverse("arabela_admin:reservation_item_ready", args=[999999]), data="{}", content_type="application/json")
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(self.unready(far).status_code, 409)
        self.assertFalse(AuditLog.objects.filter(action__in=("item.ready", "item.unready")).exists())      # a refused press is not an action

    def test_only_staff_may_press_the_buttons_and_only_by_post(self):
        item = self.book(0, 3, customer=self.customer)
        url = reverse("arabela_admin:reservation_item_ready", args=[item.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        for user in (None, self.customer):
            self.client.logout()
            if user:
                self.client.force_login(user)
            for name in ("reservation_item_ready", "reservation_item_unready"):
                response = self.client.post(reverse(f"arabela_admin:{name}", args=[item.pk]), data="{}", content_type="application/json")
                self.assertEqual(response.status_code, 401)
        self.assertIsNone(ReservationItem.objects.get(pk=item.pk).ready_at)

    def test_every_press_is_in_the_audit_log(self):
        item = self.book(0, 3, customer=self.customer)
        self.ready(item)
        self.unready(item)
        code = item.reservation.reference_code
        ready, unready = AuditLog.objects.filter(action__in=("item.ready", "item.unready")).order_by("id")
        self.assertEqual(ready.summary, f"Maria Cruz marked {item.gown_name} on booking {code} ready for pick-up")
        self.assertEqual(unready.summary, f"Maria Cruz took back the ready mark on {item.gown_name} on booking {code}")
        self.assertEqual(ready.category, "Bookings")

    def test_marking_ready_tells_the_customers_pages_there_is_news(self):
        item = self.book(0, 3, customer=self.customer)
        before = ReservationItem.objects.get(pk=item.pk).updated_at
        self.ready(item)
        self.assertGreater(ReservationItem.objects.get(pk=item.pk).updated_at, before)


@override_settings(**EMAILS_ON)
class ReadyEmailTests(Base):
    def test_the_customer_gets_an_email_that_says_which_gown_and_when(self):
        item = self.book(1, 4, gown=self.gown(), customer=self.customer)
        mail.outbox.clear()
        self.assertEqual(self.ready(item).status_code, 200)
        [email] = mail.outbox
        self.assertEqual(email.to, ["mo.juan@gmail.com"])
        self.assertEqual(email.subject, f"Your gown is ready for pick-up - {item.reservation.reference_code}")
        self.assertIn(f"{item.gown.name} is ready for pick-up at Arabela on {long_day(self.day(1))}", email.body)
        mail.outbox.clear()
        self.unready(item)
        self.ready(item)
        self.assertEqual(mail.outbox, [])


# ------------------------------------------------------------------------------------------------------------------ the page
class PageTests(Base):
    def test_it_opens_on_today_with_the_two_tiles_the_days_and_the_table(self):
        item = self.book(0, 3, gown=self.gown(), name="Ana Cruz", customer=self.customer)
        response, html = self.page()
        self.assertEqual((response.context["tab"], response.context["selection"]["mode"]), ("prepare", "today"))
        for piece in ("Gown Monitoring | Arabela System Admin Panel", "pageName: `Gown Monitoring`", "To prepare", "For return", "Date:", ">Today</a>", ">Tomorrow</a>",
                      ">Next 3 days</a>", f'min="{self.today.isoformat()}"', "Ana Cruz", "Mark ready", f'tel:{item.reservation.phone}', item.gown.gown_id):
            with self.subTest(piece=piece):
                self.assertIn(piece, html)
        row = self.row_html(html, item)
        self.assertIn('<span class="mo-chip mo-chip--prepare">To prepare</span>', row)
        self.assertIn(f'data-mo-ready="{reverse("arabela_admin:reservation_item_ready", args=[item.pk])}"', row)
        self.assertIn(f'data-gpw-name="{item.gown.name}"', row)
        self.assertIn('id="gpw"', html)                                                      # the photo window is on the page

    def headings(self, html, key):
        return re.findall(r"<span>([^<]*)</span>", re.search(r'<div class="mo-head" aria-hidden="true">(.*?)</div>', self.panel(html, key)).group(1))

    def cells(self, html, item):
        return re.findall(r'<div class="(mo-(?:gown|tag|cust|when|event|state|act))"', self.row_html(html, item))

    def test_each_thing_has_its_own_column_under_its_own_heading(self):
        waiting = self.book(0, 3, gown=self.gown(), name="Ana Cruz")
        out = self.book(-3, 0, S.RESERVED, gown=self.gown(), name="Ben Back")
        self.rest_block(self.book(4, 6, gown=self.gown(), name="Bea Booked"), 7, 11)
        self.rest_block(self.book(-4, 0, S.RETURNED, gown=self.gown(), returned_on=0, name="Rest Rita"), 1, 5)
        _, html = self.page()
        first = ["Gown", "Tag &amp; Size", "Customer"]
        self.assertEqual(self.headings(html, "prepare"), first + ["Pick-up", "Event", "Status", "Action"])
        self.assertEqual(self.headings(html, "return"), first + ["Return", "Event", "Status", "Action"])
        self.assertEqual(self.headings(html, "blocked"), first + ["Blocked dates", "Starts / Ends", "Status", "Action"])
        self.assertEqual(self.headings(html, "soon"), first + ["Blocked dates", "Starts", "Status", "Action"])
        order = ["mo-gown", "mo-tag", "mo-cust", "mo-when", "mo-event", "mo-state", "mo-act"]
        self.assertEqual(self.cells(html, waiting), order)
        self.assertEqual(self.cells(html, out), order)
        for key in ("blocked", "soon"):
            listed = self.panel(html, key)
            self.assertEqual(re.findall(r'<div class="(mo-(?:gown|tag|cust|when|event|state|act))"', listed)[:7], order)
        row = self.row_html(html, waiting)
        self.assertRegex(row, r'<div class="mo-tag">\s*<span class="mo-lab">Tag &amp; Size</span>\s*<span class="mo-codeid">')
        self.assertRegex(row, r'<div class="mo-cust"><span class="mo-lab">Customer</span><b>Ana Cruz</b><span class="mo-ids">')
        self.assertIn(f'{waiting.reservation.reference_code}</a> &middot;', row)
        self.assertRegex(row, r'<div class="mo-event"><span class="mo-lab">Event</span><b>[A-Z][a-z]{2} \d+')
        self.assertNotIn("Rest days:", self.panel(html, "prepare"))                    # the rest days live on the Blocked list only
        resting = self.panel(html, "blocked")
        self.assertIn("<b>Starts tomorrow</b>", resting)                              # back today: its rest days begin tomorrow
        self.assertIn(f'<span class="mo-detail">Returned {self.today:%b} {self.today.day}</span>', resting)
        self.assertIn("<b>Starts in 7 days</b>", self.panel(html, "soon"))
        self.assertEqual(html.count("Once a returned gown is checked and clean, press Release."), 1)      # said once, not on every line
        name = lambda n: f"{self.day(n):%b}\u00a0{self.day(n).day}" + ("" if self.day(n).year == self.today.year else f", {self.day(n).year}")
        self.assertIn(f"<b>{name(1)}\u00a0– {name(5)}</b>", resting)                  # a range breaks between its two dates only

    def test_late_days_sit_under_the_date_not_in_the_status(self):
        late = self.book(-2, 3, gown=self.gown())
        overdue = self.book(-9, -2, S.RESERVED, gown=self.gown())
        _, html = self.page()
        row = self.row_html(html, late)
        self.assertRegex(row, r'<span class="mo-lab">Pick-up was</span><b>[^<]+</b><span class="mo-sub mo-bad">[23] days late</span>')
        self.assertIn('<span class="mo-chip mo-chip--prepare">To prepare</span></div>', row)
        row = self.row_html(html, overdue)
        self.assertRegex(row, r'<span class="mo-lab">Was due</span><b>[^<]+</b><span class="mo-sub mo-bad">2 days overdue</span>')
        self.assertIn('<span class="mo-chip mo-chip--late">Overdue</span></div>', row)

    def test_the_tiles_count_their_lines_and_keep_the_days_in_their_links(self):
        self.book(1, 4, name="Ana")
        self.book(-3, 1, S.RESERVED, name="Ben")
        response, html = self.page("?when=tomorrow")
        self.assertEqual((response.context["prepare_count"], response.context["return_count"]), (1, 1))
        self.assertIn(f'href="{URL}?tab=return&amp;when=tomorrow"', html)
        self.assertIn(f'href="{URL}?when=tomorrow"', html)
        self.assertIn("Ana", html)
        self.assertNotIn("Ben", self.panel(html, "prepare"))                                   # the other list is not mixed in
        self.assertIn("Ben", self.panel(html, "return"))                                       # it is on the page already, one press away
        _, returns = self.page("?tab=return&when=tomorrow")
        self.assertIn('<input type="hidden" name="tab" value="return">', returns)
        self.assertIn("Ben", returns)
        self.assertIn(f'href="{URL}?tab=return"', returns)                                     # Today keeps the For return list

    def test_a_ready_line_offers_undo_and_asks_first_when_the_customer_was_told(self):
        item = self.book(0, 3, customer=self.customer, name="Juan")
        self.ready(item)
        _, html = self.page()
        row = self.row_html(html, item)
        self.assertIn('<span class="mo-chip mo-chip--ready">Ready</span>', row)
        self.assertIn('data-mo-told="1"', row)
        self.assertIn(f'data-mo-undo="{reverse("arabela_admin:reservation_item_unready", args=[item.pk])}"', row)

    def test_problem_and_return_lines_open_the_booking(self):
        problem = self.book(0, 3, gown=self.gown(condition=Gown.Condition.NEEDS_REPAIR))
        _, html = self.page()
        row = self.row_html(html, problem)
        self.assertIn(">View booking</a>", row)
        self.assertNotIn("<button", row)
        late = self.book(-9, -2, S.RESERVED)
        back = self.book(-4, 0, S.RETURNED, gown=self.gown(), returned_on=0)
        self.rest_block(back, 1, 5)
        _, returns = self.page("?tab=return")
        self.assertIn(">View booking</a>", self.row_html(returns, late))
        self.assertNotIn(f'data-item-id="{back.pk}"', self.panel(returns, "return"))                # a gown that is back is under Blocked
        self.assertIn("2 days overdue", returns)
        self.assertNotIn("cleaning</span>", self.panel(returns, "return"))

    def test_the_blocked_tile_and_list_with_their_buttons(self):
        resting = self.book(-4, 0, S.RETURNED, gown=self.gown(), returned_on=0, name="Rest Rita")
        rest = self.rest_block(resting, 1, 5)
        broken = self.gown(condition=Gown.Condition.NEEDS_REPAIR, status=Gown.Status.OUT_OF_STOCK)
        out = self.gown(status=Gown.Status.OUT_OF_STOCK)
        booked = self.book(4, 6, gown=self.gown(), name="Bea Booked")
        self.rest_block(booked, 7, 11)
        response, html = self.page("?tab=blocked")
        self.assertEqual((response.context["tab"], response.context["show"], response.context["blocked_count"], response.context["soon_count"]),
                         ("blocked", "now", 3, 1))
        self.assertEqual(response.context["blocked_tally"], {"repair": 1, "resting": 1, "other": 0, "out": 1})
        for piece in ('data-mo-tab="blocked"', ">Blocked now<", ">Coming up<", "data-mo-block-open", 'id="bw-win"', "Rest Rita", "Resting",
                      f'data-mo-release="{reverse("arabela_admin:gown_block_delete", args=[rest.pk])}"',
                      f'data-mo-back="{reverse("arabela_admin:gown_put_back", args=[broken.pk])}" data-mo-action="repaired"',
                      f'data-mo-back="{reverse("arabela_admin:gown_put_back", args=[out.pk])}" data-mo-action="available"',
                      ">Mark repaired</button>", ">Mark available</button>", f'data-gpw-name="{out.name}"'):
            with self.subTest(piece=piece):
                self.assertIn(piece, html)
        self.assertNotIn("Bea Booked", self.panel(html, "blocked"))
        for reason in ("Cleaning", "Repair", "Alteration", "Other"):
            self.assertIn(f'<option value="{reason}">{reason}</option>', html)
        self.assertNotIn('<option value="Cooldown">', html)
        response, soon = self.page("?tab=blocked&show=soon")
        self.assertEqual((response.context["show"], len(response.context["rows"])), ("soon", 1))
        listed = self.panel(soon, "soon")
        self.assertIn("Bea Booked", listed)
        self.assertNotIn("Rest Rita", listed)
        self.assertIn('<input type="hidden" name="show" value="soon">', soon)
        self.assertIn(f'href="{URL}?tab=blocked&amp;show=soon&amp;when=tomorrow"', soon)

    def test_the_other_lists_hide_the_show_bar_and_ignore_the_show_choice(self):
        for query in ("", "?tab=return", "?show=soon", "?tab=return&show=soon"):
            with self.subTest(query=query):
                response, html = self.page(query)
                self.assertEqual(response.context["show"], "now")
                self.assertRegex(html, r"data-mo-showbar hidden>")                      # "Block dates" belongs to the Blocked list
                for key in ("prepare", "return", "blocked", "soon"):
                    self.assertEqual(f'data-mo-panel="{key}">' in html, key == response.context["view"])
        self.assertEqual(self.page("?tab=blocked&show=nonsense")[0].context["show"], "now")
        self.assertNotRegex(self.page("?tab=blocked")[1], r"data-mo-showbar hidden>")

    def test_the_lists_and_the_days_switch_inside_the_page(self):
        _, html = self.page()
        self.assertNotIn("this.form.submit()", html)                                    # the date box no longer reloads the page
        for words in ("window.history.pushState", "live.refreshNow()", "'.mo-tabs a[href], .mo-card a[href]'", 'data-arpg-url="off"'):
            self.assertIn(words, html)
        for name in ("monitoring-days", "monitoring-label", "monitoring-list-prepare", "monitoring-list-return", "monitoring-list-blocked", "monitoring-list-soon"):
            self.assertEqual(html.count(f'data-live-region="{name}"'), 1)

    def test_what_staff_typed_in_a_note_cannot_become_markup(self):
        gown = self.gown()
        GownUnavailability.objects.create(gown=gown, start_date=self.today, end_date=self.day(1), reason=GownUnavailability.Reason.OTHER,
                                          note='<img src=x onerror=alert(1)> "quoted"')
        _, html = self.page("?tab=blocked")
        self.assertNotIn("<img src=x onerror=alert(1)>", html)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", html)
        for leak in ("{%", "{{", "{#"):
            self.assertNotIn(leak, html)
        for name in ("monitoring-tabs", "monitoring-list-blocked", "monitoring-show"):
            self.assertEqual(html.count(f'data-live-region="{name}"'), 1)

    def test_empty_days_say_so(self):
        _, html = self.page()
        self.assertIn("Nothing to prepare today.", html)
        self.assertIn("No pick-up today", html)
        _, returns = self.page(f"?tab=return&date={self.day(9).isoformat()}")
        self.assertIn(f"Nothing for return on {self.day(9):%b} {self.day(9).day}", returns)
        _, blocked = self.page("?tab=blocked")
        self.assertIn("Nothing is blocked today.", blocked)
        self.assertIn("Nothing blocked today", blocked)
        self.assertIn("Nothing coming up.", self.page("?tab=blocked&show=soon")[1])

    def test_a_wrong_date_in_the_address_never_breaks_the_page(self):
        for bad in ("nonsense", "2026-99-99", "%3Cscript%3E", "", "2099-01-01"):
            with self.subTest(bad=bad):
                response, _ = self.page(f"?date={bad}&tab=nope&when=zzz")
                self.assertEqual((response.context["selection"]["mode"], response.context["tab"]), ("today", "prepare"))

    def test_what_a_customer_typed_cannot_become_markup(self):
        item = self.book(0, 3)
        Reservation.objects.filter(pk=item.reservation_id).update(customer_name='<script>alert("x")</script>', phone='"><img src=x onerror=alert(1)>')
        ReservationItem.objects.filter(pk=item.pk).update(gown_name='<b>Gown</b> "Q"')
        _, html = self.page()
        for raw in ('<script>alert("x")</script>', "<img src=x onerror=alert(1)>", "<b>Gown</b>"):
            self.assertNotIn(raw, html)
        self.assertIn("&lt;script&gt;", html)

    def test_no_template_syntax_leaks_into_the_page_and_the_lists_update_themselves(self):
        self.book(0, 3)
        _, html = self.page()
        for leak in ("{%", "{{", "{#"):
            self.assertNotIn(leak, html)
        for name in ("monitoring-tabs", "monitoring-list-prepare"):
            self.assertEqual(html.count(f'data-live-region="{name}"'), 1)
        self.assertIn('data-arpg=".mo-row" data-arpg-noun="gowns"', html)

    def test_the_sidebar_shows_it_under_inventory_management_as_the_current_page_and_no_gown_board(self):
        _, html = self.page()
        self.assertIn(":class=\"page === 'gown-monitoring' ? 'menu-dropdown-item-active' : 'menu-dropdown-item-inactive'\"", html)
        self.assertIn("page: 'gown-monitoring'", html)
        self.assertIn("page === 'gown' || page === 'gown-monitoring') { selected = 'InventoryManagement' }", html)
        self.assertNotIn("Gown Board", html)
        for name in ("dashboard", "active_reservations", "gown_catalog"):
            with self.subTest(page=name):
                other = self.client.get(reverse(f"arabela_admin:{name}")).content.decode()
                self.assertIn(f'href="{URL}"', other)
                self.assertNotIn("Gown Board", other)

    def test_every_admin_page_template_has_the_new_menu_line_once(self):
        from pathlib import Path
        from django.conf import settings
        found = 0
        for path in sorted((Path(settings.BASE_DIR) / "templates" / "arabela_admin").glob("*.html")):
            text = path.read_text(encoding="utf8")
            if "Menu Item Inventory Management" not in text:
                continue
            found += 1
            with self.subTest(page=path.name):
                self.assertEqual(text.count("href=\"{% url 'arabela_admin:gown_monitoring' %}\""), 1)        # the menu line (the page's date form uses it too)
                self.assertNotIn("gown_board", text)
                self.assertIn("page === 'gown-monitoring') { selected = 'InventoryManagement' }", text)
        self.assertEqual(found, 18)

    def test_the_old_gown_board_address_opens_gown_monitoring(self):
        response = self.client.get(reverse("arabela_admin:gown_board"))
        self.assertRedirects(response, URL, fetch_redirect_response=False)
        response = self.client.get(reverse("arabela_admin:gown_board") + "?date=2026-12-01")
        self.assertRedirects(response, URL + "?date=2026-12-01", fetch_redirect_response=False)

    def test_the_dashboard_has_no_late_warning_line_of_its_own(self):
        # Late bookings are counted by the Dashboard's "Overdue" box, which opens Active Reservations (arabela_admin/test_dashboard_today.py).
        self.assertEqual(dashboard_money.alerts({"late_gowns": 2, "pickups_owing": 0, "online_attention": 0}), [])

    def test_it_is_closed_to_everyone_but_staff(self):
        self.client.logout()
        self.assertEqual(self.client.get(URL).status_code, 302)
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(URL).status_code, 302)
        self.assertEqual(self.client.get(reverse("arabela_admin:gown_board")).status_code, 302)


class FewQuestionsTests(BlockedBase):
    def queries(self, query=""):
        self.client.get(URL + query)                                                          # the first visit also creates the shop-settings row
        with CaptureQueriesContext(connection) as captured:
            self.assertEqual(self.client.get(URL + query).status_code, 200)
        return len(captured.captured_queries)

    def fill(self):
        gown = self.gown()
        self.book(0, 3, gown=gown, customer=self.customer)
        ready = self.book(0, 3, gown=self.gown())
        self.ready(ready)
        self.book(-8, -2, S.RESERVED, gown=self.gown())
        returned = self.book(-4, 0, S.RETURNED, gown=self.gown(), returned_on=0)
        self.rest_block(returned, 1, 5)
        booked = self.book(4, 6, gown=self.gown())
        self.rest_block(booked, 7, 11)
        self.manual(self.gown(), 0, 2)
        self.damaged()
        self.lost()
        self.gown(status=Gown.Status.OUT_OF_STOCK)

    PAGES = ("", "?tab=return&when=next3", "?tab=blocked", "?tab=blocked&show=soon")

    def test_more_gowns_do_not_mean_more_questions_of_the_database(self):
        self.fill()
        few = [self.queries(query) for query in self.PAGES]
        for _ in range(8):
            self.fill()
        self.assertEqual([self.queries(query) for query in self.PAGES], few)


# ------------------------------------------------------------------------------------------------------------------ the customer's side
class CustomerSideTests(Base):
    def test_the_customers_pages_say_ready_only_once_staff_marked_it(self):
        in_the_morning(self)
        item = self.book(0, 3, customer=self.customer)
        self.client.force_login(self.customer)
        listing = self.client.get(reverse("gowns:orders")).content.decode()
        detail = self.client.get(reverse("gowns:reservation_item_detail", args=[item.pk])).content.decode()
        for html in (listing, detail):
            self.assertIn("Awaiting Pick-up", html)
            self.assertNotIn("Ready for Pick-up", html)
        self.client.force_login(self.staff)
        self.ready(item)
        self.client.force_login(self.customer)
        listing = self.client.get(reverse("gowns:orders")).content.decode()
        detail = self.client.get(reverse("gowns:reservation_item_detail", args=[item.pk])).content.decode()
        for html in (listing, detail):
            self.assertIn("Ready for Pick-up", html)
            self.assertNotIn("Awaiting Pick-up", html)

    def test_the_pick_up_day_reminder_no_longer_claims_the_gown_is_ready(self):
        one = self.book(0, 3)
        body = reminders._body_for(reminders.PICKUP_TODAY, one, self.today)
        self.assertIn(f"Please pick up your gown at Arabela today, until 7:00 PM.", body)
        self.assertNotIn("ready", body.lower())
        booking = make_booking(pickup=0, ret=3, gowns=2)
        grouped = reminders._group_body_for(reminders.PICKUP_TODAY, list(booking.items.all()), self.today)
        self.assertIn("Please pick up your gowns at Arabela today, until 7:00 PM.", grouped)
        self.assertNotIn("ready", grouped.lower())

    def test_the_problem_check_asks_nothing_for_gowns_that_are_not_in_the_catalog(self):
        item = self.book(0, 3)
        with self.assertNumQueries(0):
            self.assertEqual(gown_problems([item], self.today), {})
