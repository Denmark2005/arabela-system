"""The Dashboard's "Today" boxes and schedule, and its "By date" part. The point of most tests: every number is the one the page it opens shows."""
import json
import random
import re
from datetime import datetime, time, timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import UserProfile
from arabela_admin import notifications, rental_report
from arabela_admin.morning import in_the_morning
from arabela_admin.test_active_dropdown import ActiveDropdownBase
from gowns.models import Gown, GownUnavailability
from reservations import payments, pickup_rules
from reservations.models import Payment, Reservation, ReservationItem

User = get_user_model()
D = Decimal
P = Payment.Purpose
S = ReservationItem.Stage
DASHBOARD = reverse("arabela_admin:dashboard")
ACTIVE = reverse("arabela_admin:active_reservations")


class Base(ActiveDropdownBase):
    def setUp(self):
        super().setUp()
        in_the_morning(self)
        quiet = mock.patch("arabela_admin.views.reservation_reminders.run_daily_sweep_if_due")
        quiet.start()
        self.addCleanup(quiet.stop)

    def dashboard(self, **params):
        response = self.client.get(DASHBOARD, params)
        self.assertEqual(response.status_code, 200)
        return response, response.content.decode()

    def work(self):
        return self.dashboard()[0].context["today_work"]

    def box(self, work, key):
        return next(b for b in work["boxes"] if b["key"] == key)

    def tab(self, work, key):
        return next(t for t in work["tabs"] if t["key"] == key)

    def words(self, box):
        return [part["text"] for part in box["parts"]]

    def one(self, name, pickup, ret, stage=S.PICKUP, **extra):
        # a walk-in: nothing counts as paid until a payment is recorded
        reservation, [item] = self.book(name, "09170000000", [(pickup, ret, stage, extra)], channel=Reservation.Channel.WALK_IN)
        return reservation, item

    def pay(self, reservation, amount="5000", purpose=P.FULL):
        return payments.record_payment(reservation_id=reservation.pk, purpose=purpose, amount=D(amount), method=Payment.Method.CASH, user=self.staff)

    def ready(self, item):
        ReservationItem.objects.filter(pk=item.pk).update(ready_at=timezone.now(), ready_for=item.rental_date)

    def active_rows(self):
        """What Active Reservations lists: [(booking id, state, its pick-up days, its return days)], read from the very attributes its filters use."""
        html = self.client.get(ACTIVE).content.decode()
        rows = re.findall(r'data-booking-id="(\d+)".*?data-state="(\w+)" data-d-pickup="([^"]*)" data-d-return="([^"]*)"', html)
        return [(int(pk), state, set(pickup.split()), set(back.split())) for pk, state, pickup, back in rows]


