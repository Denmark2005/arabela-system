import base64
import hashlib
import os
import re
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import wraps

from django.conf import settings
from django.contrib.auth import login, logout, get_user_model
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.validators import URLValidator
from django.core.paginator import Paginator
from django.db import DataError, DatabaseError, IntegrityError, transaction
from django.db.models import Q, Count, Prefetch
from django.shortcuts import redirect, render
from django.http import Http404, HttpResponse, JsonResponse
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.formats import date_format
from django.utils.http import content_disposition_header, urlencode
from django.views.decorators.cache import never_cache
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_http_methods
import json
import logging

from accounts import audit as audit_log
from accounts import admin_google
from accounts.audit import audited
from accounts.models import CustomerMessage, UserProfile
from accounts.roles import (
    PERMISSIONS, PERMISSION_KEYS, PRESETS, RECEIPT_UNDO_MINUTES, can, granted_permissions, join_permissions,
    parse_permissions, permission_message, profile_of, staff_display_name,
)
from accounts.services import CANCELLATION_FLAG_THRESHOLD, clear_proof_block, record_rejected_proof
from arabela_admin import active_booking_view, audit_describe, booking_summary, dashboard_money, gown_inventory, gown_photo, gown_return, release_log, rental_history, rental_report
from arabela_admin.date_request_views import request_row as date_request_row
from gowns import availability, deposit, design_details, gcash_numbers, view_fit
from gowns import photos as gown_photos
from gowns.models import (
    COOLDOWN_DAYS,
    EXTRA_SMALL_CATEGORY,
    CategoryCover,
    CustomCategory,
    DEFAULT_CATEGORY_TAG_COLORS,
    GOWN_COLOR_PRESETS,
    Gown,
    GownRemoval,
    GownUnavailability,
    SiteSettings,
    TAG_COLOR_HEX,
    HiddenCategory,
    TAG_COLOR_PALETTE,
    all_category_names,
    custom_category_names,
    hidden_category_names,
    resolve_tag_colors,
    visible_builtin_names,
)
from reservations import cancel_requests as reservation_cancel_requests
from reservations import date_changes, date_requests, gateway
from reservations import didit as reservation_didit
from reservations import identity as reservation_identity
from reservations import cancellation as reservation_cancellation
from reservations import ledger as reservation_ledger
from reservations import payments as reservation_payments
from reservations import owner_check as reservation_owner_check
from reservations import reminders as reservation_reminders
from reservations import timeline as reservation_timeline
from reservations import marks as reservation_marks
from reservations import not_returned, pickup_rules
from reservations.models import DateChangeRequest, Deduction, Payment, ProofRejection, Reservation, ReceiptRecord, ReservationItem, ReservationStatusEvent

User = get_user_model()


def _is_admin_staff(request):
    return request.user.is_authenticated and (request.user.is_staff or request.user.is_superuser)


def _require_admin_staff(view_func):
    """Redirects to the admin login page instead of silently rendering the panel for a
    session that isn't actually staff -- the header always shows a fixed placeholder
    name regardless of who's logged in, so without this gate a signed-out/expired
    session can browse the whole panel looking authenticated, then get a confusing
    'Unauthorized' only once a real action (like Verify) is attempted."""
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not _is_admin_staff(request):
            return redirect("arabela_admin:admin_login")
        return view_func(request, *args, **kwargs)
    return wrapper


def _is_owner(request):
    """Owner = the shop owner, who has full panel access (incl. Staff Management and
    business settings). A superuser is always an owner; otherwise the OWNER role on
    their profile decides. Staff/Manager accounts are everyone else with panel access."""
    user = request.user
    if not (user.is_authenticated and (user.is_staff or user.is_superuser)):
        return False
    if user.is_superuser:
        return True
    profile = profile_of(user)
    return bool(profile and profile.role == UserProfile.Role.OWNER)


def _can(request, key):
    """True when the signed-in account may do the sensitive action `key` (accounts.roles.PERMISSIONS): the owner always, a Staff
    account only when the owner allowed it. The rule lives in accounts.roles, which the templates' hidden buttons use too
    (`admin_perms`), so the two can never disagree."""
    return can(request.user, key)


def _permission_error(request, key):
    """None when this request may do the sensitive action `key`; else the JSON refusal to return -- 401 when nobody admin is signed
    in, 403 "You don't have permission to ..." for a Staff account the owner has not allowed (the button is hidden for them, so this
    is only reached by a forced request). A refusal is written to the Audit Log by the @audited decorator on the view."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    if not _can(request, key):
        return JsonResponse({"error": permission_message(key)}, status=403)
    return None


RECEIPTS_COMPLETE_MESSAGE = (
    "This booking already has all its receipts. To fix a wrong photo, open the booking in All Bookings, open the photo and use Replace."
)
RECEIPT_DELETE_REFUSED_MESSAGE = (
    "You can delete a receipt photo you attached in the last 15 minutes. After that, ask the owner to delete it "
    "or to allow you to delete receipt photos. To fix a wrong picture, use Replace."
)


def _receipts_prefetch(path="receipt_records"):
    """Prefetch a booking's shop receipts together with the staff member who attached each one, in one query: the proof windows
    show "by <name>" for every receipt (Reservation.receipt_proofs), and this keeps that from costing a query per receipt."""
    return Prefetch(path, queryset=ReceiptRecord.objects.select_related("uploaded_by"))


def _require_owner(view_func):
    """Owner-only gate. Page (GET) views redirect a non-owner staffer to the dashboard;
    API (POST) views return 403 JSON so the front-end can surface a clean error. The
    branch keys off the request method, matching how the existing panel splits page
    renders from fetch() endpoints."""
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not _is_owner(request):
            if not _is_admin_staff(request):
                return redirect("arabela_admin:admin_login")
            if request.method == "POST":
                return JsonResponse({"error": "Only the owner can do that."}, status=403)
            return redirect("arabela_admin:dashboard")
        return view_func(request, *args, **kwargs)
    return wrapper


def _attach_duplicate_codes(rows):
    """Set `qv_dup` on every row: the reference codes of OTHER bookings that carry the same GCash number, exactly what
    Reservation.gcash_duplicate_codes says -- but for ALL the rows in ONE query, where that property asks the database once per row."""
    def numbers(row):
        return {n for n in (row.gcash_reference, row.proof_typed_reference) if n}

    wanted = set().union(*(numbers(r) for r in rows)) if rows else set()
    others = []
    if wanted:
        others = list(
            Reservation.objects.filter(Q(gcash_reference__in=wanted) | Q(proof_typed_reference__in=wanted))
            .order_by("created_at").values_list("id", "reference_code", "gcash_reference", "proof_typed_reference")
        )
    for row in rows:
        mine = numbers(row)
        row.qv_dup = ", ".join(code for pk, code, read, typed in others if pk != row.pk and mine & {read, typed})


def _overview(what, build, fallback):
    """One part of the Dashboard's overview: if it fails it is left out (and logged), it never costs staff their dashboard."""
    try:
        return build()
    except Exception:
        logging.getLogger(__name__).exception("Dashboard: %s could not be built", what)
        return fallback


def _period_figures(period, today, *, owner, see_income):
    """(income, reservations, transactions) of the dates chosen under "By date". Earnings only for who may see them ("See rental income");
    nothing at all while the chosen dates are not valid yet. The full Dashboard and the small answer below draw from this one place."""
    from arabela_admin import dashboard_period
    income = period_bookings = transactions = None
    if not period.error:
        if see_income:
            income = _overview("the rental income", lambda: dashboard_period.income(period, today), None)
        period_bookings = _overview("the reservations", lambda: dashboard_period.reservations(period), None)
        transactions = _overview("the transactions", lambda: dashboard_period.transactions(period, owner=owner), None)
    return income, period_bookings, transactions


def _dashboard_period_part(request):
    """Only the "By date" boxes and payments, for the buttons under them (?part=period): a few questions instead of the whole Dashboard's, and no
    shared page parts. The two pieces of markup are the very files the full page draws (partials/dashboard_period_*.html), as JSON for the page's
    script to put in place."""
    from arabela_admin import dashboard_period
    today = timezone.localdate()
    owner = _is_owner(request)
    see_income = _can(request, "see_income")
    period = dashboard_period.read(request.GET, today)
    income, period_bookings, transactions = _period_figures(period, today, owner=owner, see_income=see_income)
    context = {
        "period": period, "period_title": dashboard_period.title(period), "period_tag": "Custom dates" if period.error else period.tag,
        "see_income": see_income, "income": income, "period_bookings": period_bookings, "transactions": transactions,
    }
    return JsonResponse({
        "figures": render_to_string("arabela_admin/partials/dashboard_period_figures.html", context),
        "transactions": render_to_string("arabela_admin/partials/dashboard_period_transactions.html", context),
    })


@_require_admin_staff
def dashboard_view(request):
    if request.GET.get("part") == "period":
        return _dashboard_period_part(request)
    # The shop's stand-in for a nightly cron job. This project has no scheduler, so the
    # once-a-day pick-up/return reminder sweep rides on the one page staff open every
    # day anyway. ReminderRun claims the day atomically, so repeated loads (and two
    # staff loading at once) cost nothing after the first.
    #
    # Wrapped because a reminder is a courtesy and the dashboard is the shop's control
    # panel: if messaging customers ever fails, staff must still get their dashboard.
    try:
        reservation_reminders.run_daily_sweep_if_due()
        date_requests.expire_due()              # unpaid date change requests whose time ran out
    except Exception:
        pass
    # The ID pictures' clean-up (30 days after the customer's last return) rides on the same visit. It runs at most once an hour per server process,
    # and the same rule: if it ever fails, staff still get their dashboard.
    try:
        reservation_identity.run_cleanup_if_due()
    except Exception:
        pass

    # Quick Verify lists only the latest few however many are waiting (a short fixed list never crowds the page); `pending_total` is the real
    # number waiting, for the "N waiting" count and "Showing the latest 5 of N".
    quick_verify_reservations = reservation_owner_check.annotate_waiting(
        Reservation.objects.filter(status=Reservation.Status.PENDING)
        .select_related("customer__profile")
        .prefetch_related(_receipts_prefetch(), "payments", "items")
        .order_by("-created_at")[:5]
    )
    # The booking's first pick-up and last return, for the table's Pick-up / Return columns (the same window Active Reservations and
    # All Bookings show). Read from the items prefetched above, so it costs no query per row.
    for booking in quick_verify_reservations:
        booking.qv_pickup, booking.qv_return = _reservation_window(list(booking.items.all()))
        # What the booked days outside the free days take out of the deposit (free-days bookings), said under the return day.
        booking.qv_extra = sum((i.extra_days_fee for i in booking.items.all() if i.stage != ReservationItem.Stage.CANCELLED), Decimal("0"))
    _attach_duplicate_codes(quick_verify_reservations)
    pending_total = Reservation.objects.filter(status=Reservation.Status.PENDING).count()

    # Every figure here is counted the SAME way as the page it links to, so the
    # dashboard can never contradict the detail page a staffer clicks through to --
    # active rentals uses _SCHEDULED_STATUSES (as Active Reservations does), the gown
    # tallies mirror gown_catalog_view, and customers exclude staff/superusers exactly
    # as clients_view does. These replaced hardcoded demo figures (286 / 5,359) that
    # disagreed with the real data by two orders of magnitude.
    # Gown Inventory tile: the SAME figures as Gown Catalog's stat row (Total / Available / Reserved / Blocked / Out-of-Stock),
    # worked out by the one rule in gown_inventory.py so every gown is in exactly one box and the boxes add up to the total.
    # A gown blocked by two back-to-back blocks is still one gown (the ids are a set).
    today = timezone.localdate()
    inventory = gown_inventory.split(
        Gown.objects.values_list("id", "status"),
        GownUnavailability.objects.filter(start_date__lte=today, end_date__gte=today).values_list("gown_id", flat=True),
    )
    gown_total = inventory["total"]

    # The Audit Log's clean-up of old lines rides on the owner's visit (the staff summary that used to sit here lives in the Audit Log itself).
    if _is_owner(request):
        from accounts import audit
        try:
            audit.maybe_purge()
        except Exception:
            logging.getLogger(__name__).exception("Dashboard: the audit clean-up failed")

    # The money and today's counts. It is only an overview, so each part that fails is left out (and logged) -- it never costs staff their dashboard.
    def overview(what, build, fallback):
        try:
            return build()
        except Exception:
            logging.getLogger(__name__).exception("Dashboard: %s could not be built", what)
            return fallback

    # Both read this module's own rules (what Active Reservations counts), so they are brought in here and not at the top.
    from arabela_admin import dashboard_period, dashboard_today

    today_work = overview("today's boxes", lambda: dashboard_today.build(today), None)
    shop_today = overview("today's counts", lambda: dashboard_money.shop_today(today), None)
    # "By date": Rental Income, the reservations and the transactions of the dates chosen (?period=). Earnings only for who may see them ("See rental
    # income"); everyone else gets today's money by how it was paid, for the cash count, and no totals of other dates.
    owner = _is_owner(request)
    see_income = _can(request, "see_income")
    period = dashboard_period.read(request.GET, today)
    income, period_bookings, transactions = _period_figures(period, today, owner=owner, see_income=see_income)
    today_money = None if see_income else overview("today's money", lambda: dashboard_money.today_money(today), None)
    deposits_held = overview("the deposits held", lambda: _deposits_held(today), None)
    now_local = timezone.localtime()

    return render(
        request,
        "arabela_admin/dashboard.html",
        {
            # The greeting changes by itself with the shop's clock (the page's own script); the server draws the right one first so nothing flickers.
            "greeting": dashboard_money.greeting(now_local.hour),
            "today_long": f"{today:%A}, {today:%B} {today.day}, {today.year}",
            "shop_time_zone": settings.TIME_ZONE,
            "alerts": dashboard_money.alerts(shop_today),
            "today_work": today_work,
            "period": period,
            "period_choices": dashboard_period.choices(period, today),
            "period_title": dashboard_period.title(period),
            "period_tag": "Custom dates" if period.error else period.tag,
            "custom_from": dashboard_period.custom_from(period, today),
            "custom_to": dashboard_period.custom_to(period, today),
            "see_income": see_income,
            "income": income,
            "period_bookings": period_bookings,
            "transactions": transactions,
            "today_money": today_money,
            "deposits_held": deposits_held,
            "shop_today": shop_today,
            "quick_verify_reservations": quick_verify_reservations,
            "quick_verify_count": len(quick_verify_reservations),
            # The owner's own Approve is never held back (it counts as her confirming the payment); everyone else waits for her Received.
            "viewer_is_owner": _is_owner(request),
            "pending_total": pending_total,
            "registered_customers": User.objects.filter(
                is_staff=False, is_superuser=False
            ).count(),
            # Bookings still in progress: approved, with at least one gown that is waiting for pick-up, out, or late.
            # A booking's status stays "Confirmed" forever, so counting the status alone also counted every finished
            # rental and the number only ever grew. (Active Reservations still lists finished ones, labelled Completed.)
            "active_rentals": Reservation.objects.filter(
                status__in=_SCHEDULED_STATUSES,
                items__stage__in=[s for s in ReservationItem.Stage.values if s not in ReservationItem.FINISHED_STAGES],
            ).distinct().count(),
            "gown_total": gown_total,
            "gown_available": inventory["available"],
            "gown_reserved": inventory["reserved"],
            "gown_blocked": inventory["blocked"],
            "gown_out_of_stock": inventory["out_of_stock"],
            # Drives the empty-state call to action: with no gowns the shop cannot take
            # a real booking at all, so it is the single most important thing to surface.
            "catalog_is_empty": gown_total == 0,
        },
    )


# Statuses that represent a live booking shown on the calendar / active list.
_SCHEDULED_STATUSES = [
    Reservation.Status.CONFIRMED,
    Reservation.Status.ACTIVE,
    Reservation.Status.OVERDUE,
]


# Bookings that never became an actual rental, so they must not be counted as one.
# Everything else (Pending/Confirmed/Active/Returned/Overdue) is a real booking that
# occupies a gown. Deliberately the same rule gowns.views._blocked_dates_for_category
# applies, so availability, the Monthly Rentals chart and Rental History all agree on
# what counts -- if these ever diverge the numbers on those three screens contradict.
_NON_RENTAL_STATUSES = [
    Reservation.Status.REJECTED,
    Reservation.Status.CANCELLED,
]


# Colour name -> actual rendered colour is fixed by the compiled CSS
# (event-fc-color.fc-bg-* rules in style.css / calendar.html's style block), NOT by the
# label -- fc-bg-danger renders red and fc-bg-warning renders amber. So Pick-up=Warning
# (amber), Reserved=Success (green), Return=Primary (blue), Overdue=Danger (red).


_STAGE_COLOR = {
    "Pick-up": "Warning",    # amber
    "Reserved": "Success",   # green
    "Return": "Primary",     # blue
    "Overdue": "Danger",     # red
}


def _event_date(item):
    """The customer's event/reserved day -- see ReservationItem.effective_event_date,
    the one shared definition (the customer's own order page reads it too)."""
    return item.effective_event_date


def _overdue_date(item):
    """The day the Overdue status marks. Defaults to the return date for any legacy row
    that has no explicit overdue date."""
    return item.overdue_date or item.return_date


def _original_event_date(item):
    """The event day the customer actually chose at checkout, recovered rather than
    stored directly -- nothing freezes it the way original_rental_date/original_return_date
    freeze the pick-up/return window (see reservations/models.py). Recovered from
    original_return_date - 2, mirroring products.html's own restoreSelectionFrom, which
    recovers the same day the same way for the exact reason given there: return is always
    exactly event + 2, whereas pick-up sometimes gets clamped to today for a booking made
    less than 2 days out (see clampedPickup), so only return round-trips reliably. Falls
    back to the current effective event date for the rare legacy row missing that field.
    A free-days booking (the customer chose the event, the pick-up and the return) keeps its
    first event exactly: 2 days before its free return day."""
    if item.uses_free_days:
        return item.free_return_date - timedelta(days=2)
    if item.original_return_date:
        return item.original_return_date - timedelta(days=2)
    return _event_date(item)


def _span_event(item):
    """The event day as the calendar markers use it: kept inside the booking's own days (pick-up .. return). The event stays the customer's own day on every
    page, but once staff move the pick-up later than that day the markers must not be painted on days before the gown was even collected."""
    event = _event_date(item)
    return min(max(event, item.rental_date), item.return_date) if item.return_date else max(event, item.rental_date)


def _pickup_span(item):
    rental, event = item.rental_date, _span_event(item)
    end_incl = max(rental, event - timedelta(days=1))
    return rental, end_incl


def _reserved_span(item):
    event = _span_event(item)
    return event, event


def _return_span(item):
    event, ret = _span_event(item), item.return_date
    start = min(ret, event + timedelta(days=1))
    end_incl = ret
    if end_incl < start:
        start = end_incl = ret
    return start, end_incl


def _overdue_span(item):
    """Red from the day after the return date up to today -- it grows by itself each day
    the gown is still out."""
    start = item.return_date + timedelta(days=1)
    return start, max(start, timezone.localdate())


def _effective_stage(item, today=None):
    """The stage staff should SEE. Overdue is never chosen by hand: a gown that is out
    (Reserved) and whose return date has passed is Overdue, and one marked Overdue before
    its return date has passed is simply still out. Pick-up / Returned are unchanged."""
    today = today or timezone.localdate()
    if item.stage in (ReservationItem.Stage.RESERVED, ReservationItem.Stage.OVERDUE):
        if today > item.return_date:
            return ReservationItem.Stage.OVERDUE
        return ReservationItem.Stage.RESERVED
    return item.stage


def _stage_segments(item):
    """Which marker(s) show on the calendar for the booking -- cumulative, so the calendar
    always shows the full picture so far:
      Pick-up  -> Pick-up only (nothing else is relevant until the gown is out)
      Reserved -> Reserved AND Return together (it's out + when it's due back)
      Overdue  -> Reserved + Return + Overdue (derived from the return date, see
                  _effective_stage; it adds on top, it never replaces the history)
    Each entry is (label, span_fn). The pick-up / return spans follow the booking's
    CURRENT dates, so a pick-up the customer moved earlier is painted in the Pick-up
    colour and a later return in the Return colour -- not as a grey block."""
    stage = _effective_stage(item)
    if stage == ReservationItem.Stage.PICKUP:
        return [("Pick-up", _pickup_span)]
    if stage == ReservationItem.Stage.RESERVED:
        return [("Reserved", _reserved_span), ("Return", _return_span)]
    if stage == ReservationItem.Stage.OVERDUE:
        return [("Reserved", _reserved_span), ("Return", _return_span), ("Overdue", _overdue_span)]
    return []  # RETURNED (or anything unexpected) -- nothing shown


_plural_days = date_changes.plural_days


def _event_when_text(event, today):
    """An event date the way the cancel windows show it: 'Oct 21, 2026 (in 5 days)', '(today)' or '(3 days ago)'."""
    days = (event - today).days
    return f"{event:%b} {event.day}, {event.year} " + (
        "(today)" if days == 0
        else f"({_plural_days(-days)} ago)" if days < 0
        else f"(in {_plural_days(days)})"
    )


def _item_remarks(item, today=None):
    """The status remarks staff read, as [{"text", "tone"}] -- ONE definition used by both
    Active Reservations and the (read-only) Rental Schedule, so the two can never word or
    colour the same booking differently. tone: warning (orange, pick-up), success (green,
    out), primary (blue, return), danger (red, late/overdue), muted (grey, plain info).

    A moved date is always measured against what the customer ORIGINALLY booked
    (original_rental_date / original_return_date) -- so a pick-up the customer moved to
    the 10th keeps saying "6 days early" even if they finally collect it on the 17th.
    "Days overdue" count from the return date agreed now (see _days_late): the days a
    return was moved are the date change fee, not overdue. Day counts only, no peso amounts."""
    today = today or timezone.localdate()
    scheduled_pickup = item.original_rental_date or item.rental_date
    scheduled_return = item.original_return_date or item.return_date
    stage = _effective_stage(item, today)
    remarks = []

    if stage == ReservationItem.Stage.CANCELLED:
        return [{"text": "No-show \u00b7 never picked up" if item.no_show else "Cancelled \u00b7 never picked up", "tone": "muted"}]

    if stage == ReservationItem.Stage.RETURNED and item.not_returned:
        remarks.append({"text": "Not returned", "tone": "danger"})
    elif stage == ReservationItem.Stage.RETURNED:
        when = item.returned_on
        remarks.append({"text": f"Returned {when:%b %d}" if when else "Returned", "tone": "success"})
        over = _days_late(item, today)
        if over:
            remarks.append({"text": f"{_plural_days(over)} overdue", "tone": "danger"})
    elif stage == ReservationItem.Stage.PICKUP:
        days = (item.rental_date - today).days
        if days > 0:
            remarks.append({"text": f"Pick-up in {_plural_days(days)}", "tone": "muted"})
        elif days == 0:
            if today == timezone.localdate() and pickup_rules.missed_days(item):
                remarks.append({"text": "Pick-up time ended", "tone": "danger"})
            else:
                remarks.append({"text": "Pick up today", "tone": "warning"})
        else:
            remarks.append({"text": f"{_plural_days(pickup_rules.days_late(item, today))} late for pick-up", "tone": "danger"})
    else:  # out with the customer
        remarks.append({"text": "Out with customer", "tone": "success"})
        if stage == ReservationItem.Stage.OVERDUE:
            remarks.append({"text": f"Overdue · {_plural_days(_days_late(item, today))}", "tone": "danger"})
        else:
            days = (item.return_date - today).days
            remarks.append({
                "text": "Return due today" if days == 0 else f"Return in {_plural_days(days)}",
                "tone": "primary",
            })

    moved = (scheduled_pickup - item.rental_date).days
    if moved > 0:
        remarks.append({"text": f"Pick-up {_plural_days(moved)} early", "tone": "warning"})
    elif moved < 0:
        remarks.append({"text": f"Pick-up moved {_plural_days(-moved)} later", "tone": "muted"})
    extended = (item.return_date - scheduled_return).days
    if extended > 0:
        remarks.append({"text": f"Return {_plural_days(extended)} later", "tone": "primary"})
    elif extended < 0:
        remarks.append({"text": f"Return moved {_plural_days(-extended)} earlier", "tone": "muted"})
    return remarks


def _is_change_note(remark):
    """A remark about a date that was moved (not about where the gown stands): Active Reservations keeps these inside a gown's dots and puts the others on its line."""
    return re.match(r"(Pick-up|Return) (moved |\d+ days? (early|later)$)", remark["text"]) is not None


_OUT_STAGES = (ReservationItem.Stage.RESERVED, ReservationItem.Stage.RETURN, ReservationItem.Stage.OVERDUE)


def _is_late_and_out(item, today=None):
    """The gown is with the customer and its return date has passed."""
    today = today or timezone.localdate()
    return item.stage in _OUT_STAGES and today > item.return_date


def _days_late(item, today=None):
    """How many days overdue this gown is (still out, past its return date) or was (already back). Counted from the return date agreed with the
    customer now -- a return the shop moved later is the date change fee, not overdue (reservations/ledger.agreed_return) -- so Active
    Reservations, Rental History, the Rental Schedule and Gown Monitoring always give the same number. 0 means it came back on time. None means
    there is nothing to say: not picked up yet, cancelled, out but not due yet, or an old record with no return day."""
    today = today or timezone.localdate()
    agreed = reservation_ledger.agreed_return(item)
    if item.stage == ReservationItem.Stage.RETURNED:
        if not item.returned_on or item.not_returned:          # a gown that never came back has no "days it came back late"
            return None
        return max(0, (item.returned_on - agreed).days)
    if _is_late_and_out(item, today):
        return max(1, (today - agreed).days)       # past the current return date, so at least one day overdue
    return None


def _gown_circle(item, today=None):
    """The small coloured circle on one gown's line in Active Reservations: {"kind", "number", "title"}.

    kind uses the SAME three colours as the booking's own status circle -- confirmed (green: waiting for pick-up), active (blue: out with the
    customer), overdue (red) -- plus returned / cancelled (grey). number is the days the circle carries: days until pick-up (green), days until
    it is due back (blue), days overdue (red; a pick-up that was never collected counts its days late for pick-up). title is the full sentence the old text
    chips said (the very remarks the Rental Schedule shows), so nothing is lost: it is on hover now, and written out when the line is opened."""
    today = today or timezone.localdate()
    stage = getattr(item, "effective_stage", None) or _effective_stage(item, today)
    remarks = getattr(item, "remarks", None) or _item_remarks(item, today)
    title = " · ".join(r["text"] for r in remarks)
    if stage == ReservationItem.Stage.CANCELLED:
        return {"kind": "cancelled", "number": "", "title": title}
    if stage == ReservationItem.Stage.RETURNED:
        return {"kind": "returned", "number": "", "title": title}
    if stage == ReservationItem.Stage.PICKUP:
        days = (item.rental_date - today).days
        missed = pickup_rules.missed_days(item) if today == timezone.localdate() else max(-days, 0)
        if missed:
            return {"kind": "missed", "number": missed, "title": title}          # nobody came: its own colour, counting the days missed
        return {"kind": "confirmed", "number": days, "title": title}
    if stage == ReservationItem.Stage.OVERDUE:
        return {"kind": "overdue", "number": _days_late(item, today) or 0, "title": title}
    return {"kind": "active", "number": max(0, (item.return_date - today).days), "title": title}


# What holds a gown, whether its dates may move, and the rest block: the one set of rules, also used when a paid date change is saved
# (reservations/date_changes.py).
_holding_items = date_changes.holding_items
_schedule_conflict = date_changes.schedule_conflict
_return_floor = date_changes.return_floor
_resync_cooldown_block = date_changes.resync_cooldown_block
PICKUP_MAX_DAYS_AHEAD = date_changes.PICKUP_MAX_DAYS_AHEAD
RETURN_MAX_DAYS_AHEAD = date_changes.RETURN_MAX_DAYS_AHEAD


def _other_holds_by_gown(gown_ids):
    """Every upcoming booking and block per physical gown, oldest first -- shown in the
    Booking Details modal as "This gown is also booked", so staff moving a date can see
    what's in the way without leaving the page. Only windows that haven't fully ended
    yet; the server-side check (_schedule_conflict) still covers everything."""
    today = timezone.localdate()
    holds = defaultdict(list)
    for it in (
        _holding_items(gown_ids).filter(return_date__gte=today)
        .select_related("reservation__customer__profile")
    ):
        label = f"{it.reservation.display_customer_name} ({it.reservation.reference_code})"
        if it.reservation.status == Reservation.Status.PENDING:
            label += " · awaiting payment approval"
        holds[it.gown_id].append({
            "itemId": it.id, "start": it.rental_date.isoformat(),
            "end": it.return_date.isoformat(), "label": label, "kind": "booking",
        })
    # Days held while another booking's date change waits for payment.
    for held in date_changes.held_requests(gown_ids).filter(hold_end__gte=today).select_related("reservation__customer__profile"):
        holds[held.gown_id].append({
            "itemId": held.item_id, "start": held.hold_start.isoformat(), "end": held.hold_end.isoformat(),
            "label": f"{held.reservation.display_customer_name} ({held.reservation.reference_code}) · held, waiting for payment", "kind": "booking",
        })
    for block in GownUnavailability.objects.filter(gown_id__in=gown_ids, end_date__gte=today):
        holds[block.gown_id].append({
            # A block's own auto_for_item_id (None for a manual staff block) lets the
            # calendar recognize "this is the very item I'm viewing's own cooldown",
            # instead of always reading as an unrelated hold.
            "itemId": block.auto_for_item_id, "start": block.start_date.isoformat(),
            "end": block.end_date.isoformat(), "label": f"Blocked · {block.get_reason_display()}", "kind": "block",
        })
    for gown_holds in holds.values():
        gown_holds.sort(key=lambda h: h["start"])
    return holds


def _item_gown_tag(item, tag_colors):
    """(gown_id, tag color name, tag hex) for the exact physical gown a booking item is
    matched to -- what staff need to pick the RIGHT dress off the rack at pick-up when
    several gowns share a name. All three are '' for an item with no matched gown, so
    callers can render it unconditionally. Expects item.gown to be prefetched."""
    gown = item.gown if item.gown_id else None
    if gown is None:
        return "", "", ""
    color = tag_colors.get(gown.category, "")
    return gown.gown_id, color, TAG_COLOR_HEX.get(color, "")


def _calendar_events(reservations, holds_by_gown=None, tag_colors=None):
    """Each active booking renders as one or more markers depending on its current status
    (see _stage_segments) -- Reserved and Overdue build UP on what came before instead of
    replacing it, so the calendar always shows the whole story for that booking so far.
    Every marker for the same booking shares the same itemId/customer/gown/reference/stage,
    so clicking any of them opens the same booking panel. Returned bookings drop off."""
    events = []
    tag_colors = tag_colors or {}
    for reservation in reservations:
        for item in reservation.items.all():
            if item.stage == ReservationItem.Stage.CANCELLED:
                continue    # the shop cancelled this gown before it went out: nothing to put on the calendar
            label = f"{reservation.display_customer_name} — {item.gown_name}"
            gown_code, tag_color, tag_hex = _item_gown_tag(item, tag_colors)
            base_props = {
                "itemId": item.id,
                "customer": reservation.display_customer_name,
                "reference": reservation.reference_code,
                "gownName": item.gown_name,
                # The exact physical gown this booking is matched to, and the color of
                # its category's tag -- shown in the Booking Details modal (see
                # calendar.html) so staff can match the booking to the dress by its tag.
                "gownCode": gown_code,
                "tagColor": tag_color,
                "tagHex": tag_hex,
                "stage": _effective_stage(item),
                # Read-only summary in the Booking Details window: the same remarks Active
                # Reservations shows, and where to go to actually act on this booking.
                "remarks": _item_remarks(item),
                "activeUrl": (
                    reverse("arabela_admin:active_reservations") + "?" + urlencode({"search": reservation.reference_code})
                ),
                "originalRentalDate": (item.original_rental_date or item.rental_date).isoformat(),
                "originalReturnDate": (item.original_return_date or item.return_date).isoformat(),
                "rentalDate": item.rental_date.isoformat(),
                "eventDate": _event_date(item).isoformat(),
                "returnDate": item.return_date.isoformat(),
                "overdueDate": _overdue_date(item).isoformat(),
                # What the customer actually picked, so the Booking Details modal can
                # show it whenever a reschedule has since moved eventDate away from it --
                # see calendar.html's own subtitle-note script, which reads this straight
                # out of this same JSON (calendar-init/bundle.js never touches it).
                "bookedEventDate": _original_event_date(item).isoformat(),
                # Everything else holding this same physical gown (see
                # _other_holds_by_gown) -- the modal lists it and warns live when a
                # moved date runs into one (the server's _schedule_conflict refuses it).
                "otherHolds": [
                    h for h in (holds_by_gown or {}).get(item.gown_id, [])
                    if h["itemId"] != item.id
                ] if item.gown_id else [],
            }
            for marker_label, span_fn in _stage_segments(item):
                start, end_incl = span_fn(item)
                events.append({
                    "id": f"resv-{item.id}-{marker_label.lower()}",
                    "title": f"{marker_label} · {label}",
                    "start": start.isoformat(),
                    "end": (end_incl + timedelta(days=1)).isoformat(),
                    "allDay": True,
                    "extendedProps": {**base_props, "calendar": _STAGE_COLOR[marker_label]},
                })
    return events


def _unavailability_events(blocks):
    """Maintenance blocks alongside the bookings, so the schedule answers "can this gown
    go out that day?" in one place instead of making staff cross-check the catalog.

    Deliberately carries no itemId: the calendar's click handler bails out early without
    one (see bundle.js bookingEventClick), so these render but stay read-only -- they're
    edited from the gown's own row in the Gown Catalog, which is where they're created.

    The title deliberately never includes block.note -- FullCalendar renders it as one
    unbroken line, in both the day cell and its own "+N more" popover, neither of which
    wrap or truncate cleanly. The auto-cooldown note in particular is a full sentence
    ("Auto-added post-rental cooldown, backfilled for a booking made before this rule
    shipped.") that overflowed the row and got cut off mid-word. The full note is still
    readable in its proper place -- the block's row in Gown Catalog's Blocked Dates list,
    which actually has room to wrap it -- so nothing is lost, just moved off a row too
    narrow for it."""
    events = []
    for block in blocks:
        events.append({
            "id": f"block-{block.id}",
            "title": f"{block.reason} · {block.gown.gown_id} — {block.gown.name}",
            "start": block.start_date.isoformat(),
            "end": (block.end_date + timedelta(days=1)).isoformat(),
            "allDay": True,
            "extendedProps": {"calendar": "Blocked", "blockId": block.id},
        })
    return events


@_require_admin_staff
def rental_schedule_view(request):
    reservations = list(
        Reservation.objects.filter(status__in=_SCHEDULED_STATUSES)
        .select_related("customer__profile")
        .prefetch_related("items__gown")
    )
    blocks = GownUnavailability.objects.filter(
        end_date__gte=timezone.localdate()
    ).select_related("gown")
    gown_ids = {item.gown_id for r in reservations for item in r.items.all() if item.gown_id}
    holds_by_gown = _other_holds_by_gown(gown_ids)
    tag_colors = SiteSettings.load().tag_colors()
    return render(
        request,
        "arabela_admin/calendar.html",
        {
            "page": "rental",
            "calendar_events": (
                _calendar_events(reservations, holds_by_gown, tag_colors)
                + _unavailability_events(blocks)
            ),
        },
    )


