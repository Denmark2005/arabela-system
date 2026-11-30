"""The admin panel's "Needs Attention" feed -- the bell, its dropdown and its "View all" window.

One builder (`build_context`) serves BOTH ways the bell is filled in:

  * every admin page load, through the `admin_notifications` context processor, and
  * the live feed (`feed_payload`, served at api/notifications/), which the bell's script asks
    every few seconds so a customer's reservation shows up without anyone refreshing.

Because both come from the same function -- and the live feed's HTML is rendered from the very
same small templates the page itself includes -- a live bell can never disagree with a refreshed
page.

Deliberately DERIVED from current data rather than stored as rows: every entry is something that
still needs doing, so the count falls on its own as staff work through it (approve a reservation
and it disappears) and can never drift out of sync with reality. There is no per-user read state
for the same reason -- 'unread' here means 'unhandled', which is the more useful signal for a
shop floor. (Which entries are NEW to a given person is tracked in their own browser, see
static/arabela_admin/notifications-live.js; nothing about it is stored on the server.)
"""
import hashlib
from datetime import datetime, time, timedelta
from urllib.parse import urlencode

from django.db.models import Q
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from accounts.models import AuditLog, UserProfile
from arabela_admin.views import _SCHEDULED_STATUSES, _staff_display_name
from gowns.models import Gown
from reservations import cancel_requests as reservation_cancel_requests
from reservations import gateway
from reservations import identity as reservation_identity
from reservations import ledger as reservation_ledger
from reservations import not_returned, pickup_rules
from reservations import owner_check as reservation_owner_check
from reservations.models import (
    CancellationRecord, CancelRequest, DateChangeRequest, GownChange, IdentityCheck, Payment, PaymentAttempt, Reservation, ReservationItem,
)

# What each part of the bell is drawn from. The page includes these templates; the live feed
# renders the same ones and hands the HTML to the script to swap in.
REGION_TEMPLATES = {
    "badge": "arabela_admin/partials/notif_badge.html",
    "chip": "arabela_admin/partials/notif_chip.html",
    "list": "arabela_admin/partials/notif_list.html",
    "footer": "arabela_admin/partials/notif_footer.html",
    "modal": "arabela_admin/partials/notif_modal_body.html",
}

# The filter tabs in the "View all" window. Overdue returns and missed pick-ups share one tab:
# they are both "a gown that should be somewhere else by now".
GROUP_LABELS = {
    "reservation": "Reservations",
    "payment": "Payments",
    "returns": "Returns & pick-ups",
    "inventory": "Inventory",
    "customer": "Customers",
    "staff": "Staff",
}
_KIND_GROUP = {
    "reservation": "reservation",
    "payment": "payment",
    "overdue": "returns",
    "late_pickup": "returns",
    "call": "returns",
    "inventory": "inventory",
    "customer": "customer",
    "staff": "staff",
}

# Things staff themselves cause (marking a gown Out-of-Stock, deactivating an account) still
# appear in the bell, but they never chime, pop a toast or light the "New" pill -- announcing
# someone's own action back to them is just noise.
SILENT_KINDS = frozenset({"inventory", "staff"})


def _ago(when):
    """Compact relative age ('5 min ago', '3 days ago') for a datetime OR a date."""
    if when is None:
        return ""
    now = timezone.now()
    if not hasattr(when, "hour"):  # a plain date -- compare at day granularity
        days = (timezone.localdate() - when).days
        if days <= 0:
            return "today"
        if days == 1:
            return "yesterday"
        return f"{days} days ago"
    seconds = (now - when).total_seconds()
    if seconds < 60:
        return "just now"
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes} min ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours} hr ago"
    days = hours // 24
    if days == 1:
        return "yesterday"
    if days < 30:
        return f"{days} days ago"
    return when.strftime("%b %d, %Y")


def _searchable(url_name, value):
    """A destination URL that lands on the exact row, not just the right page.

    `pending-approval.html`/`payment-verification.html` already read `?search=` on
    load and filter rows against it (proven, pre-existing); this round adds the same
    read to clients.html/security-deposits.html/staff-management.html and extends
    gown-catalog.html's existing `?category=` read. `value` MUST be something unique
    per row on that page (reference_code, gown_id, username, email) -- a display NAME
    is not safe here since more than one real account can share one (confirmed in
    this shop's own data: several customer rows are all named 'Denmark Concepcion').
    Each target template also highlights the row whose own unique field exactly
    matches this value, so there's no ambiguity even if the text search still leaves
    more than one row visible."""
    return f"{reverse(url_name)}?{urlencode({'search': value})}"