class PickUpTests(Base):
    def test_one_booking_needs_and_two_need_attention(self):
        self.one("First", 0, 4)
        self.assertEqual(self.words(self.box(self.work(), "pickups")), ["1 needs attention"])
        self.one("Second", 0, 4)
        self.assertEqual(self.words(self.box(self.work(), "pickups")), ["2 need attention"])

    def test_each_booking_says_where_it_stands_and_the_counts_add_up(self):
        paid_ready, a = self.one("Ready Paid", 0, 4)
        self.pay(paid_ready)
        self.ready(a)
        owes, b = self.one("Ready Owes", 0, 4)
        self.ready(b)
        plain, _ = self.one("Not Prepared", 0, 4)
        self.pay(plain)
        broken, c = self.one("Broken Gown", 0, 4)
        Gown.objects.filter(pk=c.gown_id).update(condition=Gown.Condition.NEEDS_REPAIR)
        gone, _ = self.one("Gone Already", 0, 4, S.RESERVED, picked_up_on=self.today)
        self.one("Tomorrow Only", 1, 5)
        work = self.work()
        box = self.box(work, "pickups")
        self.assertEqual(box["number"], 5)
        self.assertEqual(self.words(box), ["1 ready", "3 need attention", "1 picked up"])
        rows = self.tab(work, "pickups")["rows"]
        self.assertEqual([(r["customer"], r["word"], bool(r["owed"])) for r in rows], [
            ("Broken Gown", "Needs repair", True), ("Not Prepared", "To prepare", False), ("Ready Owes", "Ready", True),
            ("Ready Paid", "Ready", False), ("Gone Already", "Picked up", True)])
        self.assertEqual(rows[0]["url"], f"{ACTIVE}?search={broken.reference_code}")
        self.assertEqual(rows[2]["owed"], "₱5,000.00")

    def test_a_problem_says_why_in_gown_monitorings_own_words(self):
        other, _ = self.one("Still Out", -6, -2, S.RESERVED, picked_up_on=self.today - timedelta(days=6))
        waiting, [item] = self.book("Waiting", "09171111111", [(0, 4, S.PICKUP, {})])
        ReservationItem.objects.filter(reservation=other).update(gown_id=item.gown_id)
        resting, [held] = self.book("Resting Case", "09172222222", [(0, 4, S.PICKUP, {})])
        GownUnavailability.objects.create(gown=held.gown, start_date=self.today, end_date=self.today + timedelta(days=2),
                                          reason=GownUnavailability.Reason.COOLDOWN)
        rows = {r["customer"]: r for r in self.tab(self.work(), "pickups")["rows"]}
        self.assertEqual(rows["Waiting"]["word"], "Not back yet")
        self.assertIn("Not returned: Still Out was due", rows["Waiting"]["detail"])
        self.assertEqual(rows["Resting Case"]["word"], "Resting")
        self.assertIn("Resting after its last rental until", rows["Resting Case"]["detail"])

    def test_after_seven_a_waiting_pick_up_is_missed_and_returns_are_due_today(self):
        evening = mock.patch("reservations.pickup_rules._local",
                             lambda now=None: timezone.localtime(now) if now else timezone.localtime().replace(hour=19, minute=30))
        evening.start()
        self.addCleanup(evening.stop)
        self.one("Never Came", 0, 4)
        self.one("Still Out", -4, 0, S.RESERVED, picked_up_on=self.today - timedelta(days=4))
        work = self.work()
        self.assertEqual(self.words(self.box(work, "pickups")), ["1 missed"])
        self.assertEqual(self.tab(work, "pickups")["rows"][0]["word"], "Missed pick-up")
        self.assertEqual(self.words(self.box(work, "returns")), ["1 due today"])
        self.assertEqual(self.tab(work, "returns")["rows"][0]["word"], "Due today")
        overdue = self.box(work, "overdue")                                              # due today is not overdue, and a missed pick-up never is
        self.assertEqual((overdue["number"], self.words(overdue)), (0, []))

    def test_a_booking_with_two_gowns_is_one_line_and_a_cancelled_gown_is_left_out(self):
        self.book("Two Gowns", "09170000000", [(0, 4, S.PICKUP, {}), (0, 4, S.PICKUP, {})])
        self.book("Cancelled One", "09173333333", [(0, 4, S.CANCELLED, {}), (3, 7, S.PICKUP, {})])
        work = self.work()
        self.assertEqual(self.box(work, "pickups")["number"], 1)
        [row] = self.tab(work, "pickups")["rows"]
        self.assertEqual((row["customer"], row["more"]), ("Two Gowns", 1))


class ReturnTests(Base):
    def test_due_partly_back_not_collected_and_completed(self):
        self.one("Due Today", -4, 0, S.RESERVED, picked_up_on=self.today - timedelta(days=4))
        self.book("Half Back", "09171111111", [(-4, 0, S.RETURNED, {"picked_up_on": self.today - timedelta(days=4), "returned_on": self.today}),
                                              (-1, 3, S.RESERVED, {"picked_up_on": self.today - timedelta(days=1)})])
        self.one("Never Collected", -4, 0)
        self.one("All Back", -4, 0, S.RETURNED, picked_up_on=self.today - timedelta(days=4), returned_on=self.today)
        work = self.work()
        box = self.box(work, "returns")
        self.assertEqual(box["number"], 3)                                              # the finished one has left Active Reservations
        self.assertEqual(self.words(box), ["1 due by 7 PM", "1 partly returned", "1 not picked up", "1 completed"])
        self.assertEqual([r["word"] for r in self.tab(work, "returns")["rows"]], ["Due by 7 PM", "Not picked up", "Returned"])

    def test_when_every_return_is_back_the_box_says_so(self):
        self.one("All Back", -4, 0, S.RETURNED, picked_up_on=self.today - timedelta(days=4), returned_on=self.today)
        response, html = self.dashboard()
        box = self.box(response.context["today_work"], "returns")
        self.assertEqual((box["number"], box["empty"], self.words(box)), (0, "No returns left today", ["1 completed"]))
        self.assertIn("No returns left today. 1 booking completed today.", html)

    def test_a_gown_reported_not_returned_is_not_called_completed(self):
        _, item = self.one("Lost Gown", -14, -10, S.RESERVED, picked_up_on=self.today - timedelta(days=14))
        ReservationItem.objects.filter(pk=item.pk).update(stage=S.RETURNED, not_returned=True, returned_on=self.today)
        self.assertEqual(self.words(self.box(self.work(), "returns")), [])