def _approval_step_gone():
    """Customers pay on the online payment page and no booking is waiting for an answer: there is nothing to approve or verify, so the old Pending
    Approval and Payment Verification pages are not shown at all (the same rule that leaves them out of the menu, context_processors.admin_flow)."""
    return gateway.enabled() and not Reservation.objects.filter(status=Reservation.Status.PENDING).exists()


@_require_admin_staff
def payment_verification_view(request):
    if _approval_step_gone():
        return redirect("arabela_admin:reservation_records")
    reservations = (
        Reservation.objects.all()
        .select_related("customer__profile")
        .prefetch_related(_receipts_prefetch(), "payments", "items")
        .order_by("-created_at")
    )
    now = timezone.now()
    verified_statuses = [
        Reservation.Status.CONFIRMED, Reservation.Status.ACTIVE,
        Reservation.Status.RETURNED, Reservation.Status.OVERDUE,
    ]
    # "Verified Today" -- a same-day follow-up list so a payment that gets
    # verified doesn't just vanish from Pending with nothing left to check.
    # Deliberately scoped to today only (not the whole month, unlike the stat
    # tile above): this is meant to be glanced at and cleared the same day,
    # not accumulate into a second, bigger backlog of its own.
    verified_today = list(
        reservations.filter(
            status__in=verified_statuses,
            reviewed_at__date=timezone.localdate(),
        )
        .prefetch_related("items")
        .order_by("-reviewed_at")
    )

    # What the redesigned lists show (display only -- nothing here is read by a rule): per booking how many gowns it has (a gown the shop
    # cancelled never went out, so it is not counted), one status word, and whether the same GCash number is on another booking, answered
    # for the whole list in ONE query instead of one query per booking.
    rows = list(reservations)
    duplicates = _same_gcash_number_elsewhere(rows)
    reservation_owner_check.annotate_waiting(rows)
    owner = _is_owner(request)
    shop = SiteSettings.load()
    status_words = {
        Reservation.Status.PENDING: "Pending", Reservation.Status.REJECTED: "Rejected", Reservation.Status.CANCELLED: "Cancelled",
    }
    for booking in rows + verified_today:
        items = list(booking.items.all())
        live = [i for i in items if i.stage != ReservationItem.Stage.CANCELLED]
        booking.live_items = live or items
        booking.gown_count = len(live)
        booking.cancelled_count = len(items) - len(live)
        booking.item_total = len(items)
        booking.gcash_dups = duplicates.get(booking.id, "")
        booking.pv_status = status_words.get(booking.status, "Verified")
        # Who may press Received / Not found on this booking: the owner on any, the manager who holds the manager's GCash on a payment made to it.
        booking.can_answer_check = reservation_owner_check.can_answer(request.user, booking, is_owner=owner, shop=shop)
    return render(
        request,
        "arabela_admin/payment-verification.html",
        {
            "page": "payment-verification",
            "reservations": rows,
            "verified_today": verified_today,
            "pending_review_count": reservations.filter(status=Reservation.Status.PENDING).count(),
            # Only the owner sees this count (the template shows it to her alone): customer GCash payments she has not looked for yet.
            "owner_check_count": reservation_owner_check.awaiting().count(),
            # The same function the answer endpoint enforces (the template's admin_is_owner flag disagrees for an admin with no profile row).
            "can_answer_owner_check": _is_owner(request),
            "viewer_is_owner": owner,
            # The staff account that holds the manager's GCash gets the Received / Not found buttons for the payments made to it (and only those).
            "viewer_is_holder": (not owner) and reservation_owner_check.holds_manager_account(request.user, shop),
            "verified_this_month_count": reservations.filter(
                status__in=verified_statuses,
                reviewed_at__year=now.year, reviewed_at__month=now.month,
            ).count(),
            "rejected_count": reservations.filter(status=Reservation.Status.REJECTED).count(),
        },
    )


def _history_filter():
    """Which gown lines Rental History lists (see _history_items). All Bookings asks the same rule which bookings it can open there."""
    return (
        (~Q(reservation__status__in=[*_NON_RENTAL_STATUSES, Reservation.Status.PENDING]) & ~Q(stage=ReservationItem.Stage.CANCELLED))
        | Q(no_show=True)                                       # a no-show stays listed, under its own status
        | (Q(reservation__status=Reservation.Status.CANCELLED, reservation__cancel_record__reason="no_show", reservation__cancel_record__rule="")
           & ~Q(stage=ReservationItem.Stage.CANCELLED))         # ... also one cancelled as "not picked up" before no-shows were marked
    )


def _history_items(today):
    """Every gown of every booking that became a rental, one line per gown (ReservationItem), newest first: rejected and cancelled bookings, a request
    still waiting for approval (not a rental yet), and gowns the shop cancelled before pick-up (they never went out), are left out. Each line carries its
    booking's money statement and what Rental History says about it (arabela_admin/rental_history.py). The page, the report above it and its downloads
    all read these lines."""
    items = list(
        ReservationItem.objects.filter(_history_filter())
        .select_related("reservation__customer__profile", "reservation__cancel_record", "gown")
        .prefetch_related(_receipts_prefetch("reservation__receipt_records"), "reservation__payments", "reservation__deductions", "reservation__items",
                          "reservation__not_returned_reports")
        .order_by("-rental_date", "-id")
    )
    statements = {}          # one money statement per booking, however many of its gowns are listed
    for item in items:
        reservation = item.reservation
        if reservation.pk not in statements:
            statements[reservation.pk] = reservation_ledger.statement(reservation, today)
        item.statement = statements[reservation.pk]
        item.late_days = _days_late(item, today)       # None = nothing to say, 0 = on time, N = N days overdue (so far, if it is still out)
        item.view = rental_history.describe(item, today, item.late_days, item.statement)
        item.history_status = item.view["status"]
    return items


def _report_query(period_params, filters):
    """The address parameters of the report: the dates, then only the list filters that are on."""
    params = dict(period_params)
    for key, value, default in (("status", filters.status, "All"), ("q", filters.q, ""), ("category", filters.category, ""),
                                ("channel", filters.channel, ""), ("gown", filters.gown, "")):
        if value != default:
            params[key] = value
    return urlencode(params)


@_require_admin_staff
def rental_history_view(request):
    """Rental History and the Reservation Report: the dates (?period= and ?by=), the money boxes, the top rented gowns and categories
    (arabela_admin/rental_report.py), then every gown of those dates, one line per gown.

    Counts GOWNS, not bookings -- a three-gown reservation is three rows here but one
    in All Bookings' monthly breakdown and the dashboard's Reservations This
    Month tile, so this page's totals are expected to be higher than those.

    What each row says (its status in words, the opened row's steps and facts) comes from arabela_admin/rental_history.py.
    """
    today = timezone.localdate()
    period = rental_report.read_period(request.GET, today)
    filters = rental_report.read_filters(request.GET)
    items = _history_items(today)
    report = rental_report.build(period, items, today=today, held=_deposit_totals(today))
    # Earnings only for who may see them ("See rental income"); everyone else gets today's money by how it was paid.
    see_income = _can(request, "see_income")
    from arabela_admin.money_views import owing_and_giveback
    give_back, give_back_bookings = owing_and_giveback(None, None, "return", today)[2:]

    shown = []
    tag_colors = SiteSettings.load().tag_colors()
    for line in report["listed"]:
        item = line["item"]
        reservation = item.reservation
        item.report = line
        # What the gown's name opens when clicked (arabela_admin/gown_photo.py): its pictures and the line under the name.
        item.window_photo, item.window_sub = gown_photo.photo_url(item), gown_photo.subtitle(item, _item_gown_tag(item, tag_colors)[1])
        item.window_side, item.window_back = gown_photo.other_views(item)
        item.has_receipt = reservation_payments.has_receipt(reservation)
        # The eye: an old payment or receipt photo when there is one, else the shop's own Payment Receipt, else no eye at all.
        item.eye = "photo" if reservation.payment_proof_url or reservation.receipt_records.all() else ("receipt" if item.has_receipt else "")
        shown.append(item)
    reservation_timeline.attach_to_items(shown)

    # Mirrors the visible rows so the number on each status button can count what is
    # actually on screen. `q` is the same lowercase haystack the row filter searches, so the
    # buttons and the list can never disagree about what matches.
    rental_records = [
        {"status": line["status"], "q": line["search"], "category": line["category"], "channel": line["channel"], "gown": line["gown_key"]}
        for line in report["listed"]
    ]
    categories = {line["category"] for line in report["listed"]} | ({filters.category} if filters.category else set())
    present = {line["channel"] for line in report["listed"]} | {Reservation.Channel.ONLINE, Reservation.Channel.WALK_IN, filters.channel}
    channels = [(value, label) for value, label in Reservation.Channel.choices if value in present]

    # What the two From / To boxes hold before anyone types: the dates on screen, else this month so far.
    custom_from = period.typed_from if period.key == rental_report.CUSTOM else today.replace(day=1).isoformat()
    custom_to = period.typed_to if period.key == rental_report.CUSTOM else today.isoformat()

    def page_url(params):
        return f"{reverse('arabela_admin:rental_history')}?{_report_query(params, filters)}"

    period_links = []
    for key, label in rental_report.PERIODS:
        params = {"period": key, "by": period.kind}
        if key == rental_report.CUSTOM:
            params.update({"from": custom_from, "to": custom_to})
        period_links.append({"key": key, "label": label, "url": page_url(params)})
    kind_links = [{"key": key, "label": label, "url": page_url(dict(period.params(), by=key))} for key, label in rental_report.DATE_KINDS]
    download_links = [
        {"kind": kind, "label": label,
         "url": f"{reverse('arabela_admin:rental_report_download', args=[kind])}?{_report_query(period.params(), filters)}"}
        for kind, label in rental_report.FILE_KINDS.items()
    ]

    return render(
        request,
        "arabela_admin/rental-history.html",
        {
            "page": "rental-history",
            "rental_items": shown,
            "rental_records": rental_records,
            "status_filters": [(status, rental_history.DOTS[rental_history.LOOK[status][0]], rental_history.LOOK[status][1])
                               for status in rental_history.LOOK],
            "report": report,
            "see_income": see_income,
            "today_money": None if see_income else dashboard_money.today_money(today),
            "give_back": f"{give_back:,.2f}",
            "give_back_bookings": give_back_bookings,
            "period": period,
            "filters": filters,
            "has_history": bool(items),
            "categories": sorted(categories, key=str.casefold),
            "channels": channels,
            "period_links": period_links,
            "kind_links": kind_links,
            "download_links": download_links,
            "custom_from": custom_from,
            "custom_to": custom_to,
            "can_download": _is_owner(request),          # the same check the download itself enforces
            "is_owner": _is_owner(request),              # "Allow bookings again" on a blocked customer's lost gown
            # What the page's script starts from: the filters in the address and the dates on screen.
            "view_data": {
                "status": filters.status, "q": filters.q, "category": filters.category, "channel": filters.channel, "gown": filters.gown,
                "gownName": rental_report.gown_label(report, filters), "period": period.key, "by": period.kind,
                "from": custom_from, "to": custom_to, "error": period.error, "page": reverse("arabela_admin:rental_history"),
                "files": {kind: reverse("arabela_admin:rental_report_download", args=[kind]) for kind in rental_report.FILE_KINDS},
            },
        },
    )


@require_GET
@never_cache
@audited("report.download", "Bookings", audit_describe.report_download, sensitive=True)
def rental_report_download_view(request, kind):
    """The Reservation Report of the dates and list filters on screen, as a PDF or an Excel file. The shop owner only (it carries every customer's name and
    every amount), and every download is written in the Audit Log."""
    plain = "text/plain; charset=utf-8"
    if not _is_admin_staff(request):
        return redirect("arabela_admin:admin_login")
    if not _is_owner(request):
        return HttpResponse("Only the shop owner can download the reservation report.", status=403, content_type=plain)
    if kind not in rental_report.FILE_KINDS:
        return HttpResponse("There is no such report.", status=404, content_type=plain)
    today = timezone.localdate()
    period = rental_report.read_period(request.GET, today)
    if period.error:
        return HttpResponse(period.error, status=400, content_type=plain)
    filters = rental_report.read_filters(request.GET)
    report = rental_report.build(period, _history_items(today), today=today, held=_deposit_totals(today))
    lines = rental_report.listed_for(report, filters)
    filter_words = filters.words(rental_report.gown_label(report, filters))
    printed = {"at": timezone.localtime(), "by": staff_display_name(request.user)}
    # Imported here, not at the top: a computer that has not installed these two libraries yet still runs the rest of the panel.
    if kind == "pdf":
        from arabela_admin import rental_report_pdf

        data, content_type, extension = rental_report_pdf.build_pdf(report, lines, filter_words, printed), "application/pdf", "pdf"
    else:
        from arabela_admin import rental_report_xlsx

        data, extension = rental_report_xlsx.build_workbook(report, lines, filter_words, printed), "xlsx"
        content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    response = HttpResponse(data, content_type=content_type)
    response["Content-Disposition"] = content_disposition_header(True, f"Arabela Reservation Report {period.file_part}.{extension}")
    response["X-Content-Type-Options"] = "nosniff"
    return response


def _deposit_gown_state(item):
    """Where one gown of a booking is, for the opened booking on Security Deposits: (kind, words). Display only -- the deposit itself
    follows the gowns by Reservation.deposit_returned_on, which this does not touch."""
    stage = item.stage
    if stage == ReservationItem.Stage.CANCELLED:
        return "cancelled", ""
    if stage == ReservationItem.Stage.RETURNED:
        when = item.returned_on or timezone.localtime(item.updated_at).date()
        return "returned", f"Returned {when:%b} {when.day}"
    if item.reservation.status == Reservation.Status.CANCELLED:
        return "cancelled", "Booking cancelled"
    if stage == ReservationItem.Stage.PICKUP:
        return "waiting", "Waiting for pick-up"
    if stage == ReservationItem.Stage.OVERDUE or item.overdue_days_now:      # past its return date, also when nobody set "Overdue"
        return "late", "Out with the customer, overdue"
    return "out", "Out with the customer"


# Security Deposits: where each booking's deposit stands, read from the same payments ledger the Payments page uses (reservations/ledger.py).
#   Held         some gown is not back yet: the deposit is the shop's protection until then
#   Return due   every gown is back and there is deposit left to hand back (it is handed back in Payments, which prints the receipt)
#   Returned     every gown is back and nothing is left to hand back: it was handed back, or the fees and deductions used all of it
# A deposit marked returned by hand before the Payments page existed (deposit_returned_at) counts as Returned with its own date.
_DEPOSIT_KINDS = {"Held": "held", "Return due": "due", "Returned": "returned", "Cancelled": "cancelled"}


def _deposits_held(today):
    """The Dashboard's "Security Deposits Held" (see _deposit_totals), the amounts written as text ("24,000.00")."""
    totals = _deposit_totals(today)
    return {**totals, "held": f"{totals['held']:,.2f}", "due": f"{totals['due']:,.2f}"}


def _deposit_bookings():
    """The bookings Security Deposits lists: every running one, and every one cancelled under the refund rule whose deposit was paid (kept by the
    shop, asked for, or going back)."""
    return Reservation.objects.filter(
        Q(status__in=_SCHEDULED_STATUSES)
        | Q(status=Reservation.Status.CANCELLED, refunds_rental=True, reviewed_at__isnull=False))


def _is_deposit_booking(reservation):
    """_deposit_bookings() for one booking already in hand (the Payments page): whether Security Deposits lists it."""
    if reservation.status in _SCHEDULED_STATUSES:
        return True
    return bool(reservation.status == Reservation.Status.CANCELLED and reservation.refunds_rental and reservation.reviewed_at is not None)


def _deposit_totals(today):
    """The security deposit money the shop is holding for its customers, by the SAME states as the Security Deposits page (_deposit_state, over
    the same bookings). held = DEPOSIT money only: what was paid, less what the fees and deductions keep once every gown is back, less what was
    handed back (a cancelled booking whose deposit goes back included). due = what is to hand back now on the "Return due" ones (the deposit,
    and an extra charge going back with it). Amounts are Decimals: the Dashboard, Rental History and the money boxes all come from here."""
    held = due = Decimal("0")
    held_bookings = due_bookings = 0
    for _reservation, _live, state in _deposit_states(today):
        if state["state"] == "Return due":
            due += state["to_hand_back"]
            due_bookings += 1
        if state["deposit_held"] > 0:
            held += state["deposit_held"]
            held_bookings += 1
    return {"held": held, "held_bookings": held_bookings, "due": due, "due_bookings": due_bookings}


def _deposit_states(today):
    """(booking, its gowns that are not cancelled, its deposit state) for every booking the Security Deposits page lists: what _deposit_totals
    adds up, and what the list behind "Deposits Held" shows."""
    bookings = (_deposit_bookings().select_related("customer__profile", "cancel_record")
                .prefetch_related("items", _receipts_prefetch(), "payments", "deductions"))
    for reservation in bookings:
        live = [i for i in reservation.items.all() if i.stage != ReservationItem.Stage.CANCELLED]
        state = _deposit_state(reservation, live, today)
        if reservation.status == Reservation.Status.CANCELLED and state["paid"] <= 0:
            continue                                      # cancelled with no deposit paid: there is nothing to keep or return
        yield reservation, live, state


def _deposit_state(reservation, live_items, today):
    """The deposit of one booking for the Security Deposits list: {state, kind, notes, when, how, amounts...}. Display only: nothing is saved."""
    ledger = reservation_ledger
    statement = ledger.statement(reservation, today)
    handed_back = [
        p for p in reservation.payments.all()
        if p.direction == Payment.Direction.OUT and p.purpose == Payment.Purpose.DEPOSIT_RETURN and not p.is_void
    ]
    methods = []
    for p in handed_back:
        label = p.get_method_display()
        if label not in methods:
            methods.append(label)
    back = sum(1 for i in live_items if i.stage == ReservationItem.Stage.RETURNED)
    notes, when, how = [], None, ""
    deposit_back = dashboard_money.returned_split(statement)[0]              # of the money handed back, the DEPOSIT
    to_hand_back = statement.refund_available - statement.rental_to_return
    if statement.cancelled and statement.deposit_return <= 0 and deposit_back <= 0:
        # Cancelled and the shop keeps the deposit (so far): say so, and when the customer asked for it back.
        state = "Cancelled"
        record = reservation_cancellation.record_of(reservation)
        notes.append(f"{ledger.peso(statement.deposit_paid)} kept by the shop: booking cancelled")
        if record is not None and record.waiting:
            notes.append("The customer asked for it back")
    elif statement.cancelled:
        # The deposit goes back (all or part): the gowns never went out, so no fee comes out of it.
        left = max(statement.deposit_return - deposit_back, Decimal("0"))
        to_hand_back = min(left, statement.refund_available)
        stays = statement.deposit_paid - statement.deposit_return
        if to_hand_back > 0:
            state = "Return due"
            some = f"part of the deposit goes back, {ledger.peso(stays)} stays with the shop" if stays > 0 else "the deposit goes back"
            notes.append(f"{ledger.peso(to_hand_back)} to hand back: booking cancelled, {some}")
            if statement.refund_available > to_hand_back:
                notes.append(f"{ledger.peso(statement.refund_available - to_hand_back)} rental to give back too (Payments)")
        else:
            state = "Returned"
            if handed_back:
                when = timezone.localtime(max(p.paid_at for p in handed_back)).date()
                how = " and ".join(methods)
            notes.append(f"{ledger.peso(deposit_back)} handed back" + (f" ({how})" if how else "") + " after the cancellation"
                         + (f", {ledger.peso(stays)} kept by the shop" if stays > 0 else ""))
    elif reservation.deposit_returned_at:
        state = "Returned"
        when = timezone.localtime(reservation.deposit_returned_at).date()
        notes.append("Marked as returned before the Payments page")
    elif not statement.all_returned:
        state = "Held"
        if len(live_items) > 1:
            notes.append(f"{back} of {len(live_items)} gowns back")
        else:
            notes.append("Gown not back yet")
        if statement.rental_to_return > 0:
            notes.append(f"{ledger.peso(statement.rental_to_return)} rental of a cancelled gown to give back (Payments)")
        if statement.deposit_unpaid > 0:
            notes.append(f"{ledger.peso(statement.deposit_unpaid)} of the deposit is not paid yet")
        if statement.change_held > 0:
            notes.append(f"{ledger.peso(statement.change_held)} from a gown change goes back with it")
    elif statement.refund_available > 0:
        state = "Return due"
        rental_part = f" ({ledger.peso(statement.rental_to_return)} of it rental of a cancelled gown)" if statement.rental_to_return > 0 else ""
        if statement.change_held - statement.held_used > 0:
            rental_part += f" ({ledger.peso(statement.change_held - statement.held_used)} of it from a gown change)"
        notes.append(f"{ledger.peso(statement.refund_available)} to hand back{rental_part}")
        if statement.deposit_used > 0:
            notes.append(f"{ledger.peso(statement.deposit_used)} kept for fees or deductions")
    else:
        state = "Returned"
        when = reservation.deposit_returned_on
        if handed_back:
            when = timezone.localtime(max(p.paid_at for p in handed_back)).date()
            how = " and ".join(methods)
            notes.append(f"{ledger.peso(statement.refunded - statement.rental_returned)} handed back" + (f" ({how})" if how else ""))
        elif statement.deposit_paid <= 0:
            notes.append("No deposit was paid")
        else:
            notes.append("Nothing to hand back: the fees and deductions used the deposit")
    # What the shop still holds of the DEPOSIT: until every gown is back all that was paid (less anything handed back); then what the fees and
    # deductions leave to hand back; nothing once it is returned.
    if state == "Held":
        held = statement.deposit_paid - deposit_back
    elif state == "Return due":
        # (a cancelled booking: only what is still to go back is held for the customer; any part the owner keeps is the shop's)
        held = to_hand_back if statement.cancelled else statement.deposit_paid - deposit_back - statement.deposit_used
    else:
        held = Decimal("0")
    return {
        "state": state, "kind": _DEPOSIT_KINDS[state], "notes": notes, "when": when, "how": how, "deposit_held": max(held, Decimal("0")),
        "paid": statement.deposit_paid, "late_fee": statement.late_fee, "change_fee": statement.change_fee, "overdue_fee": statement.overdue_fee,
        "extra_days_fee": statement.extra_days_fee,
        "extra_back": statement.extra_received if statement.extra_credit > 0 else Decimal("0"),    # an extra charge paid before that goes back too
        "deductions": statement.deductions_total,
        # the DEPOSIT's own figures: rental returned for a cancelled gown is not part of the deposit
        "handed_back": statement.refunded - statement.rental_returned, "to_hand_back": to_hand_back,
    }


@_require_admin_staff
def security_deposits_view(request):
    today = timezone.localdate()
    reservations = list(
        _deposit_bookings()
        .select_related("customer__profile", "cancel_record")
        .prefetch_related("items", _receipts_prefetch(), "payments", "deductions")
    )
    counts = {"Held": 0, "Return due": 0, "Returned": 0, "Cancelled": 0}
    shown = []
    returned_this_month = 0
    totals = {"held": Decimal("0"), "holding": Decimal("0"), "due": Decimal("0"), "back": Decimal("0"), "kept": Decimal("0")}    # box and buttons
    for r in reservations:
        # What the closed line says about the gowns (a gown the shop cancelled never went out, so it is not counted). The opened booking lists every gown.
        items = list(r.items.all())
        live = [i for i in items if i.stage != ReservationItem.Stage.CANCELLED]
        r.live_items = live
        r.gown_count = len(live)
        r.cancelled_count = len(items) - len(live)
        r.item_total = len(items)
        for item in items:
            item.state_kind, item.state_text = _deposit_gown_state(item)
        deposit_state = _deposit_state(r, live, today)
        if r.status == Reservation.Status.CANCELLED and deposit_state["paid"] <= 0:
            continue                                      # cancelled with no deposit paid: nothing to show
        shown.append(r)
        r.dep = deposit_state
        counts[deposit_state["state"]] += 1
        if deposit_state["state"] == "Returned" and deposit_state["when"] and (deposit_state["when"].year, deposit_state["when"].month) == (today.year, today.month):
            returned_this_month += 1
        # The day the last gown is due back (or came back), and the days of the "On this date" bar.
        _first, last_return = _reservation_window(items)
        r.last_return = last_return
        r.last_return_late = bool(last_return and last_return < today and deposit_state["state"] == "Held")
        r.back_on = None if deposit_state["state"] == "Held" else r.deposit_returned_on     # the day the last gown came back
        if r.status == Reservation.Status.CANCELLED:
            r.last_return = None                      # nothing is coming back: the gowns never went out
        dates = _focus_dates(r, items)
        r.d_pickup, r.d_return, r.d_event = " ".join(dates["datesPickup"]), " ".join(dates["datesReturn"]), " ".join(dates["datesEvent"])
        r.d_paid = " ".join(dashboard_money.payment_days(r))
        r.has_receipt = reservation_payments.has_receipt(r)
        # What this booking adds to each button: the deposit held now, what is to hand back, and what was handed back (in centavos for the page).
        held = deposit_state["deposit_held"]
        due = deposit_state["to_hand_back"] if deposit_state["state"] == "Return due" else Decimal("0")
        back = deposit_state["handed_back"] if deposit_state["state"] == "Returned" else Decimal("0")
        totals["held"] += held
        totals["holding"] += held if deposit_state["state"] == "Held" else Decimal("0")
        totals["due"] += due
        totals["back"] += back
        kept = deposit_state["paid"] if deposit_state["state"] == "Cancelled" else Decimal("0")
        totals["kept"] += kept
        r.cents_held, r.cents_due, r.cents_back, r.cents_kept = int(held * 100), int(due * 100), int(back * 100), int(kept * 100)
        r.held_text = f"{held:,.2f}"

    return render(
        request,
        "arabela_admin/security-deposits.html",
        {
            "page": "security-deposits",
            "reservations": shown,
            "all_count": len(shown),
            "held_count": counts["Held"],
            "due_count": counts["Return due"],
            "returned_count": counts["Returned"],
            "kept_count": counts["Cancelled"],
            "returned_this_month": returned_this_month,
            # the box in full; the buttons without a needless ".00"
            "deposit_money": {name: f"{value:,.2f}" if name == "held" else f"{value:,.2f}".removesuffix(".00") for name, value in totals.items()},
        },
    )


@require_http_methods(["POST"])
@audited('receipt.upload', 'Payments', audit_describe.receipt_upload)
@_require_admin_staff
def receipt_upload_view(request):
    """Attach a photo of a manually-issued receipt to a real reservation.

    The customer name is never typed by staff -- it's resolved from the reservation
    the reference code points to (Reservation.display_customer_name, the same
    always-current name every other admin screen shows), so a receipt can never end
    up filed under a name that doesn't match its own booking.
    """
    reference_code = (request.POST.get("reference_code") or "").strip().upper()
    if not reference_code:
        return JsonResponse({"error": "Please enter the reservation's reference code."}, status=400)

    try:
        reservation = Reservation.objects.select_related("customer__profile").get(
            reference_code=reference_code
        )
    except Reservation.DoesNotExist:
        return JsonResponse(
            {"error": f"No reservation found with reference code {reference_code}."}, status=404
        )
    if reservation.receipts_complete():
        return JsonResponse({"error": RECEIPTS_COMPLETE_MESSAGE}, status=409)

    photo_file = request.FILES.get("photo")
    error = _validate_receipt_photo(photo_file)
    if error:
        return JsonResponse({"error": error}, status=400)
    file_hash = _receipt_file_hash(photo_file)
    error = _receipt_duplicate_error(file_hash, reservation=reservation)
    if error:
        return JsonResponse({"error": error}, status=409)

    try:
        photo_url = _save_receipt_photo(photo_file)
    except Exception:
        return JsonResponse(
            {"error": "The receipt photo couldn't be uploaded just now. Please try again."},
            status=502,
        )

    with transaction.atomic():
        # Two photos sent at the same moment (two staff, or a double tap) must not both pass the "is the booking complete" check:
        # the booking row is locked, so the second one sees the first one's receipt and is refused.
        locked = Reservation.objects.select_for_update().get(pk=reservation.pk)
        if locked.receipts_complete():
            return JsonResponse({"error": RECEIPTS_COMPLETE_MESSAGE}, status=409)
        receipt = ReceiptRecord.objects.create(
            reservation=locked, photo_url=photo_url, uploaded_by=request.user,
            covers=_receipt_label_for_upload(locked, request.POST.get("covers")), file_hash=file_hash,
        )
    return JsonResponse({"success": True, "receipt": _receipt_row(receipt, user=request.user)})


@require_http_methods(["POST"])
@audited('receipt.replace', 'Payments', audit_describe.receipt_replace, before=audit_describe.before_receipt)
@_require_admin_staff
def receipt_replace_view(request, receipt_id):
    """Correct a mistake on an already-attached receipt photo -- the wrong file, a bad
    scan, etc. Deliberately leaves uploaded_at/uploaded_by alone: this is fixing the
    existing record, not creating a new one."""
    try:
        receipt = ReceiptRecord.objects.select_related(
            "reservation__customer__profile", "uploaded_by"
        ).get(id=receipt_id)
    except ReceiptRecord.DoesNotExist:
        return JsonResponse({"error": "Receipt not found."}, status=404)

    photo_file = request.FILES.get("photo")
    error = _validate_receipt_photo(photo_file)
    if error:
        return JsonResponse({"error": error}, status=400)
    file_hash = _receipt_file_hash(photo_file)
    error = _receipt_duplicate_error(file_hash, reservation=receipt.reservation)
    if error:
        return JsonResponse({"error": error}, status=409)

    try:
        photo_url = _save_receipt_photo(photo_file)
    except Exception:
        return JsonResponse(
            {"error": "The receipt photo couldn't be uploaded just now. Please try again."},
            status=502,
        )

    receipt.photo_url = photo_url
    receipt.file_hash = file_hash
    receipt.save(update_fields=["photo_url", "file_hash"])
    return JsonResponse({"success": True, "receipt": _receipt_row(receipt, user=request.user)})


@require_http_methods(["POST"])
@audited('receipt.delete', 'Payments', audit_describe.receipt_delete, sensitive=True, before=audit_describe.before_receipt)
def receipt_delete_view(request, receipt_id):
    """Delete a manual receipt photo -- the wrong booking, a duplicate, a bad scan nobody wants.
    Removes the record and leaves a STAFF-ONLY line on the booking's timeline saying who deleted it and when, so a financial record
    never vanishes without a trace; the Audit Log keeps the photo's link, and the stored picture itself is kept so the owner can still
    open it from there. The booking itself is untouched.

    Who may: the owner, a staff account the owner allowed ("Delete receipt photos") -- and the staff member who attached this very
    photo, for the first 15 minutes (the undo: a photo put on the wrong booking comes off at once). Anyone else is refused. Replacing a
    wrong picture is open to every staff account and does not need this."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    try:
        receipt = ReceiptRecord.objects.select_related("reservation").get(id=receipt_id)
    except ReceiptRecord.DoesNotExist:
        return JsonResponse({"error": "That receipt was already deleted. Please refresh the page."}, status=404)
    undo = False
    if not _can(request, "delete_receipts"):
        if not receipt.undo_window_open(request.user):
            return JsonResponse({"error": RECEIPT_DELETE_REFUSED_MESSAGE}, status=403)
        undo = True

    reservation = receipt.reservation
    with transaction.atomic():
        receipt.delete()
        ReservationStatusEvent.record(
            reservation, "Receipt photo deleted",
            detail=f"Deleted by {_staff_display_name(request.user)}.",
            actor=ReservationStatusEvent.Actor.STAFF, staff_only=True,
        )
    return JsonResponse({"success": True, "reference": reservation.reference_code, "undo": undo})


# --- All Bookings -------------------------------------------------------------
# One row per reservation, with everything a staff member needs to answer a customer's
# question in one place: the rental dates, where the booking actually is, the deposit,
# the customer's own payment proof, and the shop's manual receipts (upload/view/replace
# all live right here now -- the standalone Receipt Records page this used to just link
# out to was folded into this page and removed). Nothing here is new business logic --
# every value is read from the same fields the pages it links to (Security Deposits,
# Active Reservations) already use.

def _reservation_window(items):
    """(first pick-up, last return) across every gown in the booking -- a multi-gown
    reservation can have a different window per gown."""
    if not items:
        return None, None
    # A gown the shop cancelled never went out, so it doesn't stretch the booking's window (unless nothing else is left).
    items = [i for i in items if i.stage != ReservationItem.Stage.CANCELLED] or items
    return min(i.rental_date for i in items), max(i.return_date for i in items)


def _gown_summary(items):
    """'Wedding Gown 14' or 'Wedding Gown 14 + 2 more' for a one-line table cell."""
    if not items:
        return "No gowns"
    first = items[0].gown_name
    return first if len(items) == 1 else f"{first} + {len(items) - 1} more"


def _reservation_progress(reservation, items, today):
    """One plain label for where this booking actually is right now.

    reservation.status alone can't say: nothing moves it past Confirmed once the gown
    goes out or comes back -- the gown's own stage tracks that -- so a finished rental
    would still read "Confirmed". Built from the same fields every other page reads;
    "Completed" / "Overdue" / "Not picked up" follow Rental History's own rules (every
    gown back; a gown OUT past its return date; a gown never collected once its return
    date has passed)."""
    if reservation.status == Reservation.Status.PENDING:
        return "Pending approval"
    if reservation.status == Reservation.Status.CANCELLED:
        record = reservation_cancellation.record_of(reservation)
        if record is not None and record.reason == "no_show" and record.rule in ("", pickup_rules.NO_SHOW):
            return "No-show"
    if reservation.status in _NON_RENTAL_STATUSES:
        return reservation.status
    if not items:
        return reservation.status
    # A gown the shop cancelled before pick-up is no longer part of the rental: progress is about the gowns left.
    items = [i for i in items if i.stage != ReservationItem.Stage.CANCELLED]
    if not items:
        return "Cancelled"
    returned = [i.stage == ReservationItem.Stage.RETURNED for i in items]
    if all(returned):
        if any(i.not_returned for i in items):
            return "Not returned"
        if any(i.return_condition == ReservationItem.ReturnCondition.NEEDS_REPAIR for i in items):
            return "Returned with repair"
        return "Completed"
    if any(_is_late_and_out(i, today) for i in items):
        return "Overdue"
    if any(i.stage in _OUT_STAGES for i in items):
        return "Out with customer"
    if any(_never_collected(i, today) for i in items):
        return "Not picked up"
    if any(returned):
        return "Partly returned"
    return "Waiting for pick-up"


def _never_collected(item, today):
    """Still waiting in the shop although the day it was due back has passed: nobody picked it up."""
    return item.stage == ReservationItem.Stage.PICKUP and item.return_date < today


def _record_stage(item, today):
    """The stage All Bookings shows for one gown: Overdue when it is out past its return date, "Not picked up" when nobody ever collected it."""
    if item.no_show:
        return "No-show"
    if item.stage == ReservationItem.Stage.RETURNED and item.not_returned:
        return "Not returned"
    if item.stage == ReservationItem.Stage.RETURNED and item.return_condition == ReservationItem.ReturnCondition.NEEDS_REPAIR:
        return "Returned with repair"
    if _never_collected(item, today):
        return "Not picked up"
    if _is_late_and_out(item, today):
        return ReservationItem.Stage.OVERDUE
    return _effective_stage(item, today)


def _focus_dates(reservation, items):
    """{"datesPickup", "datesReturn", "datesEvent"}: the sorted ISO days a booking's live gowns are picked up (planned and actual), come back (due and actual)
    and are worn. The "On this date" bar of Active Reservations and the money pages' date bars filter with these; empty for a booking that never became a
    rental."""
    out = {"datesPickup": set(), "datesReturn": set(), "datesEvent": set()}
    if reservation.status not in _NON_RENTAL_STATUSES:
        for i in items:
            if i.stage == ReservationItem.Stage.CANCELLED:
                continue
            out["datesPickup"].update(d.isoformat() for d in (i.rental_date, i.picked_up_on) if d)
            out["datesReturn"].update(d.isoformat() for d in (i.return_date, i.returned_on) if d)
            event = i.effective_event_date
            if event:
                out["datesEvent"].add(event.isoformat())
    return {key: sorted(days) for key, days in out.items()}


def _deposit_status(reservation, money):
    """Where the booking's security deposit stands, read from its money (reservations/ledger.py, like Security Deposits): Not paid yet / Held / Return due /
    Returned for an approved booking; a Pending one is still being checked; a cancelled one that was approved keeps what was paid."""
    if reservation.status in _SCHEDULED_STATUSES:
        return reservation_ledger.deposit_stage(reservation, money)
    if reservation.status == Reservation.Status.PENDING:
        return "Awaiting verification" if reservation.payment_proof_url else "Not paid"
    if reservation.status == Reservation.Status.CANCELLED:
        # Approved before it was cancelled = the payment was verified and the deposit is kept (not refunded), unless the owner gives it back.
        if not reservation.reviewed_at:
            return "Never verified"
        if money.deposit_back_too:
            return "Return due" if money.refund_available > 0 else "Returned"
        return "Paid, not refunded" if money.deposit_paid > 0 else "Not paid yet"
    return "Not held"


def _payment_words(reservation, money):
    """The payment line of All Bookings' details window: what is still owed while anything is, else where the payment stands (Reservation.payment_state)."""
    if money.tracked and not money.cancelled and money.balance_due > 0:
        return f"Balance {_peso(money.balance_due)} to pay"
    if money.tracked and money.refund_available > 0 and (money.cancelled or money.rental_to_return > 0):
        return f"{_peso(money.refund_available)} to give back"
    return reservation.payment_state


