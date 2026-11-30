"""A gown that is not coming back (the shop's rules of 2026-11-30).

Seven days after its return date a gown that is still out can be REPORTED as not returned: the line is closed (stage Returned, not_returned),
the gown leaves the website, and its replacement value is charged as a Deduction -- it comes out of the deposit and the rest is still to pay.
It stands INSTEAD of the overdue fee (reservations/ledger.counted_back); every other charge stays. The customer may be flagged: a warning on
their next bookings, or no new booking unless the owner makes it. GOWN CAME BACK undoes the replacement charge: the overdue fee counts again up
to today, never more than that charge was, and the gown returns to the shop (good, or needing repair)."""
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from accounts.roles import staff_display_name
from gowns.models import COOLDOWN_DAYS, Gown, GownUnavailability
from reservations import date_requests, ledger, payments
from reservations.models import Deduction, NotReturnedReport, Reservation, ReservationItem, ReservationStatusEvent

REPORT_AFTER_DAYS = 7
MAX_VALUE = Decimal("1000000")
NOTE_MAX = 300
RUNNING = (Reservation.Status.CONFIRMED, Reservation.Status.ACTIVE, Reservation.Status.OVERDUE)
REPORTED_LABEL = "Gown reported as not returned"
CAME_BACK_LABEL = "Gown came back"


class ReportError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


def days_overdue(item, today=None):
    """Days a gown still out is past the return date agreed with the customer (0 when it isn't)."""
    if item.stage not in ledger.OUT_STAGES or item.return_date is None:
        return 0
    return max(((today or timezone.localdate()) - ledger.agreed_return(item)).days, 0)


def can_report(item, today=None):
    return item.reservation.status in RUNNING and days_overdue(item, today) >= REPORT_AFTER_DAYS


def clean_value(raw):
    try:
        value = Decimal(str(raw or "").replace(",", "").strip())
    except InvalidOperation:
        raise ReportError("Type the replacement value as a number.")
    if not value.is_finite() or value <= 0:
        raise ReportError("Type the replacement value as a number.")
    if value > MAX_VALUE:
        raise ReportError(f"That replacement value is too large (at most {ledger.peso(MAX_VALUE)}).")
    return ledger.money(value)


def _loaded(reservation_id):
    return Reservation.objects.prefetch_related("items", "payments", "deductions", "receipt_records").get(pk=reservation_id)


def preview(item, value, today=None):
    """What reporting this gown would do to the money, worked out without saving anything. `value` None: only the facts."""
    today = today or timezone.localdate()
    booking = _loaded(item.reservation_id)
    line = next(i for i in booking.items.all() if i.pk == item.pk)
    now = ledger.statement(booking, today)
    late_so_far = sum((entry["amount"] for entry in now.fee_lines if entry["item_id"] == line.pk and entry["kind"] == ledger.OVERDUE_FEE), ledger.ZERO)
    out = {"days": days_overdue(line, today), "due": ledger.long_day(ledger.agreed_return(line)), "deposit": now.deposit_paid, "late": late_so_far}
    if value is None:
        return out
    line.stage, line.returned_on, line.not_returned = ReservationItem.Stage.RETURNED, today, True
    after = ledger.statement(booking, today, pending_charge=value)
    out.update(value=value, used=after.deposit_used, owes=after.balance_due, back=after.refund_available, left=after.deposit_refundable,
               other=after.total_deduction - value, all_back=after.all_returned)
    return out