class OverdueAndPrepareTests(Base):
    def test_overdue_counts_that_filter_alone_and_the_most_days_come_first(self):
        self.one("Overdue Long", -12, -8, S.RESERVED, picked_up_on=self.today - timedelta(days=12))
        self.one("Overdue Short", -5, -1, S.RESERVED, picked_up_on=self.today - timedelta(days=5))
        self.one("Missed Two", -2, 2)                                                    # never collected: not overdue
        self.one("Due Today", -4, 0, S.RESERVED, picked_up_on=self.today - timedelta(days=4))    # not overdue until tomorrow
        response, html = self.dashboard()
        work = response.context["today_work"]
        box = self.box(work, "overdue")
        self.assertEqual((box["title"], box["number"], self.words(box), box["url"]), ("Overdue", 2, ["2 gowns still out", "longest 8 days"], f"{ACTIVE}?state=overdue"))
        tab = self.tab(work, "overdue")
        self.assertEqual((tab["label"], tab["count"]), ("Overdue", 2))
        self.assertEqual([(r["customer"], r["word"]) for r in tab["rows"]], [("Overdue Long", "Overdue 8 days"), ("Overdue Short", "Overdue 1 day")])
        self.assertEqual([link["url"] for link in tab["links"]], [f"{ACTIVE}?state=overdue"])
        self.assertIn('class="db-box db-box--overdue is-hot"', html)
        self.assertNotIn(">Late<", html)
        pickups = self.box(work, "pickups")
        self.assertEqual((pickups["number"], self.words(pickups)), (0, ["1 missed earlier"]))
        self.assertEqual([p.get("url") for p in pickups["parts"]], [f"{ACTIVE}?state=missed"])
        self.assertIn(f'<a class="db-part db-part--bad" href="{ACTIVE}?state=missed">1 missed earlier</a>', html)

    def test_one_booking_with_two_gowns_out_is_one_booking_and_two_gowns(self):
        out = {"picked_up_on": self.today - timedelta(days=9)}
        self.book("Two Out", "09170000000", [(-9, -6, S.RESERVED, dict(out)), (-9, -2, S.RESERVED, dict(out))])
        work = self.work()
        box = self.box(work, "overdue")
        self.assertEqual((box["number"], self.words(box)), (1, ["2 gowns still out", "longest 6 days"]))
        [row] = self.tab(work, "overdue")["rows"]
        self.assertEqual((row["customer"], row["more"], row["word"]), ("Two Out", 1, "Overdue 6 days"))
        self.one("One Out", -5, -3, S.RESERVED, picked_up_on=self.today - timedelta(days=5))
        self.assertEqual(self.words(self.box(self.work(), "overdue")), ["3 gowns still out", "longest 6 days"])

    def test_a_gown_missed_earlier_is_still_counted_when_another_gown_of_the_booking_was_picked_up_today(self):
        self.book("Half Missed", "09170000000", [(-1, 4, S.PICKUP, {}), (0, 4, S.RESERVED, {"picked_up_on": self.today})])
        work = self.work()
        pickups = self.box(work, "pickups")
        self.assertEqual((pickups["number"], self.words(pickups)), (1, ["1 picked up", "1 missed earlier"]))
        self.assertEqual(self.box(work, "overdue")["number"], 0)

    def test_an_overdue_gown_back_again_leaves_the_box(self):
        _, item = self.one("Came Back", -9, -4, S.RESERVED, picked_up_on=self.today - timedelta(days=9))
        self.assertEqual(self.box(self.work(), "overdue")["number"], 1)
        ReservationItem.objects.filter(pk=item.pk).update(stage=S.RETURNED, returned_on=self.today)
        self.assertEqual(self.box(self.work(), "overdue")["number"], 0)

    def test_to_prepare_counts_the_gowns_not_ready_on_gown_monitorings_next_three_days(self):
        _, ready = self.one("Ready Soon", 1, 5)
        self.ready(ready)
        self.one("Plain", 2, 6)
        _, broken = self.one("Broken", 0, 4)
        Gown.objects.filter(pk=broken.gown_id).update(condition=Gown.Condition.NEEDS_REPAIR)
        self.one("Too Far", 3, 7)
        box = self.box(self.work(), "prepare")
        page = self.client.get(box["url"]).context
        tally = page["prepare_tally"]
        self.assertEqual(box["number"], tally["problem"] + tally["prepare"])
        self.assertEqual((box["number"], self.words(box), box["lead"]), (2, ["1 with a problem", "1 ready"], "Not ready, next 3 days"))
        self.assertEqual(box["url"], reverse("arabela_admin:gown_monitoring") + "?when=next3")

    def test_an_empty_shop_says_so_in_every_box_and_tab(self):
        response, html = self.dashboard()
        work = response.context["today_work"]
        self.assertEqual([b["number"] for b in work["boxes"]], [0, 0, 0, 0])
        for words in ("No pick-ups today", "No returns today", "Nothing in the next 3 days", "Nothing is overdue", "No pick-ups today.", "Nothing is overdue."):
            self.assertIn(words, html)
        self.assertNotIn("is-hot", html[html.index('class="db-today"'):html.index('class="db-card db-sched"')])

    def test_the_schedule_lists_six_and_says_how_many_more(self):
        for n in range(8):
            self.one(f"Person {n}", 0, 4)
        response, html = self.dashboard()
        tab = self.tab(response.context["today_work"], "pickups")
        self.assertEqual((tab["count"], len(tab["rows"]), tab["more"]), (8, 6, 2))
        self.assertIn("Showing 6 of 8", html)
        self.assertEqual(html.count('class="db-line"'), 6)                        # six pick-ups listed; no returns and nothing overdue
        self.assertIn(f'data-db-day="pickup">See all in Active Reservations', html)

    def test_what_a_customer_typed_cannot_become_markup(self):
        self.one('<img src=x onerror=alert(1)>', 0, 4)
        html = self.dashboard()[1]
        self.assertNotIn("<img src=x", html)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", html)