def _peso(amount):
    return f"₱{amount:,.2f}"


def _amount_or_blank(amount):
    """'8,000.00', or '' when there is nothing."""
    return f"{amount:,.2f}" if amount > 0 else ""


def _id_badge(reservation, owner):
    """The small "Valid ID" chip of a booking (reservations/identity.py): what stands behind it, and -- for the OWNER only -- the ID Checks page that opens that check.
    Read from the booking's own link (select_related), so a long list costs no extra questions. Never carries a picture or anything printed on the ID."""
    info = reservation_identity.badge(reservation)
    check = info["check"]
    link = reverse("arabela_admin:id_checks") + "?" + urlencode({"show": "all", "open": check.pk}) if owner and check is not None else ""
    return {"kind": info["kind"], "words": info["words"], "link": link}


@_require_admin_staff
def reservation_records_view(request):
    today = timezone.localdate()
    owner = _is_owner(request)
    reservations = reservation_timeline.attach_to_reservations(
        Reservation.objects.select_related("customer__profile", "recorded_by", "identity_check", "cancel_record")
        .prefetch_related(
            Prefetch("items", queryset=ReservationItem.objects.select_related("gown").order_by("rental_date", "id")),
            Prefetch(
                "receipt_records",
                queryset=ReceiptRecord.objects.select_related("uploaded_by").order_by("-uploaded_at"),
            ),
            "payments", "deductions",       # what each booking owes (reservations/ledger.py): read from these, so a longer list costs no extra questions
        )
        .order_by("-created_at")
    )

    tag_colors = SiteSettings.load().tag_colors()
    # Who cancelled each cancelled booking, when and why -- read from the status log, one query for all of them.
    cancel_events = defaultdict(list)
    cancelled_ids = [r.id for r in reservations if r.status == Reservation.Status.CANCELLED]
    if cancelled_ids:
        for event in ReservationStatusEvent.objects.filter(
            reservation_id__in=cancelled_ids,
            label__in=[
                reservation_cancellation.CUSTOMER_CANCEL_LABEL, reservation_cancellation.SHOP_CANCEL_LABEL,
                reservation_cancellation.STAFF_NOTE_LABEL,
            ],
        ).order_by("occurred_at", "id"):
            cancel_events[event.reservation_id].append(event)

    in_history = set(ReservationItem.objects.filter(_history_filter()).values_list("reservation_id", flat=True))
    records = []
    for r in reservations:
        items = list(r.items.all())
        progress = _reservation_progress(r, items, today)
        stages = [_record_stage(i, today) for i in items]
        cancel = (reservation_cancellation.cancellation_facts(r, cancel_events[r.id])
                  if r.status == Reservation.Status.CANCELLED else None)
        start, end = _reservation_window(items)
        booked = timezone.localtime(r.created_at)
        money = reservation_ledger.statement(r, today)         # what the booking still owes: worked out by the system (reservations/ledger.py)
        deposit_status = _deposit_status(r, money)
        returned_day = reservation_ledger.deposit_returned_day(r, money) if r.status in _SCHEDULED_STATUSES else None
        awaiting_payment = r.is_staff_recorded and r.status == Reservation.Status.PENDING
        balance_words, balance_tone = booking_summary.balance_of(money, deposit_status, awaiting_payment)
        records.append({
            "id": r.id,
            "reference": r.reference_code,
            "customer": r.display_customer_name,
            "customerId": r.customer_id,
            "email": r.customer.email if r.customer_id else "",
            "phone": r.phone,
            "bookedAs": r.booked_as_name,
            "booked": date_format(booked, "M j, Y"),
            "progress": progress,
            # What the list shows (arabela_admin/booking_summary.py): Ongoing / Returned / Not returned / Cancelled, the short notes under it, the balance, the day it was
            # booked (what the date bar filters on), how many gowns it has, and whether Rental History lists any of them.
            "state": booking_summary.state_of(progress),
            "notes": booking_summary.notes_of(progress, stages, cancel["reason"] if cancel else ""),
            "balanceWords": balance_words,
            "balanceTone": balance_tone,
            # Fees and deductions still to pay on top of the agreed total (what the deposit does not cover): why a balance can be more than the total.
            "extraOwed": _peso(money.extra_owed) if money.tracked and not money.cancelled and money.extra_owed > 0 else "",
            "bookedDay": booked.date().isoformat(),
            "gownCount": sum(1 for stage in stages if stage not in ("Cancelled", "No-show")) or len(stages),
            "inHistory": r.id in in_history,
            "start": start.isoformat() if start else booked.date().isoformat(),
            "end": end.isoformat() if end else booked.date().isoformat(),
            "startDisplay": date_format(start, "M j, Y") if start else "—",
            "endDisplay": date_format(end, "M j, Y") if end else "—",
            # The one month this booking counts under in the monthly breakdown, the
            # ?month= filter, and the dashboard's Reservations This Month tile: the
            # month its FIRST gown is picked up (see dashboard_view). Blank for a
            # booking with no gowns, so it is never counted anywhere.
            "pickupMonth": start.strftime("%Y-%m") if start else "",
            # The first pick-up of a gown still in the booking (blank when none is): what ?rentals=1&first_from=&first_to= filters on, the way the
            # Dashboard counts its Reservations (arabela_admin/dashboard_period.py).
            "pickupDay": start.isoformat() if any(i.stage != ReservationItem.Stage.CANCELLED for i in items) else "",
            # Rejected/Cancelled bookings never became rentals -- still listed here like
            # every other booking, but left out of those monthly counts.
            "countsAsRental": r.status not in _NON_RENTAL_STATUSES,
            "gownSummary": _gown_summary(items),
            "items": [
                {
                    "gown": i.gown_name,
                    "gownCode": i.gown.gown_id if i.gown_id else "",
                    # Color of the category tag on this exact gown, so the booking shows
                    # which tag to look for -- same helper the other booking screens use.
                    "tagColor": _item_gown_tag(i, tag_colors)[1],
                    "tagHex": _item_gown_tag(i, tag_colors)[2],
                    # What the gown's name opens when clicked (arabela_admin/gown_photo.py): its picture and the line under the name.
                    "photo": gown_photo.photo_url(i),
                    "photoSub": gown_photo.subtitle(i, _item_gown_tag(i, tag_colors)[1]),
                    "photoSide": gown_photo.other_views(i)[0],
                    "photoBack": gown_photo.other_views(i)[1],
                    "price": _peso(i.rental_price),
                    "size": i.size or "TBD",
                    "pickup": date_format(i.rental_date, "M j, Y"),
                    "event": date_format(i.effective_event_date, "M j, Y"),
                    "ret": date_format(i.return_date, "M j, Y"),
                    "stage": stages[n],
                    "pickedUpOn": date_format(i.picked_up_on, "M j, Y") if i.picked_up_on else "",
                    "returnedOn": date_format(i.returned_on, "M j, Y") if i.returned_on else "",
                }
                for n, i in enumerate(items)
            ],
            "subtotal": _peso(r.rental_subtotal),
            "deposit": _peso(r.security_deposit),
            "total": _peso(r.total_amount),
            "paymentState": _payment_words(r, money),
            "paymentProofUrl": r.payment_proof_url,
            "depositStatus": deposit_status,
            "depositReturnedOn": date_format(returned_day, "M j, Y") if returned_day else "",
            # Wherever staff would actually act on this deposit's CURRENT state: an approved
            # booking's deposit lives on Security Deposits; a booking still Awaiting
            # verification isn't on that page at all yet (it only lists Confirmed-and-
            # later bookings) -- that one's payment proof is reviewed on Payment
            # Verification instead, which already reads this exact ?search= param.
            "depositLink": (
                reverse("arabela_admin:payments") + "?" + urlencode({"open": r.id})
                if r.status == Reservation.Status.CANCELLED and (money.refund_available > 0 or cancel["waiting"])
                else reverse("arabela_admin:security_deposits") + "?" + urlencode({"search": r.reference_code})
                if r.status in _SCHEDULED_STATUSES
                else reverse("arabela_admin:payment_verification") + "?" + urlencode({"search": r.reference_code})
                if deposit_status in ("Awaiting verification", "Paid, not refunded")
                else ""
            ),
            "depositLinkLabel": (
                "Answer the deposit request in Payments" if cancel and cancel["waiting"]
                else "Give the money back in Payments" if r.status == Reservation.Status.CANCELLED and money.refund_available > 0
                else "Open in Security Deposits" if r.status in _SCHEDULED_STATUSES
                else "Open in Payment Verification" if deposit_status == "Awaiting verification"
                else "See the payment in Payment Verification" if deposit_status == "Paid, not refunded"
                else ""
            ),
            # Only a Cancelled booking has this: who cancelled it, when, why, the customer's deposit request and where the deposit stands.
            "cancel": cancel,
            "receipts": [_receipt_row(rec, today, request.user) for rec in r.receipt_records.all()],
            # The GCash reference number of the payment (the one the customer typed, else the one read from the receipt), as GCash prints it.
            "gcashReference": (r.reference_info or {}).get("reference", ""),
            # The booking already has every receipt it needs: no further photo can be added (the server refuses it); a wrong one is replaced.
            "receiptsComplete": r.receipts_complete(list(r.receipt_records.all())),
            # How the booking came in, and -- for one staff recorded (walk-in, Facebook, phone) -- who recorded it, its
            # paper number, and whether the shop's own receipts cover the rental and the deposit.
            "channel": r.channel,
            "channelLabel": r.get_channel_display(),
            "staffRecorded": r.is_staff_recorded,
            "idBadge": _id_badge(r, owner),
            "hasAccount": r.has_account,
            "recordedBy": (
                _staff_display_name(r.recorded_by) if r.recorded_by_id
                else "Removed account" if r.is_staff_recorded else ""
            ),
            "notebookNumber": r.notebook_number,
            "awaitingPayment": awaiting_payment,
            # Something is still to pay (any running booking, online or walk-in): the balance chip. The amount is what the Payments page shows.
            "hasReceipt": reservation_payments.has_receipt(r),
            "paymentIncomplete": money.tracked and not money.cancelled and money.balance_due > 0,
            "balanceDue": f"{money.balance_due:,.2f}",
            # Everything the search box should match, lower-cased once here.
            "q": " ".join(filter(None, [
                r.display_customer_name, r.booked_as_name, r.customer.email if r.customer_id else "", r.phone,
                r.notebook_number,
                r.reference_code, r.proof_search_text, *[i.gown_name for i in items],
                *[i.gown.gown_id for i in items if i.gown_id],
                cancel["why"] if cancel else "",
            ])).lower(),
        })

    # The shop's own calendar (TIME_ZONE = Asia/Manila), not the viewer's browser clock,
    # decides what "today" / "this week" / "this month" mean for the date filter.
    week_start = today - timedelta(days=today.weekday())
    month_start = today.replace(day=1)
    month_end = (month_start + timedelta(days=32)).replace(day=1) - timedelta(days=1)

    return render(
        request,
        "arabela_admin/reservation-records.html",
        {
            "page": "reservation-records",
            "records": records,
            "reservations": reservations,
            "date_ranges": {
                "today": today.isoformat(),
                "weekStart": week_start.isoformat(),
                "weekEnd": (week_start + timedelta(days=6)).isoformat(),
                "monthStart": month_start.isoformat(),
                "monthEnd": month_end.isoformat(),
                "thisMonth": month_start.strftime("%Y-%m"),
            },
        },
    )


def _gcash_reference_query(query):
    """The digits of a search that is a GCash reference number (or the last part of one, at least 6 digits), as the owner pastes it from her GCash
    app: '5046933479702', '5046 933 479702' or '933 479702'. '' for anything else (a name, a booking code like RSV-2026-0104, a short number)."""
    if not re.fullmatch(r"[\d\s\-]+", query or ""):
        return ""
    digits = re.sub(r"\D", "", query)
    return digits if len(digits) >= 6 else ""


def _gcash_reference_filter(digits):
    """The bookings carrying this number as the reference the customer typed or the one the receipt reader found."""
    return Q(gcash_reference__contains=digits) | Q(proof_typed_reference__contains=digits)


