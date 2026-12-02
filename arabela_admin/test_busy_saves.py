"""Active Reservations while something is being saved (2026-11-30).

  * The server: a save locks the booking and then reads it AGAIN, so another save that landed in between (another staff member, a second action started
    on a slow page) is never written over. Here "in between" is made real by running the other action at the moment the request asks for the lock.
  * The page: a "Saving..." cover blocks it from the moment something is sent, and afterwards only the list is drawn again instead of the whole page.
  * The live server keeps its database connections; the laptop does not."""
import json
import os
import re
from pathlib import Path
from unittest import mock

from django.db.models import F
from django.utils import timezone
from django.conf import settings
from django.urls import reverse

from arabela_admin.test_date_changes import STAGE, D, DateBase
from gowns.models import Gown
from reservations import cancellation, gown_changes
from reservations.models import GownChange, Payment, Reservation, ReservationItem
from reservations.test_ledger import pay

CHANGED = "This booking just changed. Please refresh the page."


def read(name):
    return (Path(settings.BASE_DIR) / name).read_text(encoding="utf-8")


class Base(DateBase):
    def paid(self, start=0, end=4, **extra):
        gown = self.gown()
        Gown.objects.filter(pk=gown.pk).update(status=Gown.Status.RESERVED)
        item = self.item(start, end, gown=gown, rest=True, event_date=self.day(start + 2), **extra)
        pay(item.reservation, Payment.Purpose.FULL, "5000")
        return item

    def post(self, name, arg, body=None):
        return self.client.post(reverse(f"arabela_admin:{name}", args=[arg]), data=json.dumps(body or {}), content_type="application/json")

    def while_waiting_for_the_lock(self, other, request):
        """Runs `request`; `other` is saved just as the request asks for the booking's lock."""
        real, done = Reservation.objects.select_for_update, []

        def lock(*args, **kwargs):
            if not done:
                done.append(True)
                other()
            return real(*args, **kwargs)

        with mock.patch.object(Reservation.objects, "select_for_update", lock):
            response = request()
        self.assertTrue(done, "the request never locked the booking")
        return response

    def ready(self, item):
        ReservationItem.objects.filter(pk=item.pk).update(ready_at=timezone.now(), ready_for=F("rental_date"))

    def cancel(self, item):
        cancellation.cancel_by_staff(item.reservation_id, staff_name="Staff", reason_key="customer_asked", note="",
                                     typed_code=item.reservation.reference_code)


class OverlappingSaveTests(Base):
    def test_a_gown_of_a_booking_cancelled_meanwhile_is_not_marked_picked_up(self):
        item = self.paid()
        response = self.while_waiting_for_the_lock(lambda: self.cancel(item), lambda: self.post("reservation_item_mark_picked_up", item.id))
        self.assertEqual((response.status_code, response.json()["error"], response.json()["changed"]), (409, CHANGED, True))
        item.refresh_from_db()
        self.assertEqual((item.stage, item.picked_up_on), (STAGE.PICKUP, None))

    def test_a_pick_up_moved_later_meanwhile_is_not_marked_picked_up(self):
        item = self.paid()
        later = lambda: ReservationItem.objects.filter(pk=item.pk).update(rental_date=self.day(3), event_date=self.day(3))
        response = self.while_waiting_for_the_lock(later, lambda: self.post("reservation_item_mark_picked_up", item.id))
        self.assertEqual(response.status_code, 400)
        self.assertIn("not yet", response.json()["error"])
        item.refresh_from_db()
        self.assertEqual((item.stage, item.picked_up_on), (STAGE.PICKUP, None))

    def test_a_second_pick_up_saved_meanwhile_is_not_recorded_twice(self):
        item = self.paid()
        first = lambda: ReservationItem.objects.filter(pk=item.pk).update(stage=STAGE.RESERVED, picked_up_on=self.day(0))
        response = self.while_waiting_for_the_lock(first, lambda: self.post("reservation_item_mark_picked_up", item.id))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(item.reservation.status_events.filter(label__endswith="picked up").count(), 0)

    def test_a_gown_changed_meanwhile_is_not_handed_over_until_the_new_one_is_ready(self):
        item = self.paid()
        self.ready(item)
        old, new = item.gown, self.gown()
        swap = lambda: gown_changes.change(item_id=item.id, gown_id=new.id, user=self.staff, by=GownChange.By.STAFF, request_id="busy-1")
        response = self.while_waiting_for_the_lock(swap, lambda: self.post("reservation_item_mark_picked_up", item.id))
        self.assertEqual((response.status_code, response.json()["needsReady"]), (409, True), response.content)
        self.ready(item)
        self.assertEqual(self.post("reservation_item_mark_picked_up", item.id).status_code, 200)
        old.refresh_from_db()
        new.refresh_from_db()
        self.assertEqual((old.status, new.status), (Gown.Status.AVAILABLE, Gown.Status.RESERVED))
        self.assertEqual([e.label for e in item.reservation.status_events.filter(label__endswith="picked up")], [f"{new.name} picked up"])

    def test_the_dates_of_a_booking_cancelled_meanwhile_stay(self):
        item = self.paid(3, 7)
        response = self.while_waiting_for_the_lock(lambda: self.cancel(item), lambda: self.change(item, self.day(4)))
        self.assertEqual((response.status_code, response.json()["error"]), (409, CHANGED))
        item.refresh_from_db()
        self.assertEqual(item.rental_date, self.day(3))

    def test_undo_pick_up_never_undoes_a_gown_returned_meanwhile(self):
        item = self.paid(stage=STAGE.RESERVED, picked_up_on=self.day(0))
        back = lambda: ReservationItem.objects.filter(pk=item.pk).update(stage=STAGE.RETURNED, returned_on=self.day(0))
        response = self.while_waiting_for_the_lock(back, lambda: self.post("reservation_item_undo_pickup", item.id))
        self.assertEqual(response.status_code, 400)
        self.assertIn("already been marked returned", response.json()["error"])
        item.refresh_from_db()
        self.assertEqual((item.stage, item.picked_up_on, item.returned_on), (STAGE.RETURNED, self.day(0), self.day(0)))

    def test_a_return_does_not_go_over_a_pick_up_undone_meanwhile(self):
        item = self.paid(stage=STAGE.RESERVED, picked_up_on=self.day(0))
        undo = lambda: ReservationItem.objects.filter(pk=item.pk).update(stage=STAGE.PICKUP, picked_up_on=None)
        response = self.while_waiting_for_the_lock(undo, lambda: self.post("reservation_item_mark_returned", item.id, {"condition": "Good"}))
        self.assertEqual((response.status_code, response.json()["error"]), (409, CHANGED))
        item.refresh_from_db()
        self.assertEqual((item.stage, item.returned_on), (STAGE.PICKUP, None))

    def test_the_ordinary_saves_still_work(self):
        item = self.paid()
        self.ready(item)
        self.assertEqual(self.post("reservation_item_mark_picked_up", item.id).status_code, 200)
        self.assertEqual(self.post("reservation_item_undo_pickup", item.id).status_code, 200)
        item.refresh_from_db()
        self.assertEqual((item.stage, item.picked_up_on), (STAGE.PICKUP, None))
        self.assertEqual(self.post("reservation_item_undo_pickup", item.id).status_code, 400)
        self.assertEqual(self.change(item, self.day(1)).status_code, 200)
        ReservationItem.objects.filter(pk=item.pk).update(rental_date=self.day(0))
        self.ready(item)
        self.assertEqual(self.post("reservation_item_mark_picked_up", item.id).status_code, 200)
        self.assertEqual(self.post("reservation_item_mark_returned", item.id, {"condition": "Good"}).status_code, 200)
        item.refresh_from_db()
        self.assertEqual((item.stage, item.returned_on), (STAGE.RETURNED, self.day(0)))

    def test_a_returned_or_unknown_gown_is_still_refused_as_before(self):
        item = self.paid(stage=STAGE.RETURNED, picked_up_on=self.day(0), returned_on=self.day(0))
        self.assertEqual(self.post("reservation_item_mark_picked_up", item.id).json()["error"], "This gown has already been returned.")
        for name in ("reservation_item_mark_picked_up", "reservation_item_undo_pickup"):
            with self.subTest(name=name):
                self.assertEqual(self.post(name, 999999).status_code, 404)