class EveryNumberMatchesTests(Base):
    """Many mixed bookings: the Dashboard's numbers against Active Reservations and Gown Monitoring themselves."""

    def random_bookings(self, seed, count=45):
        chance = random.Random(seed)
        offset = lambda n: self.today + timedelta(days=n)
        for number in range(count):
            gowns = []
            for _ in range(chance.choice((1, 1, 1, 2, 3))):
                pickup = chance.choice((-12, -6, -4, -2, -1, 0, 0, 0, 1, 2, 3, 6))
                ret = chance.choice((max(pickup, 0), pickup + 1, pickup + 4, pickup + 4, 0 if pickup <= 0 else pickup + 2))
                ret = max(ret, pickup)
                stage = chance.choice((S.PICKUP, S.PICKUP, S.RESERVED, S.RESERVED, S.RETURN, S.OVERDUE, S.RETURNED, S.RETURNED, S.CANCELLED))
                extra = {}
                if stage in (S.RESERVED, S.RETURN, S.OVERDUE, S.RETURNED):
                    if pickup > 0:
                        stage = S.PICKUP
                    else:
                        taken = chance.randint(pickup, 0)
                        extra["picked_up_on"] = offset(taken)
                        if stage == S.RETURNED:
                            extra["returned_on"] = offset(chance.randint(taken, 0))
                            extra["not_returned"] = chance.random() < .1
                gowns.append((pickup, ret, stage, extra))
            reservation, items = self.book(f"Person {seed}-{number}", "09170000000", gowns)
            status = chance.choice([Reservation.Status.CONFIRMED] * 6 + [Reservation.Status.ACTIVE, Reservation.Status.OVERDUE,
                                    Reservation.Status.CANCELLED, Reservation.Status.REJECTED, Reservation.Status.PENDING])
            Reservation.objects.filter(pk=reservation.pk).update(status=status)
            for item in items:
                if item.stage == S.PICKUP and chance.random() < .4:
                    self.ready(item)
                if chance.random() < .05:
                    Gown.objects.filter(pk=item.gown_id).update(condition=Gown.Condition.NEEDS_REPAIR)

    def check(self):
        today = self.today.isoformat()
        listed = self.active_rows()
        pickups = {pk for pk, _state, pickup, _back in listed if today in pickup}
        returns = {pk for pk, _state, _pickup, back in listed if today in back}
        missed = {pk for pk, state, _p, _b in listed if state == "missed"}
        overdue = {pk for pk, state, _p, _b in listed if state == "overdue"}
        work = self.work()
        self.assertEqual(self.box(work, "pickups")["number"], len(pickups))
        self.assertEqual(self.box(work, "returns")["number"], len(returns))
        box = self.box(work, "overdue")
        self.assertEqual(box["number"], len(overdue))
        today_date = self.today
        out = [i for i in ReservationItem.objects.filter(reservation_id__in=overdue, stage__in=(S.RESERVED, S.OVERDUE), return_date__lt=today_date)]
        self.assertEqual(re.findall(r"(\d+) gowns? still out", " ".join(self.words(box))), [str(len(out))] if overdue else [])
        for key, expected in (("pickups", pickups), ("returns", returns), ("overdue", overdue)):
            tab = self.tab(work, key)
            self.assertEqual(tab["count"], len(expected), key)
            shown = {r["booking_id"] for r in tab["rows"]}
            self.assertTrue(shown <= expected, key)
            self.assertEqual(len(shown), min(len(expected), 6), key)
        # the small line of a box adds up to its big number ("completed" and "missed earlier" are said beside it, not part of it)
        for key in ("pickups", "returns"):
            box = self.box(work, key)
            counted = sum(int(t.split()[0]) for t in self.words(box) if not t.endswith(("completed", "earlier")))
            self.assertEqual(counted, box["number"], (key, self.words(box)))
        # every booking of the "Missed pick-up" filter is on the Pick-ups today box: as one of today's "missed", or as "missed earlier"
        said = " ".join(self.words(self.box(work, "pickups")))
        earlier = sum(int(n) for n in re.findall(r"(\d+) missed earlier", said))
        called_missed_today = {i.reservation_id for i in ReservationItem.objects.filter(reservation_id__in=missed, stage=S.PICKUP)
                               if self.today in (i.rental_date, i.picked_up_on) and pickup_rules.missed_days(i)}
        self.assertEqual(earlier, len(missed - called_missed_today))
        monitoring = self.client.get(reverse("arabela_admin:gown_monitoring"), {"when": "next3"}).context["prepare_tally"]
        self.assertEqual(self.box(work, "prepare")["number"], monitoring["problem"] + monitoring["prepare"])
        return len(pickups), len(returns), len(missed), len(overdue)

    def test_many_mixed_shops_in_the_morning(self):
        totals = [0, 0, 0, 0]
        for seed in range(4):
            Reservation.objects.all().delete()
            self.random_bookings(seed)
            totals = [a + b for a, b in zip(totals, self.check())]
        self.assertTrue(all(totals), totals)                              # every kind of line really happened

    def test_many_mixed_shops_after_seven(self):
        evening = mock.patch("reservations.pickup_rules._local",
                             lambda now=None: timezone.localtime(now) if now else timezone.localtime().replace(hour=20, minute=0))
        evening.start()
        self.addCleanup(evening.stop)
        for seed in range(10, 13):
            Reservation.objects.all().delete()
            self.random_bookings(seed)
            self.check()

    def test_the_page_asks_the_database_no_more_questions_for_more_bookings(self):
        def asked():
            Reservation.objects.filter(status=Reservation.Status.PENDING).update(status=Reservation.Status.CONFIRMED)   # Quick Verify is not this part
            with CaptureQueriesContext(connection) as seen:
                self.dashboard()
            return [q["sql"] for q in seen.captured_queries]

        bell = mock.patch("arabela_admin.notifications.build_context", return_value=notifications.empty_context())     # nor is the bell
        bell.start()
        self.addCleanup(bell.stop)
        self.random_bookings(1, count=40)                                  # enough for every kind of line, today's pick-ups among them
        self.dashboard()                                                   # the first visit makes the shop's settings row
        few = asked()
        self.random_bookings(2, count=60)
        many = asked()
        grew = [sql[:160] for sql in many if sum(1 for s in many if s[:90] == sql[:90]) > sum(1 for s in few if s[:90] == sql[:90])]
        self.assertLessEqual(len(many), len(few) + 1, " || ".join(grew[:12]))