def receipt_reservation_search_view(request):
    """Live lookup behind All Bookings' "find the reservation" box: staff type
    part of a customer's name, email, a reference code, or a gown, and pick the booking
    from the results -- instead of having to know its exact reference code by heart.
    Read-only; the upload itself still goes through receipt_upload_view unchanged."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)

    query = (request.GET.get("q") or "").strip()
    if len(query) < 2:
        return JsonResponse({"results": []})
    reference_digits = _gcash_reference_query(query)

    matches = list(
        Reservation.objects.filter(
            Q(customer_name__icontains=query)
            | Q(reference_code__icontains=query)
            | Q(customer__profile__display_name__icontains=query)
            | Q(customer__first_name__icontains=query)
            | Q(customer__last_name__icontains=query)
            | Q(customer__email__icontains=query)
            | Q(items__gown_name__icontains=query)
            | (_gcash_reference_filter(reference_digits) if reference_digits else Q(pk__in=[]))
        )
        .distinct()
        .select_related("customer__profile")
        .prefetch_related(
            Prefetch("items", queryset=ReservationItem.objects.order_by("rental_date", "id"))
        )
        .order_by("-created_at")[:8]
    )
    receipt_counts = {
        row["reservation_id"]: row["n"]
        for row in ReceiptRecord.objects.filter(reservation_id__in=[r.id for r in matches])
        .values("reservation_id")
        .annotate(n=Count("id"))
    }

    today = timezone.localdate()
    results = []
    for r in matches:
        items = list(r.items.all())
        start, end = _reservation_window(items)
        results.append({
            "reference": r.reference_code,
            "customer": r.display_customer_name,
            "email": r.customer.email if r.customer_id else "",
            "dates": (
                f"{date_format(start, 'M j')} – {date_format(end, 'M j, Y')}" if start else "No dates"
            ),
            "gownSummary": _gown_summary(items),
            "progress": _reservation_progress(r, items, today),
            "receiptCount": receipt_counts.get(r.id, 0),
        })
    return JsonResponse({"results": results})


def _all_back(live_items):
    """Every gown still part of the booking is back: the booking is over, and Active Reservations no longer lists it."""
    return bool(live_items) and all(i.stage == ReservationItem.Stage.RETURNED for i in live_items)


def _booking_state(items, today):
    """Where a booking on Active Reservations stands, from all its gowns -- the one rule that page and the Dashboard share: "overdue" (a gown is late)
    beats "missed" (a pick-up time ended and the gown is still here) beats "active" (a gown has gone out) beats "confirmed" (waiting for a pick-up)."""
    if any(_effective_stage(i, today) == ReservationItem.Stage.OVERDUE for i in items):
        return "overdue"
    live = [i for i in items if i.stage != ReservationItem.Stage.CANCELLED]
    if any(i.stage == ReservationItem.Stage.PICKUP and pickup_rules.missed_days(i) for i in live):
        return "missed"
    if any(i.stage != ReservationItem.Stage.PICKUP for i in live):
        return "active"
    return "confirmed"


def _set_preparation(item, problems, today, ahead, monitoring_url):
    """Where a gown waiting for pick-up stands before it can be handed over (the same "ready" mark as Gown Monitoring): item.prep is "ready", "todo"
    (can be marked now), "later" (too early), "problem" (can't be got ready) or "" (not waiting, or past its return date)."""
    item.prep = ""
    if item.stage != ReservationItem.Stage.PICKUP or today > item.return_date:
        return
    why = problems.get(item.id)
    if why:
        item.prep, item.prep_why = "problem", why
        item.prep_url = monitoring_url("prepare", {"date": item.rental_date.isoformat()} if item.rental_date > today else None)
    elif item.is_ready_for_pickup:
        when = timezone.localtime(item.ready_at)
        clock = when.strftime("%I:%M %p").lstrip("0")
        item.prep = "ready"
        item.prep_by = ((f"by {staff_display_name(item.ready_by)}, " if item.ready_by else "")
                        + (clock if when.date() == today else f"{when:%b} {when.day}, {clock}"))
    elif today >= item.rental_date - timedelta(days=ahead):
        item.prep = "todo"
    else:
        item.prep, item.prep_from = "later", item.rental_date - timedelta(days=ahead)


def _why_not_listed(reservation):
    """Why a booking is not on Active Reservations: "cancelled", "finished", or "" (it is listed there, or still waits for an answer)."""
    if reservation.status in (Reservation.Status.CANCELLED, Reservation.Status.REJECTED):
        return "cancelled"
    if reservation.status == Reservation.Status.RETURNED:
        return "finished"
    if reservation.status in _SCHEDULED_STATUSES and _all_back([i for i in reservation.items.all() if i.stage != ReservationItem.Stage.CANCELLED]):
        return "finished"
    return ""


def _elsewhere(bookings, link):
    """How many of these bookings are finished or cancelled (so not on Active Reservations), and where to see them (`link` gets those bookings)."""
    away = [(r, why) for r in bookings.prefetch_related("items") if (why := _why_not_listed(r))]
    return {
        "finished": sum(1 for _, why in away if why == "finished"),
        "cancelled": sum(1 for _, why in away if why == "cancelled"),
        "url": link([r for r, _ in away]),
    }


@require_http_methods(["GET"])
def day_activity_view(request):
    """For Active Reservations' "Booking" and "Paid" buttons: one day's money (every booking's, finished ones too) and how many bookings of that
    day are not on the page because they are finished or cancelled. Everyone in the admin may see TODAY's money (the Dashboard already shows it to
    them); the total of another day needs "See rental income", because those totals add up to what the shop earns."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    today = timezone.localdate()
    asked = (request.GET.get("date") or "").strip()
    day = _parse_iso_date(asked) if asked else today
    if day is None or day > today or day.year < 2000:
        return JsonResponse({"error": "Choose a day up to today."}, status=400)
    money = None
    if day == today or _can(request, "see_income"):
        totals = dashboard_money.day_transactions(day)
        money = {key: totals[key] for key in ("count", "received", "returned")}
    found = dashboard_money.day_bookings(day)

    def in_records(away):
        return reverse("arabela_admin:reservation_records") + ("?" + urlencode({"search": away[0].reference_code}) if len(away) == 1 else "")

    def in_payments(away):
        asked_for = {"open": away[0].pk} if len(away) == 1 else {"from": day.isoformat(), "to": day.isoformat(), "kind": "paid"}
        return reverse("arabela_admin:payments") + "?" + urlencode(asked_for)

    response = JsonResponse({
        "date": day.isoformat(), "isToday": day == today,
        "label": "Today" if day == today else ("Yesterday" if (today - day).days == 1 else date_format(day, "M j, Y")),
        "money": money, "booked": _elsewhere(found["booked"], in_records), "paid": _elsewhere(found["paid"], in_payments),
    })
    response["Cache-Control"] = "no-store"
    return response


@_require_admin_staff
def active_reservations_view(request):
    date_requests.expire_due()                  # a payment request whose time ran out closes (one paid in time is saved) before the list is read
    owner = _is_owner(request)
    reservations = reservation_timeline.attach_to_reservations(
        Reservation.objects.filter(status__in=_SCHEDULED_STATUSES)
        .select_related("customer__profile", "identity_check")
        .prefetch_related("items__gown", "items__ready_by", "payments", "deductions", "receipt_records")
    )

    # The wording staff see pre-filled in the Send Reminder dialog. Computed here rather
    # than in the browser so the manual message and the automatic one are produced by the
    # exact same rules -- staff should never be offered text the system itself wouldn't send.
    today = timezone.localdate()
    tag_colors = SiteSettings.load().tag_colors()
    holds_by_gown = _other_holds_by_gown(
        {i.gown_id for r in reservations for i in r.items.all() if i.gown_id}
    )
    item_holds = {}
    # Which gowns still HAVE their rest block (the cooldown after the return): the calendars only guard the rest days of those (staff may have released one on purpose).
    rest_item_ids = set(
        GownUnavailability.objects.filter(auto_for_item_id__in=[i.id for r in reservations for i in r.items.all()]).values_list("auto_for_item_id", flat=True)
    )
    # Which waiting gowns can't be got ready, and why: Gown Monitoring's own check, asked once for the whole page.
    from .monitoring import READY_AHEAD_DAYS, gown_problems, page_url as monitoring_url      # imported here: monitoring imports this module
    problems = gown_problems([i for r in reservations for i in r.items.all() if i.stage == ReservationItem.Stage.PICKUP], today)
    for reservation in reservations:
        for item in reservation.items.all():
            # The exact gown this line is matched to + its tag color, shown under the
            # gown name so staff at pick-up can find the right dress among look-alikes.
            item.gown_code, item.tag_color, item.tag_hex = _item_gown_tag(item, tag_colors)
            # What the gown's name opens when clicked: its picture and the line under the name (arabela_admin/gown_photo.py).
            item.window_photo, item.window_sub = gown_photo.photo_url(item), gown_photo.subtitle(item, item.tag_color)
            item.window_side, item.window_back = gown_photo.other_views(item)
            item.suggested_reminder = reservation_reminders.suggested_message(item, today)
            # What the customer originally booked (never touched by a later change --
            # see the model) next to the current dates, plus the status remarks. The
            # early / late counts the Php 200/day charge is based on come from comparing
            # the two; deliberately day counts only, no peso amounts.
            item.scheduled_pickup = item.original_rental_date or item.rental_date
            item.scheduled_return = item.original_return_date or item.return_date
            item.effective_stage = _effective_stage(item, today)
            item.remarks = _item_remarks(item, today)
            item.line_remarks = [r for r in item.remarks if not _is_change_note(r)]       # the status words shown on the gown's line
            item.note_remarks = [r for r in item.remarks if _is_change_note(r)]           # the notes about moved dates, inside its dots
            item.circle = _gown_circle(item, today)
            item.has_rest = item.id in rest_item_ids
            # The event day outside the gown's own days (a pick-up moved past it): the row says so and offers "Set new event date".
            item.event_off = item.stage not in ReservationItem.FINISHED_STAGES and not item.rental_date <= item.effective_event_date <= item.return_date
            # The fee for the dates as they stand (reservations/ledger.py): ₱ per day per gown, counted from the ORIGINAL return date up to the planned return (or up to
            # today when the gown is out and already past it), read as a date change fee (the days the return was moved) and an overdue fee (the days past the agreed
            # date). Display only; the Payments page keeps working out the real, so-far figure.
            rate = int(reservation.late_fee_per_day or 0)
            # One count for every fee (reservations/ledger.fee_days): a free-days booking's early pick-up and later return days as well.
            planned_days = reservation_ledger.fee_days(item, today, planned=True)
            item.early_days_planned = planned_days[reservation_ledger.EARLY_FEE]
            item.later_days_planned = planned_days[reservation_ledger.LATER_FEE]
            item.change_days_planned = planned_days[reservation_ledger.CHANGE_FEE]
            item.overdue_days_planned = planned_days[reservation_ledger.OVERDUE_FEE]
            item.late_days_planned = sum(planned_days.values())
            item.late_fee_planned = Decimal(item.late_days_planned * rate)
            item.early_fee_planned = Decimal(item.early_days_planned * rate)
            item.later_fee_planned = Decimal(item.later_days_planned * rate)
            item.change_fee_planned = Decimal(item.change_days_planned * rate)
            item.overdue_fee_planned = Decimal(item.overdue_days_planned * rate)
            # The rows under the gown's dates: each fee with the days it counts and what they cost.
            item.fee_rows = active_booking_view.fee_rows(item, planned_days, rate, today)
            # What the change-date calendar needs: the free days (a free-days booking) and the earliest day the return may go back to.
            item.return_floor = _return_floor(item)
            # The day the later return days run up to: the return date, or the day first booked when staff moved it further (that part is a date change).
            item.later_until = min(item.return_date, item.scheduled_return)
            if item.stage == ReservationItem.Stage.RETURNED:
                item.late_fee_kind = "back"
            elif item.stage in reservation_ledger.OUT_STAGES and item.return_date and today > item.return_date:
                item.late_fee_kind = "sofar"
            else:
                item.late_fee_kind = "planned"
            # Everything else holding this same physical gown, so the Change pick-up /
            # return calendars can grey out the days that are taken and say why. The
            # server still decides (_schedule_conflict); this is only the early guide.
            item_holds[item.id] = [
                h for h in holds_by_gown.get(item.gown_id, []) if h["itemId"] != item.id
            ] if item.gown_id else []

        # The Status column shows this, not the raw reservation.status: a stage
        # change made on the Rental Schedule calendar (item.stage) is otherwise
        # invisible here, since nothing ever writes it back onto the reservation
        # itself -- reservation.status only ever becomes Overdue if something
        # explicitly sets it, which nothing in this codebase does. Computed fresh
        # on every load instead of stored, so it can never go stale, and reused
        # by Payment Verification, Security Deposits, the reminder sweep, etc.
        # exactly as before -- only what THIS page displays changes.
        reservation.has_overdue_item = any(
            item.effective_stage == ReservationItem.Stage.OVERDUE for item in reservation.items.all()
        )

        # "Cancel booking": offered only while nothing in the booking has been picked up (reservations.cancellation). A gown
        # the shop already cancelled is no longer part of the booking, so it is left out of every question below.
        booking_items = list(reservation.items.all())
        live_items = [i for i in booking_items if i.stage != ReservationItem.Stage.CANCELLED]
        # What the closed line of this booking shows: the first pick-up and the last return of the gowns still in it (a gown the
        # shop cancelled is no longer part of the booking), and how many gowns that is. Display only -- no rule reads these.
        dated = live_items or booking_items
        reservation.span_start = min((i.rental_date for i in dated), default=None)
        reservation.span_end = max((i.return_date for i in dated), default=None)
        reservation.gown_count = len(live_items)
        # The table's own columns (display only): the first event day (and the last, when the gowns are for different days), the total rental price, and -- when the
        # gown that gives the first pick-up / last return was moved -- the day it was booked for, shown as "was ...".
        reservation.multi_gown = len(live_items) > 1
        reservation.event_off = any(i.event_off for i in live_items)
        reservation.span_event_start = min((i.effective_event_date for i in dated), default=None)
        reservation.span_event_end = max((i.effective_event_date for i in dated), default=None)
        reservation.total_rental = sum((i.rental_price or Decimal("0") for i in dated), Decimal("0"))
        first_out = min(dated, key=lambda i: i.rental_date, default=None)
        last_back = max(dated, key=lambda i: i.return_date, default=None)
        reservation.pickup_was = first_out.scheduled_pickup if first_out is not None and first_out.scheduled_pickup != first_out.rental_date else None
        reservation.return_was = last_back.scheduled_return if last_back is not None and last_back.scheduled_return != last_back.return_date else None
        # Every gown still part of the booking is back: shown as Completed (a booking's own status stays "Confirmed"),
        # and not counted in the dashboard's Active Rentals tile.
        reservation.is_completed = _all_back(live_items)
        # Where this booking stands, for the badge and the filter buttons: Overdue (a gown is late) beats Active (a gown has gone out and
        # the rental has started) beats Confirmed (waiting for the first pick-up). Completed bookings are left off the page below.
        reservation.overdue_days = max(
            (_days_late(i, today) or 0 for i in live_items if i.effective_stage == ReservationItem.Stage.OVERDUE), default=0
        )
        # What the booking still owes (reservations/ledger.py): the Balance chip, and the warning when a gown is marked picked up before it is paid.
        money = reservation_ledger.statement(reservation, today)
        reservation.balance_due = money.balance_due
        reservation.extra_paid = money.extra_received                                   # already paid over the deposit (the change-date calendar reads it)
        reservation.balance_text = f"{money.balance_due:,.2f}"
        # The booking's fees (all its gowns) and how they sit against the security deposit: they come out of the deposit; what does not fit is still to pay.
        reservation.late_fee_planned = sum((i.late_fee_planned for i in booking_items), Decimal("0"))
        reservation.late_days_planned = sum(i.late_days_planned for i in booking_items)
        reservation.change_fee_planned = sum((i.change_fee_planned for i in booking_items), Decimal("0"))
        reservation.overdue_fee_planned = sum((i.overdue_fee_planned for i in booking_items), Decimal("0"))
        reservation.change_days_planned = sum(i.change_days_planned for i in booking_items)
        reservation.overdue_days_planned = sum(i.overdue_days_planned for i in booking_items)
        reservation.early_fee_planned = sum((i.early_fee_planned for i in booking_items), Decimal("0"))
        reservation.later_fee_planned = sum((i.later_fee_planned for i in booking_items), Decimal("0"))
        reservation.extra_days_fee_planned = reservation.early_fee_planned + reservation.later_fee_planned
        reservation.extra_days_planned = sum(i.early_days_planned + i.later_days_planned for i in booking_items)
        # Measured against the deposit paid -- or, when nothing is paid yet (a walk-in that pays at pick-up), the deposit the booking was made with:
        # the fee comes out of it once it is paid, so an unpaid deposit never makes every fee look "over the deposit".
        reservation.fee_deposit_paid = money.deposit_paid
        reservation.fee_deposit_basis = (money.deposit_paid if money.deposit_paid > 0 else money.deposit) + money.change_held
        reservation.change_held = money.change_held
        reservation.fee_over_deposit = max(reservation.late_fee_planned + money.deductions_total - reservation.fee_deposit_basis, Decimal("0"))
        reservation.fee_over_paid = reservation.pays_over_deposit and money.extra_received >= reservation.fee_over_deposit > 0
        for gown_item in booking_items:
            gown_item.fee_others = reservation.late_fee_planned - gown_item.late_fee_planned + money.deductions_total   # what the rest of the booking already takes from the deposit
        reservation.has_receipt = reservation_payments.has_receipt(reservation)       # the Receipt button is shown only when there is a receipt to show
        reservation.id_chip = _id_badge(reservation, owner)                            # the "Valid ID" chip in the opened booking
        # Missed pick-up: a gown still here after its pick-up time ended (7 PM). What may be done about it, and about a gown long overdue.
        for gown_item in booking_items:
            gown_item.missed = pickup_rules.missed_days(gown_item) if gown_item.stage == ReservationItem.Stage.PICKUP else 0
            gown_item.return_passed = gown_item.stage == ReservationItem.Stage.PICKUP and today > gown_item.return_date   # needs a new return date
            _set_preparation(gown_item, problems, today, READY_AHEAD_DAYS, monitoring_url)
            overdue_for = not_returned.days_overdue(gown_item, today)
            gown_item.can_report = overdue_for >= not_returned.REPORT_AFTER_DAYS
            gown_item.report_days = overdue_for
        missed_gowns = [i for i in live_items if i.missed]
        reservation.missed_days = max((i.missed for i in missed_gowns), default=0)
        reservation.missed_event_passed = bool(missed_gowns) and min(i.effective_event_date for i in missed_gowns) < today
        reservation.missed_event_today = bool(missed_gowns) and min(i.effective_event_date for i in missed_gowns) == today
        reservation.report_due = any(i.can_report for i in live_items)
        reservation.state = _booking_state(booking_items, today)
        # What the list shows (arabela_admin/active_booking_view.py, display only): the money pill with the lists behind it, the date the
        # booking is waiting for (its heading and its place in the list), and for each gown its free days, last reminder and date buttons.
        reservation.money_view = active_booking_view.money(
            money, [d for d in reservation.deductions.all() if not d.is_void],
            {reservation_ledger.EARLY_FEE: reservation.early_fee_planned, reservation_ledger.LATER_FEE: reservation.later_fee_planned,
             reservation_ledger.CHANGE_FEE: reservation.change_fee_planned, reservation_ledger.OVERDUE_FEE: reservation.overdue_fee_planned},
            reservation.multi_gown)
        reservation.next_date = active_booking_view.next_date(live_items, reservation.state, today)
        if reservation.state == "missed" and reservation.next_date and reservation.next_date["kind"] == "pickup":
            reservation.next_date.update(late=True, when=f"{_plural_days(reservation.missed_days)} late")
        reservation.collect_when = active_booking_view.collect_when(money, live_items, today)
        # When it was booked, on the shop's own clock (a walk-in: when staff saved it; online: when the customer paid), and the days it had money
        # ("Booking" and "Paid" in the date bar).
        reservation.booked_at = timezone.localtime(reservation.created_at)
        reservation.money_days = dashboard_money.booking_money_days(reservation.payments.all())
        # The date columns: the column of the date it is waiting for shows THAT date (a booking with several gowns says its first / last one under it).
        waits_for = reservation.next_date or {}
        reservation.column_pickup = waits_for.get("day") if waits_for.get("kind") == "pickup" else reservation.span_start
        reservation.column_return = waits_for.get("day") if waits_for.get("kind") == "return" else reservation.span_end
        for gown_item in booking_items:
            gown_item.strip = active_booking_view.day_strip(gown_item)
            gown_item.reminded_at = active_booking_view.last_reminder(reservation.timeline, gown_item)
            finished = gown_item.stage in ReservationItem.FINISHED_STAGES
            gown_item.may_change_pickup = not finished and not gown_item.picked_up_on and gown_item.stage == ReservationItem.Stage.PICKUP
            gown_item.may_change_return = not finished and not gown_item.returned_on
            gown_item.date_step = "pickup" if gown_item.may_change_pickup else "return"      # where the Change dates window starts
        reservation.can_cancel = reservation_cancellation.can_cancel(reservation, booking_items)
        if reservation.can_cancel:
            # what the cancel window says: what goes back and what of the deposit is kept (the cancellation rule), and what goes back if it is the
            # shop's fault (everything)
            others = max(money.received - money.deposit_paid - money.refunded, Decimal("0"))
            outcome = reservation_cancellation.outcome_if_cancelled(reservation, money)
            reservation.cancel_back = _amount_or_blank(others + outcome["back"])
            reservation.cancel_kept = _amount_or_blank(outcome["kept"])
            reservation.cancel_back_shop = _amount_or_blank(others + outcome["back"] + outcome["kept"])
            event = min(i.effective_event_date for i in live_items)
            reservation.cancel_event_text = _event_when_text(event, today)
            reservation.cancel_urgent = (event - today).days < 0   # the event is over and the gown was never collected
            reservation.cancel_gowns = ", ".join(i.gown_name for i in live_items)


        # "Cancel gown": every gown still waiting for pick-up can be cancelled on its own, in any booking that has more than
        # one gown left (a booking with just one is cancelled with Cancel booking above). And when two or more are waiting
        # while another gown has already gone out or come back -- so the whole booking can't be cancelled -- one button
        # cancels all of those at once.
        for item in booking_items:
            item.can_cancel_gown = False
        waiting = [i for i in live_items if i.stage == ReservationItem.Stage.PICKUP]
        gown_cancel_ok = reservation_cancellation.can_cancel_gowns(reservation) and len(live_items) > 1
        if gown_cancel_ok:
            for item in waiting:
                item.can_cancel_gown = True
                item.cancel_event_text = _event_when_text(item.effective_event_date, today)
                item.cancel_urgent = item.effective_event_date < today
                item.cancel_back = _amount_or_blank(reservation_cancellation.rental_back_if_gowns_cancelled(money, [item]))
        reservation.show_cancel_unpicked = gown_cancel_ok and len(waiting) >= 2 and not reservation.can_cancel
        if reservation.show_cancel_unpicked:
            first_event = min(i.effective_event_date for i in waiting)
            reservation.unpicked_count = len(waiting)
            reservation.unpicked_ids = ",".join(str(i.id) for i in waiting)
            reservation.unpicked_names = ", ".join(i.gown_name for i in waiting)
            reservation.unpicked_event_text = _event_when_text(first_event, today)
            reservation.unpicked_urgent = first_event < today
            reservation.unpicked_back = _amount_or_blank(reservation_cancellation.rental_back_if_gowns_cancelled(money, waiting))

    # A cancellation request a staff member sent for a booking is shown on it until the owner answers (reservations/cancel_requests.py).
    from arabela_admin.cancel_request_views import request_row
    waiting_requests = {
        w.reservation_id: request_row(w, user=request.user)
        for w in reservation_cancel_requests.pending().filter(reservation__in=[r.id for r in reservations])
    }
    # New dates the customer was asked to pay for first (reservations/date_requests.py), shown on the booking until paid or closed.
    pay_requests = {
        w.reservation_id: date_request_row(w)
        for w in DateChangeRequest.objects.filter(
            reservation__in=[r.id for r in reservations], status=DateChangeRequest.Status.WAITING, expires_at__gt=timezone.now())
        .select_related("item", "reservation")
    }
    for reservation in reservations:
        reservation.cancel_request = waiting_requests.get(reservation.id)
        reservation.pay_request = pay_requests.get(reservation.id)

    # This page is for rentals that are still running. A booking whose every gown is back is finished: it lives on in All Bookings and
    # Rental History, so it leaves this list. In date order, by the day each booking is waiting for, so the list reads under date headings: the
    # missed days (the oldest first: the most days overdue on top) come before today and the days to come. A tie keeps overdue ones first.
    running = [r for r in reservations if not r.is_completed]
    running.sort(key=lambda r: (r.next_date["day"] if r.next_date else date.max, 0 if r.state == "overdue" else 1, -r.overdue_days))
    # Every gown that is out carries the numbers its "Mark as returned" window works from, so the totals show the moment it opens. No query is added.
    next_pickups = gown_return.waiting_pickups(reservations, today)
    for reservation in running:
        for item in reservation.items.all():
            if item.stage in reservation_ledger.OUT_STAGES:
                item.return_totals = json.dumps(gown_return.figures(reservation, item, today, gown_return.next_pickup(next_pickups, item)))
    state_counts = {"all": len(running)}
    for key in ("confirmed", "missed", "active", "overdue"):
        state_counts[key] = sum(1 for r in running if r.state == key)
    # What staff should know about each customer from earlier bookings (no-shows, gowns not returned): two questions for the whole list.
    customer_marks = reservation_marks.marks_for(running)
    for reservation in running:
        reservation.customer_marks = customer_marks.get(reservation.id, [])
        reservation.mark_short = reservation.customer_marks[0].split(" (")[0] if reservation.customer_marks else ""

    return render(
        request,
        "arabela_admin/active-reservations.html",
        {
            "page": "active", "reservations": running, "state_counts": state_counts, "item_holds": item_holds,
            "this_year": today.year,          # a date of another year is written with its year
            # The shop's own "today" (Asia/Manila), so the calendars grey out past days by
            # the same clock the server enforces -- not the browser's.
            "today_iso": today.isoformat(),
            # Only the owner answers a cancellation request (the server makes the same test).
            "can_answer_cancel_requests": _is_owner(request),
            # The limits the date-change calendar greys out by (the server enforces the same ones).
            "cooldown_days": COOLDOWN_DAYS, "pickup_max_days": PICKUP_MAX_DAYS_AHEAD, "return_max_days": RETURN_MAX_DAYS_AHEAD,
            "online_pay": gateway.enabled(),
            "repairs": gown_return.REPAIRS, "repair_note_max": gown_return.NOTE_MAX,          # the "Mark as returned" window
            "gown_categories": sorted(set(Gown.objects.order_by().values_list("category", flat=True))),      # the "Change gown" window
        },
    )


def _waiting_text(created_at, today):
    """How long a booking has been waiting for an answer: 'Requested today', 'Waiting 1 day', 'Waiting 5 days' (the shop's own calendar day)."""
    days = max(0, (today - timezone.localtime(created_at).date()).days)
    if days == 0:
        return "Requested today"
    return f"Waiting {days} day{'s' if days != 1 else ''}"


def _same_gcash_number_elsewhere(reservations):
    """{reservation id: 'RSV-..., RSV-...'} for every booking here whose GCash reference number is also on ANOTHER booking (the same
    answer as Reservation.gcash_duplicate_codes, worked out for the whole list in ONE query instead of one query per booking)."""
    def numbers_of(r):
        return {number for number in (r.gcash_reference, r.proof_typed_reference) if number}

    numbers = set().union(*[numbers_of(r) for r in reservations]) if reservations else set()
    if not numbers:
        return {}
    holders = {}            # number -> [(booking id, booking code)] for every booking carrying it, as the typed number or the receipt's own
    rows = (
        Reservation.objects.filter(Q(gcash_reference__in=numbers) | Q(proof_typed_reference__in=numbers))
        .order_by("created_at").values_list("pk", "gcash_reference", "proof_typed_reference", "reference_code")
    )
    for pk, read, typed, code in rows:
        for number in {read, typed}:
            if number in numbers:
                holders.setdefault(number, []).append((pk, code))
    result = {}
    for r in reservations:
        mine = numbers_of(r)
        if not mine:
            continue
        others = []
        for number in sorted(mine):
            for pk, code in holders.get(number, []):
                if pk != r.id and code not in others:
                    others.append(code)
        result[r.id] = ", ".join(others)
    return result


@_require_admin_staff
def pending_approval_view(request):
    if _approval_step_gone():
        return redirect("arabela_admin:reservation_records")
    reservations = reservation_timeline.attach_to_reservations(
        Reservation.objects.filter(status=Reservation.Status.PENDING)
        .select_related("customer__profile")
        # The receipts come with the staff member who attached each one: the "View payment" window on this page shows them, and this
        # keeps that from costing a query per booking.
        .prefetch_related("items__gown", _receipts_prefetch(), "payments")
        # The booking that has waited longest comes first, so nothing sits forgotten at the bottom of a long list.
        .order_by("created_at", "id")
    )
    tag_colors = SiteSettings.load().tag_colors()
    today = timezone.localdate()
    duplicates = _same_gcash_number_elsewhere(reservations)
    reservation_owner_check.annotate_waiting(reservations)
    for reservation in reservations:
        # A booking staff recorded but not paid yet (walk-in, Facebook, phone): no online proof to check -- staff attach the
        # shop's receipt when the customer pays, then Approve.
        reservation.receipt_count = len(reservation.receipt_records.all())
        reservation.receipts_are_complete = reservation.receipts_complete(list(reservation.receipt_records.all()))
        items = list(reservation.items.all())
        for item in items:
            item.gown_code, item.tag_color, item.tag_hex = _item_gown_tag(item, tag_colors)
            # What the gown's name opens when clicked: its picture and the line under the name (arabela_admin/gown_photo.py).
            item.window_photo, item.window_sub = gown_photo.photo_url(item), gown_photo.subtitle(item, item.tag_color)
            item.window_side, item.window_back = gown_photo.other_views(item)
        # What the closed line of this booking shows (display only -- nothing reads these): how many gowns, the first pick-up and the
        # last return, how long it has waited, and whether the same GCash number is on another booking.
        reservation.gown_count = len(items)
        reservation.span_start = min((i.rental_date for i in items), default=None)
        reservation.span_end = max((i.return_date for i in items), default=None)
        reservation.waiting_text = _waiting_text(reservation.created_at, today)
        reservation.gcash_dups = duplicates.get(reservation.id, "")
    return render(
        request,
        "arabela_admin/pending-approval.html",
        {"page": "pending", "reservations": reservations, "viewer_is_owner": _is_owner(request)},
    )


# A gown counts as "due for a check" once nobody has confirmed it's physically there
# for this many days (or never has).
CHECK_STALE_DAYS = 7
_REMOVAL_LOG_LIMIT = 500


def _decorate_gowns_for_catalog(gowns, tag_colors, now):
    """Sets the per-gown display fields the catalog needs -- tag color, the number staff
    read off the tag, the search text, and how long since the last physical check --
    directly on each Gown instance, so the table row and the client-side filter data
    (gowns_min) are both built from the SAME values and can never disagree.

    The search text is one lowercase string per gown: ID, name, category, real color,
    size, tag color, and the tag number in every form staff might type it ("012",
    "12", "#12"). The catalog splits what staff type into words and requires every word
    to appear, so "white 012" or "blue #4" both work."""
    for g in gowns:
        g.tag_color = tag_colors.get(g.category, "White")
        g.tag_hex = TAG_COLOR_HEX.get(g.tag_color, "#FFFFFF")
        number = g.tracking_number
        g.tag_number = f"{number:03d}" if number is not None else "—"
        # "tag" / "no." are in there so a natural phrase like "white tag 12" or "tag no. 012"
        # (every word must match) finds the gown, not just the bare number.
        parts = [g.gown_id, g.name, g.category, g.color_name, g.size, g.tag_color, "tag"]
        if number is not None:
            parts += ["no.", f"{number:03d}", str(number), f"#{number}"]
        g.search_hay = " ".join(parts).lower()
        if g.last_checked_at is None:
            g.days_since_check = None
            g.check_label = "Never checked"
        else:
            g.days_since_check = max(0, (now - g.last_checked_at).days)
            when = timezone.localtime(g.last_checked_at)
            who = _staff_display_name(g.last_checked_by) if g.last_checked_by_id else ""
            g.check_label = f"Checked {when:%b} {when.day}" + (f" by {who}" if who else "")


def _holder_range(start, end, today):
    """A booking's pick-up to return window, short enough for a table cell: 'Oct 12', 'Oct 12–15',
    'Oct 30 – Nov 2'. The year only appears when it isn't this year."""
    def day(d, with_month=True):
        return f"{d:%b} {d.day}" if with_month else str(d.day)

    year = f", {end.year}" if end.year != today.year or start.year != today.year else ""
    if start == end:
        return day(start) + year
    if (start.year, start.month) == (end.year, end.month):
        return f"{day(start)}\u2013{day(end, with_month=False)}{year}"
    return f"{day(start)} \u2013 {day(end)}{year}"


def _reserved_gown_holders(gowns, today):
    """For every Reserved gown, who it is held for: the live bookings on that physical gown,
    nearest first, each with the page that booking can be opened on. Uses the same rule as the
    delete guard and the availability calendars (_holding_items), so Gown Catalog can never name a
    booking those pages don't count. A booking still awaiting payment approval links to Pending
    Approval (Active Reservations doesn't list it yet); a confirmed / picked-up / overdue one links
    to Active Reservations, filtered to its reference code -- the same link Booking Details uses.
    A Reserved gown with NO live booking (status set by hand) simply has an empty list."""
    reserved_ids = [g.id for g in gowns if g.status == Gown.Status.RESERVED]
    holders = defaultdict(list)
    if not reserved_ids:
        return holders
    items = (
        _holding_items(reserved_ids)
        .select_related("reservation__customer__profile")
        .order_by("rental_date", "id")
    )
    for item in items:
        reservation = item.reservation
        if reservation.status == Reservation.Status.PENDING:
            page = "arabela_admin:pending_approval"
        elif reservation.status in _SCHEDULED_STATUSES:
            page = "arabela_admin:active_reservations"
        else:
            page = ""  # no admin page lists it, so there is nothing honest to link to
        holders[item.gown_id].append({
            "customer": reservation.display_customer_name,
            "reference": reservation.reference_code,
            "range": _holder_range(item.rental_date, item.return_date, today),
            "pending": reservation.status == Reservation.Status.PENDING,
            "url": reverse(page) + "?" + urlencode({"search": reservation.reference_code}) if page else "",
        })
    return holders


@require_http_methods(["GET"])
def admin_notifications_feed_view(request):
    """The header bell's live feed: what needs attention right now, as JSON, for the bell's script
    to poll. `?v=` is the version the browser already shows; if nothing changed the answer is a
    tiny {"unchanged": true}. A signed-out or expired session gets a JSON 401 (not a redirect to a
    login page the script would mistake for data), which tells the bell to say so and stop."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    from arabela_admin.notifications import feed_payload

    response = JsonResponse(feed_payload(request.user, request.GET.get("v", "")))
    response["Cache-Control"] = "no-store"
    return response


@require_http_methods(["POST"])
def admin_notifications_read_view(request):
    """{"keys": [...]}: the notifications this admin account just clicked, or cleared with "Mark all as read". They leave ITS bell only; nothing
    about any booking changes, so it is not an audited action. Needs the page's CSRF token like every other change."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    from arabela_admin import notifications

    try:
        data = json.loads(request.body or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        data = None
    keys = notifications.valid_keys(data.get("keys")) if isinstance(data, dict) else None
    if keys is None:
        return JsonResponse({"error": "Invalid request."}, status=400)
    try:
        notifications.mark_read(request.user, keys)
    except notifications.NotReady:
        return JsonResponse({"error": "Notifications can't be saved yet: the database needs its update."}, status=503)
    return JsonResponse({"success": True})


@_require_admin_staff
def gown_catalog_view(request):
    today = timezone.localdate()
    now = timezone.now()
    site_settings = SiteSettings.load()
    tag_colors = site_settings.tag_colors()
    # one query (plus the staff name for "checked by"); iterated by the row loop AND below
    gowns = list(Gown.objects.select_related("last_checked_by"))
    # Category, then the number staff read off the tag -- so a category's gowns list in
    # the order they were added, instead of grouped by color with the numbers jumping
    # around inside each color. Gowns with no readable number sink to the end of their
    # category; the ID is only the tiebreaker (old IDs repeat 001 across colors).
    gowns.sort(key=lambda g: (
        g.category,
        g.tracking_number if g.tracking_number is not None else 10**9,
        g.gown_id,
    ))
    _decorate_gowns_for_catalog(gowns, tag_colors, now)
    # Who each Reserved gown is reserved for -- shown under its status and in its View window.
    holders_by_gown = _reserved_gown_holders(gowns, today)
    # How many gowns share each design (name + category): they carry the same fabric and description.
    design_counts = defaultdict(int)
    for g in gowns:
        design_counts[(g.category, g.name.strip().casefold())] += 1
    for g in gowns:
        g.holders = holders_by_gown.get(g.id, [])
        g.design_sizes = design_counts[(g.category, g.name.strip().casefold())]

    # Minimal per-gown data the catalog's Alpine layer needs for the client-side
    # "no gowns match your filters" count and the select-all-visible checkbox. Kept
    # separate from the rendered rows, but built from the same `gowns` list so the
    # two can never drift. `hay` is the row's own search haystack.
    gowns_min = [
        {
            "id": g.id,
            "category": g.category,
            "status": g.status,
            "hay": g.search_hay,
            # None = never checked. Lets the "not checked lately" filter count and
            # select-all-visible agree with which rows the table actually shows.
            "check_days": g.days_since_check,
            "check_label": g.check_label,
            # color_name/color_code: lets the Add/Edit modal warn about a code clash
            # (and suggest a free one) against every REAL gown already in the catalog,
            # not just the 36 presets, without a separate request for that check.
            "color_name": g.color_name,
            "color_code": g.color_code,
        }
        for g in gowns
    ]

    # Keyed by gown pk so the catalog's Alpine modal can look up whichever gown the
    # staffer opened without re-fetching. Expired blocks are left out -- a finished
    # cleaning window is history and the gown is already back in the pool.
    blocks_by_gown = defaultdict(list)
    for block in GownUnavailability.objects.filter(end_date__gte=today):
        blocks_by_gown[block.gown_id].append({
            "id": block.id,
            "start": block.start_date.isoformat(),
            "end": block.end_date.isoformat(),
            "range": (
                block.start_date.strftime("%b %d, %Y")
                if block.start_date == block.end_date
                else f'{block.start_date.strftime("%b %d")} – {block.end_date.strftime("%b %d, %Y")}'
            ),
            "reason": block.reason,
            "note": block.note,
            "active": block.covers_today,
            "delete_url": reverse("arabela_admin:gown_block_delete", args=[block.id]),
            "preview_url": reverse("arabela_admin:gown_block_release_preview", args=[block.id]),
        })

    # Counted from `gowns`, already fetched above -- no extra query. Out-of-Stock
    # excluded, matching every other "in stock" tally on this page. This one list
    # backs the category filter dropdown, the Add/Edit Gown dropdown, AND the
    # browse-by-category chip strip below, instead of each hardcoding its own copy
    # of Gown.Category (the old, easy-to-forget pattern that needed a manual edit in
    # 4 separate places every time a category was added).
    custom_by_name = {c.name: c for c in CustomCategory.objects.all()}
    from gowns.context_processors import _CATEGORIES, _MEN_KEYS
    category_names = [*visible_builtin_names(), *custom_by_name]
    builtin_keys = {c["label"]: c["key"] for c in _CATEGORIES}
    category_rows = [
        {
            "key": key,
            "label": key,
            # The owner's own categories can be removed again (while empty); built-in ones can't.
            "custom": key in custom_by_name,
            "id": custom_by_name[key].id if key in custom_by_name else None,
            "audience": custom_by_name[key].audience if key in custom_by_name else "",
            # Where the customer site lists it: the owner's choice for theirs, fixed for built-ins.
            "audience_label": (
                CustomCategory.Audience(custom_by_name[key].audience).label if key in custom_by_name
                else (CustomCategory.Audience.MEN if builtin_keys.get(key) in _MEN_KEYS else CustomCategory.Audience.WOMEN).label
            ),
            "total": sum(1 for g in gowns if g.category == key),
            "count": sum(
                1 for g in gowns
                if g.category == key and g.status != Gown.Status.OUT_OF_STOCK
            ),
            # The category's physical-tag color, so the Add Gown form and the Tag Colors
            # section read it from the same row the rest of the category data lives in.
            "tag_color": tag_colors.get(key, "White"),
            "tag_hex": TAG_COLOR_HEX.get(tag_colors.get(key, "White"), "#FFFFFF"),
        }
        for key in category_names
    ]

    # The Removal Log panel -- every gown ever removed and why, newest first. Capped so
    # the page can't grow without bound; the cap is far above what a single shop's
    # catalog could realistically remove.
    gown_removals = list(GownRemoval.objects.all()[:_REMOVAL_LOG_LIMIT])
    removal_hays = []
    for removal in gown_removals:
        removal.number_label = f"{removal.tracking_number:03d}" if removal.tracking_number is not None else "—"
        # One lowercase string per log entry for the panel's search box (ID, the number in
        # every form staff might type it, name, category, reason, note, who removed it).
        number = removal.tracking_number
        removal_hays.append(" ".join(filter(None, [
            removal.gown_id, removal.name, removal.category, removal.get_reason_display(),
            removal.note, removal.removed_by_name,
            f"{number:03d} {number} #{number}" if number is not None else "",
        ])).lower())

    # "Blocked Gowns" tile/list -- every gown with an active block TODAY, right
    # here in Inventory instead of only on the Rental Schedule calendar, so staff
    # can find one and release it without leaving this page. Sorted so whichever
    # gown frees up soonest is checked first. At most one active block per gown
    # (an overlapping block on the same gown is rejected at creation), so each
    # blocked gown contributes exactly the one block that covers today.
    blocked_gowns_today = []
    for g in gowns:
        active_block = next((b for b in blocks_by_gown.get(g.id, []) if b["active"]), None)
        if active_block:
            blocked_gowns_today.append({"gown": g, "block": active_block})
    blocked_gowns_today.sort(key=lambda row: row["block"]["end"])
    # The strip's five figures: the same one-box-per-gown rule as the dashboard tile (gown_inventory.py).
    inventory = gown_inventory.split(
        ((g.id, g.status) for g in gowns), (row["gown"].id for row in blocked_gowns_today),
    )
    # The status filter lists a gown under the same box it is counted in: an Available gown with a block today is "Blocked", not "Available".
    blocked_ids = {row["gown"].id for row in blocked_gowns_today}
    for g in gowns:
        g.filter_box = gown_inventory.box_of(g.status, g.id in blocked_ids)
    for mini in gowns_min:
        if mini["id"] in blocked_ids:
            mini["box"] = gown_inventory.box_of(mini["status"], True)

    return render(
        request,
        "arabela_admin/gown-catalog.html",
        {
            "page": "gown",
            "gowns": gowns,
            "gowns_min": gowns_min,
            # The one list the Add/Edit dropdown, the live color-code warning, and the
            # live suggestion all read -- see GOWN_COLOR_PRESETS's own docstring.
            "color_presets": [{"name": n, "code": c} for n, c in GOWN_COLOR_PRESETS],
            "gown_blocks": dict(blocks_by_gown),
            "gown_holders": dict(holders_by_gown),
            # Cooldown is left out on purpose -- it's the label the system uses for
            # its own auto-added post-rental blocks (see reservation_submit), not a
            # reason a staff member would ever pick by hand for a new one.
            "block_reasons": [r for r in GownUnavailability.Reason.values if r != GownUnavailability.Reason.COOLDOWN],
            "today_iso": today.isoformat(),
            "total_gowns_count": len(gowns),
            "available_count": inventory["available"],
            "reserved_count": inventory["reserved"],
            "blocked_count": inventory["blocked"],
            "out_of_stock_count": inventory["out_of_stock"],
            "blocked_gowns_today": blocked_gowns_today,
            "category_rows": category_rows,
            "has_custom_categories": bool(custom_by_name),
            # Tag Colors: everyone sees the list, only the owner gets the edit controls.
            # Decided HERE from _is_owner(request) -- the same check the save endpoint
            # enforces -- rather than the context-processor's admin_is_owner flag, which
            # can disagree for an admin account that has no UserProfile.
            "can_edit_tag_colors": _is_owner(request),
            "tag_colors_data": {
                key: {"color": tag_colors.get(key, "White"), "hex": TAG_COLOR_HEX.get(tag_colors.get(key, "White"), "#FFFFFF")}
                for key in category_names
            },
            "tag_palette_data": {name: hex_ for name, hex_ in TAG_COLOR_PALETTE},
            "tag_palette": [{"name": name, "hex": hex_} for name, hex_ in TAG_COLOR_PALETTE],
            "gown_removals": gown_removals,
            "removal_hays": removal_hays,
            "removal_reasons": [
                {"value": value, "label": label} for value, label in GownRemoval.Reason.choices
            ],
            "check_stale_days": CHECK_STALE_DAYS,
            "checked_recent_count": sum(
                1 for g in gowns
                if g.days_since_check is not None and g.days_since_check < CHECK_STALE_DAYS
            ),
            # The chip strip doesn't show all 15 with equal weight -- a shop that has
            # only just started stocking one category would otherwise show a wall of
            # zeros next to it, which reads as broken more than "not stocked yet".
            # Populated categories surface first, by how much stock they actually
            # carry; empty ones collapse behind a single "+N more" toggle instead.
            "category_rows_populated": sorted(
                (row for row in category_rows if row["count"] > 0),
                key=lambda row: row["count"], reverse=True,
            ),
            "category_rows_empty": [row for row in category_rows if row["count"] == 0],
        },
    )


# "Reserved" is the system's word for "a booking is holding this gown": it is set when a booking is approved or picked up and cleared when
# the booking is cancelled, rejected or returned. Setting it by hand left gowns stuck as Reserved with no booking behind them (the customer
# calendar goes by booking dates, so it never held the gown for anyone) and inflated every Reserved count. So the three places staff can set a
# status by hand -- the View window button, the bulk toolbar and Add Gown -- all refuse it with this one message.
RESERVED_IS_AUTOMATIC_MESSAGE = (
    "Reserved is set automatically when a booking is approved. To hold a gown for a customer, make a booking in New Booking."
)


@require_http_methods(["POST"])
@audited('gown.status', 'Gowns', audit_describe.gown_status, before=audit_describe.before_gown)
def gown_status_update_view(request, gown_id):
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    try:
        gown = Gown.objects.get(id=gown_id)
    except Gown.DoesNotExist:
        return JsonResponse({"error": "Gown not found"}, status=404)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    new_status = data.get("status")
    if new_status not in Gown.Status.values:
        return JsonResponse({"error": "Invalid status"}, status=400)
    if new_status == Gown.Status.RESERVED:
        return JsonResponse({"error": RESERVED_IS_AUTOMATIC_MESSAGE}, status=400)

    gown.status = new_status
    gown.save(update_fields=["status", "updated_at"])
    return JsonResponse({"success": True, "status": gown.status})


def _gown_blocking_reservation_item(gown):
    """The ReservationItem (if any) that makes this gown un-deletable -- a live
    commitment: not Returned, and not on a Rejected/Cancelled reservation. Same rule
    as gowns.views._blocked_dates_for_category / _find_available_unit / the
    availability context processor, so a delete guard built on this can never
    disagree with what the availability calendar already shows as booked. Returns
    the item (reservation + customer preloaded for the message) or None. Shared by
    the single delete and the bulk delete so the two can't drift."""
    return (
        gown.reservation_items
        .exclude(stage__in=ReservationItem.FINISHED_STAGES)
        .exclude(reservation__status__in=[Reservation.Status.REJECTED, Reservation.Status.CANCELLED])
        .select_related("reservation__customer__profile")
        .first()
    )


_REMOVAL_NOTE_MAX = 300


def _parse_removal(data):
    """Validates the "why is this gown being removed" answer from a delete request.
    Returns (reason, note, error) -- error is '' only when the reason is one of the
    real choices, the note fits, and an "Other" reason comes with a note (an "Other"
    with nothing written explains nothing, which is exactly the vague gap the removal
    log exists to prevent)."""
    if not isinstance(data, dict):
        data = {}
    reason = str(data.get("reason") or "").strip()
    note = str(data.get("note") or "").strip()
    if reason not in GownRemoval.Reason.values:
        return None, "", "Please choose why this gown is being removed."
    if len(note) > _REMOVAL_NOTE_MAX:
        return None, "", f"Please keep the note to {_REMOVAL_NOTE_MAX} characters or fewer."
    if reason == GownRemoval.Reason.OTHER and not note:
        return None, "", "Please add a short note explaining why (you chose Other)."
    return reason, note, ""


def _remove_gown(gown, reason, note, user):
    """Writes the Removal Log entry and deletes the gown as ONE atomic step: either both
    happen or neither does, so the log can never claim a gown was removed that is still
    there, and a gown can never disappear without leaving its reason behind. The log row
    copies what identifies the gown (ID, name, category, color, size, photo) because the
    gown row itself is about to stop existing."""
    with transaction.atomic():
        GownRemoval.objects.create(
            gown_id=gown.gown_id,
            tracking_number=gown.tracking_number,
            name=gown.name,
            category=gown.category,
            color_name=gown.color_name,
            size=gown.size,
            photo_url=gown.photo_url,
            reason=reason,
            note=note,
            removed_by=user if getattr(user, "is_authenticated", False) else None,
            removed_by_name=_staff_display_name(user) if getattr(user, "is_authenticated", False) else "",
            removed_at=timezone.now(),
        )
        gown.delete()


@require_http_methods(["POST"])
@audited('gown.delete', 'Gowns', audit_describe.gown_delete, sensitive=True, before=audit_describe.before_gown_delete)
def gown_delete_view(request, gown_id):
    # Needs the "Delete gowns" permission (see accounts.roles): deleting a gown retires its number for good.
    refused = _permission_error(request, "delete_gowns")
    if refused:
        return refused
    try:
        gown = Gown.objects.get(id=gown_id)
    except Gown.DoesNotExist:
        return JsonResponse({"error": "Gown not found"}, status=404)

    try:
        data = json.loads(request.body or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        data = {}
    reason, note, reason_error = _parse_removal(data)
    if reason_error:
        return JsonResponse({"error": reason_error}, status=400)

    blocking_item = _gown_blocking_reservation_item(gown)
    if blocking_item:
        reservation = blocking_item.reservation
        return JsonResponse(
            {
                "error": (
                    f"{gown.gown_id} is still on an active reservation "
                    f"({reservation.reference_code} - {reservation.display_customer_name}). "
                    "Mark it Returned, or reject/cancel the reservation, before deleting."
                )
            },
            status=400,
        )

    removed_id = gown.gown_id
    _remove_gown(gown, reason, note, request.user)
    return JsonResponse({
        "success": True,
        "removed": removed_id,
        "message": f"{removed_id} removed. Its number is retired and won't be used again.",
    })


_BULK_MAX_IDS = 200


@require_http_methods(["POST"])
@audited('gown.bulk', 'Gowns', audit_describe.gown_bulk, before=audit_describe.before_gown_bulk)
def gown_bulk_action_view(request):
    """One request, many gowns -- the catalog's multi-select toolbar. action='status'
    flips every selected gown's status; action='checked' stamps them as physically
    confirmed present right now, by whoever is logged in; action='delete' removes them
    (one reason for the whole batch, each gown getting its own Removal Log entry),
    skipping (not failing) any that are still on a live reservation and reporting which.
    Kept a single endpoint rather than a loop of per-gown fetches from the browser so a
    half-finished batch can't happen from a dropped connection mid-loop."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid request."}, status=400)
    if not isinstance(data, dict):
        return JsonResponse({"error": "Invalid request."}, status=400)

    action = data.get("action")
    if action not in ("status", "delete", "checked"):
        return JsonResponse({"error": "Unknown bulk action."}, status=400)
    # Changing a status or marking gowns as checked stays everyday work; only deleting needs the "Delete gowns" permission.
    if action == "delete" and not _can(request, "delete_gowns"):
        return JsonResponse({"error": permission_message("delete_gowns")}, status=403)

    raw_ids = data.get("ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        return JsonResponse({"error": "Please select at least one gown."}, status=400)
    try:
        ids = {int(x) for x in raw_ids}
    except (TypeError, ValueError):
        return JsonResponse({"error": "Invalid selection."}, status=400)
    if len(ids) > _BULK_MAX_IDS:
        return JsonResponse(
            {"error": f"Please select {_BULK_MAX_IDS} gowns or fewer at a time."},
            status=400,
        )

    if action == "status":
        new_status = data.get("status")
        if new_status not in Gown.Status.values:
            return JsonResponse({"error": "Invalid status."}, status=400)
        if new_status == Gown.Status.RESERVED:
            return JsonResponse({"error": RESERVED_IS_AUTOMATIC_MESSAGE}, status=400)
        # QuerySet.update() bypasses Model.save(), so it does NOT auto-bump the
        # auto_now `updated_at` -- set it here, or the admin notification feed
        # (which orders Out-of-Stock gowns by -updated_at) would show stale order.
        with transaction.atomic():
            updated = Gown.objects.filter(id__in=ids).update(
                status=new_status, updated_at=timezone.now()
            )
        noun = "gown" if updated == 1 else "gowns"
        return JsonResponse({
            "success": True,
            "updated": updated,
            "message": f"{updated} {noun} marked {new_status}.",
        })

    if action == "checked":
        # Same explicit-updated_at reason as the status branch above: .update() doesn't
        # run save(), so the auto_now field would otherwise stay stale.
        now = timezone.now()
        with transaction.atomic():
            updated = Gown.objects.filter(id__in=ids).update(
                last_checked_at=now, last_checked_by=request.user, updated_at=now
            )
        noun = "gown" if updated == 1 else "gowns"
        return JsonResponse({
            "success": True,
            "updated": updated,
            "message": f"{updated} {noun} marked as checked.",
        })

    # action == "delete" -- the reason is validated ONCE, up front, before anything is
    # touched: a batch with no reason must delete nothing, not delete some of it.
    reason, note, reason_error = _parse_removal(data)
    if reason_error:
        return JsonResponse({"error": reason_error}, status=400)

    # Best-effort, NOT one atomic block: deleting what can be deleted and reporting
    # the rest is the whole point.
    deleted = 0
    skipped = []
    for gown in Gown.objects.filter(id__in=ids):
        blocking = _gown_blocking_reservation_item(gown)
        if blocking:
            skipped.append({
                "gown_id": gown.gown_id,
                "reference_code": blocking.reservation.reference_code,
            })
            continue
        try:
            _remove_gown(gown, reason, note, request.user)
            deleted += 1
        except Exception:
            skipped.append({"gown_id": gown.gown_id, "reference_code": None})

    noun = "gown" if deleted == 1 else "gowns"
    message = f"{deleted} {noun} removed and logged."
    if skipped:
        message += f" {len(skipped)} skipped (still on active reservations)."
    return JsonResponse({
        "success": True,
        "deleted": deleted,
        "skipped": skipped,
        "message": message,
    })


@require_http_methods(["POST"])
@audited('gown.tag_colors', 'Gowns', audit_describe.tag_colors)
def gown_tag_colors_update_view(request):
    """Saves which physical-tag color each category uses. OWNER ONLY, enforced here on
    the server: the Tag Colors section hides its edit controls from staff, but hiding a
    button protects nothing on its own -- a staff account sending this request by hand
    must get refused too. (Inline rather than @_require_owner: that decorator redirects
    a signed-out session to the login page, which a fetch() would follow and choke on;
    like every other endpoint on this page, this one answers in JSON.)

    Accepts {"colors": {"Wedding Gown": "White", ...}} -- any subset of categories. The
    whole request is rejected if any entry is bad, so a typo can never save half."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    if not _is_owner(request):
        return JsonResponse({"error": "Only the owner can change tag colors."}, status=403)
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({"error": "Invalid request."}, status=400)
    colors = data.get("colors") if isinstance(data, dict) else None
    if not isinstance(colors, dict) or not colors:
        return JsonResponse({"error": "No tag colors were sent."}, status=400)

    for category, color in colors.items():
        if category not in all_category_names():
            return JsonResponse({"error": f"'{category}' isn't a gown category."}, status=400)
        if color not in TAG_COLOR_HEX:
            return JsonResponse({"error": f"'{color}' isn't one of the tag colors."}, status=400)

    with transaction.atomic():
        # Locked so two simultaneous saves (two owner tabs) apply one after the other
        # instead of one overwriting the other's whole dict.
        site_settings = SiteSettings.objects.select_for_update().filter(pk=1).first() or SiteSettings.load()
        saved = dict(site_settings.category_tag_colors) if isinstance(site_settings.category_tag_colors, dict) else {}
        saved.update(colors)
        site_settings.category_tag_colors = saved
        site_settings.save(update_fields=["category_tag_colors", "updated_at"])

    resolved = resolve_tag_colors(saved)
    # Two categories sharing one color defeats the point of color-coding: the tag would
    # no longer say which of them a gown belongs to. Allowed (the owner may have a
    # reason, or be mid-swap) but flagged so it's never a surprise.
    by_color = defaultdict(list)
    for category, color in resolved.items():
        by_color[color].append(category)
    shared = [
        {"color": color, "categories": cats}
        for color, cats in by_color.items() if len(cats) > 1
    ]
    return JsonResponse({
        "success": True,
        "colors": [
            {"category": category, "color": color, "hex": TAG_COLOR_HEX[color]}
            for category, color in resolved.items()
        ],
        "shared": shared,
    })


# Same allow-list this project already uses for reservation payment-proof uploads
# (gowns.views PROOF_ALLOWED_EXTENSIONS et al) -- mirrored here rather than imported
# across apps, matching how ReservationItem.ReturnCondition mirrors gowns.Gown.Condition.
GOWN_PHOTO_ALLOWED_EXTENSIONS = ('.jpg', '.jpeg', '.png', '.webp')
GOWN_PHOTO_ALLOWED_CONTENT_TYPES = ('image/jpeg', 'image/png', 'image/webp')
GOWN_PHOTO_MAX_BYTES = 5 * 1024 * 1024  # 5 MB


def _validate_gown_photo(photo_file, label="Gown photo") -> str:
    """Return '' when the upload is acceptable (including "no file" -- a photo is
    optional at creation time), else the message to show staff (naming which picture)."""
    if not photo_file:
        return ""
    name = (getattr(photo_file, "name", "") or "").lower()
    if not name.endswith(GOWN_PHOTO_ALLOWED_EXTENSIONS):
        return f"{label} must be a JPG, PNG, or WEBP image."
    content_type = (getattr(photo_file, "content_type", "") or "").lower()
    if content_type and content_type not in GOWN_PHOTO_ALLOWED_CONTENT_TYPES:
        return f"{label} must be a JPG, PNG, or WEBP image."
    if photo_file.size > GOWN_PHOTO_MAX_BYTES:
        return f"{label} must be 5MB or smaller."
    return ""


def _save_gown_photo(photo_file) -> str:
    """Store the upload under a collision-proof name and return its public URL.
    Uses the storage backend's own .url() rather than MEDIA_URL + path so this
    keeps working whether files land on local disk or on Cloudinary."""
    stem, extension = os.path.splitext(os.path.basename(photo_file.name))
    saved_path = default_storage.save(
        f"gown_photos/{uuid.uuid4().hex}_{stem[:60]}{extension}", photo_file         # a very long name must not overflow the address column
    )
    return default_storage.url(saved_path)


# The three pictures of a gown design: the upload's field in Add / Edit Gown, the model field, and what staff call it.
GOWN_PHOTO_VIEWS = {
    "front": ("photo", "photo_url", "Gown photo"),
    "side": ("side_photo", "side_photo_url", "Side photo"),
    "back": ("back_photo", "back_photo_url", "Back photo"),
}


class GownPhotoUploadError(Exception):
    """A picture couldn't be stored just now; the message names which one."""


def _gown_photo_files(files):
    """({view: upload} of the pictures sent with Add / Edit Gown, "") -- or ({}, the first problem with one of them)."""
    chosen = {}
    for view, (field, _, label) in GOWN_PHOTO_VIEWS.items():
        upload = files.get(field)
        error = _validate_gown_photo(upload, label)
        if error:
            return {}, error
        if upload:
            chosen[view] = upload
    return chosen, ""


def _match_to_front(upload, front_bytes, front_known, label):
    """(the file to store, a note for staff): a side or back upload redrawn to the front's size, height and white background (gowns/view_fit.py),
    or the upload as it came when that isn't possible."""
    if not front_bytes:
        why = "the front photo couldn't be read just now" if front_known else "there is no front photo to match it to"
        return upload, f"{label} saved as it is: {why}."
    data = upload.read()
    upload.seek(0)
    try:
        fitted = view_fit.fit_to_front(data, front_bytes)
    except view_fit.CannotFit as reason:
        return upload, f"{label} saved as it is: {reason}."
    except Exception:       # noqa: BLE001 - an unforeseen picture problem must never lose the upload
        logging.getLogger(__name__).exception("A %s could not be matched to the front", label.lower())
        return upload, f"{label} saved as it is: it couldn't be matched to the front just now."
    return ContentFile(fitted, name=os.path.splitext(upload.name)[0] + ".jpg"), f"{label} matched to the front."


def _rematch_to_front(url, front_bytes, label):
    """(a new file, a note) -- the stored side or back picture redrawn to a front photo that is being replaced -- or (None, why it stays)."""
    data = gown_photos.read(url)
    if not data:
        return None, f"{label} kept as it is: it couldn't be read just now."
    fitted, note = _match_to_front(ContentFile(data, name=f"{label.split()[0].lower()}.jpg"), front_bytes, True, label)
    if not note.endswith("matched to the front."):
        return None, note.replace("saved as it is", "kept as it is")
    return fitted, f"{label} matched to the new front."


def _store_gown_photos(chosen, front_url, rematch=None):
    """Stores the chosen pictures ({view: upload}). Side and back are first matched to the front: the one uploaded along with them, else the
    design's stored front (front_url). When the front itself is being replaced, the side and back the design already has (rematch =
    {view: address}) are matched to the new one. Returns ({model field: address}, notes for staff); raises GownPhotoUploadError."""
    stored, notes = {}, []
    front_bytes = None
    if "front" in chosen:
        front_bytes = chosen["front"].read()
        chosen["front"].seek(0)
        front_url = front_url or "uploaded"
    for view in ("front", "side", "back"):
        upload = chosen.get(view)
        _, model_field, label = GOWN_PHOTO_VIEWS[view]
        if upload is None:
            old = (rematch or {}).get(view)
            if view == "front" or "front" not in chosen or not old:
                continue
            upload, note = _rematch_to_front(old, front_bytes, label)
            notes.append(note)
            if upload is None:
                continue
        elif view != "front":
            if front_bytes is None:
                front_bytes = gown_photos.read(front_url) or b""
            upload, note = _match_to_front(upload, front_bytes, bool(front_url), label)
            notes.append(note)
        try:
            stored[model_field] = _save_gown_photo(upload)
        except Exception as problem:       # noqa: BLE001 - storage trouble of any kind
            raise GownPhotoUploadError(f"The {label.lower()} couldn't be uploaded just now. Please try again.") from problem
    return stored, notes


def _side_and_back_of(photos, without=()):
    """{view: address} of a design's side and back pictures (design_details.photos_of), leaving out the views named in `without`."""
    return {view: photos[GOWN_PHOTO_VIEWS[view][1]] for view in ("side", "back") if view not in without}


# Same allow-list as gown photos and (in gowns.views) customer payment-proof uploads --
# mirrored here rather than shared, matching how this file already mirrors the gown
# photo constants instead of importing them across apps.
RECEIPT_PHOTO_ALLOWED_EXTENSIONS = ('.jpg', '.jpeg', '.png', '.webp')
RECEIPT_PHOTO_ALLOWED_CONTENT_TYPES = ('image/jpeg', 'image/png', 'image/webp')
RECEIPT_PHOTO_MAX_BYTES = 5 * 1024 * 1024  # 5 MB


def _validate_receipt_photo(photo_file) -> str:
    """Return '' when the upload is acceptable, else the message to show staff.
    Unlike a gown photo, a receipt photo is never optional -- there is nothing to
    attach without one."""
    if not photo_file:
        return "Please attach a photo of the receipt."
    name = (getattr(photo_file, "name", "") or "").lower()
    if not name.endswith(RECEIPT_PHOTO_ALLOWED_EXTENSIONS):
        return "Receipt photo must be a JPG, PNG, or WEBP image."
    content_type = (getattr(photo_file, "content_type", "") or "").lower()
    if content_type and content_type not in RECEIPT_PHOTO_ALLOWED_CONTENT_TYPES:
        return "Receipt photo must be a JPG, PNG, or WEBP image."
    if photo_file.size > RECEIPT_PHOTO_MAX_BYTES:
        return "Receipt photo must be 5MB or smaller."
    return ""


def _save_receipt_photo(photo_file) -> str:
    saved_path = default_storage.save(
        f"receipt_photos/{uuid.uuid4().hex}_{photo_file.name}", photo_file
    )
    return default_storage.url(saved_path)


def _receipt_file_hash(photo_file) -> str:
    """SHA-256 of the receipt photo exactly as it was uploaded (the file is rewound afterwards, ready to be saved)."""
    digest = hashlib.sha256()
    for chunk in photo_file.chunks():
        digest.update(chunk)
    photo_file.seek(0)
    return digest.hexdigest()


def _receipt_duplicate_error(file_hash, *, reservation=None) -> str:
    """'' unless this exact photo is already the receipt of ANOTHER booking, else the message for staff: one receipt photo
    can't be passed off as the payment for two bookings. (The same booking may carry it again -- a redo is allowed.)"""
    if not file_hash:
        return ""
    other = ReceiptRecord.objects.filter(file_hash=file_hash).select_related("reservation__customer__profile")
    if reservation is not None:
        other = other.exclude(reservation=reservation)
    other = other.first()
    if other is None:
        return ""
    return (
        f"This exact receipt photo is already attached to {other.reservation.reference_code} "
        f"({other.reservation.display_customer_name}). Attach the photo of this booking's own receipt."
    )


def _receipt_covers(raw) -> str:
    """The receipt's label from a form ('' = not said)."""
    raw = (raw or "").strip()
    return raw if raw in ReceiptRecord.Covers.values else ""


def _receipt_label_for_upload(reservation, requested) -> str:
    """What a receipt uploaded for `reservation` is for. Staff are never asked: an online booking's receipt is the full one, and
    a walk-in's is whatever its payment is still missing (Reservation.next_receipt_covers). The one exception is a walk-in
    still waiting in Pending Approval -- a booking recorded before "Not paid yet" went away -- where the Attach receipt window
    asks whether the customer paid in full or only the deposit, and that answer is kept."""
    if (reservation.is_staff_recorded and reservation.status == Reservation.Status.PENDING
            and _receipt_covers(requested) in (ReceiptRecord.Covers.BOTH, ReceiptRecord.Covers.DEPOSIT)):
        return _receipt_covers(requested)
    return reservation.next_receipt_covers()


def _receipt_row(receipt, today=None, user=None):
    """Serialize one ReceiptRecord for the Alpine table -- shape matches exactly what
    the page's existing client-side search/filter code already expects
    (customer/reservation/uploaded/photoUrl), plus year/isThisWeek so that filtering
    can be done generically in the template instead of the page's old hardcoded
    per-row 'yearFilter === "2026"'-style conditions (one meant literally for every
    single row, real data can't be baked into the template like that)."""
    today = today or timezone.localdate()
    week_start = today - timedelta(days=today.weekday())
    local_uploaded = timezone.localtime(receipt.uploaded_at)
    # date_format, not strftime's platform-specific "no leading zero" flags (%-d is
    # Linux-only; Windows needs %#d) -- this dev machine is Windows, the deploy target
    # is Linux, and Django's own formatter (j/g are already "no leading zero" by
    # definition) works identically on both.
    uploaded_display = f"{date_format(local_uploaded, 'M j, Y')} · {date_format(local_uploaded, 'g:i A')}"
    return {
        "id": receipt.id,
        "customer": receipt.reservation.display_customer_name,
        "reservation": receipt.reservation.reference_code,
        "uploaded": uploaded_display,
        # Who attached it -- so the owner can see, per receipt, which staff member
        # filed it. "Removed account" when that staff account was later deleted
        # (uploaded_by is SET_NULL on purpose: the receipt itself must survive).
        "uploadedBy": _staff_display_name(receipt.uploaded_by) if receipt.uploaded_by else "Removed account",
        "covers": receipt.covers,
        # The name staff read for it ('Paid in full' is the stored 'Rental + deposit'; an online booking's unlabelled one is that too).
        "coversName": ReceiptRecord.name_for(receipt.covers, receipt.reservation.is_staff_recorded),
        "photoUrl": receipt.photo_url,
        "year": str(local_uploaded.year),
        "isThisWeek": local_uploaded.date() >= week_start,
        # Whether THIS person may delete it: the "Delete receipt photos" permission, or the 15-minute undo of their own photo.
        # The same two tests receipt_delete_view makes, so a button is never shown that the server would refuse.
        "canDelete": bool(user is not None and (can(user, "delete_receipts") or receipt.undo_window_open(user))),
    }


def _validate_gown_fields(name, category, color_name, color_code, size, design_variant="",
                          exclude_gown_id=None):
    """Shared field checks for Add Gown and Edit Gown, so a rule added to one can never
    silently miss the other. Returns an error message, or '' when everything is valid.

    Every length check here mirrors the model's max_length, so an over-long value is
    turned into a sentence staff can act on instead of a raw database DataError. The
    catalog's own dropdowns can't produce over-long values, but the "Other" free-text
    fallbacks (and any caller that skips the page's JS) can.

    `exclude_gown_id` is the gown currently being edited (gown_update_view passes its
    own id): without it, a gown that already correctly owns a code would collide with
    itself on every single edit, even one that changes nothing about its color."""
    if not name:
        return "Please enter a gown name."
    if len(name) > 150:
        return "Gown name must be 150 characters or fewer."
    if category not in all_category_names():
        return "Please choose a valid category."
    if not color_name:
        return "Please enter a color name."
    if not color_code:
        return "Please enter a color code."
    if len(color_code) > 2:
        return "Color code must be 1-2 letters (e.g. WH)."
    if len(color_name) > 40:
        return "Color name must be 40 characters or fewer."
    if size not in Gown.Size.values:
        return "Please choose a valid size."
    if size == Gown.Size.EXTRA_SMALL and category != EXTRA_SMALL_CATEGORY:
        return f"Extra Small is only for {EXTRA_SMALL_CATEGORY}. Please choose another size."
    if len(design_variant) > 60:
        return "Design variant must be 60 characters or fewer."

    # A 2-letter code must always mean the same color everywhere in the catalog --
    # this is the actual guarantee behind the Add/Edit dropdown's live warning and
    # suggestion (both client-side conveniences; this check is what makes either of
    # them a promise rather than just a hint). Checked two ways, matching the two
    # ways a color can be "known": a name on the preset list below, or a name some
    # earlier gown already established for a code that isn't a preset at all (a
    # custom color entered once through "Other").
    error = _check_color_code_consistency(color_code, color_name, exclude_gown_id)
    if error:
        return error

    return ""


def _check_color_code_consistency(color_code, color_name, exclude_gown_id=None):
    """Returns an error message if `color_code` already means a color other than
    `color_name`, or '' if the pairing is fine (new, or already correct).

    Comparison is case-insensitive so "white"/"White"/"WHITE" are the same color, but
    whatever the caller submitted is what gets saved -- this never rewrites input.
    """
    preset_names_by_code = {code: name for name, code in GOWN_COLOR_PRESETS}
    preset_name = preset_names_by_code.get(color_code)
    if preset_name is not None:
        if preset_name.casefold() != color_name.casefold():
            return (
                f'"{color_code}" already means {preset_name}. Please use a different '
                f"code, or change the color name to {preset_name} if that's what this is."
            )
        return ""

    # Not a preset code -- it may still already mean something, from an earlier "Other"
    # entry. One indexed lookup; excludes the gown being edited so correcting (or simply
    # re-saving) its own existing pairing never reads as a conflict with itself.
    conflict = Gown.objects.filter(color_code=color_code).exclude(color_name__iexact=color_name)
    if exclude_gown_id is not None:
        conflict = conflict.exclude(id=exclude_gown_id)
    existing = conflict.first()
    if existing is not None:
        return (
            f'"{color_code}" already means {existing.color_name} '
            f"(used on {existing.gown_id}). Please choose a different code."
        )
    return ""


def _parse_rental_price(raw):
    """Returns (price, error). error is '' only when raw is a finite amount that fits
    Gown.rental_price (max_digits=8, decimal_places=2): 0 < price <= 999999.99, quantized
    to 2 decimal places. Every other input yields a staff-facing sentence, never a
    downstream database DataError."""
    price_raw = str(raw or "").replace(",", "").replace("₱", "").strip()
    try:
        price = Decimal(price_raw)
    except (InvalidOperation, ValueError):
        return None, "Please enter a valid rental price."
    # is_finite() must be tested first: Decimal('NaN') <= 0 raises InvalidOperation, so
    # this short-circuit is what keeps NaN / sNaN / Infinity out of the comparison.
    if not price.is_finite() or price <= 0:
        return None, "Please enter a valid rental price."
    try:
        price = price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None, "That rental price looks too high. Please check the amount."
    if price <= 0:  # e.g. "0.004" quantizes down to 0.00
        return None, "Please enter a valid rental price."
    if price > Decimal("999999.99"):
        return None, "That rental price looks too high. Please check the amount."
    return price, ""


def _next_free_gown_name(category, name):
    """`name` with the smallest "(n)" suffix (n >= 2) that no gown in this category
    already uses -- "White" -> "White (2)" -> "White (3)". Any suffix already on `name`
    is dropped first, so re-adding "White (2)" gives "White (3)" and never "White (2)
    (2)". Compared case-insensitively, the same way the customer site decides whether
    two gowns share a name. The base is trimmed if needed so the result always fits the
    150-character name column."""
    root = re.sub(r"\s*\(\d+\)\s*$", "", name).strip() or name
    taken = {
        existing.casefold()
        for existing in Gown.objects.filter(category=category, name__istartswith=root)
        .values_list("name", flat=True)
    }
    n = 2
    while True:
        suffix = f" ({n})"
        candidate = root[: 150 - len(suffix)] + suffix
        if candidate.casefold() not in taken:
            return candidate
        n += 1


@require_http_methods(["POST"])
@audited('gown.create', 'Gowns', audit_describe.gown_create)
def gown_create_view(request):
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)

    name = (request.POST.get("name") or "").strip()
    category = request.POST.get("category")
    color_name = (request.POST.get("color_name") or "").strip()
    color_code = (request.POST.get("color_code") or "").strip().upper()
    size = request.POST.get("size")
    design_variant = (request.POST.get("design_variant") or "").strip()
    status = request.POST.get("status") or Gown.Status.AVAILABLE
    # The Add form sends these too -- read them so they're not silently dropped
    # (before this, condition/notes could only be set later via Edit Gown).
    condition = request.POST.get("condition") or Gown.Condition.GOOD
    if condition not in Gown.Condition.values:
        condition = Gown.Condition.GOOD
    notes = (request.POST.get("notes") or "").strip()
    # What customers read on the gown's page, shared by every size of the design (gowns/design_details.py).
    fabric = design_details.clean_fabric(request.POST.get("fabric"))
    description = design_details.clean_description(request.POST.get("description"))

    error = (_validate_gown_fields(name, category, color_name, color_code, size, design_variant)
             or design_details.problem(fabric, description))
    if error:
        return JsonResponse({"error": error}, status=400)

    if status not in Gown.Status.values:
        status = Gown.Status.AVAILABLE
    if status == Gown.Status.RESERVED:
        return JsonResponse({"error": RESERVED_IS_AUTOMATIC_MESSAGE}, status=400)

    rental_price, price_error = _parse_rental_price(request.POST.get("rental_price"))
    if price_error:
        return JsonResponse({"error": price_error}, status=400)

    chosen_photos, photo_error = _gown_photo_files(request.FILES)
    if photo_error:
        return JsonResponse({"error": photo_error}, status=400)

    # Same name already used in this category? The customer site groups every gown that
    # shares a name into ONE product with a quantity ("3 available") -- exactly right for
    # another size/unit of the same dress, and exactly wrong for a genuinely different
    # dress that just happens to share the name (it would silently vanish into the other
    # one's listing). Only the person adding it knows which this is, so ask -- and do it
    # here, BEFORE the photo upload below, so answering the question never uploads the
    # photo twice.
    name_choice = (request.POST.get("name_choice") or "").strip()
    same_name = Gown.objects.filter(category=category, name__iexact=name)
    if same_name.exists():
        if name_choice not in ("same", "different"):
            existing = list(same_name.order_by("gown_id")[:6])
            return JsonResponse({
                "code": "name_conflict",
                "error": f'A gown named "{name}" already exists in {category}.',
                "name_conflict": {
                    "name": name,
                    "count": same_name.count(),
                    "existing": [
                        {"gown_id": g.gown_id, "size": g.size, "color_name": g.color_name}
                        for g in existing
                    ],
                },
            }, status=409)
        if name_choice == "different":
            name = _next_free_gown_name(category, name)

    # Photos first: nothing is in the DB yet, so a storage failure here is a clean
    # "try again" with zero cleanup rather than a half-created gown.
    design_photos = design_details.photos_of(design_details.units_of(category, name))
    try:
        stored_photos, photo_notes = _store_gown_photos(chosen_photos, design_photos["photo_url"], rematch=_side_and_back_of(design_photos))
    except GownPhotoUploadError as problem:
        return JsonResponse({"error": str(problem)}, status=502)

    # Neither gown_id nor slug can collide from a genuine race anymore:
    # next_tracking_number() and Gown._generate_unique_slug() (via GownSequence /
    # GownSlugSequence) each hand out their value under a real row lock, so no two
    # requests can ever receive the same one -- see those models' docstrings. This
    # retry now stays purely as defense-in-depth for hand-edited/corrupted data, not
    # as the primary defense it used to be. Each attempt re-reads via a fresh
    # transaction.atomic() (a savepoint), which keeps the connection usable after a
    # failed INSERT instead of poisoning the whole request.
    #
    # The number comes from ONE counter for the whole category (color plays no part in
    # it), so every gown in a category gets a number no other gown in it has ever had.
    gown = None
    for _attempt in range(3):
        tracking_number = Gown.next_tracking_number(category)
        gown_id = f"{category}-{color_code}-{tracking_number:03d}"
        try:
            with transaction.atomic():
                # Another size of a design: what was left empty takes the design's text and photos; what was typed or uploaded goes to every size.
                design_units = list(design_details.units_of(category, name))
                design_fabric, design_description = design_details.text_of(design_units)
                photo_values = {**design_details.photos_of(design_units), **stored_photos}
                gown = Gown.objects.create(
                    gown_id=gown_id,
                    name=name,
                    category=category,
                    color_name=color_name,
                    color_code=color_code,
                    size=size,
                    design_variant=design_variant,
                    rental_price=rental_price,
                    condition=condition,
                    notes=notes,
                    fabric=fabric or design_fabric,
                    description=description or design_description,
                    status=status,
                    **photo_values,
                )
                design_details.share(category, name, gown.fabric, gown.description)
                design_details.share_photos(category, name, stored_photos)
        except IntegrityError:
            gown = None
            continue
        except DataError:
            return JsonResponse(
                {"error": "Some of those values are out of range. Please shorten the "
                          "text fields or lower the price."},
                status=400,
            )
        break

    if gown is None:
        return JsonResponse(
            {"error": "Couldn't save that gown just now. Please try again."},
            status=409,
        )

    return JsonResponse({
        "success": True,
        "gown": {
            "id": gown.id,
            "gown_id": gown.gown_id,
            "slug": gown.slug,
            "name": gown.name,
            "category": gown.category,
            "color_name": gown.color_name,
            "size": gown.size,
            "rental_price": str(gown.rental_price),
            "status": gown.status,
            "photo_url": gown.photo_url,
            "side_photo_url": gown.side_photo_url,
            "back_photo_url": gown.back_photo_url,
        },
        "notes": photo_notes,
    })


@require_http_methods(["POST"])
@audited('gown.update', 'Gowns', audit_describe.gown_update, before=audit_describe.before_gown)
def gown_update_view(request, gown_id):
    """Edits an existing gown's descriptive/business details.

    Deliberately leaves 2 things untouched no matter what's submitted:
      * gown_id -- a once-assigned tag, not something that should shuffle every time
        a typo gets fixed elsewhere on the row.
      * slug -- the stable, permanent identity a customer's product link (and the
        booking-matching fix in gowns.views._find_available_unit) depends on. Letting
        this regenerate on a name edit would silently break bookmarked product links.
    Status has its own dedicated action (gown_status_update_view). Photos can be added,
    replaced or removed here or in the photo window (gown_photo_update_view); either way
    they go to every size of the design."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    try:
        gown = Gown.objects.get(id=gown_id)
    except Gown.DoesNotExist:
        return JsonResponse({"error": "Gown not found"}, status=404)

    name = (request.POST.get("name") or "").strip()
    category = request.POST.get("category")
    color_name = (request.POST.get("color_name") or "").strip()
    color_code = (request.POST.get("color_code") or "").strip().upper()
    size = request.POST.get("size")
    design_variant = (request.POST.get("design_variant") or "").strip()
    condition = request.POST.get("condition") or gown.condition
    notes = (request.POST.get("notes") or "").strip()
    # A request without these boxes (an Edit window left open from before they existed) keeps the text as it is.
    fabric = design_details.clean_fabric(request.POST["fabric"]) if "fabric" in request.POST else gown.fabric
    description = (design_details.clean_description(request.POST["description"]) if "description" in request.POST
                   else gown.description)

    error = _validate_gown_fields(
        name, category, color_name, color_code, size, design_variant,
        exclude_gown_id=gown.id,
    ) or design_details.problem(fabric, description)
    if error:
        return JsonResponse({"error": error}, status=400)

    rental_price, price_error = _parse_rental_price(request.POST.get("rental_price"))
    if price_error:
        return JsonResponse({"error": price_error}, status=400)

    if condition not in Gown.Condition.values:
        condition = gown.condition

    chosen_photos, photo_error = _gown_photo_files(request.FILES)
    if photo_error:
        return JsonResponse({"error": photo_error}, status=400)
    removed_views = [view for view in ("side", "back") if request.POST.get(f"remove_{view}") == "1" and view not in chosen_photos]

    # Moved into another design (renamed or re-categorised onto gowns that already exist): the text that was left as it was, or emptied,
    # follows the design it joins -- another dress's words must never overwrite that design's. Text typed now goes to all of them.
    others = list(design_details.units_of(category, name, exclude_pk=gown.pk))
    moved = (category, name.casefold()) != (gown.category, gown.name.strip().casefold())
    if moved and others:
        design_fabric, design_description = design_details.text_of(others)
        if fabric in ("", gown.fabric):
            fabric = design_fabric
        if description in ("", gown.description):
            description = design_description

    # Photos belong to the design like the text: what is uploaded or removed here goes to every size, and a gown joining another design takes
    # that design's photos (its side and back too, even when it has none). Stored before anything is saved, so a storage failure leaves the
    # gown exactly as it was.
    photos_before = {field: getattr(gown, field) for field in design_details.PHOTO_FIELDS}
    their_photos = design_details.photos_of(others)
    front_for_matching = (their_photos["photo_url"] if moved else "") or gown.photo_url or their_photos["photo_url"]
    if moved and others:
        design_photos = their_photos
        removed_views = []          # the Remove buttons were pressed on the old design's pictures, never on the ones of the design it joins
    elif moved:
        design_photos = photos_before
    else:
        design_photos = design_details.photos_of(design_details.units_of(gown.category, gown.name))
    try:
        stored_photos, photo_notes = _store_gown_photos(chosen_photos, front_for_matching,
                                                        rematch=_side_and_back_of(design_photos, without=removed_views))
    except GownPhotoUploadError as problem:
        return JsonResponse({"error": str(problem)}, status=502)
    photo_changes = {**stored_photos, **{GOWN_PHOTO_VIEWS[view][1]: "" for view in removed_views}}
    if moved and their_photos["photo_url"]:
        joined_photos = their_photos                    # another dress's side or back must never show on this design
    else:
        joined_photos = {field: url for field, url in their_photos.items() if url} if moved else {}
    for field, url in {**joined_photos, **photo_changes}.items():
        setattr(gown, field, url)
    changed_photo_fields = [field for field in design_details.PHOTO_FIELDS if getattr(gown, field) != photos_before[field]]

    gown.name = name
    gown.category = category
    gown.color_name = color_name
    gown.color_code = color_code
    gown.size = size
    gown.design_variant = design_variant
    gown.rental_price = rental_price
    gown.condition = condition
    gown.notes = notes
    gown.fabric = fabric
    gown.description = description
    # _validate_gown_fields + _parse_rental_price already bound every field to its
    # column, so DataError here should be unreachable -- this is a backstop that keeps
    # even a future unguarded field from turning into a raw 500 for staff.
    try:
        with transaction.atomic():
            gown.save(update_fields=[
                "name", "category", "color_name", "color_code", "size",
                "design_variant", "rental_price", "condition", "notes", "fabric", "description", *changed_photo_fields, "updated_at",
            ])
            if moved or "fabric" in request.POST or "description" in request.POST:
                design_units = design_details.share(category, name, fabric, description)
            else:
                design_units = design_details.units_of(category, name).count()
            design_details.share_photos(category, name, photo_changes)
    except DataError:
        return JsonResponse(
            {"error": "Some of those values are out of range. Please shorten the "
                      "text fields or lower the price."},
            status=400,
        )

    return JsonResponse({
        "success": True,
        "gown": {
            "id": gown.id,
            "gown_id": gown.gown_id,
            "slug": gown.slug,
            "name": gown.name,
            "category": gown.category,
            "color_name": gown.color_name,
            "color_code": gown.color_code,
            "size": gown.size,
            "design_variant": gown.design_variant,
            "rental_price": str(gown.rental_price),
            "condition": gown.condition,
            "notes": gown.notes,
            "fabric": gown.fabric,
            "description": gown.description,
            "status": gown.status,
            "photo_url": gown.photo_url,
            "side_photo_url": gown.side_photo_url,
            "back_photo_url": gown.back_photo_url,
        },
        "design_units": design_units,              # how many sizes/units share this fabric, description and photos
        "notes": photo_notes,
    })


@require_http_methods(["POST"])
@audited('gown.photo', 'Gowns', audit_describe.gown_photo)
def gown_photo_update_view(request, gown_id):
    """The photo window: add or replace a gown's front, side or back photo (view = front / side / back, front when not said), or take a side or
    back photo away (remove = 1). Every size of the design gets the same picture; a side or back is matched to the front first, and a new
    front gets the design's side and back matched to it."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    try:
        gown = Gown.objects.get(id=gown_id)
    except Gown.DoesNotExist:
        return JsonResponse({"error": "Gown not found"}, status=404)

    view = (request.POST.get("view") or "front").strip()
    if view not in GOWN_PHOTO_VIEWS:
        return JsonResponse({"error": "Choose the Front, Side or Back photo."}, status=400)
    _, model_field, label = GOWN_PHOTO_VIEWS[view]
    removing = request.POST.get("remove") == "1"
    notes = []
    if removing:
        if view == "front":
            return JsonResponse({"error": "The front photo can be replaced, not removed."}, status=400)
        changes = {model_field: ""}
    else:
        photo_file = request.FILES.get("photo")
        error = _validate_gown_photo(photo_file, label)
        if error:
            return JsonResponse({"error": error}, status=400)
        if not photo_file:
            return JsonResponse({"error": "Please choose a photo to upload."}, status=400)
        design_photos = design_details.photos_of(design_details.units_of(gown.category, gown.name))
        try:
            changes, notes = _store_gown_photos({view: photo_file}, gown.photo_url or design_photos["photo_url"],
                                                rematch=_side_and_back_of(design_photos))
        except GownPhotoUploadError as problem:
            return JsonResponse({"error": str(problem)}, status=502)
    design_units = design_details.share_photos(gown.category, gown.name, changes)
    gown.refresh_from_db(fields=list(design_details.PHOTO_FIELDS))
    return JsonResponse({
        "success": True, "view": view, "removed": removing, "design_units": design_units, "notes": notes,
        "photo_url": gown.photo_url, "side_photo_url": gown.side_photo_url, "back_photo_url": gown.back_photo_url,
    })


def _parse_iso_date(raw):
    try:
        return datetime.strptime(str(raw).strip(), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def _bookings_over(gown, start, end, today):
    """The live bookings of this gown that need it on any of these days: booked for one of them, or still out with a customer past its return day
    while the days start today or earlier."""
    live = (gown.reservation_items.exclude(stage__in=ReservationItem.FINISHED_STAGES)
            .exclude(reservation__status__in=_NON_RENTAL_STATUSES)
            .select_related("reservation__customer__profile").order_by("rental_date", "id"))
    return [item for item in live
            if (item.rental_date <= end and item.return_date >= start) or (_is_late_and_out(item, today) and start <= today)]


def _booked_question(items, today):
    """What staff are asked before blocking days a customer has booked."""
    day = lambda d: f"{d:%b} {d.day}" + ("" if d.year == today.year else f", {d.year}")
    who = [f"{i.reservation.display_customer_name} ({i.reservation.reference_code}), {day(i.rental_date)} – {day(i.return_date)}"
           + (", not returned yet" if _is_late_and_out(i, today) else "") for i in items[:3]]
    if len(items) > 3:
        who.append(f"and {len(items) - 3} more")
    return ("This gown is booked on those days: " + "; ".join(who)
            + ". Blocking the dates does not move or cancel the booking. Block them anyway?")


@require_http_methods(["POST"])
@audited('gown.block', 'Gowns', audit_describe.gown_block_create)
def gown_block_create_view(request, gown_id):
    """Take one gown unit off the rental pool for a date range -- the post-return
    cleaning/repair gap. The customer product calendar subtracts these from that
    category's capacity per date (gowns.views._blocked_dates_for_category)."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    try:
        gown = Gown.objects.get(id=gown_id)
    except Gown.DoesNotExist:
        return JsonResponse({"error": "Gown not found"}, status=404)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    start_date = _parse_iso_date(data.get("start_date"))
    end_date = _parse_iso_date(data.get("end_date"))
    if not start_date or not end_date:
        return JsonResponse({"error": "Please choose both a start and an end date."}, status=400)
    if end_date < start_date:
        return JsonResponse({"error": "The end date can't be before the start date."}, status=400)
    # The template sets min= on the date inputs, but that's client-side only -- enforce
    # it here too so a block can't be created entirely in the past (it would do nothing
    # and just clutter the list).
    if end_date < timezone.localdate():
        return JsonResponse({"error": "The end date is already in the past."}, status=400)

    reason = data.get("reason")
    if reason not in GownUnavailability.Reason.values:
        reason = GownUnavailability.Reason.CLEANING

    # Locking the gown row serializes two staff blocking the same gown at the same
    # instant, so the overlap check just below can never be fooled by a race -- the
    # second request waits for the first to commit, then sees its new block.
    with transaction.atomic():
        try:
            Gown.objects.select_for_update().get(id=gown.id)
        except Gown.DoesNotExist:
            return JsonResponse({"error": "Gown not found"}, status=404)

        # Same inclusive-overlap rule gowns.views._blocked_dates_for_category and
        # _find_available_unit already use for GownUnavailability -- one active block
        # per date range per gown, so this can never disagree with what those two
        # already treat as occupied. Expired blocks (end_date in the past) are left
        # out -- they're history, not a live conflict.
        conflict = (
            GownUnavailability.objects
            .filter(gown=gown, end_date__gte=timezone.localdate())
            .filter(start_date__lte=end_date, end_date__gte=start_date)
            .first()
        )
        if conflict:
            return JsonResponse(
                {
                    "error": (
                        f"This overlaps an existing block: {conflict.start_date:%b %d, %Y} "
                        f"– {conflict.end_date:%b %d, %Y} ({conflict.reason}). Release "
                        "that block first, or choose dates that don't overlap."
                    )
                },
                status=400,
            )

        # Days a customer has booked are only blocked once staff say so ("confirm_booked"): nothing about the booking changes.
        if data.get("confirm_booked") is not True:
            booked = _bookings_over(gown, start_date, end_date, timezone.localdate())
            if booked:
                return JsonResponse({"error": _booked_question(booked, timezone.localdate()), "needs_confirm": True}, status=409)

        block = GownUnavailability.objects.create(
            gown=gown,
            start_date=start_date,
            end_date=end_date,
            reason=reason,
            note=(data.get("note") or "").strip()[:200],
        )
    return JsonResponse({
        "success": True,
        "block": {
            "id": block.id,
            "start_date": block.start_date.isoformat(),
            "end_date": block.end_date.isoformat(),
            "reason": block.reason,
            "note": block.note,
        },
    })


def _days_text(days):
    """['2026-11-06', '2026-11-07', '2026-11-12'] -> 'Nov 6 - Nov 7, Nov 12' (consecutive days become one range)."""
    runs, start, previous = [], None, None
    for day in sorted(days):
        if previous is not None and (day - previous).days == 1:
            previous = day
            continue
        if start is not None:
            runs.append((start, previous))
        start = previous = day
    if start is not None:
        runs.append((start, previous))
    label = lambda d: f"{d:%b} {d.day}"
    return ", ".join(label(a) if a == b else f"{label(a)} - {label(b)}" for a, b in runs)


def _early_release_warning(block, today):
    """Said before releasing the rest days of a rental that is not finished ('' otherwise): the gown is not back, so there would be no time to check
    it before someone else gets it."""
    item = block.auto_for_item if block.auto_for_item_id else None
    if (block.reason != GownUnavailability.Reason.COOLDOWN or item is None or item.stage in ReservationItem.FINISHED_STAGES
            or item.reservation.status in _NON_RENTAL_STATUSES):
        return ""
    due = f"{item.return_date:%b} {item.return_date.day}"
    when = f"was due back on {due} and is not back yet" if item.return_date < today else f"is due back on {due}"
    return (f"Warning: this rental is not finished. The gown with {item.reservation.display_customer_name} "
            f"({item.reservation.reference_code}) {when}. If you release these rest days, someone else can book it with no time to check and "
            "clean it first.")


@require_http_methods(["GET"])
def gown_block_release_preview_view(request, block_id):
    """The reminder staff read BEFORE releasing blocked days: what releasing would really open for customers.

    Works it out with gowns.availability -- the same rules the customer's calendar and checkout use -- by comparing the
    bookable event dates with this block and without it. A rental needs the event day, the 2 return days and the cleaning
    days in a row, so freeing a gap that is too short opens nothing, and staff are told so instead of assuming."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    block = (GownUnavailability.objects.select_related("gown", "auto_for_item__reservation__customer__profile")
             .filter(id=block_id).first())
    if block is None:
        return JsonResponse({"error": "Blocked range not found"}, status=404)
    gown = block.gown
    need = availability.rental_days_needed()
    warning = _early_release_warning(block, timezone.localdate())
    said_first = f"{warning}\n\n" if warning else ""
    if gown.status == Gown.Status.OUT_OF_STOCK:
        return JsonResponse({"success": True, "opens": [], "need": need, "warning": warning, "message": said_first + (
            "Note: this gown is Out of Stock, so customers can't book it even after these days are released.")})

    now = availability.now_local()
    today = now.date()
    horizon = availability.HORIZON_DAYS
    units = availability.bookable_units(gown.category, gown.name)
    unit_ids = [unit.id for unit in units]
    bookings, blocks_with = availability.load_busy_ranges(unit_ids, today, horizon)
    _, blocks_without = availability.load_busy_ranges(unit_ids, today, horizon, exclude_block_id=block.id)
    before = availability.open_event_dates(units, bookings, blocks_with, now, horizon)
    after = availability.open_event_dates(units, bookings, blocks_without, now, horizon)
    opens = sorted(datetime.fromisoformat(day).date() for day in after - before)

    # How many days in a row THIS gown is free around the released days (its other bookings and blocks stay as they are).
    taken = list(bookings.get(gown.id, ())) + list(blocks_without.get(gown.id, ()))
    covered = lambda day: any(start <= day <= end for start, end in taken)
    floor, ceiling = availability.earliest_pickup_day(now), today + timedelta(days=horizon + need)
    run_start, run_end = max(block.start_date, floor), block.end_date
    while run_start - timedelta(days=1) >= floor and not covered(run_start - timedelta(days=1)):
        run_start -= timedelta(days=1)
    while run_end < ceiling and not covered(run_end + timedelta(days=1)):
        run_end += timedelta(days=1)
    open_ended = run_end >= ceiling
    run_days = (run_end - run_start).days + 1

    if opens:
        message = (f"After you release this, customers will be able to choose these new event dates: {_days_text(opens)}.")
    elif not open_ended and run_days < need:
        message = (
            f"Heads up: after releasing, this gown is free for only {run_days} day{'s' if run_days != 1 else ''} in a row "
            f"({_days_text(run_start + timedelta(days=n) for n in range(run_days))}). A new rental needs {need} days in a row (the event day, "
            f"{availability.RETURN_DAYS} return days and {availability.COOLDOWN_DAYS} cleaning days), so customers still "
            "won't be able to book these days.")
    else:
        message = ("Releasing these days won't open any new event dates for customers right now "
                   "(the gown is already bookable then, or the dates are too close to the next booking).")
    return JsonResponse({"success": True, "opens": [day.isoformat() for day in opens], "need": need, "warning": warning,
                         "free_run_days": None if open_ended else run_days, "message": said_first + message})


@require_http_methods(["POST"])
@audited('gown.unblock', 'Gowns', audit_describe.gown_block_delete, before=audit_describe.before_gown_block_delete)
def gown_block_delete_view(request, block_id):
    """Hand the blocked days back -- the gown is available again from this moment on."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    try:
        block = GownUnavailability.objects.get(id=block_id)
    except GownUnavailability.DoesNotExist:
        return JsonResponse({"error": "Blocked range not found"}, status=404)
    with transaction.atomic():
        block.delete()
        release_log.record(block, request.user)             # what it was and who released it (Gown Monitoring's Released list); never stops the release
    return JsonResponse({"success": True})


def _already_reviewed_response(pk):
    """Approve/Reject on a reservation that is no longer Pending: 404 if it is gone, else a 409 saying what happened,
    so a second staff member working from an old page is told to refresh instead of overturning the first decision."""
    reservation = Reservation.objects.filter(id=pk).only("status").first()
    if reservation is None:
        return JsonResponse({"error": "Reservation not found"}, status=404)
    done = {
        Reservation.Status.REJECTED: "already rejected",
        Reservation.Status.CANCELLED: "cancelled by the customer",
    }.get(reservation.status, "already approved")
    return JsonResponse({"error": f"This reservation was {done}. Please refresh the page."}, status=409)


def _gown_names_text(reservation):
    """'Wedding Gown 1', 'A and B', 'A, B and C' -- the gowns of a booking, for a message to the customer."""
    names = [item.gown_name for item in reservation.items.all()]
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


@require_http_methods(["POST"])
@audited('booking.approve', 'Bookings', audit_describe.booking_approve)
def reservation_approve_view(request, pk):
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    # Claim it only while it is still Pending: one conditional UPDATE, so of two staff clicking at the same moment
    # (or one on an old page) exactly one wins and the other is told it was already decided.
    # A payment made to the OWNER's GCash (or to the manager's while that account is out of service) cannot be approved by the staff until she
    # has confirmed it: the very same UPDATE refuses it, so there is no gap to slip through. Her own Approve counts as her confirmation.
    now = timezone.now()
    owner_approves = _is_owner(request)
    claim = Reservation.objects.filter(id=pk, status=Reservation.Status.PENDING)
    if not owner_approves:
        claim = claim.exclude(reservation_owner_check.waiting_filter())
    claimed = claim.update(status=Reservation.Status.CONFIRMED, reviewed_at=now, updated_at=now)
    if not claimed:
        if not owner_approves and Reservation.objects.filter(id=pk, status=Reservation.Status.PENDING).filter(
                reservation_owner_check.waiting_filter()).exists():
            return JsonResponse({
                "error": ("Waiting for the owner to confirm the payment in GCash. This payment went to the owner's GCash account, which only she can "
                          "see, so it can be approved once she has pressed Received. You can still reject it."),
                "waiting_for_owner": True,
            }, status=409)
        return _already_reviewed_response(pk)
    reservation = Reservation.objects.get(id=pk)
    if owner_approves and reservation_owner_check.owner_must_confirm(reservation):
        reservation_owner_check.confirm_received(reservation, request.user, now, by_approving=True)
    ReservationStatusEvent.record(
        reservation, "Reservation approved",
        detail="Your payment was verified. Your booking is confirmed.",
        actor=ReservationStatusEvent.Actor.STAFF,
    )
    # The customer is waiting on this answer, so it also rings their bell (the email is sent separately from the line above).
    # General messages are never emailed, so this does not double up. A walk-in with no website account is told in person.
    if reservation.has_account:
        CustomerMessage.objects.create(
            recipient=reservation.customer,
            category=CustomerMessage.Category.GENERAL,
            body=(
                f"Good news! Your reservation {reservation.reference_code} ({_gown_names_text(reservation)}) was approved. "
                "Your payment was verified and your booking is confirmed."
            ),
        )

    # Flip any linked inventory gowns to Reserved so the catalog reflects the booking.
    for item in reservation.items.all():
        if item.gown_id and item.gown.status == Gown.Status.AVAILABLE:
            item.gown.status = Gown.Status.RESERVED
            item.gown.save(update_fields=["status", "updated_at"])

    # The payment records: an online booking's deposit (paid by GCash, just checked) goes onto the Payments page with a numbered receipt. This can
    # never undo the approval: if it fails, the Payments page reads the booking from what it already carries.
    try:
        reservation_payments.record_approval_payment(reservation.pk, request.user)
    except Exception:       # noqa: BLE001
        logging.getLogger(__name__).exception("The deposit of %s could not be put on the Payments page", reservation.reference_code)

    return JsonResponse({"success": True, "status": reservation.status})


@require_http_methods(["POST"])
@audited('booking.reject', 'Bookings', audit_describe.booking_reject)
def reservation_reject_view(request, pk):
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        data = {}
    reason = (data.get("reason") or "").strip()

    # Same claim as Approve: only a reservation still Pending can be rejected.
    now = timezone.now()
    changes = {"status": Reservation.Status.REJECTED, "reviewed_at": now, "updated_at": now}
    if reason:
        changes["notes"] = reason
    with transaction.atomic():
        claimed = Reservation.objects.filter(id=pk, status=Reservation.Status.PENDING).update(**changes)
        if not claimed:
            return _already_reviewed_response(pk)
        reservation = Reservation.objects.get(id=pk)
        # These gowns never went out, so there is no rental to rest from: the automatic rest block checkout added after each one is
        # dropped with the booking (the same rule cancelling an approved booking follows, reservations.cancellation._release_gowns).
        # Without this the rejected booking's dates came free but the 5 days after them stayed blocked on that gown -- and every
        # other size of the same design was fine, which made it look like a size problem.
        GownUnavailability.objects.filter(auto_for_item__reservation=reservation).delete()
        ReservationStatusEvent.record(
            reservation, "Reservation rejected",
            detail=reason or "Please contact the shop for details.",
            actor=ReservationStatusEvent.Actor.STAFF,
        )
        if reservation.has_account:
            CustomerMessage.objects.create(
                recipient=reservation.customer,
                category=CustomerMessage.Category.GENERAL,
                body=(
                    f"Your reservation {reservation.reference_code} ({_gown_names_text(reservation)}) was not approved. "
                    + (f"Reason: {reason} " if reason else "")
                    + "Please contact the shop if you have any questions about your payment."
                ),
            )
    # A booking the staff turned down because of its payment proof counts as a refused proof for that account (4 in a week pause it).
    if reservation.has_account and reservation.payment_proof_url and reservation.channel == Reservation.Channel.ONLINE:
        record_rejected_proof(
            reservation.customer, source=ProofRejection.Source.STAFF, reason=(reason or "rejected by staff")[:200], reservation=reservation,
        )
    return JsonResponse({"success": True, "status": reservation.status})


@require_http_methods(["POST"])
@audited('payment.owner_check', 'Payments', audit_describe.booking_owner_check)
def reservation_owner_check_view(request, pk):
    """The owner's answer after looking in her own GCash: {"result": "received"} or {"result": "not_found"}. OWNER ONLY, enforced here (the
    staff cannot see the GCash account, so they cannot answer for her). Everything it does is in reservations/owner_check.py."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    owner = _is_owner(request)
    shop = SiteSettings.load()
    # The owner answers for every payment. The manager who holds the manager's GCash may answer for the payments made to it, and only those.
    if not owner and not reservation_owner_check.holds_manager_account(request.user, shop):
        return JsonResponse({"error": "Only the owner can confirm a payment in the GCash account."}, status=403)
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    result = data.get("result") if isinstance(data, dict) else None
    if result not in ("received", "not_found"):
        return JsonResponse({"error": "Choose Received or Not found."}, status=400)
    with transaction.atomic():
        reservation = Reservation.objects.select_for_update(of=("self",)).select_related("customer").filter(pk=pk).first()
        if reservation is None:
            return JsonResponse({"error": "Reservation not found"}, status=404)
        if not reservation_owner_check.can_answer(request.user, reservation, is_owner=owner, shop=shop):
            return JsonResponse({"error": "Only the owner can confirm a payment made to her GCash account."}, status=403)
        if reservation.owner_check != Reservation.OwnerCheck.PENDING:
            if reservation.owner_check in (Reservation.OwnerCheck.RECEIVED, Reservation.OwnerCheck.NOT_FOUND):
                return JsonResponse({"error": "This payment was already checked. Please refresh the page."}, status=409)
            return JsonResponse({"error": "This booking has no GCash payment to check."}, status=400)
        if result == "received":
            reservation_owner_check.confirm_received(reservation, request.user)
            outcome = "confirmed"
        else:
            outcome = reservation_owner_check.mark_not_found(reservation, request.user)
    return JsonResponse({
        "success": True, "result": result, "outcome": outcome, "status": reservation.status, "owner_check": reservation.owner_check,
    })


@require_http_methods(["POST"])
@audited('booking.cancel', 'Bookings', audit_describe.booking_cancel, sensitive=True)
def reservation_cancel_view(request, pk):
    """Cancel an approved booking that nobody has picked up (a no-show, or the customer phoned to cancel).

    What of the deposit goes back follows the shop's rules (reservations/pickup_rules.py); the booking stays on record as Cancelled. Everything it does -- and every refusal -- is in
    reservations.cancellation.cancel_by_staff, so this is only the web wrapper. Manager or owner only: cancelling decides whether the
    customer keeps the security deposit. Needs the "Cancel bookings" permission; a staff account without it sends a cancellation request
    for the owner to decide (cancel_request_create_view)."""
    refused = _permission_error(request, "cancel_bookings")
    if refused:
        return refused
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        data = None
    if not isinstance(data, dict):
        return JsonResponse({"error": "Invalid request."}, status=400)
    try:
        reservation = reservation_cancellation.cancel_by_staff(
            pk,
            staff_name=_staff_display_name(request.user),
            reason_key=str(data.get("reason") or ""),
            note=str(data.get("note") or ""),
            typed_code=str(data.get("confirm") or ""),
        )
    except reservation_cancellation.CannotCancel as exc:
        return JsonResponse({"error": exc.message}, status=exc.status)
    return JsonResponse({"success": True, "reference": reservation.reference_code, "status": reservation.status})


@require_http_methods(["POST"])
@audited('booking.cancel_gowns', 'Bookings', audit_describe.booking_cancel_gowns, sensitive=True)
def reservation_cancel_gowns_view(request, pk):
    """Cancel one or more gowns of an approved booking -- the ones nobody picked up -- and leave the rest of the booking alone.

    Sends the exact gowns ("items": [ids]) the staff member saw in the confirm window, so a gown that changed in the meantime is
    refused instead of being cancelled by surprise. Everything it does -- and every refusal -- is in
    reservations.cancellation.cancel_gowns_by_staff, so this is only the web wrapper. Needs the "Cancel bookings" permission, like cancelling a booking."""
    refused = _permission_error(request, "cancel_bookings")
    if refused:
        return refused
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        data = None
    if not isinstance(data, dict):
        return JsonResponse({"error": "Invalid request."}, status=400)
    item_ids = data.get("items")
    if (not isinstance(item_ids, list) or not item_ids or len(item_ids) > 200
            or any(isinstance(i, bool) or not isinstance(i, int) for i in item_ids)):
        return JsonResponse({"error": "Choose which gown to cancel."}, status=400)
    try:
        result = reservation_cancellation.cancel_gowns_by_staff(
            pk,
            item_ids,
            staff_name=_staff_display_name(request.user),
            reason_key=str(data.get("reason") or ""),
            note=str(data.get("note") or ""),
        )
    except reservation_cancellation.CannotCancel as exc:
        return JsonResponse({"error": exc.message}, status=exc.status)
    return JsonResponse({
        "success": True,
        "reference": result.reservation.reference_code,
        "count": len(result.cancelled),
        "gowns": ", ".join(item.gown_name for item in result.cancelled),
        "booking_cancelled": result.booking_cancelled,
        "booking_complete": result.booking_complete,
    })


@require_http_methods(["POST"])
@audited('item.return', 'Bookings', audit_describe.item_return)
def reservation_item_mark_returned_view(request, item_id):
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    try:
        item = ReservationItem.objects.select_related("gown", "reservation").get(id=item_id)
    except ReservationItem.DoesNotExist:
        return JsonResponse({"error": "Item not found"}, status=404)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    # Only two ways to check a gown back in: "Returned" (sent as Good -- straight back
    # on the website) or "Returned -- needs repair" (Needs Repair -- kept off it until
    # staff set it back to Available in Gown Catalog). "Fair" used to be a third choice
    # but did exactly what Good does, so it's no longer offered; older bookings that
    # recorded it keep it. What the gown's condition was is the shop's business, not
    # the customer's: the customer-facing timeline entry is the same either way, and
    # the repair note goes on a staff-only entry.
    condition = data.get("condition", "")
    if condition not in (ReservationItem.ReturnCondition.GOOD, ReservationItem.ReturnCondition.NEEDS_REPAIR):
        return JsonResponse({"error": "Choose Returned or Returned — needs repair."}, status=400)
    needs_repair = condition == ReservationItem.ReturnCondition.NEEDS_REPAIR

    if item.stage == ReservationItem.Stage.CANCELLED:
        return JsonResponse({"error": "This gown was cancelled, so it can't be checked in. Please refresh the page."}, status=409)

    # Claim the check-in only while the gown is not back yet: one conditional UPDATE, so a second click (another staff
    # member, an old page, a double tap) can never log it twice or move the real return date to a later day.
    # The repair charge typed in the window (any staff member who may check a gown in checks its damage). It is saved WITH the check-in: if one of
    # them can't be saved, neither is.
    live_gowns = item.reservation.items.exclude(stage=ReservationItem.Stage.CANCELLED).count()
    try:
        charge, reason, words = gown_return.repair_details(data, gown_name=item.gown_name, several_gowns=live_gowns > 1, needs_repair=needs_repair)
    except gown_return.ReturnError as exc:
        return JsonResponse({"error": exc.message}, status=400)
    if charge > 0 and item.stage == ReservationItem.Stage.PICKUP:
        return JsonResponse({"error": "This gown was never picked up, so there is no repair to charge."}, status=400)

    today, now = timezone.localdate(), timezone.now()
    try:
        with transaction.atomic():
            # The booking's row first (the order payments and pick-ups lock in), so two staff actions can never wait on each other.
            list(Reservation.objects.select_for_update(of=("self",)).filter(pk=item.reservation_id))
            # Judged again under the lock: a cancelled booking, or a pick-up undone a moment ago, is not checked in over.
            seen = ReservationItem.objects.filter(id=item.id).values_list("stage", "reservation__status").first()
            if seen is None or seen[1] == Reservation.Status.CANCELLED or (seen[0] != item.stage and seen[0] not in ReservationItem.FINISHED_STAGES):
                return _changed_meanwhile()
            claimed = ReservationItem.objects.filter(id=item.id).exclude(stage__in=ReservationItem.FINISHED_STAGES).update(
                stage=ReservationItem.Stage.RETURNED, returned_on=today, return_condition=condition, updated_at=now,
            )
            if not claimed:
                return JsonResponse({"error": "This gown is already checked in. Please refresh the page."}, status=409)
            item.stage = ReservationItem.Stage.RETURNED
            item.returned_on = today
            item.return_condition = condition
            item.updated_at = now
            ReservationStatusEvent.record(
                item.reservation, f"{item.gown_name} returned", item=item,
                detail="Checked in by staff.",
                actor=ReservationStatusEvent.Actor.STAFF,
            )
            if needs_repair:
                ReservationStatusEvent.record(
                    item.reservation, f"{item.gown_name} needs repair", item=item,
                    detail=(f"Repair: {words}. " if words else "") + "Checked in needing repair — kept off the website until it's set back to Available in Gown Catalog.",
                    actor=ReservationStatusEvent.Actor.STAFF,
                    staff_only=True,
                )
            if charge > 0:
                # Taken from the security deposit like any other charge: Payments, the receipts and the customer's page all read this one record.
                reservation_payments.add_deduction(reservation_id=item.reservation_id, amount=charge, reason=reason, user=request.user,
                                                   request_id=f"return-{item.id}-{int(now.timestamp())}")
    except reservation_payments.PaymentError as exc:
        return JsonResponse({"error": exc.message}, status=exc.status)

    date_requests.close(item.reservation_id, note="The gown is back.", item_ids=[item.id])      # new dates asked for it are no longer needed

    # Once the LAST gown on the booking is back AND nothing is left to hand back or to pay, the customer's timeline says the deposit is settled (and
    # they are emailed). While money is still to move, that line waits for it (the Payments page writes it when it does).
    reservation_payments.sync_settled(item.reservation_id)

    if item.gown_id:
        item.gown.condition = condition
        if needs_repair:
            item.gown.status = Gown.Status.OUT_OF_STOCK
        elif not item.gown_held_by_another_active_item:
            # Don't clobber Reserved back to Available if this same physical gown is
            # also booked (for different, non-overlapping dates) by another still-active
            # reservation -- that booking's own return is what should flip it, not this one.
            item.gown.status = Gown.Status.AVAILABLE
        item.gown.last_returned_at = timezone.localdate()
        item.gown.save(update_fields=["condition", "status", "last_returned_at", "updated_at"])
        # Good condition only: resync the cooldown to the ACTUAL return day, which
        # may be earlier or later than what was planned. Skipped for needs-repair --
        # Out-of-Stock already keeps the gown off the market indefinitely on its own,
        # so a temporary cooldown window would be redundant (and, if left stale,
        # confusing once staff restore it to Available later).
        if not needs_repair:
            _resync_cooldown_block(item, item.returned_on)

    return JsonResponse({
        "success": True, "stage": item.stage,
        "returned_on": item.returned_on.isoformat(),
        "return_condition": item.return_condition,
        "charge": f"{charge:,.2f}" if charge > 0 else "", "reason": reason if charge > 0 else "",
        "money": _after_return_money(item.reservation_id),
    })


@require_http_methods(["GET"])
def reservation_item_return_preview_view(request, item_id):
    """The totals of the "Mark as returned" window: the booking's money as if this gown came back today with the charge typed so far."""
    item, error = _load_open_item(request, item_id)
    if error:
        return error
    needs_repair = request.GET.get("repair") == "1"
    try:
        charge = gown_return.parse_charge(request.GET.get("charge") if needs_repair else "")
    except gown_return.ReturnError as exc:
        return JsonResponse({"error": exc.message}, status=400)
    data = gown_return.preview(item.id, item.reservation_id, charge=charge, needs_repair=needs_repair, listed_statuses=_SCHEDULED_STATUSES)
    response = JsonResponse({**data, "gown": item.gown_name, "customer": item.reservation.display_customer_name, "ref": item.reservation.reference_code})
    response["Cache-Control"] = "no-store"
    return response


def _after_return_money(reservation_id):
    """Where the booking's money stands right after a gown is checked in, for the pop-up's next step: whether every gown is back, what of the deposit is to be
    handed back (in Payments), what the customer still owes, and whether a deposit was paid at all. None for a booking whose payments aren't tracked."""
    try:
        booking = Reservation.objects.prefetch_related("items", "payments", "deductions", "receipt_records").get(pk=reservation_id)
        statement = reservation_ledger.statement(booking)
    except Exception:                                       # noqa: BLE001 -- the gown IS checked in; the pop-up then just says that
        logging.getLogger(__name__).exception("The money after a return could not be worked out for reservation %s", reservation_id)
        return None
    if not statement.tracked or statement.cancelled:
        return None
    return {
        "allReturned": statement.all_returned,
        "toHandBack": f"{statement.refund_available:,.2f}" if statement.refund_available > 0 else "",
        "stillOwed": f"{statement.balance_due:,.2f}" if statement.balance_due > 0 else "",
        "depositPaid": statement.deposit_paid > 0,
        # the fees and charges used the deposit exactly: no money moves, so no receipt -- the deposit statement shows where it went
        "statementUrl": (reverse("arabela_admin:payment_statement", args=[reservation_id])
                         if reservation_payments.statement_ready(booking, statement) else ""),
        "paymentsUrl": reverse("arabela_admin:payments") + "?" + urlencode({"open": reservation_id}),
        # "Customer needs to pay": straight to the Record payment window, with cash or the QR code chosen.
        "cashUrl": reverse("arabela_admin:payments") + "?" + urlencode({"open": reservation_id, "pay": "cash"}),
        "qrUrl": (reverse("arabela_admin:payments") + "?" + urlencode({"open": reservation_id, "pay": "qr"})) if gateway.enabled() else "",
    }


@require_http_methods(["POST"])
@audited('item.reminder', 'Bookings', audit_describe.item_reminder)
def reservation_item_send_reminder_view(request, item_id):
    """Send a reminder a staff member wrote, to the customer holding this gown.

    The counterpart to the automatic sweep in reservations/reminders.py. Staff can send
    one on ANY active booking, whether or not a date is near: they can see things the
    schedule cannot, and a button that refuses to work when the operator knows better is
    worse than no button. Terminal bookings are refused, though -- messaging someone
    about a gown they already returned, or a reservation that was cancelled, would be
    the shop contradicting its own records.
    """
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    try:
        item = ReservationItem.objects.select_related("reservation__customer").get(id=item_id)
    except ReservationItem.DoesNotExist:
        return JsonResponse({"error": "Item not found"}, status=404)
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    if item.reservation.status not in _SCHEDULED_STATUSES:
        return JsonResponse(
            {"error": "Reminders can only be sent for confirmed or active bookings."},
            status=400,
        )
    if item.stage == ReservationItem.Stage.RETURNED:
        return JsonResponse(
            {"error": "This gown has already been returned."}, status=400
        )
    if item.stage == ReservationItem.Stage.CANCELLED:
        return JsonResponse(
            {"error": "This gown was cancelled, so there is nothing to remind the customer about."}, status=400
        )

    body = (data.get("body") or "").strip()
    if not body:
        return JsonResponse({"error": "The reminder message cannot be empty."}, status=400)

    try:
        sent = reservation_reminders.send_manual_reminder(
            item, body, sent_by=_staff_display_name(request.user)
        )
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except Exception:
        return JsonResponse(
            {"error": "Could not send this reminder. Please try again."}, status=500
        )

    return JsonResponse({"success": True, "body": sent})


def _parse_iso_date(raw):
    try:
        return datetime.strptime((raw or "").strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


def _load_open_item(request, item_id):
    """(item, None) for a booking staff may act on, else (None, JsonResponse). Shared by
    the three scheduling actions below: signed in as staff, the item exists, its
    reservation is approved (Confirmed/Active/Overdue) and the gown isn't already back."""
    if not _is_admin_staff(request):
        return None, JsonResponse({"error": "Unauthorized"}, status=401)
    try:
        item = ReservationItem.objects.select_related("gown", "reservation").get(id=item_id)
    except ReservationItem.DoesNotExist:
        return None, JsonResponse({"error": "Item not found"}, status=404)
    if item.reservation.status not in _SCHEDULED_STATUSES:
        return None, JsonResponse(
            {"error": "Only approved bookings can be changed here. Approve it first in Pending Approval."},
            status=400,
        )
    if item.stage == ReservationItem.Stage.RETURNED:
        return None, JsonResponse({"error": "This gown has already been returned."}, status=400)
    if item.stage == ReservationItem.Stage.CANCELLED:
        return None, JsonResponse({"error": "This gown was cancelled. Please refresh the page."}, status=409)
    return item, None


def _changed_meanwhile():
    return JsonResponse({"error": "This booking just changed. Please refresh the page.", "changed": True}, status=409)


def _lock_open_item(request, item_id):
    """_load_open_item, then the booking's row locked and everything read AGAIN, so whatever was saved in between (another staff member, or a second
    action started on a slow page) is seen and never written over: (item, None) or (None, JsonResponse). MUST run inside a transaction."""
    item, error = _load_open_item(request, item_id)
    if error:
        return None, error
    list(Reservation.objects.select_for_update(of=("self",)).filter(pk=item.reservation_id))
    item, error = _load_open_item(request, item_id)
    if error:
        return None, _changed_meanwhile()
    return item, None


@require_http_methods(["POST"])
@audited('item.pickup', 'Bookings', audit_describe.item_pickup)
@transaction.atomic  # the availability check locks the gown row until the save commits
def reservation_item_mark_picked_up_view(request, item_id):
    """The gown leaves the shop. Only on or after the booking's CURRENT pick-up date (the
    one the customer moved it to, if they did) -- before that the booking isn't due yet.
    The recorded pick-up is always today. Coming later than the booked day is allowed and
    costs nothing, but never after the return date: staff set a new return date first.
    Never while the booking has money unpaid (the rental, the deposit, or fees over it):
    the payment is recorded in Payments first. And never before the gown is marked ready
    (here or on Gown Monitoring), or while something keeps it from being ready."""
    # The booking's row is locked first (the order a date change payment locks things in), then the gown line is judged as it is NOW.
    item, error = _lock_open_item(request, item_id)
    if error:
        return error
    if item.stage != ReservationItem.Stage.PICKUP:
        return JsonResponse({"error": "This item has already been marked picked up."}, status=400)
    today = timezone.localdate()
    if today < item.rental_date:
        return JsonResponse({
            "error": (
                f"Pick-up is {item.rental_date:%b %d, %Y}, not yet. It can be marked picked up "
                f"on that day or after. If the customer wants it earlier, use Change pick-up date."
            ),
        }, status=400)

    if today > item.return_date:
        return JsonResponse({
            "error": (
                f"The return date ({item.return_date:%b %d, %Y}) has passed. Set a new return date first "
                f"(Change dates), or mark it as a no-show."
            ),
        }, status=400)

    # No payment, no gown: what the booking still owes, worked out the same way as Payments, with its row locked.
    booking = Reservation.objects.prefetch_related("items", "payments", "deductions", "receipt_records").get(pk=item.reservation_id)
    owed = reservation_ledger.statement(booking, today).balance_due
    if owed > 0:
        return JsonResponse({
            "error": f"\u20b1{owed:,.2f} is still unpaid. The gown can be released after it is paid.",
            "balance": f"{owed:,.2f}",
            "payUrl": reverse("arabela_admin:payments") + "?" + urlencode({"open": item.reservation_id, "pay": "cash"}),
        }, status=409)
    # No Ready, no pick-up: somebody prepared this gown for this booking, and nothing has gone wrong with it since.
    from .monitoring import gown_problems                      # imported here: monitoring imports this module
    why = gown_problems([item], today).get(item.id)
    if why:
        return JsonResponse({"error": f"This gown can't be handed over yet: {why}. See Gown Monitoring."}, status=409)
    if not item.is_ready_for_pickup:
        return JsonResponse({"error": "Prepare this gown first: mark it ready, here or on Gown Monitoring.", "needsReady": True}, status=409)
    # Claim the pick-up only while the gown is still waiting for it: one conditional UPDATE, so a pick-up marked at the
    # same moment another staff member cancels this gown (or marks it too) can never overwrite what they did.
    claimed = ReservationItem.objects.filter(id=item.id, stage=ReservationItem.Stage.PICKUP).update(
        stage=ReservationItem.Stage.RESERVED, picked_up_on=today, updated_at=timezone.now(),
    )
    if not claimed:
        return JsonResponse(
            {"error": "This gown just changed (it may have been cancelled or marked picked up). Please refresh the page."},
            status=409,
        )
    item.stage = ReservationItem.Stage.RESERVED
    item.picked_up_on = today
    if DateChangeRequest.objects.filter(item_id=item.id, status=DateChangeRequest.Status.WAITING, want_pickup__isnull=False).exists():
        date_requests.close(item.reservation_id, note="The gown was picked up.", item_ids=[item.id])
    ReservationStatusEvent.record(
        item.reservation, f"{item.gown_name} picked up", item=item,
        detail="The gown is now with the customer.",
        actor=ReservationStatusEvent.Actor.STAFF,
    )
    if item.gown_id and item.gown.status == Gown.Status.AVAILABLE:
        item.gown.status = Gown.Status.RESERVED
        item.gown.save(update_fields=["status", "updated_at"])
    return JsonResponse({"success": True, "stage": item.stage, "picked_up_on": today.isoformat()})


def _date_choices(request, pickup_key, return_key, event_key=None):
    """({"pickup": date or None, "return": date or None, "event": date or None}, None) from the JSON body of a date change, or (None, JsonResponse) when
    the body or a date is not valid. A key that is missing or empty means "not changing that one"."""
    try:
        data = json.loads(request.body or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None, JsonResponse({"error": "Invalid JSON"}, status=400)
    if not isinstance(data, dict):
        return None, JsonResponse({"error": "Invalid JSON"}, status=400)
    chosen = {"pickup": None, "return": None, "event": None}
    for name, key in (("pickup", pickup_key), ("return", return_key), ("event", event_key)):
        raw = data.get(key) if key else None
        if raw in (None, ""):
            continue
        parsed = _parse_iso_date(raw) if isinstance(raw, str) else None
        if parsed is None:
            return None, JsonResponse({"error": "Invalid date"}, status=400)
        chosen[name] = parsed
    return chosen, None


def _change_item_dates(request, item_id, want_pickup, want_return, want_event=None):
    """The ONE place staff change a gown's pick-up, return and/or event date (the three views below call it). Everything is checked before anything is
    saved, and the dates are saved together or not at all (the views run in one transaction, and the booking's and the gown's rows are locked first, so two
    staff members can never double-book it). The rules and the saving: reservations/date_changes.py.

    A change that would cost more than the security deposit covers (a booking that pays such amounts right away) is NOT saved: the answer says what has to
    be paid, and the page offers to send a payment request (reservations/date_requests.py). A change that saves closes a request still waiting on the booking."""
    # The booking's row, then the gown's: the order a date change payment locks them in. One change at a time per gown.
    item, error = _lock_open_item(request, item_id)
    if error:
        return error
    if item.gown_id:
        list(Gown.objects.select_for_update().filter(id=item.gown_id))
    item.refresh_from_db(fields=["stage", "rental_date", "return_date", "original_rental_date", "original_return_date", "event_date", "overdue_date", "picked_up_on", "returned_on",
                                 "free_pickup_date", "free_return_date", "planned_return_date", "return_changes"])
    try:
        plan = date_changes.check(item, want_pickup, want_return, want_event)
    except date_changes.DateChangeError as exc:
        return JsonResponse({"error": exc.message}, status=exc.status)
    due = date_requests.money_needed(item, plan)
    if due > 0:
        until = date_requests.moment_text(date_requests.expiry_for(plan))
        return JsonResponse({
            "needsPayment": True, "amount": f"{due:,.2f}", "hasAccount": item.reservation.customer_id is not None, "until": until,
            "error": (f"These dates cost ₱{due:,.2f} more than the security deposit covers. Send a payment request: the dates change once it is paid."),
        }, status=409)
    result = date_changes.apply(item, plan, by_name=staff_display_name(request.user))
    date_requests.close(item.reservation_id, note="The shop changed the dates.")
    return JsonResponse(result)


@require_http_methods(["POST"])
@audited('item.change_pickup', 'Bookings', audit_describe.item_change_pickup, before=audit_describe.before_item)
@transaction.atomic
def reservation_item_change_pickup_view(request, item_id):
    """The customer wants a different pick-up day: earlier, or later (a customer who cannot come on the booked day). See _change_item_dates for every rule. A pick-up
    later than the current return date or the event date needs those new dates too: send them all to change-dates."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    chosen, error = _date_choices(request, "date", None)
    if error:
        return error
    if chosen["pickup"] is None:
        return JsonResponse({"error": "Invalid date"}, status=400)
    return _change_item_dates(request, item_id, chosen["pickup"], None)


@require_http_methods(["POST"])
@audited('item.change_return', 'Bookings', audit_describe.item_change_return, before=audit_describe.before_item)
@transaction.atomic
def reservation_item_change_return_view(request, item_id):
    """The customer needs the gown LONGER: move the return date later. Only later (there is no early return -- bringing it back sooner changes nothing), never to a
    day that has passed, never into days another booking or block holds the gown, and the gown's rest days after the new return must stay free too. The gown's own
    rest block moves along with it. The extra days are the date change fee, counted from the ORIGINAL return date."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    chosen, error = _date_choices(request, None, "date")
    if error:
        return error
    if chosen["return"] is None:
        return JsonResponse({"error": "Invalid date"}, status=400)
    return _change_item_dates(request, item_id, None, chosen["return"])


@require_http_methods(["POST"])
@audited('item.change_dates', 'Bookings', audit_describe.item_change_dates, before=audit_describe.before_item)
@transaction.atomic
def reservation_item_change_dates_view(request, item_id):
    """Change the pick-up, the return and/or the event date in ONE step -- {"pickup": "YYYY-MM-DD", "return": "YYYY-MM-DD", "event": "YYYY-MM-DD"}, each
    optional. What the Active Reservations calendar sends: a pick-up moved past the current return date must come with its new return date, one moved
    past the event date with its new event date, and everything is saved together or not at all."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    chosen, error = _date_choices(request, "pickup", "return", "event")
    if error:
        return error
    return _change_item_dates(request, item_id, chosen["pickup"], chosen["return"], chosen["event"])


@require_http_methods(["POST"])
@audited('item.undo_pickup', 'Bookings', audit_describe.item_undo_pickup)
@transaction.atomic
def reservation_item_undo_pickup_view(request, item_id):
    """Reverses an accidental "Mark Picked Up" click: clears picked_up_on and puts
    the item back at the Pick-up stage, exactly as if it was never clicked. Not
    owner-gated -- it only erases a record (logged all the same, below) rather than
    fabricating one; re-marking it afterwards goes through Mark Picked Up, which
    stamps today and only works on or after the pick-up date."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    # The booking's row first (the order check-ins and pick-ups lock in): the line is read only after it, so a check-in saved a moment ago is seen.
    reservation_id = ReservationItem.objects.filter(id=item_id).values_list("reservation_id", flat=True).first()
    list(Reservation.objects.select_for_update(of=("self",)).filter(pk=reservation_id))
    try:
        item = ReservationItem.objects.select_related("reservation").get(id=item_id)
    except ReservationItem.DoesNotExist:
        return JsonResponse({"error": "Item not found"}, status=404)

    if not item.picked_up_on:
        return JsonResponse({"error": "This item hasn't been marked picked up."}, status=400)
    if item.returned_on or item.stage == ReservationItem.Stage.RETURNED:
        return JsonResponse({
            "error": "This item has already been marked returned, so its pickup can't be undone here.",
        }, status=400)

    # One conditional UPDATE: never on a gown that came back or was cancelled in the meantime.
    claimed = (ReservationItem.objects.filter(id=item.id, picked_up_on__isnull=False, returned_on__isnull=True)
               .exclude(stage__in=ReservationItem.FINISHED_STAGES)
               .update(picked_up_on=None, stage=ReservationItem.Stage.PICKUP, updated_at=timezone.now()))
    if not claimed:
        return _changed_meanwhile()
    item.picked_up_on = None
    item.stage = ReservationItem.Stage.PICKUP
    for fee in Deduction.objects.filter(item_id=item.id, kind=Deduction.Kind.LATE_PICKUP, status=Deduction.Status.RECORDED):
        try:
            reservation_payments.void_deduction(deduction_id=fee.pk, reason="The pick-up was undone.", user=request.user)
        except reservation_payments.PaymentError as exc:
            transaction.set_rollback(True)
            return JsonResponse({"error": exc.message}, status=exc.status)

    ReservationStatusEvent.record(
        item.reservation, f"{item.gown_name} pickup undone", item=item,
        detail="Mark Picked Up was undone -- reverted to Pick-up.",
        actor=ReservationStatusEvent.Actor.STAFF,
    )

    return JsonResponse({"success": True, "stage": item.stage})


def _name_key(name):
    """A name the way a person compares it: capitals and extra spaces don't make a different name."""
    return " ".join((name or "").split()).casefold()


def _reservation_names(reservations):
    """The distinct names typed on one customer's reservations -- the name that ends up on their
    receipt, which can be quite different from the name on their account (Gmail). `reservations`
    must be newest first. Each entry is {"name", "count", "last"}: the newest spelling of that name,
    how many reservations used it, and when it was last used.

    The FIRST entry is the one to show: the name on their most recent reservation that is still a real
    booking (not cancelled or rejected -- a typo on a cancelled attempt shouldn't hide the name on the
    one that went through); if every reservation was cancelled or rejected, simply the most recent
    one. Reservation.customer_name is a snapshot taken at submission (see its docstring), so this is
    always what the customer actually typed, never what their account is called today."""
    groups = {}
    primary = None
    for r in reservations:
        key = _name_key(r.customer_name)
        if not key:
            continue
        group = groups.get(key)
        if group is None:
            group = groups[key] = {
                "name": " ".join(r.customer_name.split()), "count": 0,
                "last": date_format(timezone.localtime(r.created_at), "M j, Y"),
            }
        group["count"] += 1
        if primary is None and r.status not in _NON_RENTAL_STATUSES:
            primary = key
    if not groups:
        return []
    if primary is None:
        primary = next(iter(groups))
    return [groups[primary]] + [g for key, g in groups.items() if key != primary]


def _cancellation_history():
    """{customer id: [their cancelled bookings, newest first]} for the customer record: when, which booking, who cancelled it, why and what
    became of the deposit. A handful of questions to the database however many customers there are."""
    bookings = list(
        Reservation.objects.filter(status=Reservation.Status.CANCELLED, customer__isnull=False)
        .select_related("cancel_record")
        .prefetch_related("items", "payments", "deductions", "receipt_records", dashboard_money.cancel_events()))
    history = defaultdict(list)
    for r in bookings:
        record = reservation_cancellation.record_of(r)
        day = dashboard_money.cancelled_on(r)
        line = next(iter(r.cancel_lines), None)
        if record is not None:
            by_shop = record.by == record.By.STAFF
        else:
            by_shop = line is not None and line.label == reservation_cancellation.SHOP_CANCEL_LABEL
        history[r.customer_id].append({
            "id": r.id, "reference": r.reference_code, "when": date_format(day, "M j, Y"), "sort": day.isoformat(),
            "by": "Shop" if by_shop else "Customer", "reason": reservation_cancellation.reason_text(record),
            "deposit": reservation_cancellation.deposit_outcome(r, reservation_ledger.statement(r)),
            "waiting": bool(record and record.waiting),
        })
    for rows in history.values():
        rows.sort(key=lambda row: (row["sort"], row["id"]), reverse=True)
    return history


@_require_admin_staff
def clients_view(request):
    now = timezone.now()
    customers = list(
        User.objects.filter(is_staff=False, is_superuser=False)
        .select_related("profile")
        .annotate(reservation_count=Count("reservations"))
        .prefetch_related(
            Prefetch(
                "reservations",
                queryset=Reservation.objects.select_related("cancel_record").order_by("-created_at"),
                to_attr="ordered_reservations",
            )
        )
        .order_by("-date_joined")
    )

    history = _cancellation_history()

    for c in customers:
        profile = getattr(c, "profile", None)
        latest = c.ordered_reservations[0] if c.ordered_reservations else None
        c.contact_phone = latest.phone if latest else ""
        c.contact_address = latest.address if latest else ""
        c.contact_city = latest.city if latest else ""
        c.contact_postal = latest.postal_code if latest else ""
        c.is_flagged = profile.is_flagged if profile else False
        # Counted from the already-prefetched rows rather than a second
        # annotate() -- a Count over the same relation as reservation_count
        # risks join multiplication, and this costs no extra query.
        # The same rule as accounts.services.count_cancellations: a cancellation that was the shop's fault does not count.
        c.submitted_cancellations = sum(
            1
            for r in c.ordered_reservations
            if r.status == Reservation.Status.CANCELLED
            and getattr(reservation_cancellation.record_of(r), "reason", "") != "shop"
        )
        c.abandoned_holds = profile.hold_abandon_count if profile else 0
        # What actually drives the auto-flag: cancelled reservations plus
        # selections held and walked away from.
        c.cancellation_count = c.submitted_cancellations + c.abandoned_holds
        c.at_cancellation_limit = c.cancellation_count >= CANCELLATION_FLAG_THRESHOLD
        # The two lighter tiers below the flag (see accounts.services). Only
        # meaningful while cancel_lockout_until is still in the future -- it's
        # left in place (not cleared) once it passes, so this is what actually
        # tells "currently locked" apart from "was locked once, a while ago".
        lockout_until = profile.cancel_lockout_until if profile else None
        c.cancel_lockout_until = lockout_until
        c.cancel_locked_now = bool(lockout_until and lockout_until > now)
        c.display_name = UserProfile.customer_display_name(c)
        # The name(s) they typed on their reservations, shown beside the account name so staff can
        # tell at a glance whose account a receipt name belongs to. Built from the reservations
        # already loaded above -- no extra query.
        names = _reservation_names(c.ordered_reservations)
        c.reservation_names = names
        c.reservation_name = names[0]["name"] if names else ""
        c.reservation_name_differs = bool(names) and _name_key(names[0]["name"]) != _name_key(c.display_name)
        c.reservation_name_extra = max(len(names) - 1, 0)
        c.reservation_other_names = ", ".join(n["name"] for n in names[1:])
        # Everything the search box should match, lower-cased once here.
        c.reservation_names_search = " ".join(n["name"] for n in names).lower()
        c.reservation_names_json = json.dumps(names)
        c.cancellations_json = json.dumps(history.get(c.pk, []))
        c.is_new_this_month = (
            c.date_joined.year == now.year and c.date_joined.month == now.month
        )

    return render(
        request,
        "arabela_admin/clients.html",
        {
            "page": "clients",
            "customers": customers,
            "total_customers": len(customers),
            "new_this_month": sum(1 for c in customers if c.is_new_this_month),
            "flagged_count": sum(1 for c in customers if c.is_flagged),
        },
    )


@require_http_methods(["POST"])
@audited('customer.flag', 'Customers', audit_describe.customer_flag, sensitive=True)
def customer_flag_view(request, user_id):
    # Flagging and unflagging: needs the "Flag customers" permission (see accounts.roles).
    refused = _permission_error(request, "flag_customers")
    if refused:
        return refused
    try:
        customer = User.objects.get(id=user_id, is_staff=False, is_superuser=False)
    except User.DoesNotExist:
        return JsonResponse({"error": "Customer not found"}, status=404)
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    flagged = bool(data.get("flagged"))
    reason = (data.get("reason") or "").strip()
    if flagged and not reason:
        return JsonResponse(
            {"error": "Please provide a reason for flagging this account."}, status=400
        )

    profile, _ = UserProfile.objects.get_or_create(user=customer)
    profile.is_flagged = flagged
    profile.save(update_fields=["is_flagged"])
    if not flagged and profile.proof_blocked:
        clear_proof_block(profile)      # the account may reserve again, and the refused-proof count starts again from now

    if flagged:
        body = reason
        category = CustomerMessage.Category.ACCOUNT_FLAGGED
    else:
        body = reason or "Your account is no longer flagged."
        category = CustomerMessage.Category.ACCOUNT_UNFLAGGED
    CustomerMessage.objects.create(recipient=customer, category=category, body=body)

    return JsonResponse({"success": True, "flagged": profile.is_flagged})


@require_http_methods(["POST"])
@audited('customer.unlock', 'Customers', audit_describe.customer_unlock, sensitive=True)
def customer_unlock_view(request, user_id):
    """Lift a customer's temporary cancellation lockout early (Client List's "Remove lock").

    For a lock that came from a site problem rather than real cancelling. Only the lock goes: the
    attempt count stays, and since each lock step fires once, the next one is still the 2-hour lock at 10
    attempts. Same permission as flagging ("Flag customers") and only ever this one account's row."""
    refused = _permission_error(request, "flag_customers")
    if refused:
        return refused
    try:
        customer = User.objects.get(id=user_id, is_staff=False, is_superuser=False)
    except User.DoesNotExist:
        return JsonResponse({"error": "Customer not found"}, status=404)

    profile, _ = UserProfile.objects.get_or_create(user=customer)
    if not (profile.cancel_lockout_until and profile.cancel_lockout_until > timezone.now()):
        return JsonResponse({"error": "This account is not locked right now."}, status=400)
    profile.cancel_lockout_until = None
    profile.save(update_fields=["cancel_lockout_until"])
    CustomerMessage.objects.create(
        recipient=customer,
        category=CustomerMessage.Category.GENERAL,
        body="The shop has lifted the temporary lock on your account, so you can make reservations again.",
    )
    return JsonResponse({"success": True})


# ---- Customer emails: preview + test (owner only; the emails themselves are accounts/customer_emails.py) ----
_EMAIL_TEST_MIN_SECONDS = 5


def _email_time_text(moment):
    """'Oct 15, 5:29 PM' in shop time."""
    local = timezone.localtime(moment)
    return f"{local:%b} {local.day}, {local.hour % 12 or 12}:{local:%M} {local:%p}"


_EMAIL_HISTORY_PAGE_SIZE = 25
_EMAIL_HISTORY_FILTERS = (("all", "All"), ("sent", "Sent"), ("failed", "Failed"), ("skipped", "Not sent"))


def _email_history_row(at, kind, to, outcome, reason, reference):
    from accounts import customer_emails
    return {
        "at_text": _email_time_text(at),
        "label": customer_emails.KIND_LABELS.get(kind, "Test email" if kind == "test" else kind),
        "to": to, "outcome": outcome, "reason": reason, "reference": reference,
    }


def _email_history(request):
    """The owner's Email history: every email the site tried to send to a customer, newest first, 25 to a page, with a
    filter on the result and a search by address or booking code. Read from the CustomerEmailLog table; when that table does
    not exist yet (the migration has not been applied) it falls back to the short in-memory list and says so."""
    from accounts import customer_emails
    from accounts.models import CustomerEmailLog

    show = request.GET.get("show", "all")
    if show not in dict(_EMAIL_HISTORY_FILTERS):
        show = "all"
    query = (request.GET.get("q") or "").strip()[:100]

    def link(*, show_value=None, query_value=None, page_number=1):
        params = {}
        wanted_show = show if show_value is None else show_value
        wanted_query = query if query_value is None else query_value
        if wanted_show != "all":
            params["show"] = wanted_show
        if wanted_query:
            params["q"] = wanted_query
        if page_number > 1:
            params["page"] = page_number
        return (f"?{urlencode(params)}" if params else "?") + "#history"

    try:
        with transaction.atomic():
            counts = {row["outcome"]: row["n"] for row in CustomerEmailLog.objects.values("outcome").annotate(n=Count("id"))}
            rows = CustomerEmailLog.objects.all()
            if show != "all":
                rows = rows.filter(outcome=show)
            if query:
                rows = rows.filter(Q(to_address__icontains=query) | Q(reference_code__icontains=query))
            page = Paginator(rows, _EMAIL_HISTORY_PAGE_SIZE).get_page(request.GET.get("page"))
            shown = [
                _email_history_row(r.created_at, r.kind, r.to_address, r.outcome, r.reason, r.reference_code) for r in page
            ]
    except DatabaseError:
        return {
            "saved": False,
            "rows": [
                _email_history_row(r["at"], r["kind"], r["to"], r["outcome"], r["reason"], r.get("reference", ""))
                for r in customer_emails.recent_attempts()
            ],
        }
    total_all = sum(counts.values())
    return {
        "saved": True, "rows": shown, "show": show, "query": query, "found": page.paginator.count, "total": total_all,
        "page_number": page.number, "page_count": page.paginator.num_pages,
        "newer_url": link(page_number=page.number - 1) if page.has_previous() else "",
        "older_url": link(page_number=page.number + 1) if page.has_next() else "",
        "filters": [
            {"label": label, "count": total_all if key == "all" else counts.get(key, 0), "active": key == show,
             "url": link(show_value=key)}
            for key, label in _EMAIL_HISTORY_FILTERS
        ],
        "clear_url": link(query_value=""),
    }


@_require_owner
def email_preview_view(request):
    """The owner's "Customer emails" page: how every email looks, how emails would go out right now, and a
    button that sends a sample to the signed-in owner (and nobody else)."""
    from accounts import customer_emails
    # With no approval step left, no booking can be rejected: that email is not offered.
    gone = {customer_emails.REJECTED} if _approval_step_gone() else set()
    return render(request, "arabela_admin/email-preview.html", {
        "email_kinds": [{"key": key, "label": label} for key, label in customer_emails.KIND_LABELS.items() if key not in gone],
        "email_status": customer_emails.delivery_status(),
        "owner_email": request.user.email,
        "history": _email_history(request),
    })


@xframe_options_sameorigin
@_require_owner
def email_preview_render_view(request, kind):
    """One sample email as the exact HTML a customer would get -- shown inside the preview page's frame."""
    from accounts import customer_emails
    if kind not in customer_emails.KIND_LABELS:
        raise Http404("Unknown email type")
    return HttpResponse(customer_emails.sample_email(kind).html)


@require_http_methods(["POST"])
@audited('email.test', 'Settings', audit_describe.email_test)
@_require_owner
def email_test_send_view(request):
    """Send a sample of one email right now and say what happened: to the signed-in owner's own address, or -- when "to"
    is given -- to the address of an existing CUSTOMER account (to prove delivery to a real customer's Gmail).

    Works whether or not customer emails are switched on: it is how the owner proves that delivery works
    BEFORE turning them on. It can never mail an address that is not the owner's or an existing customer's."""
    from accounts import customer_emails
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid request."}, status=400)
    kind = data.get("kind") if isinstance(data, dict) else None
    if kind not in customer_emails.KIND_LABELS:
        return JsonResponse({"error": "Choose which email to send."}, status=400)
    to_address = request.user.email
    asked_for = (data.get("to") or "").strip() if isinstance(data, dict) else ""
    if asked_for:
        customer = User.objects.filter(email__iexact=asked_for, is_staff=False, is_superuser=False).first()
        if customer is None:
            return JsonResponse(
                {"error": "That address is not a customer account. A test can only go to you or to a customer who has "
                          "signed in to Arabela."}, status=400)
        to_address = customer.email
    elif "@" not in (request.user.email or ""):
        return JsonResponse(
            {"error": "Your admin account has no email address. Add one in Edit Profile, then try again."}, status=400)

    now = timezone.now().timestamp()
    if now - float(request.session.get("email_test_sent_at") or 0) < _EMAIL_TEST_MIN_SECONDS:
        return JsonResponse({"error": "Please wait a few seconds between tests."}, status=429)
    request.session["email_test_sent_at"] = now

    ok, message = customer_emails.send_test_email(kind, to_address)
    if not ok:
        return JsonResponse({"error": message}, status=502)
    return JsonResponse({"success": True, "message": message})


def _staff_display_name(user):
    """The one name to show for a staff/manager account everywhere in admin (Staff
    Management's own table, and the notifications context processor). Deliberately
    does NOT consult UserProfile.display_name -- that field is a customer-facing
    concept (see UserProfile.customer_display_name); staff are named from the real
    name entered when the account was created."""
    return staff_display_name(user)


def _staff_row(user):
    """Serialize one staff/manager account for the table + JSON responses. `date_added`
    is a pre-formatted display string so the whole dict is JSON-serializable (the client
    seeds its table array from these via json_script)."""
    profile = getattr(user, "profile", None)
    return {
        "id": user.id,
        "name": _staff_display_name(user),
        "email": user.email or "",          # the Gmail this person signs in with (Google); older accounts may have none yet
        "username": user.username,
        # There is no Manager role any more: every account here is Staff, and what each may do beyond the daily work is `permissions`
        # (the effective list -- an old Manager row that has not been converted yet reads as having all four).
        "role": "Staff",
        "permissions": [key for key in PERMISSION_KEYS if key in granted_permissions(user, profile)],
        "is_active": user.is_active,
        "date_added": user.date_joined.strftime("%b %d, %Y"),
    }


def _permissions_from_request(data):
    """(list of permission keys, error) from the `permissions` the Staff Management form sent. Unknown keys are refused rather than
    ignored, so a typo can never silently leave an account with less (or more) than the owner meant."""
    raw = data.get("permissions", [])
    if not isinstance(raw, list):
        return None, "Choose what this staff account can do."
    unknown = [item for item in raw if str(item) not in PERMISSION_KEYS]
    if unknown:
        return None, "That permission does not exist."
    return parse_permissions(raw), None


def _staff_queryset():
    """The staff roster: admin-capable accounts that are NOT owners."""
    return (
        User.objects.filter(is_staff=True, is_superuser=False)
        .exclude(profile__role=UserProfile.Role.OWNER)
        .select_related("profile")
        .order_by("-date_joined")
    )


@_require_owner
def staff_management_view(request):
    staff_accounts = [_staff_row(u) for u in _staff_queryset()]
    # The stat cards + table count only the staff roster (the accounts this page
    # manages), NOT owner/superuser logins -- so a shop with no staff yet correctly reads 0.
    return render(
        request,
        "arabela_admin/staff-management.html",
        {
            "page": "staff-management",
            "staff_accounts": staff_accounts,
            "staff_count": len(staff_accounts),
            # The checkboxes in Add / Edit Account, and the two quick settings above them.
            "permission_choices": [
                {"key": key, "label": info["label"], "help": info["help"]} for key, info in PERMISSIONS.items()
            ],
            "permission_presets": [{"id": pid, "label": label, "keys": list(keys)} for pid, label, keys in PRESETS],
        },
    )


def _split_name(full_name):
    parts = (full_name or "").strip().split(maxsplit=1)
    first = parts[0] if parts else ""
    last = parts[1] if len(parts) > 1 else ""
    return first, last


def _get_manageable_staff(user_id, request):
    """Resolve a target staff account for edit/status/delete, enforcing the guardrails:
    the target must be a real non-owner staff account, and the owner can't act on their
    own account or on another owner/superuser. Returns (user, None) or (None, error_response)."""
    target = User.objects.filter(id=user_id).select_related("profile").first()
    if not target or not target.is_staff:
        return None, JsonResponse({"error": "Staff account not found."}, status=404)
    if target.id == request.user.id:
        return None, JsonResponse({"error": "You can't change your own account here."}, status=400)
    profile = getattr(target, "profile", None)
    if target.is_superuser or (profile and profile.role == UserProfile.Role.OWNER):
        return None, JsonResponse({"error": "That is an owner account."}, status=400)
    return target, None


@require_http_methods(["POST"])
@audited('staff.create', 'Staff', audit_describe.staff_create, sensitive=True)
@_require_owner
def staff_create_view(request):
    """Create a Staff admin account from the Gmail the owner types. The person signs in to the admin panel with that Google account:
    there is no username and no password (the account's password is unusable). is_staff=True so it can open the panel;
    is_superuser=False so it never gains owner powers. `permissions` = the sensitive actions the owner allows it."""
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid request."}, status=400)

    full_name = (data.get("name") or "").strip()
    email = admin_google.normalize_email(data.get("email"))
    permissions, permission_error = _permissions_from_request(data)

    if not full_name:
        return JsonResponse({"error": "Full name is required."}, status=400)
    problem = admin_google.gmail_problem(email)
    if problem:
        return JsonResponse({"error": problem}, status=400)
    if permission_error:
        return JsonResponse({"error": permission_error}, status=400)
    first, last = _split_name(full_name)

    user = User(
        username=admin_google.unique_username(email),
        email=email,
        first_name=first,
        last_name=last,
        is_staff=True,
        is_superuser=False,
        is_active=True,
    )
    user.set_unusable_password()
    user.save()
    UserProfile.objects.update_or_create(
        user=user, defaults={"role": UserProfile.Role.STAFF, "display_name": full_name, "permissions": join_permissions(permissions)}
    )
    user = User.objects.select_related("profile").get(pk=user.pk)
    return JsonResponse({"success": True, "account": _staff_row(user)})


@require_http_methods(["POST"])
@audited('staff.update', 'Staff', audit_describe.staff_update, sensitive=True, before=audit_describe.before_staff)
@_require_owner
def staff_update_view(request, user_id):
    """Edit a staff account: its name, the Gmail it signs in with, and what it may do."""
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid request."}, status=400)

    target, error = _get_manageable_staff(user_id, request)
    if error:
        return error

    full_name = (data.get("name") or "").strip()
    permissions, permission_error = _permissions_from_request(data)

    if not full_name:
        return JsonResponse({"error": "Full name is required."}, status=400)
    if permission_error:
        return JsonResponse({"error": permission_error}, status=400)
    # The Gmail is only changed when the request sends one (Staff Management always does); it must be a Gmail nobody else uses.
    email = admin_google.normalize_email(data["email"]) if "email" in data else None
    if email is not None:
        problem = admin_google.gmail_problem(email, exclude_pk=target.pk)
        if problem:
            return JsonResponse({"error": problem}, status=400)

    first, last = _split_name(full_name)
    target.first_name = first
    target.last_name = last
    if email is not None:
        target.email = email
    target.save()
    profile, _ = UserProfile.objects.get_or_create(user=target)
    # Saving converts an old Manager row to Staff on the spot: what it may do is exactly the boxes ticked now.
    profile.role = UserProfile.Role.STAFF
    profile.display_name = full_name
    profile.permissions = join_permissions(permissions)
    profile.save(update_fields=["role", "display_name", "permissions"])
    # target.profile was cached (stale) by the select_related in _get_manageable_staff;
    # point it at the freshly-saved profile so the serialized row reflects the new access.
    target.profile = profile
    return JsonResponse({"success": True, "account": _staff_row(target)})


@require_http_methods(["POST"])
@audited('staff.status', 'Staff', audit_describe.staff_status, sensitive=True)
@_require_owner
def staff_toggle_status_view(request, user_id):
    """Activate / deactivate a staff account -- deactivating blocks their login without
    deleting their record."""
    target, error = _get_manageable_staff(user_id, request)
    if error:
        return error
    target.is_active = not target.is_active
    target.save(update_fields=["is_active"])
    return JsonResponse({"success": True, "is_active": target.is_active, "account": _staff_row(target)})


@require_http_methods(["POST"])
@audited('staff.delete', 'Staff', audit_describe.staff_delete, sensitive=True, before=audit_describe.before_staff)
@_require_owner
def staff_delete_view(request, user_id):
    """Permanently remove a staff account."""
    target, error = _get_manageable_staff(user_id, request)
    if error:
        return error
    target.delete()
    return JsonResponse({"success": True})


# Django overwrites User.last_login with "now" on every sign-in, so by the time anyone looks at it, it only
# says "you are signed in right now". To let the owner notice a sign-in she doesn't recognise, the time of the
# sign-in BEFORE this one is read just ahead of login() and kept in this session (no database change).
_PREVIOUS_LOGIN_SESSION_KEY = "admin_previous_login"


def _previous_login(request):
    """The datetime this account last signed in before the current session, or None when it isn't known
    (a first sign-in, or a session that began before this was recorded)."""
    raw = request.session.get(_PREVIOUS_LOGIN_SESSION_KEY)
    return parse_datetime(raw) if raw else None


@never_cache
def admin_login_view(request):
    """The admin sign-in page: ONE "Continue with Google" button (same look as the customer sign-in page). Only the owner's Gmail and the
    Gmail accounts the owner added in Staff Management can open the admin panel (accounts.admin_google). No username, no password."""
    if _is_admin_staff(request):
        return redirect("arabela_admin:dashboard")
    error = admin_google.SIGN_IN_PROBLEMS.get(request.GET.get("problem", ""), "")
    response = render(request, "arabela_admin/admin-login.html", admin_google.sign_in_context(request, error))
    # While this page is open, a Google answer that fails comes back here (accounts.adapters.on_authentication_error reads this).
    response.set_cookie(admin_google.TRY_COOKIE, "1", max_age=600, httponly=True, samesite="Lax", secure=request.is_secure())
    return response


@never_cache
def admin_google_finish_view(request):
    """Where the Google sign-in lands for the admin panel. The link was made by accounts.adapters (only for an allowed Gmail, valid for two
    minutes, usable once). It signs the person in HERE, inside the admin area, so the admin session cookie is the one that is created.
    The session ends when the browser is closed (no 'keep me signed in'); the Sign out button ends it at once."""
    user, change_to = admin_google.read_signin_token(request.GET.get("t", ""))
    if user is None:
        # The same link used a second time while this browser is ALREADY signed in to the admin panel (Chrome on a phone replays the
        # hand-over address when "Desktop site" is switched): nothing went wrong, so go to the dashboard instead of saying "expired".
        # A link made for a Gmail change keeps its own message.
        if _is_admin_staff(request):
            kept = admin_google.peek_signin_token(request.GET.get("t", ""))
            if kept is not None and not kept.get("c"):
                return redirect("arabela_admin:dashboard")
        return render(request, "arabela_admin/admin-login.html", admin_google.sign_in_context(request, admin_google.MESSAGES["link_expired"]), status=400)
    old_email = user.email
    if change_to:
        # The owner confirmed a new sign-in Gmail by signing in to it. Check it is still free, then save it.
        problem = admin_google.gmail_problem(change_to, exclude_pk=user.pk, allow_owner_gmail=True)
        if problem:
            return render(request, "arabela_admin/admin-login.html", admin_google.sign_in_context(request, problem), status=400)
        user.email = change_to
        user.save(update_fields=["email"])
    previous_login = user.last_login          # read BEFORE login() overwrites it
    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    request.session[_PREVIOUS_LOGIN_SESSION_KEY] = previous_login.isoformat() if previous_login else ""
    request.session.set_expiry(0)             # until the browser is closed
    if change_to:
        audit_log.record(user, category="Account", action="account.gmail", sensitive=True, request=request, network=True,
                         summary=f"{_staff_display_name(user)} changed their sign-in Gmail to {change_to}", details={"from": old_email, "to": change_to})
    response = redirect("arabela_admin:dashboard")
    response.delete_cookie(admin_google.TRY_COOKIE)
    return response


@require_http_methods(["POST"])
@audited('account.gmail_start', 'Staff', audit_describe.gmail_change_start, sensitive=True)
@_require_owner
def owner_gmail_change_start_view(request):
    """Edit Profile > "Change sign-in Gmail": the owner types a new Gmail; the answer is the Google address she must open to prove the Gmail
    is really hers. Nothing is saved yet: the new Gmail replaces the old one only after she signs in to it (admin_google_finish_view)."""
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid request."}, status=400)
    new_email = admin_google.normalize_email(data.get("email"))
    if admin_google.canonical_email(new_email) == admin_google.canonical_email(request.user.email):
        return JsonResponse({"error": "That is already your sign-in Gmail."}, status=400)
    problem = admin_google.gmail_problem(new_email, exclude_pk=request.user.pk, allow_owner_gmail=True)
    if problem:
        return JsonResponse({"error": problem}, status=400)
    url = admin_google.google_login_url(request, admin_google.make_change_token(request.user, new_email))
    return JsonResponse({"success": True, "url": url, "email": new_email})


@require_http_methods(["POST"])
def admin_logout_view(request):
    """Explicit, deliberate sign-out -- POST-only so it can't fire from merely loading a
    URL (a GET-triggered logout would defeat 'Keep me logged in' any time that URL is hit
    for any reason: a bookmark, browser back/forward, etc.)."""
    logout(request)
    return redirect("arabela_admin:admin_login")


def page_view(request, page: str):
    # Only the real Edit Profile page. Note this deliberately
    # EXCLUDES calendar / payment-verification / security-deposits: those have their
    # own gated named routes, and letting the "<page>.html" catch-all also render
    # them bypassed that auth (and served them with no context).
    allowed_pages = {
        "profile",
    }
    if page not in allowed_pages:
        raise Http404("Page not found")

    # Every branch requires a signed-in staff session -- these are admin-panel pages.
    if not _is_admin_staff(request):
        return redirect("arabela_admin:admin_login")

    if page == "profile":
        profile, _ = UserProfile.objects.get_or_create(user=request.user)
        return render(request, "arabela_admin/profile.html", {
            "first_name": request.user.first_name,
            "last_name": request.user.last_name,
            "email": request.user.email,
            "bio": profile.display_name,
            "previous_login": _previous_login(request),
            # The shop's public phone, Facebook link and address are the OWNER's to change. This is the very check save_profile_view
            # makes before it writes them, so the page can never show a box the server would quietly throw away.
            "can_edit_shop_settings": _is_owner(request),
            # The owner's "valid ID before booking" switch (Edit Profile card): its state, and whether Didit is set up at all.
            "id_rule_on": reservation_identity.switch_on(),
            "id_didit_on": reservation_didit.enabled(),
            "id_didit_test": reservation_didit.is_test(),
            # The staff accounts the owner can pick to hold the manager's GCash phone (only she sees the GCash card, so only she pays for the list).
            "gcash_holders": [_holder_row(user) for user in _gcash_holders()] if _is_owner(request) else [],
            # A staff account sees what the owner allowed it to do besides the daily work ("Your access"); the owner has no such box.
            "your_access": [
                PERMISSIONS[key]["label"] for key in PERMISSION_KEYS if key in granted_permissions(request.user, profile)
            ],
        })
    raise Http404("Page not found")


_FACEBOOK_URL_MAX = 200   # SiteSettings.facebook_url is a URLField (200 characters)


def _facebook_url_error(value):
    """None when `value` may be saved as the shop's Facebook address (blank, or a normal http/https web address), else the
    sentence to show the owner. Anything else -- javascript:, data:, a bare word -- would be printed as a link on every page."""
    if not value:
        return None
    if len(value) > _FACEBOOK_URL_MAX:
        return f"The Facebook address is too long (the limit is {_FACEBOOK_URL_MAX} characters)."
    try:
        URLValidator(schemes=["http", "https"])(value)
    except ValidationError:
        return "Enter the Facebook address as a full web link that starts with https:// (for example https://www.facebook.com/yourpage)."
    return None


@require_http_methods(["POST"])
@audited('profile.save', 'Staff', audit_describe.save_profile)
def save_profile_view(request):
    """Save admin staff profile information (name/email/bio, personal to the
    logged-in user) plus the site-wide contact info (Facebook/phone/shop
    address, shared with the public site via SiteSettings)."""
    if not request.user.is_authenticated or not (request.user.is_staff or request.user.is_superuser):
        return JsonResponse({"error": "Unauthorized"}, status=401)

    try:
        data = json.loads(request.body)

        # The shop's Facebook address is printed as a link on every page, so it must be a real web address -- checked
        # BEFORE anything is saved, so a refused value leaves the whole profile untouched. Owner only, like the save below.
        if 'facebook' in data and _is_owner(request):
            data['facebook'] = str(data['facebook'] or '').strip()
            facebook_error = _facebook_url_error(data['facebook'])
            if facebook_error:
                return JsonResponse({"error": facebook_error}, status=400)

        # Update User fields
        if 'firstName' in data:
            request.user.first_name = data['firstName']
        if 'lastName' in data:
            request.user.last_name = data['lastName']
        # The email is NOT saved here: it is the Gmail this account signs in with (Google). The owner changes a staff Gmail in Staff
        # Management, and her own through Edit Profile > Change sign-in Gmail (confirmed with Google), so a profile save can never hand
        # the admin panel to somebody else's Gmail.
        request.user.save()

        # Update UserProfile fields
        profile, _ = UserProfile.objects.get_or_create(user=request.user)
        if 'bio' in data:
            profile.display_name = data['bio']
        profile.save()

        # Update site-wide contact info (public Facebook/phone/shop address). These are
        # core business settings -- OWNER ONLY. A non-owner staffer editing their profile
        # simply has these keys ignored (their personal name/email/bio above still saved),
        # and the UI hides these sections from them anyway; this is the server-side guard.
        site_fields = {'facebook', 'phone', 'country', 'cityState', 'postalCode', 'street'}
        if (site_fields & data.keys()) and _is_owner(request):
            settings_obj = SiteSettings.load()
            if 'facebook' in data:
                settings_obj.facebook_url = data['facebook']
            if 'phone' in data:
                settings_obj.phone = data['phone']
            if 'street' in data:
                settings_obj.shop_street = data['street']
            if 'country' in data:
                settings_obj.shop_country = data['country']
            if 'cityState' in data:
                settings_obj.shop_city = data['cityState']
            if 'postalCode' in data:
                settings_obj.shop_postal_code = data['postalCode']
            settings_obj.save()

        return JsonResponse({"success": True, "message": "Profile updated successfully"})
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)


_AVATAR_MAX_BYTES = 5 * 1024 * 1024
_AVATAR_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}


def _clamp_position(value, default=50):
    try:
        return max(0, min(100, round(float(value))))
    except (TypeError, ValueError):
        return default


def _delete_old_avatar(profile):
    """Remove the previously uploaded file so replacing a photo doesn't orphan it.
    Only touches files we saved ourselves under profile_pictures/ -- an externally
    hosted picture (e.g. the Google avatar set by accounts/adapters.py on social
    login) is left alone. Matches on the folder name appearing anywhere in the
    URL (rather than requiring it to start with MEDIA_URL) so this still finds
    the right file whether it's on local disk (/media/profile_pictures/x.jpg) or
    on Cloudinary (https://res.cloudinary.com/.../profile_pictures/x.jpg)."""
    old = profile.profile_picture_url or ""
    marker = "profile_pictures/"
    idx = old.find(marker)
    if idx == -1:
        return
    rel = old[idx:]
    try:
        if default_storage.exists(rel):
            default_storage.delete(rel)
    except Exception:
        # A missing/locked old file must never block setting the new one.
        pass


@require_http_methods(["POST"])
@audited('profile.picture', 'Staff', audit_describe.profile_picture)
def upload_profile_picture_view(request):
    """Store a new avatar for the signed-in staff member and return its URL so the
    page can swap the image in without a reload."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)

    upload = request.FILES.get("profile_picture")
    if not upload:
        return JsonResponse({"error": "No image was selected."}, status=400)

    if upload.size > _AVATAR_MAX_BYTES:
        return JsonResponse({"error": "Image must be 5MB or smaller."}, status=400)

    ext = os.path.splitext(upload.name)[1].lower()
    if ext not in _AVATAR_EXTENSIONS:
        return JsonResponse(
            {"error": "Use a JPG, PNG, WEBP or GIF image."}, status=400
        )

    # Confirm the bytes really are an image, not just a renamed file.
    try:
        from PIL import Image

        Image.open(upload).verify()
    except Exception:
        return JsonResponse({"error": "That file isn't a valid image."}, status=400)
    upload.seek(0)

    try:
        profile, _ = UserProfile.objects.get_or_create(user=request.user)
        _delete_old_avatar(profile)
        saved_path = default_storage.save(
            f"profile_pictures/{uuid.uuid4().hex}{ext}", upload
        )
        profile.profile_picture_url = default_storage.url(saved_path)
        # A freshly chosen photo is positioned via the same drag-to-place step the
        # upload form always runs first, so trust whatever it sent (default center
        # if it's missing for any reason) rather than keeping the old photo's crop.
        profile.avatar_position_x = _clamp_position(request.POST.get("position_x"))
        profile.avatar_position_y = _clamp_position(request.POST.get("position_y"))
        profile.save(update_fields=["profile_picture_url", "avatar_position_x", "avatar_position_y"])
        return JsonResponse({
            "success": True,
            "url": profile.profile_picture_url,
            "position_x": profile.avatar_position_x,
            "position_y": profile.avatar_position_y,
        })
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)


@require_http_methods(["POST"])
@audited('profile.picture_remove', 'Staff', audit_describe.profile_picture_remove)
def remove_profile_picture_view(request):
    """Clear the avatar, falling back to the default person icon."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)

    try:
        profile, _ = UserProfile.objects.get_or_create(user=request.user)
        _delete_old_avatar(profile)
        profile.profile_picture_url = ""
        profile.avatar_position_x = 50
        profile.avatar_position_y = 50
        profile.save(update_fields=["profile_picture_url", "avatar_position_x", "avatar_position_y"])
        return JsonResponse({"success": True, "url": ""})
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)


# ---- Add Category / Remove Category (owner only) ------------------------------------------------
# The 13 original categories live in code; the owner can add more here without a developer. They
# are stored as gowns.models.CustomCategory and treated like the built-in ones everywhere.
_CATEGORY_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 \-]*")
_MAX_CUSTOM_CATEGORIES = 40


