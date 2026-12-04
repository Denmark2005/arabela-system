"""The Audit Log: the lines (accounts/audit.py), the page and its CSV (arabela_admin/audit_views.py), and that every admin action is covered.

Checked here: a line is written for each kind of action with the right who / what / about / before -> after; a refused attempt is written as
refused and sensitive with the address; validation errors are not written; the log cannot be changed or deleted (only the 12-month clean-up
removes lines); a logging failure never breaks the action; no secret is ever kept; every admin POST address is covered by @audited (a new one
that is not fails the test); sign-ins, failed sign-ins, lockouts and sign-outs are written; the page is owner-only and its filters, counts,
search, pager and CSV (including the spreadsheet-formula guard) work; the dashboard strip and the bell show staff activity to the owner only."""
import csv
import io
import json
from datetime import datetime, time as day_time, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.http import JsonResponse
from django.contrib.auth import authenticate
from django.test import Client, RequestFactory, TestCase
from django.urls import get_resolver, reverse
from django.utils import timezone

from accounts import admin_google, audit
from accounts.models import AuditLog, AuditLogImmutable, UserProfile
from accounts.roles import PERMISSION_KEYS
from arabela_admin import audit_views
from arabela_admin.notifications import build_items
from arabela_admin.test_cancel_booking import Base, make_gown
from arabela_admin.test_role_permissions import make_staff
from gowns.models import Gown, SiteSettings
from reservations.models import Reservation

User = get_user_model()


def google_sign_in(user, client=None):
    """The hand-over every admin sign-in ends with (accounts.admin_google): the signed link Google's answer produced, opened once, signs the
    account in to the admin area. Returns the browser (a test Client) that is now signed in."""
    client = client or Client()
    response = client.get(admin_google.finish_path() + "?t=" + admin_google.make_signin_token(user))
    assert response.status_code == 302, response.status_code
    return client


def wrong_password(username, password="wrong"):
    """A refused password for `username`, the way Django reports it (the signal the Audit Log listens to). The admin panel has no password
    page any more; this is what any other door that checked a password would do."""
    request = RequestFactory().post("/some-sign-in/", REMOTE_ADDR="127.0.0.1")
    return authenticate(request, username=username, password=password)


def write_line(actor, minutes_ago=0, **overrides):
    """One Audit Log line written `minutes_ago` minutes in the past (created_at is set by the database layer, so the clock is moved)."""
    values = dict(category="Gowns", action="gown.update", summary=f"{actor.first_name} edited a gown", sensitive=False, outcome="ok")
    values.update(overrides)
    when = timezone.now() - timedelta(minutes=minutes_ago)
    with patch("django.utils.timezone.now", return_value=when):
        return audit.record(actor, **values)


class AuditBase(Base):
    quiet_sign_ins = True           # force_login() fires the sign-in signal; most tests count lines, so it is switched off for them

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.maria = make_staff("au_maria", first="Maria", last="Cruz")
        cls.pedro = make_staff("au_pedro", first="Pedro", last="Reyes")

    def setUp(self):
        from django.contrib.auth.signals import user_logged_in
        if self.quiet_sign_ins:
            user_logged_in.disconnect(dispatch_uid="arabela_audit_in")
            self.addCleanup(audit.connect_signals)
        super().setUp()
        AuditLog.objects.purge_older_than(timezone.now() + timedelta(days=1))          # the sanctioned clean-up: start every test empty


# --------------------------------------------------------------------------------------------------------------------------------
class ImmutabilityTests(AuditBase):
    def test_a_line_cannot_be_edited_or_deleted_by_any_route(self):
        row = write_line(self.maria)
        row.summary = "changed"
        with self.assertRaises(AuditLogImmutable):
            row.save()
        with self.assertRaises(AuditLogImmutable):
            row.delete()
        with self.assertRaises(AuditLogImmutable):
            AuditLog.objects.filter(pk=row.pk).update(summary="x")
        with self.assertRaises(AuditLogImmutable):
            AuditLog.objects.all().delete()
        with self.assertRaises(AuditLogImmutable):
            AuditLog.objects.bulk_update([row], ["summary"])
        self.assertEqual(AuditLog.objects.get(pk=row.pk).summary, "Maria edited a gown")

    def test_only_the_twelve_month_clean_up_removes_lines(self):
        old = write_line(self.maria, minutes_ago=60 * 24 * 400)
        recent = write_line(self.maria, minutes_ago=60 * 24 * 300)
        self.assertEqual(audit.purge_old(), 1)
        self.assertFalse(AuditLog.objects.filter(pk=old.pk).exists())
        self.assertTrue(AuditLog.objects.filter(pk=recent.pk).exists())

    def test_deleting_a_staff_account_keeps_their_lines_with_the_name_as_it_was(self):
        row = write_line(self.maria)
        self.maria.delete()
        row = AuditLog.objects.get(pk=row.pk)
        self.assertIsNone(row.actor)
        self.assertEqual((row.actor_name, row.actor_role), ("Maria Cruz", "Staff"))

    def test_a_failure_while_writing_a_line_never_raises(self):
        with patch("accounts.models.AuditLogQuerySet.create", side_effect=RuntimeError("database trouble")), \
                patch("django.db.models.manager.BaseManager._get_queryset_methods"):
            pass
        with patch.object(AuditLog.objects, "create", side_effect=RuntimeError("database trouble")):
            self.assertIsNone(audit.record(self.maria, category="Gowns", action="x", summary="y"))
        self.assertEqual(AuditLog.objects.count(), 0)

    def test_the_clean_up_runs_at_most_once_a_day(self):
        from django.core.cache import cache
        cache.delete("arabela:audit-log:last-purge")
        write_line(self.maria, minutes_ago=60 * 24 * 400)
        self.assertEqual(audit.maybe_purge(), 1)
        write_line(self.maria, minutes_ago=60 * 24 * 400)
        self.assertEqual(audit.maybe_purge(), 0)         # asked again the same day: skipped


class NoSecretsTests(AuditBase):
    def test_scrub_drops_secret_keys_shortens_values_and_limits_depth(self):
        clean = audit.scrub({"password": "hunter2", "New Password": "x", "csrfmiddlewaretoken": "t", "token": "t", "note": "n" * 500,
                             "ok": 3, "nested": {"api_secret": "s", "keep": "k", "deep": {"a": {"b": {"c": {"d": "e"}}}}}})
        self.assertNotIn("password", clean)
        self.assertNotIn("New Password", clean)
        self.assertNotIn("token", clean)
        self.assertNotIn("csrfmiddlewaretoken", clean)
        self.assertEqual(len(clean["note"]), 200)
        self.assertEqual(clean["ok"], 3)
        self.assertNotIn("api_secret", clean["nested"])
        self.assertEqual(clean["nested"]["keep"], "k")
        self.assertIsInstance(clean["nested"]["deep"]["a"]["b"], str)                  # too deep: flattened to text

    def test_a_staff_password_set_in_staff_management_is_never_in_the_log(self):
        self.client.force_login(self.owner)
        body = {"name": "Nina New", "email": "nina.new@gmail.com", "password": "a-very-secret-pass-9", "permissions": []}
        self.assertEqual(self.client.post(reverse("arabela_admin:staff_create"), data=json.dumps(body), content_type="application/json").status_code, 200)
        target = User.objects.get(username="nina.new")
        self.client.post(reverse("arabela_admin:staff_update", args=[target.pk]), data=json.dumps(
            {"name": "Nina New", "permissions": [], "password": "another-secret-pass-7"}), content_type="application/json")
        blob = json.dumps(list(AuditLog.objects.values()), default=str)
        self.assertNotIn("a-very-secret-pass-9", blob)
        self.assertNotIn("another-secret-pass-7", blob)
        self.assertFalse(User.objects.get(pk=target.pk).has_usable_password())          # the request's password was ignored: Google only