class ByDateTests(Base):
    def moment(self, day, hour=12, minute=0, second=0):
        return timezone.make_aware(datetime.combine(day, time(hour, minute, second)))

    def money(self, name, when, purpose=P.FULL, amount="5000", pickup=3):
        reservation, _ = self.one(name, pickup, pickup + 4)
        payment = self.pay(reservation, amount, purpose)
        Payment.objects.filter(pk=payment.pk).update(paid_at=when)
        return reservation, payment

    def history(self):
        today = self.today
        first = today.replace(day=1)
        self.money("Just Now", self.moment(today, 0, 0, 1), pickup=0)
        self.money("Last Night", self.moment(today - timedelta(days=1), 23, 59, 59), pickup=1)
        self.money("Six Days", self.moment(today - timedelta(days=6)), pickup=-6)
        self.money("Seven Days", self.moment(today - timedelta(days=7)), pickup=-7)
        self.money("Month Start", self.moment(first, 0, 0, 0), P.DEPOSIT, "2000", pickup=(first - today).days)
        self.money("Last Month", self.moment(first - timedelta(days=1)), pickup=(first - today).days - 1)
        self.money("Long Ago", self.moment(today - timedelta(days=400)), pickup=-400)
        self.money("Far Ahead", self.moment(today), pickup=45)
        _, voided = self.money("Voided One", self.moment(today), P.DEPOSIT, "2000", pickup=2)
        Payment.objects.filter(pk=voided.pk).update(status=Payment.Status.VOID)
        cancelled, _ = self.money("Cancelled", self.moment(today), pickup=0)
        Reservation.objects.filter(pk=cancelled.pk).update(status=Reservation.Status.CANCELLED)

    def choices(self):
        today = self.today
        return [{}, {"period": "all"}, {"period": "today"}, {"period": "week"}, {"period": "month"},
                {"period": "custom", "from": (today - timedelta(days=500)).isoformat(), "to": (today - timedelta(days=300)).isoformat()},
                {"period": "custom", "from": today.isoformat(), "to": (today + timedelta(days=60)).isoformat()},
                {"period": "custom", "from": (today - timedelta(days=1)).isoformat(), "to": (today - timedelta(days=1)).isoformat()}]

    def records(self):
        html = self.client.get(reverse("arabela_admin:reservation_records")).content.decode()
        return json.loads(re.search(r'<script id="reservation-records-data" type="application/json">(.*?)</script>', html, re.S).group(1))

    def test_money_reservations_and_transactions_follow_the_dates_and_match_their_pages(self):
        self.client.force_login(User.objects.create_superuser("bd_owner", "bd.owner@gmail.com", "x"))
        self.history()
        records = self.records()
        for params in self.choices():
            with self.subTest(params=params):
                context = self.dashboard(**params)[0].context
                period = context["period"]
                inside = lambda day: (period.start is None or day >= period.start) and (period.end is None or day <= period.end)
                # Rental Income: Rental History's own figure for the same dates
                report = self.client.get(reverse("arabela_admin:rental_history"),
                                         {"period": period.key, "from": params.get("from", ""), "to": params.get("to", "")}).context["report"]
                self.assertEqual(context["income"]["amount"], report["text"]["income"])
                # Reservations: the rows All Bookings shows from the card's own link
                url = context["period_bookings"]["url"]
                if "month=" in url:
                    month = url.split("month=")[1]
                    shown = [r for r in records if r["pickupMonth"] == month and r["countsAsRental"]]
                else:
                    self.assertIn("rentals=1", url)
                    shown = [r for r in records if r["pickupDay"] and r["countsAsRental"]
                             and inside(datetime.strptime(r["pickupDay"], "%Y-%m-%d").date())]
                self.assertEqual(context["period_bookings"]["count"], len(shown))
                # Transactions: every payment of those days, the void one counted apart
                paid = [p for p in Payment.objects.all() if inside(timezone.localtime(p.paid_at).date())]
                good = [p for p in paid if not p.is_void]
                listed = context["transactions"]
                self.assertEqual((listed["count"], listed["void"]), (len(good), len(paid) - len(good)))
                self.assertEqual(listed["received"], f"{sum((p.amount for p in good if p.direction == Payment.Direction.IN), D(0)):,.2f}")
                self.assertEqual(len(listed["rows"]), min(len(paid), 10))
                self.assertEqual([r["id"] for r in listed["rows"]], [p.pk for p in sorted(paid, key=lambda p: (p.paid_at, p.pk), reverse=True)[:10]])
                # ... and All receipts, from "View all", holds the same ones
                receipts = self.client.get(listed["url"]).context
                self.assertEqual(receipts["totals"]["count"], len(paid))

    def test_the_names_of_the_dates(self):
        today = self.today
        start, end = today - timedelta(days=40), today - timedelta(days=30)
        expected = [({"period": "all"}, "All transactions", "All dates"), ({"period": "today"}, "Today's transactions", "Today"),
                    ({"period": "week"}, "Transactions: last 7 days", "Last 7 days"), ({}, f"Transactions: {today:%B %Y}", f"{today:%B %Y}"),
                    ({"period": "custom", "from": start.isoformat(), "to": end.isoformat()},
                     f"Transactions: {rental_report.span_text(start, end)}", rental_report.span_text(start, end))]
        for params, title, tag in expected:
            with self.subTest(params=params):
                context = self.dashboard(**params)[0].context
                self.assertEqual((context["period_title"], context["period_tag"]), (title, tag))

    def test_an_unknown_choice_is_this_month_and_the_button_is_marked(self):
        for params in ({}, {"period": "forever"}, {"period": ""}):
            response, html = self.dashboard(**params)
            self.assertEqual(response.context["period"].key, "month")
            self.assertRegex(html, r'class="db-per is-on" href="[^"]*period=month" data-db-period="month" aria-current="true">This month<')
        self.assertEqual(len(re.findall(r'class="db-per(?: is-on)?"', html)), 5)
        self.assertRegex(html, r'<form class="db-dates" id="db-dates"[^>]* hidden>')

    def test_custom_dates_that_cannot_be_used_show_the_reason_and_nothing_else(self):
        self.history()
        for params, words in (({"period": "custom"}, "Pick a From date and a To date."),
                              ({"period": "custom", "from": "2026-13-40", "to": "x"}, "Pick a From date and a To date."),
                              ({"period": "custom", "from": self.today.isoformat(), "to": (self.today - timedelta(days=2)).isoformat()},
                               "The To date can&#x27;t be before the From date.")):
            with self.subTest(params=params):
                response, html = self.dashboard(**params)
                context = response.context
                self.assertEqual((context["income"], context["period_bookings"], context["transactions"]), (None, None, None))
                self.assertIn(words, html)
                self.assertIn("Pick a From date and a To date above, then press Show.", html)
                self.assertNotRegex(html, r'<form class="db-dates" id="db-dates"[^>]* hidden>')

    def test_the_today_part_never_changes_with_the_dates(self):
        self.history()
        base = self.dashboard()[0].context
        for params in self.choices():
            context = self.dashboard(**params)[0].context
            self.assertEqual(context["today_work"], base["today_work"], params)
            self.assertEqual(context["deposits_held"], base["deposits_held"], params)

    def test_staff_without_see_rental_income_get_no_totals_of_any_dates(self):
        self.history()
        staff = User.objects.create_user("bd_staff", password="x", is_staff=True)
        UserProfile.objects.update_or_create(user=staff, defaults={"role": UserProfile.Role.STAFF, "permissions": ""})
        self.client.force_login(staff)
        for params in self.choices():
            with self.subTest(params=params):
                response, html = self.dashboard(**params)
                self.assertIsNone(response.context["income"])
                main = html[html.index("<main>"):]
                self.assertNotIn("Rental Income", main)
                self.assertNotIn(" received &middot; ", main)
                self.assertNotIn("handed back</p>", main)
                self.assertIn("Today's Money", main)
        self.assertNotIn("payments/receipts", self.dashboard()[0].context["transactions"]["url"])

    def test_all_bookings_has_the_first_pick_up_filter(self):
        reservation, _ = self.book("Cancelled Gown", "09170000000", [(-3, 1, S.CANCELLED, {}), (4, 8, S.PICKUP, {})])
        row = next(r for r in self.records() if r["reference"] == reservation.reference_code)
        self.assertEqual(row["pickupDay"], (self.today + timedelta(days=4)).isoformat())          # a cancelled gown's day is not it
        html = self.client.get(reverse("arabela_admin:reservation_records")).content.decode()
        for piece in ("params.get('rentals') === '1'", "r.pickupDay < this.firstFrom", "r.pickupDay > this.firstTo", "rentalRangeWords()", 'x-show="rentalsOnly"'):
            self.assertIn(piece, html)