def report(item_id, value, *, block, note, user, request_id="", today=None):
    """Report the gown. Returns the NotReturnedReport (an earlier one when `request_id` was used). ReportError: nothing changed."""
    request_id = (request_id or "")[:40] or None
    value = clean_value(value)
    note = " ".join(str(note or "").split())[:NOTE_MAX]
    today = today or timezone.localdate()
    reservation_id = ReservationItem.objects.filter(pk=item_id).values_list("reservation_id", flat=True).first()
    if reservation_id is None:
        raise ReportError("That gown was not found.", 404)
    with transaction.atomic():
        # the booking's row first, the order pick-ups, check-ins and payments lock in
        list(Reservation.objects.select_for_update(of=("self",)).filter(pk=reservation_id))
        earlier = NotReturnedReport.objects.filter(request_id=request_id).first() if request_id else None
        if earlier is not None:
            return earlier
        item = ReservationItem.objects.select_related("reservation__customer", "gown").get(pk=item_id)
        if item.not_returned:
            raise ReportError("This gown was already reported. Please refresh the page.", 409)
        if not can_report(item, today):
            raise ReportError(f"A gown can be reported once it is {REPORT_AFTER_DAYS} or more days overdue. This one changed: please refresh the page.", 409)
        claimed = ReservationItem.objects.filter(pk=item.pk, stage__in=ledger.OUT_STAGES, not_returned=False).update(
            stage=ReservationItem.Stage.RETURNED, returned_on=today, return_condition="", not_returned=True, overdue_cap_days=None,
            updated_at=timezone.now())
        if not claimed:
            raise ReportError("This gown just changed. Please refresh the page.", 409)
        item.refresh_from_db()
        try:
            deduction = payments.add_deduction(
                reservation_id=reservation_id, amount=value, reason=f"Replacement of {item.gown_name} (not returned)"[:200], user=user,
                kind=Deduction.Kind.REPLACEMENT, item=item, quiet=True)
        except payments.PaymentError as exc:
            raise ReportError(exc.message, exc.status)
        if item.gown_id:
            gown = item.gown
            gown.status = Gown.Status.OUT_OF_STOCK                       # off the website until it comes back or is removed
            gown.save(update_fields=["status", "updated_at"])
            GownUnavailability.objects.filter(auto_for_item=item).delete()
        date_requests.close(reservation_id, note="The gown was reported as not returned.", item_ids=[item.id])
        row = NotReturnedReport.objects.create(
            reservation_id=reservation_id, item=item, replacement_value=value, deduction=deduction, block_customer=bool(block), note=note,
            reported_by=user, reported_by_name=staff_display_name(user), request_id=request_id)
        statement = ledger.statement(_loaded(reservation_id), today)
        owes = f" {ledger.peso(statement.balance_due)} is still to pay." if statement.balance_due > 0 else ""
        ReservationStatusEvent.record(item.reservation, f"{item.gown_name} reported as not returned", item=item,
                                      detail=f"Replacement charge {ledger.peso(value)}, taken from the security deposit.{owes}",
                                      actor=ReservationStatusEvent.Actor.STAFF)
        ReservationStatusEvent.record(item.reservation, REPORTED_LABEL,
                                      detail=f"{row.reported_by_name}: {item.gown_name}. " + (note or "No note.")
                                             + (" New bookings only by the owner." if block else " Warning only."),
                                      actor=ReservationStatusEvent.Actor.STAFF, staff_only=True)
        payments.sync_settled(reservation_id, quiet=True)
        payments._notify(
            item.reservation, None,
            f"{item.gown_name} ({item.reservation.reference_code}) has not been returned. A replacement charge of {ledger.peso(value)} was recorded; "
            f"it replaces the overdue fee.{owes} If you still have the gown, please return it to the shop.",
            subject=f"Your gown has not been returned - {item.reservation.reference_code}", heading="Gown not returned")
    return row