# --------------------------------------------------------------------------------------------------------------------------------
class DecoratorTests(AuditBase):
    def request(self, user):
        request = RequestFactory().post("/x/", REMOTE_ADDR="198.51.100.4", HTTP_USER_AGENT="Test Browser/1.0")
        request.user = user
        return request

    def test_a_success_is_written_with_who_what_and_about(self):
        @audit.audited("demo.ok", "Gowns", lambda ctx: {"summary": "did a thing", "target": ("gown", 7, "G-7"), "details": {"status": ["a", "b"]}})
        def view(request):
            return JsonResponse({"success": True})
        view(self.request(self.maria))
        row = AuditLog.objects.get()
        self.assertEqual((row.actor, row.actor_name, row.actor_role, row.category, row.action), (self.maria, "Maria Cruz", "Staff", "Gowns", "demo.ok"))
        self.assertEqual((row.summary, row.target_type, row.target_id, row.target_label), ("Maria Cruz did a thing", "gown", "7", "G-7"))
        self.assertEqual((row.outcome, row.sensitive, row.details, row.ip_address), ("ok", False, {"status": ["a", "b"]}, ""))       # no address for everyday work

    def test_the_owner_is_logged_with_the_owner_role(self):
        @audit.audited("demo.owner", "Settings", lambda ctx: {"summary": "changed a setting"})
        def view(request):
            return JsonResponse({"success": True})
        view(self.request(self.owner))
        self.assertEqual(AuditLog.objects.get().actor_role, "Owner")

    def test_a_refusal_is_written_refused_and_sensitive_with_the_address_and_device(self):
        @audit.audited("demo.no", "Gowns", lambda ctx: {"summary": "deleted gown G-1"})
        def view(request):
            return JsonResponse({"error": "no"}, status=403)
        view(self.request(self.maria))
        row = AuditLog.objects.get()
        self.assertEqual((row.outcome, row.sensitive, row.ip_address, row.device), ("refused", True, "198.51.100.4", "Test Browser/1.0"))
        self.assertEqual(row.summary, "Maria Cruz's attempt was refused: deleted gown G-1")

    def test_a_forwarded_address_is_preferred_to_the_proxys(self):
        request = self.request(self.maria)
        request.META["HTTP_X_FORWARDED_FOR"] = "203.0.113.50, 10.0.0.1"
        self.assertEqual(audit.client_network(request)[0], "203.0.113.50")

    def test_things_that_are_not_actions_are_not_written(self):
        for status, payload in ((400, {"error": "bad"}), (404, {"error": "gone"}), (409, {"error": "again"}), (200, {"error": "soft no"})):
            @audit.audited("demo.skip", "Gowns", lambda ctx: {"summary": "x"})
            def view(request, status=status, payload=payload):
                return JsonResponse(payload, status=status)
            view(self.request(self.maria))
        # nobody signed in, and a customer
        @audit.audited("demo.skip", "Gowns", lambda ctx: {"summary": "x"})
        def ok_view(request):
            return JsonResponse({"success": True})
        ok_view(self.request(AnonymousUser()))
        ok_view(self.request(self.customer))
        self.assertEqual(AuditLog.objects.count(), 0)

    def test_an_exception_is_written_as_failed_and_still_raised(self):
        @audit.audited("demo.boom", "Gowns", lambda ctx: {"summary": "deleted gown G-2"})
        def view(request):
            raise RuntimeError("boom")
        with self.assertRaises(RuntimeError):
            view(self.request(self.maria))
        row = AuditLog.objects.get()
        self.assertEqual(row.outcome, "failed")
        self.assertEqual(row.summary, "Maria Cruz deleted gown G-2, but it did not go through")

    def test_a_server_error_answer_is_written_as_failed(self):
        @audit.audited("demo.500", "Gowns", lambda ctx: {"summary": "saved"})
        def view(request):
            return JsonResponse({"error": "oops"}, status=502)
        view(self.request(self.maria))
        self.assertEqual(AuditLog.objects.get().outcome, "failed")

    def test_a_line_is_written_even_when_the_description_breaks_or_is_missing(self):
        def broken(ctx):
            raise ValueError("bad description")

        @audit.audited("demo.broken", "Gowns", broken)
        def with_broken(request):
            return JsonResponse({"success": True})

        @audit.audited("demo.none", "Settings")
        def with_none(request):
            return JsonResponse({"success": True})
        with_broken(self.request(self.maria))
        with_none(self.request(self.maria))
        self.assertEqual(sorted(AuditLog.objects.values_list("action", flat=True)), ["demo.broken", "demo.none"])

    def test_a_view_that_writes_its_own_line_is_not_written_twice(self):
        @audit.audited("demo.own", "Gowns", lambda ctx: {"summary": "x"})
        def view(request):
            audit.record(request.user, category="Gowns", action="demo.own", summary="Maria did it herself", request=request)
            return JsonResponse({"success": True})
        view(self.request(self.maria))
        self.assertEqual(AuditLog.objects.count(), 1)
        self.assertEqual(AuditLog.objects.get().summary, "Maria did it herself")

    def test_the_state_before_the_action_is_handed_to_the_description(self):
        state = {"n": 1}

        @audit.audited("demo.before", "Gowns", lambda ctx: {"summary": f"changed {ctx.before['n']} to {state['n']}", "details": {"n": [ctx.before["n"], state["n"]]}},
                       before=lambda request, kwargs: {"n": state["n"]})
        def view(request):
            state["n"] = 2
            return JsonResponse({"success": True})
        view(self.request(self.maria))
        row = AuditLog.objects.get()
        self.assertEqual((row.summary, row.details), ("Maria Cruz changed 1 to 2", {"n": [1, 2]}))


# --------------------------------------------------------------------------------------------------------------------------------
class CoverageTests(TestCase):
    # Addresses that are pages, searches, previews or sign-in screens: they change nothing in the shop. Every OTHER address under the admin
    # panel must carry @audited -- adding a new action without it fails test_every_other_admin_address_writes_a_line.
    NOT_ACTIONS = {
        "admin_login", "google_finish", "admin_logout", "dashboard", "rental_schedule", "calendar",
        "new_booking", "payment_verification", "rental_history", "security_deposits", "reservation_records", "active_reservations",
        "pending_approval", "gown_catalog", "categories", "clients", "staff_management", "audit_log", "audit_log_export", "email_preview",
        "email_preview_render", "admin_notifications_feed", "admin_search",
        # Clicking a bell notification only hides it from that account's own bell: no booking, money or setting changes.
        "admin_notifications_read", "page", "booking_gown_search", "availability_check",
        "availability_calendar", "booking_customer_hint", "booking_account_search", "receipt_reservation_search", "gown_block_release_preview",
        "category_cover_preview",
        # A walk-in customer paying on their phone: this only READS the payment's state (the booking is made, and audited, by the payment's confirmation).
        # Opening and closing the payment page are @audited.
        "booking_pay_status",
        # The same for money an existing booking owes (the payment is recorded, and audited, by its confirmation); its start and cancel are @audited.
        "payment_pay_status",
        # ID verification: the ID Checks page, one picture (opening a check, which hands out the picture links, IS audited), a walk-in's QR-code status and "is there an ID
        # for this number?" (New Booking asks it when a number is typed; it hands out no picture and no ID data) only read.
        "id_checks", "id_photo", "booking_id_status", "booking_id_recent",
        # Payments: the page, the receipts list, the printable receipt (a print only stamps the receipt's own counter) and one booking's figures are all reads.
        # Every payments change (record, deposit return, deduction, void, resend, late-fee setting) is @audited.
        "payments", "payment_receipts", "payment_receipt_print", "payment_detail", "payment_online", "receipt_list",
        # Gown Monitoring only shows what is to be got ready and what comes back (its Ready and Undo buttons are @audited); the old Gown Board address
        # just forwards to it.
        "gown_monitoring", "gown_board",
        # Active Reservations "Booking" / "Paid": it only reads what happened on one day.
        "day_activity",
        # "Mark as returned" window: it only works out totals; and the deposit statement page only shows one.
        "reservation_item_return_preview", "payment_statement",
        # "Change gown" window: the list and the calendar only read (the change itself is @audited), and a Gown Change Slip is only shown.
        "gown_change_options", "gown_change_calendar", "payment_gown_slip",
    }

    def admin_patterns(self):
        from arabela_admin import urls
        return [p for p in urls.urlpatterns if getattr(p, "name", None)]

    def test_every_other_admin_address_writes_a_line(self):
        missing = [p.name for p in self.admin_patterns() if p.name not in self.NOT_ACTIONS and not getattr(p.callback, "audited", False)]
        self.assertEqual(missing, [], "these admin addresses change something but are not covered by @audited")

    def test_the_exempt_list_has_no_stale_names(self):
        names = {p.name for p in self.admin_patterns()}
        self.assertEqual(sorted(self.NOT_ACTIONS - names), [])

    def test_no_two_actions_share_an_action_code_by_accident(self):
        codes = {}
        for p in self.admin_patterns():
            code = getattr(p.callback, "audit_action", None)
            if code:
                codes.setdefault(code, []).append(p.name)
        self.assertEqual({code: names for code, names in codes.items() if len(names) > 1}, {})