def _category_owner_error(request):
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    if not _is_owner(request):
        return JsonResponse({"error": "Only the owner can add or remove categories."}, status=403)
    return None


@require_http_methods(["POST"])
@audited('category.create', 'Gowns', audit_describe.category_create)
def gown_category_create_view(request):
    """Add a category. Name: 2-20 letters, numbers, spaces or hyphens (20 = the size of
    Gown.category), different from every existing category -- compared ignoring capitals -- and
    its page address must not collide with a built-in one."""
    refused = _category_owner_error(request)
    if refused:
        return refused
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    if not isinstance(data, dict):
        return JsonResponse({"error": "Invalid request."}, status=400)

    from django.utils.text import slugify
    from gowns.context_processors import _CATEGORIES, _RENAMED_COLLECTION_KEYS

    audience = str(data.get("audience") or CustomCategory.Audience.WOMEN)
    if audience not in CustomCategory.Audience.values:
        return JsonResponse({"error": "Choose Women's collection or Men's collection."}, status=400)

    name = re.sub(r"\s+", " ", str(data.get("name") or "")).strip()
    if len(name) < 2:
        return JsonResponse({"error": "Please type a category name (at least 2 letters)."}, status=400)
    if len(name) > 20:
        return JsonResponse({"error": "The category name must be 20 characters or fewer."}, status=400)
    if not _CATEGORY_NAME_RE.fullmatch(name):
        return JsonResponse({"error": "Use only letters, numbers, spaces and hyphens in the name."}, status=400)

    # Typing the name of a built-in category the owner removed brings it back, as it was.
    for hidden_name in hidden_category_names():
        if hidden_name.casefold() == name.casefold():
            HiddenCategory.objects.filter(name=hidden_name).delete()
            return JsonResponse({
                "success": True, "restored": True, "name": hidden_name,
                "message": f'"{hidden_name}" is back. You can use it again when you add a gown.',
            })

    existing = {n.casefold() for n in all_category_names()}
    if name.casefold() in existing:
        return JsonResponse({"error": f'There is already a category called "{name}".'}, status=400)
    slug = slugify(name)
    reserved = {c["key"] for c in _CATEGORIES} | {"all"} | set(_RENAMED_COLLECTION_KEYS)
    if not slug or slug in reserved or CustomCategory.objects.filter(slug=slug).exists():
        return JsonResponse({"error": "That name is too close to an existing category. Try a different name."}, status=400)
    if CustomCategory.objects.count() >= _MAX_CUSTOM_CATEGORIES:
        return JsonResponse({"error": "That is the most categories you can add."}, status=400)

    try:
        with transaction.atomic():
            category = CustomCategory.objects.create(name=name, slug=slug, audience=audience)
    except IntegrityError:
        return JsonResponse({"error": "That category was just added. Please refresh the page."}, status=409)
    return JsonResponse({
        "success": True, "id": category.id, "name": category.name,
        "message": f'"{category.name}" added. You can now choose it when you add a gown.',
    })


