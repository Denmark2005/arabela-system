"""No Ready, no pick-up. The mark is one thing (Gown Monitoring and Active Reservations both set it); a gown is handed over only with it, and only while
nothing keeps it from being ready. A gown late for pick-up stays on Gown Monitoring until its return date. The rest days of a rental are easy to find
there."""
import re
from datetime import timedelta

from django.urls import reverse

from accounts.models import CustomerMessage
from gowns.models import Gown, GownUnavailability
from reservations import pickup_rules
from reservations.models import ReservationItem
from reservations.test_pickup_rules import Base

Stage = ReservationItem.Stage


class Ready(Base):
    def ready(self, item):
        return self.post("arabela_admin:reservation_item_ready", [item.pk])

    def pick_up(self, item):
        return self.post("arabela_admin:reservation_item_mark_picked_up", [item.pk])

    def line(self, item):
        """The buttons and chips of one gown on Active Reservations."""
        html = self.client.get(reverse("arabela_admin:active_reservations")).content.decode()
        status = re.search(r'(?s)data-item-status="%d">(.*?)</div>' % item.pk, html).group(1)
        bar = re.search(r'(?s)data-item-actions="%d">(.*?)<template class="ar-menu" id="ar-more-%d">' % (item.pk, item.pk), html).group(1)
        menu = re.search(r'(?s)<template class="ar-menu" id="ar-more-%d">(.*?)</template>' % item.pk, html).group(1)
        return status, bar, menu

    def monitoring(self, query=""):
        response = self.client.get(reverse("arabela_admin:gown_monitoring") + query)
        return response, response.content.decode()


class NoReadyNoPickUpTests(Ready):
    def test_a_gown_not_marked_ready_stays_in_the_shop(self):
        _, [item] = self.booking(pickup=0)
        response = self.pick_up(item)
        self.assertEqual((response.status_code, response.json()["needsReady"]), (409, True), response.content)
        self.assertIn("Prepare this gown first", response.json()["error"])
        item.refresh_from_db()
        self.assertEqual((item.stage, item.picked_up_on), (Stage.PICKUP, None))
        self.assertEqual(self.ready(item).status_code, 200)
        self.assertEqual(self.pick_up(item).status_code, 200)

    def test_money_is_still_asked_for_first(self):
        _, [item] = self.booking(pickup=0, paid=False)
        self.assertIn("still unpaid", self.pick_up(item).json()["error"])

    def test_a_ready_gown_that_has_gone_wrong_is_not_handed_over(self):
        _, [item] = self.booking(pickup=0)
        self.assertEqual(self.ready(item).status_code, 200)
        Gown.objects.filter(pk=item.gown_id).update(condition=Gown.Condition.NEEDS_REPAIR)
        response = self.pick_up(item)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn("can't be handed over yet: Needs repair", response.json()["error"])

    def test_moving_the_pick_up_day_asks_for_a_new_check(self):
        _, [item] = self.booking(pickup=1)
        self.assertEqual(self.ready(item).status_code, 200)
        ReservationItem.objects.filter(pk=item.pk).update(rental_date=self.today)
        self.assertEqual(self.pick_up(item).json()["needsReady"], True)


class ActiveReservationsTests(Ready):
    def test_each_waiting_gown_says_where_it_stands_and_offers_the_next_step(self):
        _, [item] = self.booking(pickup=0)
        status, bar, menu = self.line(item)
        self.assertIn("Not prepared", status)
        self.assertIn(f'data-url="{reverse("arabela_admin:reservation_item_ready", args=[item.pk])}"', bar)
        self.assertIn(">Mark ready</button>", bar)
        self.assertNotIn("resv-mark-pickedup-btn", bar)
        self.assertNotIn("resv-unready-btn", menu)
        self.ready(item)
        status, bar, menu = self.line(item)
        self.assertIn("Ready &middot; by Maria Cruz,", status)
        self.assertIn("resv-mark-pickedup-btn", bar)
        self.assertNotIn("resv-ready-btn", bar)
        self.assertIn(f'data-url="{reverse("arabela_admin:reservation_item_unready", args=[item.pk])}"', menu)

    def test_too_early_a_problem_and_a_passed_return(self):
        _, [early] = self.booking(pickup=6)
        status, bar, _ = self.line(early)
        self.assertIn("Can prepare from", status)
        self.assertNotIn("resv-ready-btn", bar)
        self.assertNotIn("resv-mark-pickedup-btn", bar)
        _, [broken] = self.booking(pickup=0)
        Gown.objects.filter(pk=broken.gown_id).update(condition=Gown.Condition.NEEDS_REPAIR)
        status, bar, _ = self.line(broken)
        self.assertIn("Can&rsquo;t be ready: Needs repair", status)
        self.assertIn(">Open Gown Monitoring</a>", bar)
        self.assertNotIn("resv-ready-btn", bar)
        _, [ended] = self.booking(pickup=-6)
        status, bar, _ = self.line(ended)
        self.assertNotIn("Not prepared", status)
        self.assertRegex(bar, r'resv-mark-pickedup-btn[^>]*data-ended=')


class GownMonitoringTests(Ready):
    def test_a_late_gown_stays_on_to_prepare_until_its_return_date(self):
        _, [late] = self.booking(pickup=-2)
        _, [ended] = self.booking(pickup=-6)
        response, html = self.monitoring()
        rows = {row["id"]: row for row in response.context["rows"]}
        count = pickup_rules.days_late(late, self.today)                  # 2, or 3 once today's pick-up time has ended (7 PM)
        self.assertEqual((rows[late.pk]["date_label"], rows[late.pk]["detail"], rows[late.pk]["can_ready"]), ("Pick-up was", f"{count} days late for pick-up", True))
        self.assertNotIn(ended.pk, rows)
        tomorrow, _ = self.monitoring("?when=tomorrow")                  # a view without today leaves the late ones out
        self.assertNotIn(late.pk, [row["id"] for row in tomorrow.context["rows"]])
        self.assertEqual(self.ready(late).status_code, 200)
        message = CustomerMessage.objects.filter(recipient=self.customer, body__startswith="Good news!").latest("id").body
        self.assertIn(f"{self.today:%B} {self.today.day}, {self.today.year}", message)          # ready from today, not on the day that passed
        _, html = self.monitoring()
        self.assertIn(">Open booking</a>", html)

    def test_the_rest_days_of_a_rental_are_easy_to_find(self):
        _, [item] = self.booking(pickup=0)
        GownUnavailability.objects.create(gown=item.gown, start_date=item.return_date + timedelta(days=1), end_date=item.return_date + timedelta(days=5),
                                          reason=GownUnavailability.Reason.COOLDOWN, auto_for_item=item)
        response, html = self.monitoring()
        [row] = [r for r in response.context["rows"] if r["id"] == item.pk]
        self.assertTrue(row["rest_text"].startswith("Rest days: "))
        self.assertIn("tab=blocked&show=soon", row["rest_url"])
        self.assertIn("1 coming up", html)
        blocked, html = self.monitoring("?tab=blocked&show=soon")
        [rest] = [r for r in blocked.context["rows"] if r["booking"] == item.reservation.reference_code]
        self.assertTrue(rest["release_url"])
        ReservationItem.objects.filter(pk=item.pk).update(stage=Stage.RETURNED, picked_up_on=self.today, returned_on=self.today)
        blocked, _ = self.monitoring("?tab=blocked")
        [rest] = [r for r in blocked.context["rows"] if r["booking"] == item.reservation.reference_code]
        self.assertEqual((rest["detail"], rest["hint"]), ("Rest days after this rental", "Checked and clean? Press Release."))