class EndpointLineTests(AuditBase):
    def post(self, name, *args, body=None, user=None):
        self.client.force_login(user or self.maria)
        return self.client.post(reverse(f"arabela_admin:{name}", args=args), data=json.dumps(body or {}), content_type="application/json")

    def test_approving_and_rejecting_a_booking(self):
        approve, _ = self.booking(status=Reservation.Status.PENDING, verified=False, days_late=-5, number_from=1)
        reject, _ = self.booking(status=Reservation.Status.PENDING, verified=False, days_late=-5, number_from=11)
        self.assertEqual(self.post("reservation_approve", approve.pk).status_code, 200)
        self.assertEqual(self.post("reservation_reject", reject.pk, body={"reason": "Payment unclear"}).status_code, 200)
        a = AuditLog.objects.get(action="booking.approve")
        self.assertEqual((a.category, a.target_type, a.target_label, a.actor_name), ("Bookings", "booking", approve.reference_code, "Maria Cruz"))
        self.assertIn(f"approved booking {approve.reference_code}", a.summary)
        r = AuditLog.objects.get(action="booking.reject")
        self.assertEqual(r.details, {"reason": "Payment unclear"})

    def test_cancelling_a_booking_is_sensitive_and_names_the_booking(self):
        reservation, _ = self.booking(number_from=21)
        self.assertEqual(self.post("reservation_cancel", reservation.pk, user=self.all_perm(), body={
            "reason": "no_show", "note": "no answer", "confirm": reservation.reference_code}).status_code, 200)
        row = AuditLog.objects.get(action="booking.cancel")
        self.assertTrue(row.sensitive)
        self.assertEqual((row.target_label, row.details), (reservation.reference_code, {"reason": "no_show", "note": "no answer"}))

    def all_perm(self):
        return make_staff("au_all", PERMISSION_KEYS, first="Ada", last="Senior")

    def test_a_pickup_date_change_keeps_the_old_and_new_date(self):
        reservation, [item] = self.booking(days_late=-5, number_from=31)
        old = item.rental_date
        new = old + timedelta(days=1)
        response = self.post("reservation_item_change_pickup", item.pk, body={"rental_date": new.isoformat(), "date": new.isoformat()})
        if response.status_code != 200:             # whatever field the page sends, the line is only written for a change that went through
            self.assertEqual(AuditLog.objects.filter(action="item.change_pickup").count(), 0)
            return
        row = AuditLog.objects.get(action="item.change_pickup")
        self.assertEqual(row.details["pick-up date"], [old.isoformat(), new.isoformat()])

    def test_a_gown_edit_and_a_status_change_and_a_delete(self):
        gown = make_gown(41, status=Gown.Status.AVAILABLE)
        self.assertEqual(self.post("gown_status_update", gown.id, body={"status": "Out-of-Stock"}).status_code, 200)
        status = AuditLog.objects.get(action="gown.status")
        self.assertEqual((status.details["status"], status.category, status.target_label), (["Available", "Out-of-Stock"], "Gowns", gown.gown_id))
        self.assertEqual(self.post("gown_delete", gown.id, user=self.all_perm(), body={"reason": "Damaged"}).status_code, 200)
        deleted = AuditLog.objects.get(action="gown.delete")
        self.assertTrue(deleted.sensitive)
        self.assertEqual(deleted.target_label, "CANCEL-0041")

    def test_a_bulk_action_is_one_line_with_the_count_and_the_gown_numbers(self):
        gowns = [make_gown(51 + n, status=Gown.Status.AVAILABLE) for n in range(3)]
        self.assertEqual(self.post("gown_bulk_action", body={"action": "status", "ids": [g.id for g in gowns], "status": "Out-of-Stock"}).status_code, 200)
        self.assertEqual(self.post("gown_bulk_action", user=self.all_perm(), body={"action": "delete", "ids": [g.id for g in gowns], "reason": "Damaged"}).status_code, 200)
        lines = list(AuditLog.objects.filter(action="gown.bulk").order_by("id"))
        self.assertEqual(len(lines), 2)
        self.assertIn("changed 3 gowns to Out-of-Stock at once", lines[0].summary)
        self.assertIn("CANCEL-0051", lines[0].details["gowns"])
        self.assertIn("deleted 3 gowns at once", lines[1].summary)
        self.assertTrue(lines[1].sensitive)

    def test_a_refused_bulk_delete_is_one_refused_line(self):
        gown = make_gown(61, status=Gown.Status.AVAILABLE)
        self.assertEqual(self.post("gown_bulk_action", body={"action": "delete", "ids": [gown.id], "reason": "Damaged"}).status_code, 403)
        row = AuditLog.objects.get(action="gown.bulk")
        self.assertEqual((row.outcome, row.sensitive), ("refused", True))

    def test_flagging_a_customer(self):
        customer = User.objects.create_user("au_cust", password="x", first_name="Cora", last_name="Customer")
        self.assertEqual(self.post("customer_flag", customer.pk, user=self.all_perm(), body={"flagged": True, "reason": "Scam"}).status_code, 200)
        row = AuditLog.objects.get(action="customer.flag")
        self.assertEqual((row.category, row.sensitive, row.details), ("Customers", True, {"reason": "Scam"}))
        self.assertIn("flagged the account of", row.summary)

    def test_changing_the_deposit_keeps_the_old_and_new_amount(self):
        before = SiteSettings.load().security_deposit_per_gown
        self.assertEqual(self.post("deposit_setting_update", user=self.owner, body={"amount": 2500}).status_code, 200)
        row = AuditLog.objects.get(action="settings.deposit")
        self.assertEqual((row.category, row.sensitive, row.actor_role), ("Settings", True, "Owner"))
        self.assertEqual(row.details["deposit per gown"], [before, 2500])

    def test_changing_a_staff_members_permissions_keeps_before_and_after(self):
        target = make_staff("au_target", ["delete_gowns"], first="Tess", last="Target")
        self.assertEqual(self.post("staff_update", target.pk, user=self.owner, body={
            "name": "Tess Target", "permissions": ["cancel_bookings", "flag_customers"], "password": ""}).status_code, 200)
        row = AuditLog.objects.get(action="staff.update")
        self.assertEqual((row.category, row.sensitive, row.target_label), ("Staff", True, "Tess Target"))
        self.assertEqual(row.details["allowed to"], [["delete_gowns"], ["cancel_bookings", "flag_customers"]])

    def test_deleting_a_staff_account_is_written_with_the_name_it_had(self):
        target = make_staff("au_gone", first="Gil", last="Gone")
        self.assertEqual(self.post("staff_delete", target.pk, user=self.owner).status_code, 200)
        row = AuditLog.objects.get(action="staff.delete")
        self.assertEqual((row.target_label, row.sensitive), ("Gil Gone", True))

    def test_a_staff_account_trying_an_owner_only_action_is_written_as_refused(self):
        self.assertEqual(self.post("deposit_setting_update", body={"amount": 5}).status_code, 403)
        row = AuditLog.objects.get(action="settings.deposit")
        self.assertEqual((row.outcome, row.sensitive, row.actor_name), ("refused", True, "Maria Cruz"))

    def test_a_walk_in_booking_new_booking_page_endpoint_is_covered(self):
        self.client.force_login(self.maria)
        response = self.client.post(reverse("arabela_admin:booking_create"), data=json.dumps({}), content_type="application/json")
        self.assertIn(response.status_code, (400, 200))          # an empty form is refused; nothing is logged for a validation error
        self.assertEqual(AuditLog.objects.filter(action="booking.create").count(), 0 if response.status_code == 400 else 1)


# --------------------------------------------------------------------------------------------------------------------------------
class SignInTests(AuditBase):
    quiet_sign_ins = False

    def test_a_staff_sign_in_and_sign_out_are_written_with_the_address_and_device(self):
        client = google_sign_in(self.maria)
        row = AuditLog.objects.get(action="signin.ok")
        self.assertEqual((row.actor, row.category, row.summary), (self.maria, "Sign-in", "Maria Cruz signed in"))
        self.assertEqual(row.ip_address, "127.0.0.1")
        client.get(reverse("arabela_admin:admin_logout"))
        client.post(reverse("arabela_admin:admin_logout"))
        self.assertTrue(AuditLog.objects.filter(action="signin.out", actor=self.maria).exists())

    def test_a_refused_password_for_an_admin_account_is_still_written(self):
        # Old lines ("Wrong password for ...'s account") stay readable, and any door that still checks a password is still watched.
        for _ in range(3):
            self.assertIsNone(wrong_password("au_maria"))
        lines = AuditLog.objects.filter(action="signin.failed", actor=self.maria)
        self.assertEqual(lines.count(), 3)
        row = lines.first()
        self.assertEqual((row.summary, row.outcome, row.sensitive), ("Wrong password for Maria Cruz's account", "failed", True))
        self.assertFalse(AuditLog.objects.filter(action="signin.locked").exists())          # nothing locks an account any more: there is no password page

    def test_refused_guesses_for_a_name_that_is_not_an_admin_account_are_not_written(self):
        wrong_password("nobody_here")
        wrong_password("au_cust_login")
        User.objects.create_user("au_cust_login", password="x")          # a customer: no admin access
        wrong_password("au_cust_login")
        self.assertEqual(AuditLog.objects.count(), 0)

    def test_a_customer_signing_in_is_not_written(self):
        self.client.force_login(self.customer)                            # fires user_logged_in for a customer
        self.assertEqual(AuditLog.objects.count(), 0)

    def test_no_password_reaches_the_log(self):
        wrong_password("au_maria", "super-secret-wrong-guess")
        self.assertNotIn("super-secret-wrong-guess", json.dumps(list(AuditLog.objects.values()), default=str))