@require_http_methods(["POST"])
@audited('category.audience', 'Gowns', audit_describe.category_audience)
def gown_category_audience_view(request, category_id):
    """Move a category the owner added to the Women's or Men's collection page."""
    refused = _category_owner_error(request)
    if refused:
        return refused
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    audience = str(data.get("audience") or "") if isinstance(data, dict) else ""
    if audience not in CustomCategory.Audience.values:
        return JsonResponse({"error": "Choose Women's collection or Men's collection."}, status=400)
    updated = CustomCategory.objects.filter(id=category_id).update(audience=audience)
    if not updated:
        return JsonResponse({"error": "That category no longer exists. Please refresh the page."}, status=404)
    return JsonResponse({"success": True, "message": f"Moved to the {CustomCategory.Audience(audience).label}."})


@require_http_methods(["POST"])
@audited('category.hide', 'Gowns', audit_describe.category_remove_builtin, sensitive=True)
def gown_builtin_category_remove_view(request):
    """Remove (hide) one of the 13 original categories -- only while no gown is filed under it,
    and only the owner. It leaves Add Gown, the catalog, Tag Colors, the customer menu, search, the
    Women's/Men's page and the All page, and its own page becomes a 404. Adding a category with the
    same name later brings it back."""
    refused = _category_owner_error(request)
    if refused:
        return refused
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    name = str(data.get("name") or "").strip() if isinstance(data, dict) else ""
    if name not in Gown.Category.values:
        return JsonResponse({"error": "That isn't one of the original categories."}, status=404)
    if name in hidden_category_names():
        return JsonResponse({"error": f'"{name}" is already removed. Please refresh the page.'}, status=400)
    in_use = Gown.objects.filter(category=name).count()
    if in_use:
        return JsonResponse({
            "error": (
                f'"{name}" still has {in_use} gown{"s" if in_use != 1 else ""} in it. '
                f"Move or remove them first, then you can remove the category."
            ),
        }, status=400)
    HiddenCategory.objects.get_or_create(name=name)
    return JsonResponse({
        "success": True,
        "message": f'"{name}" removed. To bring it back, add a category with the same name.',
    })