def came_back(item_id, condition, *, user, today=None):
    """The reported gown is back after all. Returns the item. ReportError: nothing changed."""
    if condition not in (ReservationItem.ReturnCondition.GOOD, ReservationItem.ReturnCondition.NEEDS_REPAIR):
        raise ReportError("Choose Good or Needs repair.")
    today = today or timezone.localdate()
    reservation_id = ReservationItem.objects.filter(pk=item_id).values_list("reservation_id", flat=True).first()
    if reservation_id is None:
        raise ReportError("That gown was not found.", 404)
    with transaction.atomic():
        list(Reservation.objects.select_for_update(of=("self",)).filter(pk=reservation_id))
        item = ReservationItem.objects.select_related("reservation__customer", "gown").get(pk=item_id)
        row = item.not_returned_reports.filter(came_back_at__isnull=True).order_by("-id").first()
        if not item.not_returned or row is None:
            raise ReportError("This gown isn't marked as not returned. Please refresh the page.", 409)
        rate = int(item.reservation.late_fee_per_day or 0)
        cap = int(row.replacement_value // rate) if rate > 0 else 0
        ReservationItem.objects.filter(pk=item.pk).update(not_returned=False, returned_on=today, return_condition=condition, overdue_cap_days=cap,
                                                          updated_at=timezone.now())
        item.refresh_from_db()
        if row.deduction_id and not row.deduction.is_void:
            try:
                payments.void_deduction(deduction_id=row.deduction_id, reason="The gown came back.", user=user)
            except payments.PaymentError as exc:
                raise ReportError(exc.message, exc.status)
        row.came_back_at, row.came_back_by_name = timezone.now(), staff_display_name(user)
        row.save(update_fields=["came_back_at", "came_back_by_name"])
        if item.gown_id:
            gown = item.gown
            gown.condition = condition
            if condition == ReservationItem.ReturnCondition.NEEDS_REPAIR:
                gown.status = Gown.Status.OUT_OF_STOCK
            else:
                gown.status = Gown.Status.RESERVED if item.gown_held_by_another_active_item else Gown.Status.AVAILABLE
                GownUnavailability.objects.create(
                    gown=gown, start_date=today + timedelta(days=1), end_date=today + timedelta(days=COOLDOWN_DAYS),
                    reason=GownUnavailability.Reason.COOLDOWN, auto_for_item=item, note="Auto-added: the gown came back late.")
            gown.last_returned_at = today
            gown.save(update_fields=["condition", "status", "last_returned_at", "updated_at"])
        statement = ledger.statement(_loaded(reservation_id), today)
        money = (f" {ledger.peso(statement.balance_due)} is still to pay." if statement.balance_due > 0 else
                 f" {ledger.peso(statement.refund_available)} will be returned." if statement.refund_available > 0 else "")
        ReservationStatusEvent.record(item.reservation, f"{item.gown_name} came back", item=item,
                                      detail=f"The replacement charge was removed; the overdue fee counts instead.{money}",
                                      actor=ReservationStatusEvent.Actor.STAFF)
        ReservationStatusEvent.record(item.reservation, CAME_BACK_LABEL, detail=f"{row.came_back_by_name}: {item.gown_name}.",
                                      actor=ReservationStatusEvent.Actor.STAFF, staff_only=True)
        payments.sync_settled(reservation_id, quiet=True)
    return item


def unblock(report_id, *, user):
    """The owner lets a blocked customer book again."""
    updated = NotReturnedReport.objects.filter(pk=report_id, block_customer=True, unblocked_at__isnull=True).update(
        unblocked_at=timezone.now(), unblocked_by_name=staff_display_name(user))
    if not updated:
        raise ReportError("This customer is already allowed to book. Please refresh the page.", 409)


def _phone_key(phone):
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    return digits[-10:] if len(digits) >= 10 else ""


def blocking_report(customer_id=None, phone=""):
    """The report that keeps this customer (a website account, or the phone number of a walk-in) from booking, or None. A gown that came back
    or a block the owner lifted no longer counts."""
    who = Q()
    if customer_id:
        who |= Q(reservation__customer_id=customer_id)
    key = _phone_key(phone)
    if key:
        who |= Q(reservation__phone__endswith=key)
    if not who:
        return None
    return (NotReturnedReport.objects.filter(who, block_customer=True, came_back_at__isnull=True, unblocked_at__isnull=True)
            .select_related("reservation").order_by("-reported_at").first())


BLOCKED_CUSTOMER = ("New bookings are paused on this account because a rented gown was not returned. Please contact the shop.")
BLOCKED_STAFF = "A gown this customer rented was not returned. Only the owner can book for them."