def _item(*, key, kind, level, actor, text, subject, module, url, when, sort):
    return {
        # Stable identity of THIS piece of work (the reservation's reference code, the booking
        # line's id...). The bell's script calls an entry "new" when it sees a key it has not
        # announced before -- which keeps working when the count itself doesn't change.
        "key": key,
        "kind": kind,
        "group": _KIND_GROUP[kind],
        "level": level,
        "icon": kind,
        "alert": kind not in SILENT_KINDS,
        "actor": actor,
        "text": text,
        "subject": subject,
        # The same sentence as plain text, for the toast and the desktop pop-up.
        "title": f"{actor} {text} {subject}",
        "module": module,
        "url": url,
        "when": when,
        "ago": _ago(when),
        "sort": sort,
    }


def _user_is_owner(user, profile):
    role = profile.role if profile else UserProfile.Role.OWNER
    return bool(user.is_superuser or role == UserProfile.Role.OWNER)


def build_items(user):
    """Live work-queue notifications for the admin panel header, most urgent first.

    Each notification carries the URL of the module it belongs to, so clicking one lands
    on the page where the work is actually done.

    Role-aware: staff/manager accounts see the operational queues they can act on; the
    owner additionally sees staff-account items, mirroring the existing rule that staff
    get every module except Staff Management (see _is_owner / _require_owner in views).
    """
    profile = UserProfile.objects.filter(user=user).first()
    is_owner = _user_is_owner(user, profile)

    today = timezone.localdate()
    items = []

    # --- Reservations awaiting approval -------------------------------------------
    for r in (
        Reservation.objects.filter(status=Reservation.Status.PENDING)
        .select_related("customer__profile")
        .order_by("-created_at")[:10]
    ):
        items.append(_item(
            key=f"reservation:{r.reference_code}",
            kind="reservation",
            level="info",
            actor=r.display_customer_name,
            # A booking staff recorded at the counter (or from Facebook / a phone call) that is still unpaid: the thing to do
            # is take the payment, not check an online proof.
            text=(
                f"has a {r.get_channel_display().lower()} booking waiting for payment:"
                if r.is_staff_recorded and not r.payment_proof_url else "is waiting for approval on"
            ),
            subject=r.reference_code,
            module="Reservations",
            url=_searchable("arabela_admin:pending_approval", r.reference_code),
            when=r.created_at,
            sort=r.created_at,
        ))

    # --- Payment proofs uploaded but not yet verified ------------------------------
    for r in (
        Reservation.objects.filter(status=Reservation.Status.PENDING)
        .exclude(payment_proof_url="")
        .select_related("customer__profile")
        .order_by("-created_at")[:10]
    ):
        items.append(_item(
            key=f"payment:{r.reference_code}",
            kind="payment",
            level="warning",
            actor=r.display_customer_name,
            text="uploaded payment proof for",
            subject=r.reference_code,
            module="Payments",
            url=_searchable("arabela_admin:payment_verification", r.reference_code),
            when=r.created_at,
            sort=r.created_at,
        ))

    # --- The owner's GCash check: customer payments only she can confirm (the GCash account is hers alone) ---------------------------
    # One entry per booking, oldest first (it stays until she answers Received or Not found, whether or not staff already approved).
    # Clicking it opens the payment window with the receipt picture, so she can look for it in her GCash.
    # Only a real owner, by the SAME test the endpoint enforces (a superuser, or the OWNER role): an admin with no profile row counts as an owner for
    # the other items here, but the server would refuse her answer, so she must not be shown a task she cannot do.
    if user.is_superuser or (profile is not None and profile.role == UserProfile.Role.OWNER):
        for r in reservation_owner_check.awaiting().select_related("customer__profile")[:10]:
            items.append(_item(
                key=f"gcashcheck:{r.reference_code}",
                kind="payment",
                level="warning",
                actor=r.display_customer_name,
                text="has a payment for you to check in your GCash:",
                subject=r.reference_code,
                module="Payments",
                url=f"{reverse('arabela_admin:payment_verification')}?{urlencode({'search': r.reference_code, 'check': 'owner'})}",
                when=r.created_at,
                sort=r.created_at,
            ))

    # --- Cancellation requests: a staff member who may not cancel asks the owner to (reservations/cancel_requests.py) ---------------
    # The owner sees every waiting request (same owner test the approve/decline endpoints make); it turns critical after 48 hours.
    # A staff member sees the answer when the owner DECLINED theirs (with her note), for three days.
    if user.is_superuser or (profile is not None and profile.role == UserProfile.Role.OWNER):
        for w in reservation_cancel_requests.pending()[:10]:
            items.append(_item(
                key=f"cancelreq:{w.id}",
                kind="reservation",
                level="critical" if reservation_cancel_requests.is_overdue(w) else "warning",
                actor=w.requested_by_name,
                text="asked you to cancel",
                subject=f"{w.reservation.reference_code} ({reservation_cancel_requests.what_text(w)})",
                module="Reservations",
                url=_searchable("arabela_admin:active_reservations", w.reservation.reference_code),
                when=w.created_at,
                sort=w.created_at,
            ))
    for w in (
        CancelRequest.objects.filter(
            requested_by=user, status=CancelRequest.Status.DECLINED, decided_at__gte=timezone.now() - timedelta(days=3))
        .select_related("reservation").order_by("-decided_at")[:5]
    ):
        items.append(_item(
            key=f"cancelreq-declined:{w.id}",
            kind="reservation",
            level="info",
            actor=w.decided_by_name or "The owner",
            text=f"declined your request to cancel {w.reservation.reference_code}: \u201c{w.decision_note}\u201d",
            subject="",
            module="Reservations",
            url=_searchable("arabela_admin:active_reservations", w.reservation.reference_code),
            when=w.decided_at,
            sort=w.decided_at,
        ))

    # --- ID checks the verification service could not decide (reservations/identity.py): only the OWNER decides them -------------------
    # One entry per waiting check, oldest first; it stays until she approves or declines it in ID Checks (so the count falls by itself). The same owner test as
    # the ID Checks page and its Approve / Decline endpoints, so nobody is shown a task they cannot do. Clicking it opens that check.
    if user.is_superuser or (profile is not None and profile.role == UserProfile.Role.OWNER):
        for check in IdentityCheck.objects.filter(status=IdentityCheck.Status.REVIEW).select_related("customer__profile").order_by("updated_at", "id")[:10]:
            items.append(_item(
                key=f"idcheck:{check.pk}",
                kind="customer",
                level="warning",
                actor=reservation_identity.who(check),
                text="has an ID waiting for your review",
                subject="",
                module="Customers",
                url=f"{reverse('arabela_admin:id_checks')}?{urlencode({'open': check.pk})}",
                when=check.updated_at,
                sort=check.updated_at,
            ))

    # --- Overdue returns (the most time-critical queue) ----------------------------
    # A gown still at Pick-up never left the shop, so it cannot be overdue for return -- that is a missed pick-up, below.
    overdue_items = (
        ReservationItem.objects.filter(return_date__lt=today)
        .exclude(stage__in=[*ReservationItem.FINISHED_STAGES, ReservationItem.Stage.PICKUP])
        .exclude(reservation__status__in=[
            Reservation.Status.REJECTED,
            Reservation.Status.CANCELLED,
        ])
        .select_related("reservation__customer__profile")
        .order_by("return_date")[:10]
    )
    for it in overdue_items:
        days_late = (today - it.return_date).days
        # From the 7th day overdue the gown can be reported as not returned (reservations/not_returned.py): said as a new entry, on the booking.
        report = not_returned.can_report(it, today)
        items.append(_item(
            key=f"overdue:{it.id}:report" if report else f"overdue:{it.id}",
            kind="overdue",
            level="critical",
            actor=it.gown_name,
            text=(f"is {days_late} days overdue and can be reported as not returned:" if report
                  else f"is {days_late} day{'s' if days_late != 1 else ''} overdue for return from"),
            subject=it.reservation.display_customer_name,
            module="Schedule",
            url=(_searchable("arabela_admin:active_reservations", it.reservation.reference_code) if report
                 else reverse("arabela_admin:rental_schedule")),
            when=it.return_date,
            # A plain date has no time; midnight is close enough for ordering, and the
            # sort only ever calls .timestamp() on each key in isolation.
            sort=datetime.combine(it.return_date, time.min),
        ))

    # --- Missed pick-ups (approved, still sitting in the shop past the pick-up date) --
    # Deliberately just a staff-facing nudge, no customer message -- unlike the overdue-
    # return reminder, nothing automatically contacts the customer for this one. Scoped
    # to _SCHEDULED_STATUSES (the same filter Active Reservations itself queries on) so
    # a click always lands on a row that's actually visible there.
    #
    # ONE entry per booking (a three-gown booking used to make three). Two stages:
    #   * pick-up date passed, event not yet over  -> a warning: call the customer;
    #   * the event date has passed and nothing in the booking was picked up -> critical, "mark as no-show": the gown can no
    #     longer be used, and Active Reservations has the Mark as no-show button for exactly this.
    # A booking that also has a gown already out can't be cancelled whole, so it stays a plain warning.
    # Today's pick-ups count too once their pick-up time has ended (7 PM): the same count of missed days Active Reservations shows.
    late_pickup_items = [
        it for it in ReservationItem.objects.filter(
            stage=ReservationItem.Stage.PICKUP,
            rental_date__lte=today,
            reservation__status__in=_SCHEDULED_STATUSES,
        )
        .select_related("reservation__customer__profile")
        .order_by("rental_date", "id")
        if pickup_rules.missed_days(it)
    ]
    late_by_booking = {}
    for it in late_pickup_items:
        late_by_booking.setdefault(it.reservation_id, []).append(it)
    # "Partly out" = a gown really went out. A gown the shop already cancelled never did, so it doesn't count.
    partly_out = set(
        ReservationItem.objects.filter(reservation_id__in=late_by_booking)
        .exclude(stage__in=[ReservationItem.Stage.PICKUP, ReservationItem.Stage.CANCELLED])
        .values_list("reservation_id", flat=True)
    )
    for reservation_id, group in list(late_by_booking.items())[:10]:
        reservation = group[0].reservation
        count = len(group)
        first_day = group[0].rental_date
        days_late = pickup_rules.missed_days(group[0])
        event_over_by = (today - min(g.effective_event_date for g in group)).days
        if event_over_by > 0 and reservation_id not in partly_out:
            plural = "s" if event_over_by != 1 else ""
            items.append(_item(
                key=f"late_pickup:{reservation_id}:decide",
                kind="late_pickup",
                level="critical",
                actor=reservation.display_customer_name,
                text=(f"never picked up {'the gown' if count == 1 else 'the gowns'} and the event date passed "
                      f"{event_over_by} day{plural} ago. Mark as no-show"),
                subject=reservation.reference_code,
                module="Reservations",
                url=_searchable("arabela_admin:active_reservations", reservation.reference_code),
                when=first_day,
                sort=datetime.combine(first_day, time.min),
            ))
            continue
        gowns = group[0].gown_name if count == 1 else f"{group[0].gown_name} and {count - 1} more"
        items.append(_item(
            key=f"late_pickup:{reservation_id}",
            kind="late_pickup",
            level="warning",
            actor=gowns,
            text=f"{'is' if count == 1 else 'are'} {days_late} day{'s' if days_late != 1 else ''} late for pick-up by",
            subject=reservation.display_customer_name,
            module="Reservations",
            url=_searchable("arabela_admin:active_reservations", reservation.reference_code),
            when=first_day,
            sort=datetime.combine(first_day, time.min),
        ))

    # --- Pick-up today with money still to pay ---------------------------------------
    # The customer is coming in today and the booking still has a balance (the rental, or part of it): staff collect it at the counter and
    # record it in Payments. One entry per booking, only for bookings with a balance, so a paid booking never shows up here.
    due_today_ids = list(dict.fromkeys(
        ReservationItem.objects.filter(
            stage=ReservationItem.Stage.PICKUP, rental_date=today, reservation__status__in=_SCHEDULED_STATUSES,
        ).order_by("id").values_list("reservation_id", flat=True)
    ))[:10]
    if due_today_ids:
        for reservation in Reservation.objects.filter(id__in=due_today_ids).select_related("customer__profile").prefetch_related(
                "items", "payments", "deductions", "receipt_records"):
            balance = reservation_ledger.statement(reservation, today).balance_due
            if balance > 0:
                items.append(_item(
                    key=f"payment:balance:{reservation.id}",
                    kind="payment",
                    level="warning",
                    actor=reservation.display_customer_name,
                    text=f"picks up today and still has {reservation_ledger.peso(balance)} to pay. Record it in Payments:",
                    subject=reservation.reference_code,
                    module="Payments",
                    url=reverse("arabela_admin:payments") + "?" + urlencode({"open": reservation.id}),
                    when=today,
                    sort=datetime.combine(today, time.min),
                ))

    # --- Online payments that need a person ----------------------------------------------------------------------------------------------
    # Money that arrived on PayMongo's page with no booking behind it, or a refund that did not go through (PaymentAttempt.needs_a_look). It stays
    # until someone sends it back or marks it handled on the Payments page's Online payments tab.
    for attempt in PaymentAttempt.objects.filter(PaymentAttempt.attention_filter()).order_by("-created_at")[:10]:
        refund_failed = attempt.status == PaymentAttempt.Status.REFUNDED
        existing = attempt.source == PaymentAttempt.Source.SHOP or attempt.date_change_id          # the booking was there already
        unmade = "paid online but the payment is not recorded yet:" if existing else "paid online but has no booking yet:"
        items.append(_item(
            key=f"online:{attempt.id}",
            kind="payment",
            level="warning",
            actor=attempt.customer_name or "A customer",
            text=("has an online payment whose refund did not go through:" if refund_failed else unmade),
            subject=f"₱{attempt.paid_amount or attempt.amount:,.2f}",
            module="Payments",
            url=reverse("arabela_admin:payment_online") + "?show=attention",
            when=attempt.paid_at or attempt.created_at,
            sort=attempt.paid_at or attempt.created_at,
        ))

    # --- A deposit refund PayMongo accepted and then could not send ------------------------------------------------------------------------
    # reservations/payments.py on_online_refund_updated cancels such a deposit return, so the deposit is again "still to hand back". It stays here
    # until staff hand it back another way (the booking's deposit shows nothing left to return) -- derived, like every entry on this bell.
    failed_returns = (
        Payment.objects.filter(direction=Payment.Direction.OUT, provider__in=gateway.PROVIDERS, status=Payment.Status.VOID, voided_by_name__in=list(gateway.LABELS.values()),
                               voided_at__gte=timezone.now() - timedelta(days=30))
        .select_related("reservation__customer__profile").order_by("-voided_at")[:5]
    )
    for failed in failed_returns:
        reservation = failed.reservation
        if reservation_ledger.statement(reservation).refund_available <= 0:
            continue
        items.append(_item(
            key=f"refundfailed:{failed.id}",
            kind="payment",
            level="warning",
            actor=reservation.display_customer_name,
            text=f"has a deposit {gateway.label()} could not send back automatically. Hand it back for",
            subject=reservation.reference_code,
            module="Payments",
            url=reverse("arabela_admin:payments") + "?" + urlencode({"open": reservation.id}),
            when=failed.voided_at,
            sort=failed.voided_at,
        ))

    # --- Date change requests (reservations/date_requests.py): paid online, or not paid in time. Both leave the bell after 3 days. -------
    recent = timezone.now() - timedelta(days=3)
    finished = (
        DateChangeRequest.objects.filter(status__in=(DateChangeRequest.Status.APPLIED, DateChangeRequest.Status.EXPIRED), finished_at__gte=recent)
        .select_related("reservation__customer__profile", "item", "payment").order_by("-finished_at")[:10]
    )
    for row in finished:
        paid = row.status == DateChangeRequest.Status.APPLIED
        if paid and (row.payment is None or not row.payment.provider):
            continue                                       # cash taken at the counter: staff did that themselves
        reservation = row.reservation
        items.append(_item(
            key=f"datereq:{row.id}",
            kind="payment",
            level="info" if paid else "warning",
            actor=reservation.display_customer_name,
            text=(f"paid ₱{row.amount:,.2f}: the new dates are saved on" if paid else f"did not pay ₱{row.amount:,.2f} in time: the old dates stay on"),
            subject=reservation.reference_code,
            module="Active Reservations",
            url=reverse("arabela_admin:active_reservations") + "?" + urlencode({"search": reservation.reference_code}),
            when=row.finished_at,
            sort=row.finished_at,
        ))

    # --- Money to give back: a cancelled booking, or the rental of a gown cancelled from a running one (one question to the database) -----
    owed_back = (
        Reservation.objects.filter(
            Q(Q(pays_over_deposit=True) | Q(refunds_rental=True), status=Reservation.Status.CANCELLED,
              updated_at__gte=timezone.now() - timedelta(days=60))
            | Q(status__in=_SCHEDULED_STATUSES, items__rental_dropped=True),
            reviewed_at__isnull=False, payments__isnull=False)
        .distinct().select_related("customer__profile").prefetch_related("items", "payments", "deductions", "receipt_records")[:20]
    )
    for reservation in owed_back:
        statement = reservation_ledger.statement(reservation)
        cancelled = reservation.status == Reservation.Status.CANCELLED
        back = statement.refund_available if cancelled else statement.rental_to_return
        if back <= 0:
            continue
        when = reservation.updated_at if cancelled else max(i.updated_at for i in reservation.items.all() if i.rental_dropped)
        items.append(_item(
            key=f"{'overback' if cancelled else 'rentalback'}:{reservation.id}",
            kind="payment",
            level="warning",
            actor=reservation.display_customer_name,
            text=(f"is owed ₱{back:,.2f} back on the cancelled booking" if cancelled
                  else f"is owed ₱{back:,.2f} back (rental of a cancelled gown) on"),
            subject=reservation.reference_code,
            module="Payments",
            url=reverse("arabela_admin:payments") + "?" + urlencode({"open": reservation.id}),
            when=when,
            sort=when,
        ))

    # --- Calls to make: bookings with no website account ---------------------------
    # A customer who booked online is reminded automatically (reservations/reminders.py) a day before their pick-up and
    # their return. A walk-in, Facebook or phone booking recorded without an account can't be messaged, so the same two
    # moments come to staff instead, with the phone number to call. Overdue returns and missed pick-ups of these bookings
    # are already in the two lists above.
    soon = today + timedelta(days=1)
    calls = (
        ReservationItem.objects.filter(
            reservation__customer__isnull=True,
            reservation__status__in=_SCHEDULED_STATUSES,
        )
        .filter(
            Q(stage=ReservationItem.Stage.PICKUP, rental_date__gte=today, rental_date__lte=soon)
            | Q(stage__in=[ReservationItem.Stage.RESERVED, ReservationItem.Stage.RETURN, ReservationItem.Stage.OVERDUE],
                return_date__gte=today, return_date__lte=soon)
        )
        .select_related("reservation")
        .order_by("rental_date", "id")
    )
    call_groups = {}
    for it in calls:
        what = "pickup" if it.stage == ReservationItem.Stage.PICKUP else "return"
        day = it.rental_date if what == "pickup" else it.return_date
        call_groups.setdefault((it.reservation_id, what, day), []).append(it)
    for (reservation_id, what, day), group in list(call_groups.items())[:10]:
        reservation = group[0].reservation
        when_text = "today" if day == today else "tomorrow"
        gowns = group[0].gown_name if len(group) == 1 else f"{group[0].gown_name} and {len(group) - 1} more"
        phone = reservation.phone or "no phone on file"
        items.append(_item(
            key=f"call:{what}:{reservation_id}:{day.isoformat()}",
            kind="call",
            level="warning" if day == today else "info",
            actor=f"Call {reservation.display_customer_name} ({phone}):",
            text=(f"pick-up of {gowns} is {when_text} for" if what == "pickup" else f"return of {gowns} is due {when_text} for"),
            subject=reservation.reference_code,
            module="Reservations",
            url=_searchable("arabela_admin:active_reservations", reservation.reference_code),
            when=day,
            sort=datetime.combine(day, time.min),
        ))

    # --- Inventory needing attention ----------------------------------------------
    for g in (
        Gown.objects.filter(status=Gown.Status.OUT_OF_STOCK)
        .order_by("-updated_at")[:6]
    ):
        items.append(_item(
            key=f"inventory:{g.id}",
            kind="inventory",
            level="critical",
            actor=g.gown_id,
            text="is marked",
            subject=g.status,
            module="Inventory",
            url=_searchable("arabela_admin:gown_catalog", g.gown_id),
            when=g.updated_at,
            sort=g.updated_at,
        ))

    # --- Customers who cancelled on the website, and their requests to get the deposit back (reservations/cancellation.py) ----------
    # The cancellation shows for three days to everyone; a request stays until someone answers it (any staff can). One question
    # to the database for both.
    recently = timezone.now() - timedelta(days=3)
    cancellations = list(
        CancellationRecord.objects.filter(
            Q(asked_at__isnull=False, decision="", reservation__status=Reservation.Status.CANCELLED)
            | Q(by=CancellationRecord.By.CUSTOMER, cancelled_at__gte=recently))
        .select_related("reservation__customer__profile").order_by("-cancelled_at", "-id")[:60])
    for record in [r for r in cancellations if r.waiting][:10]:
        booking = record.reservation
        items.append(_item(
            key=f"depositask:{booking.id}",
            kind="payment",
            level="warning",
            actor=booking.display_customer_name,
            text="asks for the security deposit back on",
            subject=booking.reference_code,
            module="Payments",
            url=reverse("arabela_admin:payments") + "?" + urlencode({"open": booking.id}),
            when=record.asked_at,
            sort=record.asked_at,
        ))
    # (a booking with a request is heard of as the request above, and once it is answered it is done)
    for record in [r for r in cancellations if r.by == CancellationRecord.By.CUSTOMER and r.cancelled_at >= recently
                   and r.asked_at is None][:10]:
        booking = record.reservation
        items.append(_item(
            key=f"cancelled:{booking.id}",
            kind="reservation",
            level="info",
            actor=booking.display_customer_name,
            text=f"cancelled ({record.get_reason_display().lower()}):",
            subject=booking.reference_code,
            module="Reservations",
            url=_searchable("arabela_admin:reservation_records", booking.reference_code),
            when=record.cancelled_at,
            sort=record.cancelled_at,
        ))

    # --- A customer changed a gown on the website (reservations/gown_changes.py): prepare the new one. Three days. -------------------
    for change in (GownChange.objects.filter(by=GownChange.By.CUSTOMER, created_at__gte=recently)
                   .select_related("reservation__customer__profile").order_by("-created_at", "-id")[:10]):
        booking = change.reservation
        items.append(_item(
            key=f"gownchange:{change.id}",
            kind="reservation",
            level="info",
            actor=booking.display_customer_name,
            text=f"changed to {change.new_gown_name} on",
            subject=booking.reference_code,
            module="Reservations",
            url=_searchable("arabela_admin:active_reservations", booking.reference_code),
            when=change.created_at,
            sort=change.created_at,
        ))

    # --- Flagged customers ---------------------------------------------------------
    for p in (
        UserProfile.objects.filter(is_flagged=True)
        .select_related("user")[:6]
    ):
        items.append(_item(
            key=f"customer:{p.user_id}",
            kind="customer",
            level="warning",
            # Same resolution Client List itself uses for this row -- otherwise the
            # notification can name the account something that never appears on the
            # page it links to (this is the exact bug being fixed here: a blank
            # display_name plus a real first/last name showed as the username here
            # but as the full name on Client List, for the very same account).
            actor=UserProfile.customer_display_name(p.user),
            text="is flagged for review in",
            subject="Client List",
            module="Customers",
            # Search by email, not name: this shop's own data already has several
            # different customer accounts sharing the exact display name "Denmark
            # Concepcion" (different emails), so a name search would not narrow the
            # list to the one flagged account it's actually about.
            url=_searchable("arabela_admin:clients", p.user.email),
            when=None,
            sort=None,
        ))

    # --- Owner-only: staff roster ---------------------------------------------------
    # Staff accounts are managed solely by the owner (Staff Management is owner-gated),
    # so surfacing roster items to a staff member would just link them somewhere they
    # can't go.
    if is_owner:
        inactive_staff = UserProfile.objects.filter(
            role__in=[UserProfile.Role.MANAGER, UserProfile.Role.STAFF],
            user__is_staff=True,
            user__is_active=False,
        ).select_related("user")[:5]
        for p in inactive_staff:
            items.append(_item(
                key=f"staff:{p.user_id}",
                kind="staff",
                level="info",
                # Same resolution Staff Management's own table uses (_staff_row) --
                # deliberately not customer_display_name; that one is a customer
                # concept (checks profile.display_name), staff are named from their
                # real name instead. See _staff_display_name's own docstring.
                actor=_staff_display_name(p.user),
                text="is a deactivated staff account in",
                subject="Staff Management",
                module="Staff",
                # Username is unique, unlike a name -- narrows to exactly one row.
                url=_searchable("arabela_admin:staff_management", p.user.username),
                when=None,
                sort=None,
            ))

    # --- Owner-only: important things STAFF did in the last 24 hours (the Audit Log's orange and red lines) ------------------------------
    # At most five, newest first; the owner's own actions are never announced back to her. Silent (no chime): the Audit Log is the record.
    if user.is_superuser or (profile is not None and profile.role == UserProfile.Role.OWNER):
        for row in (
            AuditLog.objects.filter(created_at__gte=timezone.now() - timedelta(hours=24), actor_role="Staff")
            .filter(Q(sensitive=True) | ~Q(outcome="ok")).exclude(category=AuditLog.Category.SIGN_IN)
            .exclude(action__startswith="cancel_request.")      # those already have their own bell entry above
            .order_by("-created_at", "-id")[:5]
        ):
            items.append(_item(
                key=f"audit:{row.id}",
                kind="staff",
                level="warning" if row.outcome != "ok" else "info",
                actor=row.actor_name or "Staff",
                text="did something important: " + (row.summary[len(row.actor_name) + 1:] if row.actor_name and row.summary.startswith(row.actor_name + " ") else row.summary),
                subject="",
                module="Staff",
                url=reverse("arabela_admin:audit_log") + "?important=1",
                when=row.created_at,
                sort=row.created_at,
            ))

    # Critical first, then newest -- an overdue gown should never sit below a routine
    # approval just because the approval happens to be more recent.
    level_rank = {"critical": 0, "warning": 1, "info": 2}
    items.sort(key=lambda n: (
        level_rank.get(n["level"], 3),
        -(n["sort"].timestamp() if n["sort"] is not None else 0),
    ))
    return items