@require_http_methods(["POST"])
@audited('category.delete', 'Gowns', audit_describe.category_delete, sensitive=True)
def gown_category_delete_view(request, category_id):
    """Remove a category the owner added -- only while no gown is filed under it, so nothing is
    ever left pointing at a category that no longer exists. Built-in categories can't be removed."""
    refused = _category_owner_error(request)
    if refused:
        return refused
    try:
        category = CustomCategory.objects.get(id=category_id)
    except CustomCategory.DoesNotExist:
        return JsonResponse({"error": "That category no longer exists. Please refresh the page."}, status=404)
    in_use = Gown.objects.filter(category=category.name).count()
    if in_use:
        return JsonResponse({
            "error": (
                f'"{category.name}" still has {in_use} gown{"s" if in_use != 1 else ""} in it. '
                f"Move or remove them first, then you can remove the category."
            ),
        }, status=400)
    name = category.name
    slug = category.slug
    category.delete()
    _forget_category_cover(slug)
    return JsonResponse({"success": True, "message": f'"{name}" removed.'})


# ---- Category pictures (Admin -> Categories) ----------------------------------------------------------------
# The picture on each category's tile on the customer site. Owner-only, like adding and removing categories.
# gowns.covers decides which picture a tile shows and gowns.cover_images turns an upload into the exact tile
# picture, so what the owner sees on this page is what customers see.
_COVER_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
_COVER_STORAGE_FOLDER = "category_covers/"
_COVER_PAGE_NAMES = {"women": "Women's collection page", "men": "Men's collection page"}
_COVER_UNAVAILABLE = "Uploads aren't ready yet. The database update is still waiting."