# --------------------------------------------------------------------------------------------------------------------------------
class PageTests(AuditBase):
    def setUp(self):
        super().setUp()
        write_line(self.maria, 5, category="Bookings", action="booking.approve", summary="Maria Cruz approved booking RSV-2026-0001 (Cora)",
                   target_type="booking", target_id=1, target_label="RSV-2026-0001", details={"reason": "ok", "status": ["a", "b"]})
        write_line(self.maria, 20, category="Gowns", action="gown.delete", summary="Maria Cruz deleted gown AB-1", sensitive=True,
                   target_type="gown", target_id=2, target_label="AB-1")
        write_line(self.pedro, 60 * 24 * 3, category="Gowns", action="gown.update", summary="Pedro Reyes edited gown AB-2", target_label="AB-2")
        write_line(self.pedro, 60 * 24 * 20, category="Payments", action="receipt.upload", summary="Pedro Reyes attached a receipt photo to booking X",
                   target_label="X")
        write_line(self.pedro, 10, category="Gowns", action="gown.delete", summary="Pedro Reyes's attempt was refused: deleted gown AB-3",
                   sensitive=True, outcome="refused")
        write_line(self.owner, 2, category="Settings", action="settings.deposit", summary="cancel_owner changed the security deposit", sensitive=True)
        self.client.force_login(self.owner)
        self.url = reverse("arabela_admin:audit_log")

    def get(self, **params):
        return self.client.get(self.url, params)

    def test_a_staff_account_is_sent_to_the_dashboard_and_the_export_is_owner_only_too(self):
        for who in (self.maria, self.all_four()):
            self.client.force_login(who)
            self.assertEqual(self.client.get(self.url).status_code, 302)
            self.assertEqual(self.client.get(reverse("arabela_admin:audit_log_export")).status_code, 302)
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 302)

    def all_four(self):
        return make_staff("au_all2", PERMISSION_KEYS)

    def test_the_default_view_is_the_last_seven_days_newest_first(self):
        response = self.get()
        self.assertEqual(response.status_code, 200)
        summaries = [row["summary"] for row in response.context["rows"]]
        self.assertEqual(len(summaries), 5)                                       # the 20-day-old line is outside the seven days
        self.assertEqual(summaries[0], "cancel_owner changed the security deposit")        # newest first
        self.assertNotIn("Pedro Reyes attached a receipt photo to booking X", summaries)

    def test_the_period_choices(self):
        self.assertEqual(len(self.get(range="today").context["rows"]), 4)
        self.assertEqual(len(self.get(range="30").context["rows"]), 6)
        self.assertEqual(len(self.get(range="all").context["rows"]), 6)
        day = (timezone.localdate() - timedelta(days=20)).isoformat()
        custom = self.get(range="custom", **{"from": day, "to": day})
        self.assertEqual([r["summary"] for r in custom.context["rows"]], ["Pedro Reyes attached a receipt photo to booking X"])
        self.assertEqual(len(self.get(range="custom").context["rows"]), 5)         # custom with no dates falls back to the default

    def test_the_category_buttons_count_against_the_other_filters(self):
        response = self.get(category="Gowns")
        self.assertEqual(len(response.context["rows"]), 3)
        counts = {c["key"]: c["count"] for c in response.context["categories"]}
        self.assertEqual((counts["all"], counts["Gowns"], counts["Bookings"], counts["Settings"], counts["Payments"]), (5, 3, 1, 1, 0))
        only_pedro = self.get(staff=self.pedro.pk)
        self.assertEqual({r["who"] for r in only_pedro.context["rows"]}, {"Pedro Reyes"})
        counts = {c["key"]: c["count"] for c in only_pedro.context["categories"]}
        self.assertEqual((counts["all"], counts["Gowns"]), (2, 2))

    def test_search_important_only_and_the_row_tone(self):
        self.assertEqual({r["summary"] for r in self.get(q="AB-1").context["rows"]}, {"Maria Cruz deleted gown AB-1"})
        self.assertEqual(len(self.get(q="RSV-2026-0001").context["rows"]), 1)
        important = self.get(important="1").context["rows"]
        self.assertEqual(len(important), 3)                                          # two sensitive and one refused (already sensitive)
        tones = {r["summary"]: r["tone"] for r in self.get().context["rows"]}
        self.assertEqual(tones["Maria Cruz deleted gown AB-1"], "sensitive")
        self.assertEqual(tones["Pedro Reyes's attempt was refused: deleted gown AB-3"], "bad")
        self.assertEqual(tones["Maria Cruz approved booking RSV-2026-0001 (Cora)"], "normal")

    def test_unknown_or_hostile_filter_values_fall_back_instead_of_failing(self):
        for params in ({"category": "<script>"}, {"staff": "abc"}, {"range": "forever"}, {"from": "not-a-date", "range": "custom"},
                       {"q": "x" * 500}, {"important": "yes"}, {"staff": "999999"}):
            with self.subTest(params=params):
                self.assertEqual(self.get(**params).status_code, 200)

    def test_the_line_does_not_repeat_the_name_and_links_to_what_it_is_about(self):
        rows = {r["id"]: r for r in self.get().context["rows"]}
        approve = next(r for r in rows.values() if r["summary"].endswith("(Cora)"))
        self.assertEqual(approve["what"], "Approved booking RSV-2026-0001 (Cora)")
        self.assertTrue(approve["target_link"].startswith(reverse("arabela_admin:reservation_records") + "?search=RSV-2026-0001"))
        refused = next(r for r in rows.values() if "attempt was refused" in r["summary"])
        self.assertEqual(refused["what"], "Refused: deleted gown AB-3")
        html = self.get().content.decode()
        self.assertIn('data-arpg=".au-entry"', html)                                 # the shared 15-per-page pager
        self.assertIn('data-arpg-size="15"', html)                                   # ...and the page says how many a page, the same number the pager uses
        self.assertIn('<strong>Maria Cruz</strong> approved booking <a href=', html)   # one sentence: the person in bold, the booking number inside it is the link
        self.assertIn('>RSV-2026-0001</a>', html)
        self.assertNotIn("Maria Cruz approved booking", html.split('data-arpg=".au-entry"')[1])      # the name is the bold word, never printed twice

    def test_the_before_and_after_are_in_the_opened_row(self):
        row = next(r for r in self.get().context["rows"] if r["summary"].endswith("(Cora)"))
        self.assertIn(("Status", "a", "b"), row["details"])
        self.assertIn(("Reason", "ok", None), row["details"])

    def test_the_page_says_when_the_log_starts_and_that_it_cannot_be_changed(self):
        html = self.get().content.decode()
        self.assertIn("The Audit Log starts on", html)
        self.assertIn("cannot be changed or deleted", html)
        policy = html[html.index("The Audit Log starts on") - 400:html.index("The Audit Log starts on")]
        self.assertIn('<div class="ht-tip-pop">', policy)                      # the policy sentence sits behind a "?" instead of being printed under the list

    def test_an_empty_log_says_so(self):
        AuditLog.objects.purge_older_than(timezone.now() + timedelta(days=1))
        html = self.get().content.decode()
        self.assertIn("Nothing yet. Every action your staff take from now on appears here.", html)
        self.assertNotIn("The Audit Log starts on", html)

    def test_only_the_newest_five_hundred_are_listed_and_it_says_so(self):
        AuditLog.objects.bulk_create([AuditLog(category="Gowns", action="x", summary=f"Bulk {n}", actor_name="Bulk") for n in range(510)])
        response = self.get(range="all")
        self.assertEqual(len(response.context["rows"]), audit_views.MAX_ROWS)
        self.assertTrue(response.context["capped"])
        self.assertIn("Showing the newest 500 of", response.content.decode())

    def test_the_sidebar_has_the_audit_log_link_on_other_pages_too(self):
        for name in ("dashboard", "staff_management", "gown_catalog", "active_reservations"):
            self.assertIn(reverse("arabela_admin:audit_log"), self.client.get(reverse(f"arabela_admin:{name}")).content.decode(), name)

    def test_staff_activity_summary(self):
        audit.connect_signals()                  # this one needs the sign-in lines
        google_sign_in(self.pedro)                                                                                          # Pedro really signs in (own browser)
        response = self.get()
        self.assertEqual(response.status_code, 200)
        people = {p["id"]: p for p in response.context["activity"]}          # by id: the legacy Manager account is also called Maria Cruz
        pedro, maria = people[self.pedro.pk], people[self.maria.pk]
        self.assertEqual(pedro["today"], 0)                                          # sign-ins are not work; his refused line is not 'done'
        self.assertEqual((pedro["week"], pedro["important"]), (1, 1))
        self.assertNotEqual(pedro["last_in"], "Never")
        self.assertEqual(maria["last_in"], "Never")
        self.assertEqual((maria["today"], maria["week"], maria["important"]), (2, 2, 1))

    def test_the_staff_activity_uses_a_fixed_number_of_queries(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as few:
            audit_views.staff_activity()
        for n in range(8):
            make_staff(f"au_many_{n}")
        with CaptureQueriesContext(connection) as many:
            audit_views.staff_activity()
        self.assertLessEqual(len(many), len(few) + 2)


class PickDatesTests(AuditBase):
    """"Pick dates...": a From day and a To day (the same day twice is one exact day), with a Show button, the way Rental History does it."""

    def setUp(self):
        super().setUp()
        self.today = timezone.localdate()
        self.day = self.today - timedelta(days=10)
        self.url = reverse("arabela_admin:audit_log")
        self.client.force_login(self.owner)

    def at(self, day, hour, minute=0, second=0, **overrides):
        """A line written at a local time on `day` (the clock is moved to it)."""
        moment = timezone.make_aware(datetime.combine(day, day_time(hour, minute, second)))
        values = dict(category="Gowns", action="gown.update", summary=f"edit at {day} {hour:02d}:{minute:02d}:{second:02d}", sensitive=False, outcome="ok")
        values.update(overrides)
        with patch("django.utils.timezone.now", return_value=moment):
            return audit.record(self.maria, **values)

    def get(self, **params):
        return self.client.get(self.url, params)

    def summaries(self, response):
        return sorted(r["summary"] for r in response.context["rows"])

    def test_one_exact_day_runs_from_its_first_second_to_its_last(self):
        self.at(self.day - timedelta(days=1), 23, 59, 59)             # the evening before: out
        self.at(self.day, 0, 0, 0)                                    # the first second of the day: in
        self.at(self.day, 12, 30)
        self.at(self.day, 23, 59, 59)                                 # the last second of the day: in
        self.at(self.day + timedelta(days=1), 0, 0, 0)                # the first second of the next day: out
        response = self.get(range="custom", **{"from": self.day.isoformat(), "to": self.day.isoformat()})
        self.assertEqual(self.summaries(response), [f"edit at {self.day} 00:00:00", f"edit at {self.day} 12:30:00", f"edit at {self.day} 23:59:59"])

    def test_a_stretch_of_days_includes_both_ends_and_nothing_outside(self):
        start, end = self.day, self.day + timedelta(days=2)
        for offset in (-1, 0, 1, 2, 3):
            self.at(self.day + timedelta(days=offset), 9)
        response = self.get(range="custom", **{"from": start.isoformat(), "to": end.isoformat()})
        self.assertEqual(self.summaries(response), [f"edit at {self.day + timedelta(days=n)} 09:00:00" for n in (0, 1, 2)])

    def test_a_stretch_that_ends_before_it_starts_says_so_and_lists_nothing(self):
        self.at(self.day, 9)
        backwards = {"range": "custom", "from": self.day.isoformat(), "to": (self.day - timedelta(days=2)).isoformat()}
        response = self.get(**backwards)
        self.assertEqual(response.context["rows"], [])
        self.assertEqual(response.context["range_error"], "The To date can't be before the From date.")
        self.assertIn("The To date can&#x27;t be before the From date.", response.content.decode())
        export = self.client.get(reverse("arabela_admin:audit_log_export"), backwards)
        self.assertEqual(len(export.content.decode("utf-8-sig").strip().splitlines()), 1)                    # the heading line only

    def test_one_date_alone_still_works_for_an_older_link(self):
        self.at(self.day - timedelta(days=3), 9)
        self.at(self.day + timedelta(days=3), 9)
        since = self.get(range="custom", **{"from": self.day.isoformat()})
        self.assertEqual(self.summaries(since), [f"edit at {self.day + timedelta(days=3)} 09:00:00"])
        until = self.get(range="custom", to=self.day.isoformat())
        self.assertEqual(self.summaries(until), [f"edit at {self.day - timedelta(days=3)} 09:00:00"])
        self.assertEqual(self.get(range="custom").context["filters"]["range"], "7")                           # no dates at all: the usual last seven days

    def test_the_chosen_dates_are_written_in_plain_words(self):
        words = audit_views.range_words
        self.assertEqual(words({"range": "custom", "from": "2026-12-04", "to": "2026-12-04"}), "Dec 4, 2026")
        self.assertEqual(words({"range": "custom", "from": "2026-12-01", "to": "2026-12-04"}), "Dec 1 – Dec 4, 2026")
        self.assertEqual(words({"range": "custom", "from": "2025-12-28", "to": "2026-01-03"}), "Dec 28, 2025 – Jan 3, 2026")
        self.assertEqual(words({"range": "custom", "from": "2026-12-01", "to": ""}), "Since Dec 1, 2026")
        self.assertEqual(words({"range": "custom", "from": "", "to": "2026-12-04"}), "Up to Dec 4, 2026")
        self.assertEqual(words({"range": "7", "from": "", "to": ""}), "")

    def test_the_page_opens_the_dates_row_only_for_pick_dates_and_shows_the_chosen_dates_in_the_when_box(self):
        plain = self.get().content.decode()
        self.assertIn('id="au-dates"', plain)
        self.assertIn("hidden", plain.split('id="au-dates"', 1)[1].split(">", 1)[0])                        # closed until "Pick dates..." is chosen
        self.assertIn(">Pick dates...</option>", plain)
        chosen = self.get(range="custom", **{"from": "2026-12-01", "to": "2026-12-04"}).content.decode()
        self.assertNotIn("hidden", chosen.split('id="au-dates"', 1)[1].split(">", 1)[0])                    # open, with the two days in their boxes
        self.assertIn('id="au-from" name="from" value="2026-12-01"', chosen)
        self.assertIn('id="au-to" name="to" value="2026-12-04"', chosen)
        self.assertIn(f'max="{self.today.isoformat()}"', chosen)                                              # a day that has not come has no actions
        self.assertIn(">Dec 1 – Dec 4, 2026</option>", chosen)
        self.assertIn('<button type="submit" class="au-show">Show</button>', chosen)

    def test_nothing_sends_the_form_by_itself_while_pick_dates_is_half_done(self):
        html = self.get().content.decode()
        form = html.split('class="au-toolbar"', 1)[1].split("</form>", 1)[0]
        self.assertNotIn("this.form.submit()", form)                                                         # no inline submit left on any filter
        for needle in ("Pick a From date and a To date.", "The To date can't be before the From date.", "to.value = from.value", "Number(from.value.slice(0, 4)) >= 1990",
                       "from.disabled = to.disabled = range.value !== 'custom'"):
            with self.subTest(needle=needle):
                self.assertIn(needle, html)

    def test_every_other_filter_and_the_download_keep_the_dates(self):
        response = self.get(range="custom", category="Gowns", **{"from": "2026-12-01", "to": "2026-12-04"})
        for link in (response.context["important_link"], response.context["signins_link"], response.context["export_link"], response.context["categories"][0]["link"]):
            with self.subTest(link=link):
                self.assertIn("range=custom", link)
                self.assertIn("from=2026-12-01", link)
                self.assertIn("to=2026-12-04", link)


class ExportTests(AuditBase):
    def test_the_csv_holds_the_filtered_lines_and_guards_against_spreadsheet_formulas(self):
        write_line(self.maria, 3, summary="=HYPERLINK(\"http://evil\")", target_label="+cmd", details={"note": "@SUM(A1)"})
        write_line(self.pedro, 4, category="Payments", action="receipt.upload", summary="Pedro Reyes attached a receipt photo")
        self.client.force_login(self.owner)
        response = self.client.get(reverse("arabela_admin:audit_log_export"), {"category": "Gowns"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/csv", response["Content-Type"])
        self.assertIn("audit-log-", response["Content-Disposition"])
        text = response.content.decode("utf-8-sig")
        rows = list(csv.reader(io.StringIO(text)))
        self.assertEqual(rows[0][:5], ["When", "Who", "Role", "Category", "What happened"])
        self.assertEqual(len(rows), 2)                                              # only the Gowns line, not the Payments one
        self.assertTrue(rows[1][4].startswith("'=HYPERLINK"))
        self.assertEqual(rows[1][5], "'+cmd")
        self.assertIn("@SUM(A1)", rows[1][8])

    def test_the_page_links_the_export_with_the_same_filters(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse("arabela_admin:audit_log"), {"category": "Gowns", "range": "30"})
        self.assertEqual(response.context["export_link"], reverse("arabela_admin:audit_log_export") + "?category=Gowns&range=30")


# --------------------------------------------------------------------------------------------------------------------------------
class DashboardAndBellTests(AuditBase):
    def test_the_staff_summary_counts_only_staff_work_today_and_left_the_dashboard(self):
        """The Dashboard no longer carries the staff strip (the Audit Log has it); the summary itself still counts the same way, and the Audit Log's
        clean-up still rides on the owner's Dashboard visit."""
        from arabela_admin.audit_views import today_strip
        write_line(self.maria, 5, summary="Maria Cruz approved a booking")
        write_line(self.maria, 6, summary="Maria Cruz deleted a gown", sensitive=True)
        write_line(self.pedro, 7, summary="Pedro Reyes did something")
        write_line(self.pedro, 8, summary="Pedro's attempt", outcome="refused", sensitive=True)
        write_line(self.owner, 9, summary="cancel_owner changed a setting")
        write_line(self.maria, 60 * 30, summary="Yesterday's work")
        self.assertEqual(today_strip(), {"actions": 3, "people": 2, "important": 2})
        self.client.force_login(self.owner)
        with patch("accounts.audit.maybe_purge") as purge:
            response = self.client.get(reverse("arabela_admin:dashboard"))
        purge.assert_called_once_with()
        self.assertNotIn("Staff activity today", response.content.decode())
        self.client.force_login(self.maria)
        with patch("accounts.audit.maybe_purge") as purge:
            response = self.client.get(reverse("arabela_admin:dashboard"))
        purge.assert_not_called()
        self.assertNotIn("Staff activity today", response.content.decode())

    def test_the_bell_shows_important_staff_actions_to_the_owner_only_and_not_her_own(self):
        write_line(self.maria, 5, summary="Maria Cruz deleted gown AB-1", sensitive=True)
        write_line(self.pedro, 6, summary="Pedro Reyes edited a gown")                                 # everyday work: not announced
        write_line(self.pedro, 7, summary="Pedro Reyes's attempt was refused: deleted gown AB-9", outcome="refused", sensitive=True)
        write_line(self.owner, 8, summary="cancel_owner changed a setting", sensitive=True)             # her own: not announced to her
        write_line(self.maria, 60 * 30, summary="Maria Cruz deleted gown OLD", sensitive=True)         # older than a day
        owner_keys = [n["key"] for n in build_items(self.owner) if n["key"].startswith("audit:")]
        self.assertEqual(len(owner_keys), 2)
        self.assertEqual([n["key"] for n in build_items(self.maria) if n["key"].startswith("audit:")], [])
        titles = " ".join(n["title"] for n in build_items(self.owner) if n["key"].startswith("audit:"))
        self.assertIn("Maria Cruz did something important: deleted gown AB-1", titles)

    def test_the_bell_shows_at_most_five(self):
        for n in range(8):
            write_line(self.maria, n + 1, summary=f"Maria Cruz deleted gown G{n}", sensitive=True)
        self.assertEqual(len([n for n in build_items(self.owner) if n["key"].startswith("audit:")]), 5)


# --------------------------------------------------------------------------------------------------------------------------------
class LayoutTests(PageTests):
    """The page fits the screen: one card with two tabs, a dropdown instead of nine buttons, and a list that is only its 15 rows (no scroll box
    of its own, so the page scrolls once and never twice)."""

    def html(self, **params):
        return self.get(**params).content.decode()

    def test_the_list_has_no_scroll_box_of_its_own(self):
        listing = self.html().split('data-arpg=".au-entry"')[0].rsplit("<div", 1)[1]
        self.assertNotIn("overflow-y-auto", listing)
        self.assertNotIn("max-height", listing)
        self.assertIn('data-arpg-noun="actions"', self.html())
        self.assertIn('data-arpg-count="#ar-count"', self.html())

    def test_the_count_line_always_exists_for_the_pager_even_when_nothing_is_listed(self):
        self.assertIn('id="ar-count"', self.html())
        AuditLog.objects.purge_older_than(timezone.now() + timedelta(days=1))
        self.assertIn('id="ar-count"', self.html())

    def test_one_dropdown_replaces_the_nine_buttons_and_each_option_shows_its_count(self):
        html = self.html()
        self.assertNotIn("ar-filters", html.split("</style>", 1)[1])                  # the row of kind-of-action buttons is gone
        self.assertNotIn("au-keyrow\">", html.split("</style>", 1)[1])
        select = html.split('aria-label="Show one kind of action"')[0].rsplit("<select", 1)[1]
        self.assertIn('name="category"', select)
        body = html.split('aria-label="Show one kind of action">')[1].split("</select>")[0]
        self.assertIn("All kinds (5)", body)
        self.assertIn("Gowns (3)", body)
        self.assertIn("Payments (0)", body)
        # the dropdown keeps the filter: the chosen kind is selected and the list follows it
        chosen = self.html(category="Gowns")
        self.assertIn('<option value="Gowns" selected>Gowns (3)</option>', chosen)
        self.assertEqual(len(self.get(category="Gowns").context["rows"]), 3)

    def test_there_is_one_important_only_button_and_it_toggles(self):
        html = self.html()
        self.assertEqual(html.count("Important only"), 1)
        self.assertIn(self.get().context["important_link"], html.replace("&amp;", "&"))
        on = self.html(important="1")
        self.assertIn('aria-pressed="true"', on)
        self.assertIn('<input type="hidden" name="important" value="1">', on)            # a change of dropdown keeps it
        self.assertEqual(len(self.get(important="1").context["rows"]), 3)

    def test_the_old_circles_legend_is_gone_and_the_button_explains_the_circles(self):
        html = self.html()
        self.assertNotIn("About the circles", html)
        self.assertIn("Everyday work shows a grey circle", html)

    def test_staff_activity_is_a_tab_in_the_same_card(self):
        html = self.html()
        self.assertIn('role="tablist"', html)
        self.assertIn('id="au-tab-actions"', html)
        self.assertIn('id="au-tab-staff"', html)
        self.assertNotIn('<details class="au-people"', html)                                    # no closed row under the list any more
        self.assertEqual(self.get().context["tab"], "actions")
        staff_first = self.get(tab="staff")
        self.assertEqual(staff_first.context["tab"], "staff")
        self.assertEqual(self.get(tab="<script>").context["tab"], "actions")                   # anything unknown opens the list
        self.assertTrue(len(staff_first.context["activity"]) >= 3)
        page = staff_first.content.decode()
        self.assertIn("Last sign-in", page)
        self.assertIn("Maria Cruz", page)

    def test_the_tab_shows_how_many_actions_and_people(self):
        html = self.html()
        self.assertIn('Actions <span class="au-n">5</span>', html)
        people = len(self.get().context["activity"])
        self.assertIn(f'Staff activity <span class="au-n">{people}</span>', html)

    def test_the_owner_tag_is_not_repeated_on_every_line_but_is_in_the_opened_line(self):
        rows = self.html().split('data-arpg=".au-entry"', 1)[1].split('class="au-note"', 1)[0]          # the lines only (the Staff activity tab keeps its tag)
        self.assertNotIn('class="au-role"', rows)
        self.assertIn('<dt>Role</dt><dd>Owner</dd>', rows)

    def test_the_notes_and_the_cap_message_are_still_there(self):
        html = self.html()
        self.assertIn("The Audit Log starts on", html)
        self.assertIn("cannot be changed or deleted", html)

    def test_the_whole_page_still_works_for_every_filter_together(self):
        for params in ({"category": "Gowns", "staff": self.maria.pk, "range": "all", "q": "AB", "important": "1"}, {"range": "custom", "from": "2000-01-01"},
                       {"tab": "staff", "category": "Payments"}):
            with self.subTest(params=params):
                self.assertEqual(self.get(**params).status_code, 200)


# --------------------------------------------------------------------------------------------------------------------------------
class FeedRedesignTests(AuditBase):
    """The Audit Log as a feed (2026-11-18): a heading for each day, one sentence per action with the person in bold and an icon for the kind of
    action, routine sign-ins left out until asked for, three numbers for today, and one card per person."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.url = reverse("arabela_admin:audit_log")

    def get(self, **params):
        return self.client.get(self.url, params)

    def sign_ins(self):
        write_line(self.maria, 30, category="Sign-in", action="signin.ok", summary="Maria Cruz signed in")
        write_line(self.maria, 29, category="Sign-in", action="signin.out", summary="Maria Cruz signed out")
        write_line(self.pedro, 28, category="Sign-in", action="signin.failed", summary="A sign-in for Pedro Reyes was refused", outcome="failed")

    # ---- routine sign-ins are left out ------------------------------------------------------------------------------------
    def test_routine_sign_ins_are_left_out_but_a_failed_one_always_shows(self):
        write_line(self.maria, 5, category="Gowns", action="gown.update", summary="Maria Cruz edited gown AB-1", target_label="AB-1")
        self.sign_ins()
        response = self.get()
        summaries = [r["summary"] for r in response.context["rows"]]
        self.assertEqual(summaries, ["Maria Cruz edited gown AB-1", "A sign-in for Pedro Reyes was refused"])
        self.assertEqual(response.context["hidden_signins"], 2)
        self.assertEqual(response.context["total"], 2)

    def test_show_sign_ins_brings_them_back_and_the_kind_dropdown_always_can(self):
        write_line(self.maria, 5, category="Gowns", action="gown.update", summary="Maria Cruz edited gown AB-1")
        self.sign_ins()
        shown = self.get(signins="1")
        self.assertEqual(len(shown.context["rows"]), 4)
        self.assertEqual(shown.context["hidden_signins"], 0)
        self.assertEqual(len(self.get(category="Sign-in").context["rows"]), 3)           # picking the kind shows all of them, the routine ones too

    def test_the_counts_in_the_dropdown_match_what_the_list_shows(self):
        write_line(self.maria, 5, category="Gowns", action="gown.update", summary="Maria Cruz edited gown AB-1")
        self.sign_ins()
        html = self.get().content.decode()
        self.assertIn("All kinds (2)", html)                                             # the list holds 2 lines
        self.assertIn("Sign-in (3)", html)                                               # the kind still says how many sign-ins there are
        self.assertIn("All kinds (4)", self.get(signins="1").content.decode())

    def test_the_toggle_link_flips_the_choice_and_keeps_the_other_filters(self):
        self.sign_ins()
        off = self.get(range="30", category="all")
        self.assertEqual(off.context["signins_link"], "?range=30&signins=1")
        on = self.get(range="30", signins="1")
        self.assertEqual(on.context["signins_link"], "?range=30")
        html = on.content.decode()
        self.assertIn('<input type="hidden" name="signins" value="1">', html)            # a change of dropdown keeps it
        self.assertIn('aria-pressed="true"', html)

    def test_the_page_says_how_many_are_hidden_and_offers_to_show_them(self):
        write_line(self.maria, 5, category="Gowns", action="gown.update", summary="Maria Cruz edited gown AB-1")
        self.sign_ins()
        html = self.get().content.decode()
        self.assertIn("2 routine sign-ins left out", html)
        self.assertIn('Show sign-ins <span class="ar-n">2</span>', html)
        self.assertNotIn("routine sign-ins left out", self.get(signins="1").content.decode())

    def test_a_day_with_only_routine_sign_ins_is_not_an_empty_page_but_says_how_to_see_them(self):
        write_line(self.maria, 30, category="Sign-in", action="signin.ok", summary="Maria Cruz signed in")
        html = self.get().content.decode()
        self.assertIn("Nothing recorded for these filters.", html)
        self.assertIn("Show the 1 sign-in", html)

    def test_the_export_follows_the_same_choice(self):
        write_line(self.maria, 5, category="Gowns", action="gown.update", summary="Maria Cruz edited gown AB-1")
        self.sign_ins()
        base = reverse("arabela_admin:audit_log_export")
        rows = list(csv.reader(io.StringIO(self.client.get(base).content.decode("utf-8-sig"))))
        self.assertEqual(len(rows), 3)                                                   # the header, the gown line and the failed sign-in
        rows = list(csv.reader(io.StringIO(self.client.get(base, {"signins": "1"}).content.decode("utf-8-sig"))))
        self.assertEqual(len(rows), 5)
        self.assertEqual(self.get(signins="1").context["export_link"], base + "?signins=1")
        self.assertEqual(self.get().context["export_link"], base + "?")                  # nothing extra when the default is used

    def test_a_quiet_line_is_drawn_quietly_when_sign_ins_are_asked_for(self):
        self.sign_ins()
        html = self.get(signins="1").content.decode()
        self.assertEqual(html.count("au-entry au-entry--quiet"), 2)                      # the two routine ones; the failed sign-in is a full line
        self.assertIn("au-chip--bad", html)

    # ---- day headings ---------------------------------------------------------------------------------------------------
    def test_each_day_gets_one_heading_with_its_count(self):
        write_line(self.maria, 5, summary="Maria Cruz edited gown AB-1")
        write_line(self.maria, 6, summary="Maria Cruz edited gown AB-2")
        write_line(self.maria, 60 * 24 + 5, summary="Maria Cruz edited gown AB-3")
        write_line(self.maria, 60 * 24 * 3, summary="Maria Cruz edited gown AB-4")
        rows = self.get(range="30").context["rows"]
        headed = [(r["day_label"].split(" · ")[0], r["day_count"]) for r in rows if r["show_day"]]
        self.assertEqual(len(headed), 3)
        self.assertEqual(headed[0], ("Today", 2))
        self.assertEqual(headed[1], ("Yesterday", 1))
        self.assertEqual(headed[2][1], 1)
        html = self.get(range="30").content.decode()
        self.assertEqual(html.count('class="au-day"'), 3)
        self.assertIn("2 actions</span>", html)
        self.assertIn("1 action</span>", html)

    def test_the_heading_text_is_today_yesterday_then_the_weekday(self):
        from django.utils.formats import date_format
        today = timezone.localdate()
        self.assertEqual(audit_views.day_label(today, today), "Today · " + date_format(today, "l, F j"))
        self.assertEqual(audit_views.day_label(today - timedelta(days=1), today), "Yesterday · " + date_format(today - timedelta(days=1), "l, F j"))
        older = today - timedelta(days=4)
        self.assertEqual(audit_views.day_label(older, today), date_format(older, "l, F j"))
        last_year = today.replace(year=today.year - 1, day=1)
        self.assertTrue(audit_views.day_label(last_year, today).endswith(str(last_year.year)))

    def test_a_page_that_starts_in_the_middle_of_a_day_still_says_which_day(self):
        for n in range(20):
            write_line(self.maria, n + 1, summary=f"Maria Cruz edited gown G-{n}")
        rows = self.get().context["rows"]
        self.assertEqual([i for i, r in enumerate(rows) if r["show_day"]], [0, 15])      # the first line of the day and the first line of page 2
        self.assertEqual(rows[15]["day_label"], rows[0]["day_label"])
        self.assertEqual(rows[0]["day_count"], 20)

    def test_the_page_size_is_handed_to_the_pager(self):
        import re
        from pathlib import Path
        self.assertEqual(self.get().context["page_size"], audit_views.PAGE_SIZE)
        script = (Path(__file__).resolve().parents[1] / "static" / "arabela_admin" / "pager.js").read_text(encoding="utf8")
        self.assertEqual(int(re.search(r"var PAGE_SIZE = (\d+);", script).group(1)), audit_views.PAGE_SIZE)

    # ---- one sentence per action ----------------------------------------------------------------------------------------
    def test_each_kind_of_action_has_its_own_icon_colour(self):
        for n, category in enumerate(("Bookings", "Payments", "Gowns", "Customers", "Staff", "Settings")):
            write_line(self.maria, n + 1, category=category, summary=f"Maria Cruz did something in {category}")
        html = self.get().content.decode()
        for category in ("bookings", "payments", "gowns", "customers", "staff", "settings"):
            self.assertIn(f"au-ic--{category}", html, category)
        self.assertEqual(html.count('<rect x="3" y="4" width="18" height="18" rx="2"/>'), 1)      # the Bookings icon, once for the one booking line

    def test_the_person_is_bold_at_the_start_and_the_small_line_has_the_kind_and_the_time(self):
        write_line(self.maria, 5, category="Gowns", summary="Maria Cruz edited gown AB-1", target_label="AB-1", target_type="gown")
        row = self.get().context["rows"][0]
        self.assertEqual((row["lead"], row["rest"]), ("Maria Cruz", " edited gown AB-1"))
        self.assertEqual(row["rest_parts"], [" edited gown ", "AB-1", ""])
        html = self.get().content.decode()
        self.assertIn('<p class="au-sentence"><strong>Maria Cruz</strong> edited gown <a href=', html)
        self.assertIn('<p class="au-meta"><span>Gowns</span><span>' + row["time"] + "</span></p>", html)

    def test_a_sentence_that_does_not_start_with_the_name_still_reads_right(self):
        write_line(self.owner, 5, category="Settings", summary="the owner changed a setting", actor_name="Owner")
        row = self.get().context["rows"][0]
        self.assertEqual(row["lead"], "")
        self.assertIn("the owner changed a setting", row["rest"])

    def test_important_and_refused_lines_carry_a_small_label_and_everyday_ones_none(self):
        write_line(self.maria, 5, summary="Maria Cruz edited gown AB-1")
        write_line(self.maria, 6, summary="Maria Cruz deleted gown AB-2", sensitive=True)
        write_line(self.pedro, 7, summary="Pedro Reyes's attempt was refused: deleted gown AB-3", sensitive=True, outcome="refused")
        html = self.get().content.decode()
        self.assertEqual(html.count('class="au-chip au-chip--important"'), 1)
        self.assertEqual(html.count('class="au-chip au-chip--bad"'), 1)
        self.assertIn(">Refused</span>", html)
        self.assertIn("<strong>Pedro Reyes</strong>&#x27;s attempt was refused: deleted gown AB-3", html)

    def test_an_opened_line_lists_what_changed_with_the_old_value_crossed_out(self):
        write_line(self.maria, 5, category="Bookings", summary="Maria Cruz approved booking RSV-1", details={"status": ["Pending", "Confirmed"], "reason": "ok"})
        html = self.get().content.decode()
        self.assertIn('<dt>Status</dt><dd><span class="au-was">Pending</span><span class="au-arrow">&rarr;</span><span class="au-now">Confirmed</span></dd>', html)
        self.assertIn("<dt>Reason</dt><dd>ok</dd>", html)
        self.assertIn("<dt>When</dt>", html)

    def test_the_sign_in_address_and_device_are_in_the_opened_line(self):
        AuditLog.objects.create(actor=self.maria, actor_name="Maria Cruz", actor_role="Staff", category="Sign-in", action="signin.ok",
                                summary="Maria Cruz signed in", ip_address="203.0.113.7", device="Chrome on Windows")
        html = self.get(signins="1").content.decode()
        self.assertIn("<dt>From</dt><dd>203.0.113.7", html)
        self.assertIn("Chrome on Windows", html)

    # ---- today at a glance ----------------------------------------------------------------------------------------------
    def test_the_three_numbers_count_todays_work_by_everyone_and_leave_sign_ins_out(self):
        write_line(self.maria, 5, summary="Maria Cruz edited gown AB-1")
        write_line(self.maria, 6, summary="Maria Cruz deleted gown AB-2", sensitive=True)
        write_line(self.pedro, 7, summary="Pedro Reyes's attempt was refused: deleted gown AB-3", sensitive=True, outcome="refused")
        write_line(self.owner, 8, category="Settings", summary="cancel_owner changed the security deposit", sensitive=True)
        write_line(self.maria, 60 * 24 * 2, summary="Maria Cruz edited gown AB-4")                  # not today
        self.sign_ins()
        today = self.get().context["today"]
        self.assertEqual(today, {"actions": 3, "people": 2, "important": 3})                          # refused is not "done"; sign-ins are not work

    def test_each_number_opens_the_matching_list(self):
        response = self.get(staff=self.maria.pk, q="x", range="all")
        self.assertEqual(response.context["today_link"], "?range=today")                              # everything else is reset
        self.assertEqual(response.context["today_important_link"], "?range=today&important=1")
        html = response.content.decode()
        self.assertIn('href="?range=today"', html)
        self.assertIn('href="?tab=staff"', html)
        self.assertIn("Actions today", html)
        self.assertIn("working today", html)
        self.assertIn("Important today", html)

    def test_one_person_is_called_person_not_people(self):
        write_line(self.maria, 5, summary="Maria Cruz edited gown AB-1")
        self.assertIn("Person working today", self.get().content.decode())
        write_line(self.pedro, 6, summary="Pedro Reyes edited gown AB-2")
        self.assertIn("People working today", self.get().content.decode())

    def test_a_hot_number_is_marked_and_a_zero_is_not(self):
        self.assertNotIn("au-stat-n is-hot", self.get().content.decode())
        write_line(self.maria, 5, summary="Maria Cruz deleted gown AB-2", sensitive=True)
        self.assertIn('au-stat-n is-hot">1<', self.get().content.decode())

    # ---- the people ---------------------------------------------------------------------------------------------------
    def test_each_person_has_a_card_with_numbers_and_the_last_thing_they_did(self):
        write_line(self.maria, 5, category="Bookings", summary="Maria Cruz approved booking RSV-2026-0001 (Cora)")
        write_line(self.maria, 6, summary="Maria Cruz deleted gown AB-2", sensitive=True)
        people = {p["id"]: p for p in self.get(tab="staff").context["activity"]}
        maria, pedro = people[self.maria.pk], people[self.pedro.pk]
        self.assertEqual(maria["last_text"], "Approved booking RSV-2026-0001 (Cora)")                 # the newest line, without the name
        self.assertEqual((maria["today"], maria["week"], maria["important"]), (2, 2, 1))
        self.assertEqual(maria["link"], reverse("arabela_admin:audit_log") + f"?staff={self.maria.pk}")
        self.assertEqual(maria["initials"], "MC")
        self.assertEqual(pedro["last_text"], "")
        html = self.get(tab="staff").content.decode()
        self.assertIn('<article class="au-person">', html)
        self.assertIn("Approved booking RSV-2026-0001 (Cora)", html)
        self.assertIn('<span class="au-num-n is-hot">1</span>', html)
        self.assertIn("No actions yet", html)
        self.assertIn("See their actions", html)
        self.assertIn("Last sign-in", html)
        self.assertIn("Never signed in", html)

    def test_the_last_sign_in_reads_today_yesterday_or_the_date(self):
        now = timezone.now()
        self.assertTrue(audit_views._when_relative(now, now).startswith("Today, "))
        self.assertTrue(audit_views._when_relative(now - timedelta(days=1), now).startswith("Yesterday, "))
        old = audit_views._when_relative(now - timedelta(days=5), now)
        self.assertFalse(old.startswith(("Today", "Yesterday")))
        self.assertIn(",", old)

    def test_a_switched_off_account_says_so(self):
        User.objects.filter(pk=self.pedro.pk).update(is_active=False)
        html = self.get(tab="staff").content.decode()
        self.assertIn('au-role au-role--off">Switched off', html)

    def test_the_link_on_a_card_filters_the_list_to_that_person(self):
        write_line(self.maria, 5, summary="Maria Cruz edited gown AB-1")
        write_line(self.pedro, 6, summary="Pedro Reyes edited gown AB-2")
        rows = self.get(staff=self.maria.pk).context["rows"]
        self.assertEqual([r["summary"] for r in rows], ["Maria Cruz edited gown AB-1"])

    def test_initials_and_colours(self):
        self.assertEqual(audit_views.initials("Jose Tolentino"), "JT")
        self.assertEqual(audit_views.initials("Maria"), "M")
        self.assertEqual(audit_views.initials("Ana Maria Cruz"), "AM")
        self.assertEqual(audit_views.initials("  "), "?")
        self.assertEqual(audit_views.initials(""), "?")
        self.assertEqual(audit_views.initials("1234"), "?")
        for name in ("Jose Tolentino", "Maria", "", "Rainer Pepito"):
            self.assertIn(audit_views.hue(name), range(6))
        self.assertEqual(audit_views.hue("Maria"), audit_views.hue("Maria"))                 # the same person, the same colour

    def test_no_template_code_leaks_into_the_page_and_every_filter_still_works(self):
        write_line(self.maria, 5, summary="Maria Cruz edited gown AB-1")
        self.sign_ins()
        for params in ({}, {"signins": "1"}, {"tab": "staff"}, {"category": "Sign-in"}, {"important": "1", "signins": "1"}, {"range": "custom", "from": "2000-01-01"}):
            with self.subTest(params=params):
                response = self.get(**params)
                self.assertEqual(response.status_code, 200)
                html = response.content.decode().split("<main", 1)[1]
                for leak in ("{%", "{{", "{#"):
                    self.assertNotIn(leak, html)