class PageTests(Base):
    def setUp(self):
        super().setUp()
        self.paid()
        response = self.client.get(reverse("arabela_admin:active_reservations"))
        self.html = response.content.decode()

    def test_the_cover_is_on_the_page_once_and_above_the_message_windows(self):
        self.assertEqual(self.html.count('id="ar-busy" hidden data-overlay-root'), 1)
        self.assertIn("window.arabelaBusy = {", self.html)
        self.assertIn("z-index: 100100", self.html)
        self.assertIn("This is taking long.", self.html)

    def test_every_save_covers_the_page_and_draws_only_the_list_again(self):
        script = self.html
        self.assertNotRegex(script, r"then\(function \(\) \{ window\.location\.reload\(\)")                  # no save loads the whole page again
        self.assertIn("window.arabelaAfterChange = arAfterChange;", script)
        for path in ("/mark-picked-up/", "/undo-pickup/", "/change-dates/", "/request-payment/"):
            at = script.index(path + "'")
            self.assertIn("window.arabelaBusy.start(", script[at - 1100:at], path)
        for name in ("return_window", "gown_change_window", "cancel_booking"):
            part = read(f"templates/arabela_admin/partials/{name}.html")
            self.assertIn("window.arabelaBusy", part, name)
            self.assertIn("window.arabelaAfterChange", part, name)

    def test_the_held_days_are_drawn_again_with_the_list(self):
        self.assertIn('<span hidden data-live-data="item-holds" data-live-source="#item-holds-data"></span>', self.html)
        self.assertIn("window.ArabelaLiveData['item-holds'] = function", self.html)
        self.assertLess(self.html.index("window.ArabelaLiveData['item-holds']"), self.html.index("arabela_admin/pager.js"))

    def test_the_live_script_can_be_asked_for_a_fresh_copy_at_once(self):
        live = read("static/arabela_admin/live-regions.js")
        for needle in ("refreshNow: refreshNow", "mine !== generation", "compare(text, true)", "ASKED_TIMEOUT_MS"):
            self.assertIn(needle, live)


class ConnectionTests(DateBase):
    def test_the_laptop_opens_a_new_connection_and_the_live_web_server_keeps_it(self):
        self.assertIn("'CONN_MAX_AGE': int(os.getenv('DATABASE_CONN_MAX_AGE', '0') or 0)", read("arabela_system/settings.py"))
        self.assertIn("'CONN_HEALTH_CHECKS': True", read("arabela_system/settings.py"))
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DATABASE_CONN_MAX_AGE", None)
            exec(compile(read("gunicorn.conf.py"), "gunicorn.conf.py", "exec"), {})
            self.assertEqual(os.environ["DATABASE_CONN_MAX_AGE"], "60")
        with mock.patch.dict(os.environ, {"DATABASE_CONN_MAX_AGE": "0"}):
            exec(compile(read("gunicorn.conf.py"), "gunicorn.conf.py", "exec"), {})
            self.assertEqual(os.environ["DATABASE_CONN_MAX_AGE"], "0")                  # set on the hosting: that wins