def _cover_owner_error(request):
    """A JsonResponse when this request may not change category pictures, else None."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    if not _is_owner(request):
        return JsonResponse({"error": "Only the owner can change the category pictures."}, status=403)
    return None


def _delete_cover_file(storage_name):
    """Remove a picture file this feature saved earlier, by the name the storage gave it when it saved it,
    so replacing or resetting a picture leaves no orphan. Only files in this feature's own folder are ever
    touched, and a missing file must never block the change."""
    name = (storage_name or "").replace("\\", "/")
    if _COVER_STORAGE_FOLDER not in name or ".." in name.split("/"):
        return
    try:
        default_storage.delete(name)
    except Exception:
        pass


def _forget_category_cover(key):
    """When a category the owner added is removed, its picture goes with it -- otherwise adding a category
    with the same name later would quietly bring the old picture back. Best effort: it must never be able
    to stop the removal itself."""
    try:
        with transaction.atomic():
            row = CategoryCover.objects.filter(key=key).first()
            if row:
                name = row.storage_name
                row.delete()
                _delete_cover_file(name)
    except Exception:
        pass


def _category_cover_rows():
    """One row per category the owner can see (the same list the customer site shows), with the picture it
    has now, the one it would go back to on Reset, and where on the customer site the picture appears."""
    from gowns.context_processors import HOME_TILE_KEYS, all_categories
    from gowns.covers import cover_for, owner_cover_urls

    owner_urls = owner_cover_urls()
    rows = []
    for category in all_categories():
        key = category["key"]
        current = cover_for(key, owner_urls)
        default = cover_for(key, {})
        shown_on = ["Rentals page", _COVER_PAGE_NAMES.get(category.get("audience"), "")]
        if key in HOME_TILE_KEYS:
            shown_on.append("Home page")
        rows.append({
            "key": key,
            "label": category["label"],
            "custom": bool(category.get("custom")),
            "cover_url": current["url"],
            "is_photo": current["is_photo"],
            "has_upload": current["owner"],
            "default_url": default["url"],
            "default_is_photo": default["is_photo"],
            "shown_on": " \u00b7 ".join(part for part in shown_on if part),
        })
    return rows


def _known_category_key(key):
    from gowns.context_processors import all_categories
    return any(category["key"] == key for category in all_categories())


@ensure_csrf_cookie
@_require_owner
def categories_view(request):
    """The owner's "Categories" page: the picture each category shows on the customer site, with upload / replace / reset."""
    from gowns.covers import covers_ready

    return render(request, "arabela_admin/categories.html", {
        "category_rows": _category_cover_rows(),
        # False until the database update that adds the pictures table has been run: the page then says so and
        # switches Upload off, rather than letting the owner press it and fail.
        "covers_ready": covers_ready(),
    })


def _checked_cover_upload(request):
    """What the Categories upload and preview have in common: the right owner, a known category, a photo of the right
    kind and size that follows the picture rules (gowns.cover_images.prepare_cover). Returns (key, PreparedCover),
    or the JsonResponse that says what is wrong. Stores nothing."""
    refused = _cover_owner_error(request)
    if refused:
        return refused
    key = str(request.POST.get("key") or "").strip()
    if not _known_category_key(key):
        return JsonResponse({"error": "That category no longer exists. Please refresh the page."}, status=404)
    upload = request.FILES.get("image")
    if not upload:
        return JsonResponse({"error": "No image was selected."}, status=400)
    if upload.size > _AVATAR_MAX_BYTES:
        return JsonResponse({"error": "Image must be 5MB or smaller."}, status=400)
    if os.path.splitext(upload.name)[1].lower() not in _COVER_EXTENSIONS:
        return JsonResponse({"error": "Use a JPG, PNG or WEBP image."}, status=400)

    from gowns.cover_images import CoverImageError, prepare_cover

    try:
        return key, prepare_cover(upload)
    except CoverImageError as exc:
        return JsonResponse({"error": str(exc)}, status=400)


@require_http_methods(["POST"])
def category_cover_preview_view(request):
    """Shows exactly how an upload would look on its tile, or which picture rule the photo breaks -- without saving
    anything (no file stored, no database row). The Categories page calls this when a photo is chosen, so the owner
    sees the result and decides with Save / Cancel."""
    checked = _checked_cover_upload(request)
    if isinstance(checked, JsonResponse):
        return checked
    _key, prepared = checked
    return JsonResponse({
        "success": True,
        "preview": "data:image/jpeg;base64," + base64.b64encode(prepared.data).decode("ascii"),
        "warnings": list(prepared.warnings),
    })


@require_http_methods(["POST"])
@audited('category.cover', 'Gowns', audit_describe.category_cover_upload)
def category_cover_upload_view(request):
    """Set (or replace) one category's picture. The photo must follow the picture rules and is turned into the exact
    tile picture (see gowns.cover_images), then stored like every other admin upload."""
    checked = _checked_cover_upload(request)
    if isinstance(checked, JsonResponse):
        return checked
    key, prepared = checked
    picture = prepared.data

    try:
        saved_path = default_storage.save(f"{_COVER_STORAGE_FOLDER}{uuid.uuid4().hex}.jpg", ContentFile(picture))
        new_url = default_storage.url(saved_path)
    except Exception:
        return JsonResponse({"error": "The picture couldn't be uploaded just now. Please try again."}, status=502)

    try:
        previous = CategoryCover.objects.filter(key=key).first()
        old_name = previous.storage_name if previous else ""
        CategoryCover.objects.update_or_create(key=key, defaults={"image_url": new_url, "storage_name": saved_path})
    except DatabaseError:
        _delete_cover_file(saved_path)
        return JsonResponse({"error": _COVER_UNAVAILABLE}, status=503)
    _delete_cover_file(old_name)
    return JsonResponse({"success": True, "url": new_url, "is_photo": True, "has_upload": True})


@require_http_methods(["POST"])
@audited('category.cover_reset', 'Gowns', audit_describe.category_cover_reset)
def category_cover_reset_view(request):
    """Take the owner's picture away from one category; it goes back to the picture the site came with (or the
    plain placeholder when it never had one)."""
    refused = _cover_owner_error(request)
    if refused:
        return refused
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    key = str(data.get("key") or "").strip() if isinstance(data, dict) else ""
    if not _known_category_key(key):
        return JsonResponse({"error": "That category no longer exists. Please refresh the page."}, status=404)

    from gowns.covers import cover_for

    try:
        previous = CategoryCover.objects.filter(key=key).first()
        old_name = previous.storage_name if previous else ""
        if previous:
            previous.delete()
    except DatabaseError:
        return JsonResponse({"error": _COVER_UNAVAILABLE}, status=503)
    _delete_cover_file(old_name)
    default = cover_for(key, {})
    return JsonResponse({"success": True, "url": default["url"], "is_photo": default["is_photo"], "has_upload": False})


# ---- GCash payment details (shown to customers when they pay the security deposit) -----------
# Owner-only business settings, like the shop address. Answers are always JSON (401 signed out,
# 403 for staff who aren't the owner) so the Edit Profile card can show a plain message.
_GCASH_QR_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}


def _gcash_owner_error(request):
    """A JsonResponse when this request may not change the GCash settings, else None."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    if not _is_owner(request):
        return JsonResponse({"error": "Only the owner can change the GCash details."}, status=403)
    return None


def _normalize_gcash_number(raw):
    """'09171234567' for any common way of writing a Philippine mobile number ('0917 123 4567',
    '+63 917 123 4567', '639171234567'), '' for blank, None when it isn't one."""
    cleaned = re.sub(r"[\s\-().]", "", raw or "")
    if not cleaned:
        return ""
    if cleaned.startswith("+63"):
        cleaned = "0" + cleaned[3:]
    elif cleaned.startswith("63") and len(cleaned) == 12:
        cleaned = "0" + cleaned[2:]
    return cleaned if re.fullmatch(r"09\d{9}", cleaned) else None


def _delete_old_gcash_qr(url):
    """Remove a QR file this feature saved earlier (and only those -- never an outside URL), so
    replacing or removing it doesn't leave an orphan. A missing file must never block the change."""
    marker = "gcash_qr/"
    idx = (url or "").find(marker)
    if idx == -1:
        return
    try:
        rel = url[idx:]
        if default_storage.exists(rel):
            default_storage.delete(rel)
    except Exception:
        pass


def _gcash_account_from(data, key="account", default=gcash_numbers.OWNER):
    """"owner" / "manager" from a request (JSON dict or form), `default` when it says nothing, None when it says something else."""
    value = (data.get(key) if hasattr(data, "get") else None) or default
    value = str(value) if value is not None else None
    return value if value in gcash_numbers.ACCOUNTS else None


def _gcash_holders():
    """The staff accounts that may hold the manager's GCash: the active staff accounts (never the owner)."""
    return list(_staff_queryset().filter(is_active=True))


def _holder_row(user):
    return {"id": user.pk, "name": _staff_display_name(user)} if user is not None else {"id": "", "name": ""}


def _gcash_state(settings_obj):
    """Both accounts and which one is active, as the Edit Profile card shows them after a change."""
    holder = settings_obj.manager_gcash_holder
    return {
        "active": gcash_numbers.active_account(settings_obj),
        "owner": gcash_numbers.account_details(gcash_numbers.OWNER, settings_obj),
        "manager": {**gcash_numbers.account_details(gcash_numbers.MANAGER, settings_obj), "holder_id": holder.pk if holder else "",
                    "holder_name": _staff_display_name(holder) if holder else ""},
    }


@require_http_methods(["POST"])
@audited('settings.gcash', 'Settings', audit_describe.gcash_details, sensitive=True, before=audit_describe.before_settings)
def gcash_details_update_view(request):
    """Save the name and number of ONE of the shop's two GCash accounts (the owner's by default, or the manager's with its "Held by" staff
    account). Blank clears the name or number, except for the account customers are paying right now."""
    refused = _gcash_owner_error(request)
    if refused:
        return refused
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    if not isinstance(data, dict):
        return JsonResponse({"error": "Invalid request."}, status=400)
    account = _gcash_account_from(data)
    if account is None:
        return JsonResponse({"error": "Choose the owner's or the manager's GCash."}, status=400)
    manager = account == gcash_numbers.MANAGER

    name = str(data.get("name") or "").strip()
    if len(name) > 100:
        return JsonResponse({"error": "The account name must be 100 characters or fewer."}, status=400)
    number = _normalize_gcash_number(str(data.get("number") or ""))
    if number is None:
        return JsonResponse(
            {"error": "Enter the GCash number as 11 digits starting with 09, like 0917 123 4567."}, status=400,
        )

    settings_obj = SiteSettings.load()
    other = gcash_numbers.MANAGER if not manager else gcash_numbers.OWNER
    if number and number == gcash_numbers.normalize(gcash_numbers.account_details(other, settings_obj)["number"]):
        return JsonResponse({"error": "The owner's and the manager's GCash must use different numbers."}, status=400)
    active = gcash_numbers.active_account(settings_obj)
    holder = settings_obj.manager_gcash_holder
    if manager and "holder_id" in data:
        raw = data.get("holder_id")
        if raw in (None, "", 0, "0"):
            holder = None
        else:
            holder = next((user for user in _gcash_holders() if str(user.pk) == str(raw)), None)
            if holder is None:
                return JsonResponse({"error": "Choose one of the active staff accounts to hold the manager's GCash."}, status=400)
    if manager and active == gcash_numbers.MANAGER and (not name or not number or holder is None):
        return JsonResponse({"error": "Customers are paying the manager's GCash right now, so its name, number and holder cannot be left empty. "
                                      "Switch to the owner's GCash first."}, status=400)

    old_number = gcash_numbers.account_details(account, settings_obj)["number"]
    if manager:
        settings_obj.manager_gcash_name, settings_obj.manager_gcash_number, settings_obj.manager_gcash_holder = name, number, holder
        fields = ["manager_gcash_name", "manager_gcash_number", "manager_gcash_holder", "updated_at"]
    else:
        settings_obj.gcash_account_name, settings_obj.gcash_number = name, number
        fields = ["gcash_account_name", "gcash_number", "updated_at"]
    with transaction.atomic():
        settings_obj.save(update_fields=fields)
        # When the account customers pay changed its number, the old number is remembered, with how long receipts to it are still accepted, so a
        # customer who paid it just before the change is not turned away (gowns/gcash_numbers.py). An account nobody is paying has no history.
        if account == active:
            gcash_numbers.record_change(old_number, number, data.get("old_number_grace_hours"), account=account)
    return JsonResponse({"success": True, "account": account, "name": name, "number": number, **_gcash_state(settings_obj)})


@require_http_methods(["POST"])
@audited('settings.gcash_active', 'Settings', audit_describe.gcash_active, sensitive=True, before=audit_describe.before_settings)
def gcash_active_update_view(request):
    """Switch which GCash account customers are shown and pay to: the owner's or the manager's. Owner only.

    The account being switched ON must be ready (a number; the manager's also a name, a QR picture and a staff account that holds it). The number
    being switched OFF keeps counting for receipts for 0, 24 or 48 hours (`old_number_grace_hours`), exactly like a changed number. Payments
    already made keep following the account they were paid to, so switching never weakens an older booking."""
    refused = _gcash_owner_error(request)
    if refused:
        return refused
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    if not isinstance(data, dict):
        return JsonResponse({"error": "Invalid request."}, status=400)
    target = _gcash_account_from(data, key="active", default=None)
    if target is None:
        return JsonResponse({"error": "Choose the owner's or the manager's GCash."}, status=400)

    settings_obj = SiteSettings.load()
    current = gcash_numbers.active_account(settings_obj)
    if target == current:
        return JsonResponse({"success": True, "changed": False, **_gcash_state(settings_obj)})
    details = gcash_numbers.account_details(target, settings_obj)
    number = gcash_numbers.normalize(details["number"])
    label = "manager's" if target == gcash_numbers.MANAGER else "owner's"
    missing = []
    if not number:
        missing.append("a GCash number")
    if target == gcash_numbers.MANAGER:
        holder = settings_obj.manager_gcash_holder
        if not (details["name"] or "").strip():
            missing.append("an account name")
        if not details["qr_url"]:
            missing.append("a QR picture")
        if holder is None or not holder.is_active:
            missing.append("an active staff account that holds it")
    if missing:
        return JsonResponse({"error": f"The {label} GCash cannot be switched on yet. It still needs " + ", ".join(missing[:-1]) +
                                      (" and " if len(missing) > 1 else "") + missing[-1] + "."}, status=400)

    old_number = gcash_numbers.account_details(current, settings_obj)["number"]
    with transaction.atomic():
        settings_obj.gcash_active = target
        settings_obj.save(update_fields=["gcash_active", "updated_at"])
        gcash_numbers.record_change(old_number, number, data.get("old_number_grace_hours"), account=target, old_account=current)
    return JsonResponse({"success": True, "changed": True, **_gcash_state(settings_obj)})


@require_http_methods(["POST"])
@audited('settings.deposit', 'Settings', audit_describe.deposit_setting, sensitive=True, before=audit_describe.before_settings)
def deposit_setting_update_view(request):
    """Save the security deposit asked for each gown (whole pesos, 2,000 to 10,000: the owner may raise it, never lower it below 2,000). Owner only.
    It applies to NEW bookings: every booking keeps the deposit it was made with."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    if not _is_owner(request):
        return JsonResponse({"error": "Only the owner can change the security deposit."}, status=403)
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    if not isinstance(data, dict):
        return JsonResponse({"error": "Invalid request."}, status=400)
    amount = deposit.clean(data.get("amount"))
    if amount is None:
        return JsonResponse(
            {"error": f"Enter a whole number of pesos from {deposit.MIN_PER_GOWN:,} to {deposit.MAX_PER_GOWN:,}, like 2000. "
                      f"The deposit can be raised, but never set below ₱{deposit.MIN_PER_GOWN:,}."}, status=400,
        )
    settings_obj = SiteSettings.load()
    settings_obj.security_deposit_per_gown = amount
    settings_obj.save(update_fields=["security_deposit_per_gown", "updated_at"])
    return JsonResponse({"success": True, "amount": amount, "is_default": amount == deposit.DEFAULT_PER_GOWN})


@require_http_methods(["POST"])
@audited('settings.gcash_qr', 'Settings', audit_describe.gcash_qr_upload, sensitive=True)
def gcash_qr_upload_view(request):
    """Store the shop's GCash QR picture (kept whole -- never cropped, a QR has to scan)."""
    refused = _gcash_owner_error(request)
    if refused:
        return refused
    account = _gcash_account_from(request.POST)
    if account is None:
        return JsonResponse({"error": "Choose the owner's or the manager's GCash."}, status=400)
    field = "manager_gcash_qr_url" if account == gcash_numbers.MANAGER else "gcash_qr_url"
    upload = request.FILES.get("qr")
    if not upload:
        return JsonResponse({"error": "No image was selected."}, status=400)
    if upload.size > _AVATAR_MAX_BYTES:
        return JsonResponse({"error": "Image must be 5MB or smaller."}, status=400)
    ext = os.path.splitext(upload.name)[1].lower()
    if ext not in _GCASH_QR_EXTENSIONS:
        return JsonResponse({"error": "Use a JPG, PNG or WEBP image."}, status=400)
    try:
        from PIL import Image

        Image.open(upload).verify()  # really an image, not just a renamed file
    except Exception:
        return JsonResponse({"error": "That file isn't a valid image."}, status=400)
    upload.seek(0)

    settings_obj = SiteSettings.load()
    old_url = getattr(settings_obj, field)
    try:
        saved_path = default_storage.save(f"gcash_qr/{uuid.uuid4().hex}{ext}", upload)
        new_url = default_storage.url(saved_path)
    except Exception:
        return JsonResponse({"error": "The image couldn't be uploaded just now. Please try again."}, status=502)
    setattr(settings_obj, field, new_url)
    settings_obj.save(update_fields=[field, "updated_at"])
    _delete_old_gcash_qr(old_url)
    return JsonResponse({"success": True, "url": new_url})


@require_http_methods(["POST"])
@audited('settings.gcash_qr_remove', 'Settings', audit_describe.gcash_qr_remove, sensitive=True)
def gcash_qr_remove_view(request):
    """Remove the QR picture of one account (the owner's unless the request says the manager's); checkout goes back to its 'QR coming soon'
    message. The manager's QR cannot be removed while customers are paying that account."""
    refused = _gcash_owner_error(request)
    if refused:
        return refused
    try:
        data = json.loads(request.body or "{}")
    except json.JSONDecodeError:
        data = {}
    account = _gcash_account_from(data if isinstance(data, dict) else {})
    if account is None:
        return JsonResponse({"error": "Choose the owner's or the manager's GCash."}, status=400)
    settings_obj = SiteSettings.load()
    if account == gcash_numbers.MANAGER and gcash_numbers.active_account(settings_obj) == gcash_numbers.MANAGER:
        return JsonResponse({"error": "Customers are paying the manager's GCash right now, so its QR cannot be removed. Switch to the owner's GCash first."},
                            status=400)
    field = "manager_gcash_qr_url" if account == gcash_numbers.MANAGER else "gcash_qr_url"
    old_url = getattr(settings_obj, field)
    setattr(settings_obj, field, "")
    settings_obj.save(update_fields=[field, "updated_at"])
    _delete_old_gcash_qr(old_url)
    return JsonResponse({"success": True, "url": ""})


@require_http_methods(["POST"])
@audited('profile.avatar_position', 'Staff', audit_describe.avatar_position)
def update_avatar_position_view(request):
    """Reposition the currently saved photo (no new file) -- used by 'Adjust position'
    on an avatar that's already uploaded."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    try:
        profile, _ = UserProfile.objects.get_or_create(user=request.user)
        if not profile.profile_picture_url:
            return JsonResponse({"error": "No photo to reposition."}, status=400)
        profile.avatar_position_x = _clamp_position(data.get("position_x"), profile.avatar_position_x)
        profile.avatar_position_y = _clamp_position(data.get("position_y"), profile.avatar_position_y)
        profile.save(update_fields=["avatar_position_x", "avatar_position_y"])
        return JsonResponse({
            "success": True,
            "position_x": profile.avatar_position_x,
            "position_y": profile.avatar_position_y,
        })
    except Exception as e:
        return JsonResponse({"error": str(e)}, status=500)


def admin_search_view(request):
    """Global header search (all admin pages): matches reservations by customer name
    or reference code, and matches gowns by gown ID, name, or category. Each result
    points at the list page an admin would actually act on it from -- for reservations
    that's Pending Approval while awaiting review, Active Reservations once approved,
    Payment Verification as the catch-all for everything else (it lists every
    reservation regardless of status); for gowns it's always Gown Catalog. Those target
    pages read the ?search= query string back into their own row filter, so the click
    actually lands pre-filtered (and, on Gown Catalog, highlighted)."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)

    query = (request.GET.get("q") or "").strip()
    if len(query) < 2:
        return JsonResponse({"results": []})
    reference_digits = _gcash_reference_query(query)

    matches = (
        Reservation.objects.filter(
            Q(customer_name__icontains=query)
            | Q(reference_code__icontains=query)
            | Q(customer__profile__display_name__icontains=query)
            | (_gcash_reference_filter(reference_digits) if reference_digits else Q(pk__in=[]))
        )
        .select_related("customer__profile")
        .order_by("-created_at")[:5]
    )

    results = []
    for r in matches:
        if r.status == Reservation.Status.PENDING:
            target_name = "arabela_admin:pending_approval"
        elif r.status in _SCHEDULED_STATUSES:
            target_name = "arabela_admin:active_reservations"
        else:
            target_name = "arabela_admin:payment_verification"
        name = r.display_customer_name
        # A search for a GCash reference number lands on the page filtered by that number (every list matches it), not by the name.
        target_url = reverse(target_name) + "?" + urlencode({"search": reference_digits or name})
        results.append({
            "type": "reservation",
            "customer_name": name,
            "reference_code": r.reference_code,
            "status": r.status,
            "target_url": target_url,
        })

    # Gowns are matched the same way the catalog's own local search already matches them
    # (gown_id/name/category, case-insensitive) -- landing there with ?search=<gown_id>
    # reuses that existing filter + row highlight, no new page logic needed.
    gown_matches = (
        Gown.objects.filter(
            Q(gown_id__icontains=query)
            | Q(name__icontains=query)
            | Q(category__icontains=query)
        )
        .order_by("gown_id")[:5]
    )
    for g in gown_matches:
        target_url = reverse("arabela_admin:gown_catalog") + "?" + urlencode({"search": g.gown_id})
        results.append({
            "type": "gown",
            "gown_id": g.gown_id,
            "gown_name": g.name,
            "category": g.category,
            "status": g.status,
            "target_url": target_url,
        })

    return JsonResponse({"results": results})