def feed_version(items):
    """A short fingerprint of everything the bell would show for these items. The live feed
    compares it with the version the browser already has and, when they match, answers with a
    tiny 'unchanged' instead of re-sending the bell's HTML. The relative ages ('5 min ago') are
    part of it, so those tick over on their own."""
    digest = hashlib.sha1()
    for n in items:
        digest.update("|".join((n["key"], n["level"], n["ago"], n["title"], n["url"])).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()[:16]


def _context_for(items, user_id):
    groups = []
    for key, label in GROUP_LABELS.items():
        count = sum(1 for n in items if n["group"] == key)
        if count:
            groups.append({"key": key, "label": label, "count": count})
    return {
        "admin_notifications": items,
        "admin_notification_count": len(items),
        "admin_notification_urgent": sum(1 for n in items if n["level"] == "critical"),
        "admin_notification_groups": groups,
        "admin_notification_keys": [n["key"] for n in items],
        "admin_notification_version": feed_version(items),
        "admin_notification_user": user_id,
    }


def empty_context():
    """What anonymous visitors and customers get: nothing, and it costs nothing."""
    return _context_for([], 0)


def build_context(user):
    """The bell's template variables for a signed-in staff member."""
    return _context_for(build_items(user), user.pk)


def feed_payload(user, known_version=""):
    """The live feed's JSON body. `known_version` is what the browser already shows; when the
    data hasn't changed since, the answer is just {"unchanged": true} -- no HTML, no items."""
    context = build_context(user)
    version = context["admin_notification_version"]
    if known_version and known_version == version:
        return {"version": version, "unchanged": True}
    return {
        "version": version,
        "count": context["admin_notification_count"],
        "urgent": context["admin_notification_urgent"],
        "items": [
            {
                "key": n["key"], "kind": n["kind"], "group": n["group"], "level": n["level"],
                "alert": n["alert"], "title": n["title"], "module": n["module"], "url": n["url"],
            }
            for n in context["admin_notifications"]
        ],
        # Rendered from the same templates the page includes, so a live update looks exactly like
        # what a refresh would show. No `request` on purpose: that would run every context
        # processor again -- including this feed -- for nothing.
        "html": {name: render_to_string(template, context) for name, template in REGION_TEMPLATES.items()},
    }
