"""Active Reservations' missed pick-up and overdue actions: Mark as no-show, Log call, Report as not returned, Gown came back. The rules and the
money are in reservations/pickup_rules.py, cancellation.py and not_returned.py; these only check who asks and answer the page."""
import json

from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from accounts.audit import audited
from accounts.roles import permission_message, staff_display_name
from arabela_admin import audit_describe
from reservations import cancellation, ledger, not_returned, pickup_rules
from reservations.models import CallLog, Reservation, ReservationItem, ReservationStatusEvent

SCHEDULED = (Reservation.Status.CONFIRMED, Reservation.Status.ACTIVE, Reservation.Status.OVERDUE)
NOTE_MAX = 150


def _refused(request, key=None):
    """None when this request may go on: a signed-in admin, and -- when `key` is given -- one allowed that action."""
    from arabela_admin.views import _can, _is_admin_staff

    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    if key and not _can(request, key):
        return JsonResponse({"error": permission_message(key)}, status=403)
    return None


def _body(request):
    try:
        data = json.loads(request.body or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _amount(value):
    return f"{ledger.money(value):,.2f}"


def _day(value):
    return f"{value:%b} {value.day}"


def call_summary(calls):
    """{"count", "words"} of a booking's calls: "3 calls, last Nov 26 (no answer)"."""
    calls = list(calls)
    if not calls:
        return {"count": 0, "words": "No call logged"}
    last = calls[-1]
    when = timezone.localtime(last.created_at)
    return {"count": len(calls), "words": (f"{len(calls)} call{'' if len(calls) == 1 else 's'}, last {_day(when)} "
                                           f"({'answered' if last.answered else 'no answer'})")}


# ---------------------------------------------------------------- no-show
def _no_show_facts(reservation_id):
    """(the booking freshly read, its gowns whose pick-up was missed) or (None, a JsonResponse)."""
    booking = (Reservation.objects.select_related("customer__profile").prefetch_related("items", "payments", "deductions", "receipt_records", "calls")
               .filter(pk=reservation_id).first())
    if booking is None:
        return None, JsonResponse({"error": "Reservation not found."}, status=404)
    if booking.status not in SCHEDULED:
        return None, JsonResponse({"error": "This booking just changed. Please refresh the page.", "changed": True}, status=409)
    missed = sorted((i for i in booking.items.all() if pickup_rules.is_missed(i)), key=lambda i: i.id)
    if not missed:
        return None, JsonResponse({"error": "No pick-up of this booking has been missed.", "changed": True}, status=409)
    return booking, missed


def no_show_preview(booking, missed):
    """What Mark as no-show would do, in the numbers the window shows."""
    items = list(booking.items.all())
    statement = ledger.statement(booking)
    available = max(statement.deposit_paid - statement.deductions_total, ledger.ZERO)
    live = [i for i in items if i.stage != ReservationItem.Stage.CANCELLED]
    whole = {i.id for i in live} == {i.id for i in missed}
    charges = pickup_rules.no_show_charges(booking, missed, items)
    if whole:
        outcome = pickup_rules.cancel_outcome(booking, missed, items, reason="no_show", available=available)
        keep, deposit_back = outcome["kept"], outcome["back"]
        rental_back = max(statement.received - statement.deposit_paid - statement.refunded, ledger.ZERO)
    else:
        keep = min(sum((c["keeps"] for c in charges), ledger.ZERO), available)
        deposit_back = available - keep
        rental_back = cancellation.rental_back_if_gowns_cancelled(statement, missed)
    long = pickup_rules.long_notice(booking, items)
    rate = int(booking.late_fee_per_day or 0)
    why = (f"Booked {pickup_rules.lead_days(booking, items)} days before pick-up (10 or more): the deposit is not refunded." if long
           else f"₱{rate:,} per gown for each missed day, up to the deposit.")
    return {
        "reference": booking.reference_code, "customer": booking.display_customer_name,
        "gowns": [{"id": c["item"].id, "name": c["item"].gown_name, "days": c["days"], "pickup": _day(c["item"].rental_date)} for c in charges],
        "whole": whole, "why": why, "depositPaid": _amount(statement.deposit_paid), "keep": _amount(keep),
        "depositBack": _amount(deposit_back), "rentalBack": _amount(rental_back),
        "totalBack": _amount(deposit_back + rental_back) if whole else _amount(rental_back),
        "calls": call_summary(booking.calls.all())["words"],
    }


@require_http_methods(["GET", "POST"])
@audited("booking.no_show", "Bookings", audit_describe.booking_no_show, sensitive=True)
def reservation_no_show_view(request, pk):
    """GET: what marking this booking's missed gowns as a no-show would do (any admin). POST {"items": [ids], "note"}: do it (needs "Cancel
    bookings"; other staff send a request instead). The gowns sent must be exactly the ones missed now."""
    refused = _refused(request, "cancel_bookings" if request.method == "POST" else None)
    if refused:
        return refused
    booking, missed = _no_show_facts(pk)
    if booking is None:
        return missed
    if request.method == "GET":
        return JsonResponse({"success": True, **no_show_preview(booking, missed)})
    data = _body(request)
    if data is None:
        return JsonResponse({"error": "Invalid request."}, status=400)
    if sorted(data.get("items") or [], key=str) != sorted((i.id for i in missed), key=str):
        return JsonResponse({"error": "This booking just changed. Please check the numbers again.", "changed": True}, status=409)
    preview = no_show_preview(booking, missed)
    try:
        result = cancellation.cancel_gowns_by_staff(
            booking.pk, [i.id for i in missed], staff_name=staff_display_name(request.user), reason_key="no_show",
            note=str(data.get("note") or "")[:NOTE_MAX])
    except cancellation.CannotCancel as exc:
        return JsonResponse({"error": exc.message}, status=exc.status)
    return JsonResponse({**preview, "success": True, "booking_cancelled": result.booking_cancelled,
                         "paymentsWaiting": float(preview["totalBack"].replace(",", "")) > 0})


# ---------------------------------------------------------------- calls
@require_http_methods(["POST"])
@audited("booking.call", "Bookings", audit_describe.booking_call)
def reservation_call_view(request, pk):
    """"Log call" {"answered": true/false, "note", "request_id"}: any admin, on an approved booking."""
    refused = _refused(request)
    if refused:
        return refused
    data = _body(request)
    if data is None or not isinstance(data.get("answered"), bool):
        return JsonResponse({"error": "Choose Answered or No answer."}, status=400)
    booking = Reservation.objects.filter(pk=pk).first()
    if booking is None:
        return JsonResponse({"error": "Reservation not found."}, status=404)
    if booking.status not in SCHEDULED:
        return JsonResponse({"error": "This booking just changed. Please refresh the page.", "changed": True}, status=409)
    note = " ".join(str(data.get("note") or "").split())[:NOTE_MAX]
    request_id = str(data.get("request_id") or "")[:40] or None
    if request_id and CallLog.objects.filter(request_id=request_id).exists():
        return JsonResponse({"success": True, **call_summary(booking.calls.all())})
    name = staff_display_name(request.user)
    CallLog.objects.create(reservation=booking, answered=data["answered"], note=note, by=request.user, by_name=name, request_id=request_id)
    said = "answered" if data["answered"] else "no answer"
    ReservationStatusEvent.record(booking, "Customer called", detail=f"{name}: {said}." + (f" {note}" if note else ""),
                                  actor=ReservationStatusEvent.Actor.STAFF, staff_only=True)
    return JsonResponse({"success": True, **call_summary(booking.calls.all())})


# ---------------------------------------------------------------- not returned
def _item_or_404(item_id):
    return ReservationItem.objects.select_related("reservation__customer__profile", "gown").filter(pk=item_id).first()


@require_http_methods(["GET", "POST"])
@audited("item.not_returned", "Bookings", audit_describe.item_not_returned, sensitive=True)
def item_not_returned_view(request, item_id):
    """GET ?value=: the facts and, with a value, what reporting would do to the money. POST {"value", "block", "note", "request_id"}: report it.
    Both need "Report gowns not returned"."""
    refused = _refused(request, "report_not_returned")
    if refused:
        return refused
    item = _item_or_404(item_id)
    if item is None:
        return JsonResponse({"error": "That gown was not found."}, status=404)
    if request.method == "GET":
        if not not_returned.can_report(item):
            return JsonResponse({"error": "This booking just changed. Please refresh the page.", "changed": True}, status=409)
        raw = (request.GET.get("value") or "").strip()
        try:
            value = not_returned.clean_value(raw) if raw else None
        except not_returned.ReportError as exc:
            return JsonResponse({"error": exc.message}, status=exc.status)
        facts = not_returned.preview(item, value)
        money = {key: _amount(facts[key]) for key in ("deposit", "late", "value", "used", "owes", "back", "left", "other") if key in facts}
        return JsonResponse({"success": True, "days": facts["days"], "due": facts["due"], "allBack": facts.get("all_back", False),
                             "calls": call_summary(item.reservation.calls.all())["words"], **money})
    data = _body(request)
    if data is None:
        return JsonResponse({"error": "Invalid request."}, status=400)
    try:
        report = not_returned.report(item_id, data.get("value"), block=bool(data.get("block")), note=data.get("note"), user=request.user,
                                     request_id=str(data.get("request_id") or ""))
    except not_returned.ReportError as exc:
        return JsonResponse({"error": exc.message}, status=exc.status)
    booking = Reservation.objects.prefetch_related("items", "payments", "deductions", "receipt_records").get(pk=report.reservation_id)
    statement = ledger.statement(booking)
    return JsonResponse({"success": True, "value": _amount(report.replacement_value),
                         "owes": _amount(statement.balance_due) if statement.balance_due > 0 else "", "bookingId": booking.pk})


@require_http_methods(["POST"])
@audited("item.came_back", "Bookings", audit_describe.item_came_back, sensitive=True)
def item_came_back_view(request, item_id):
    """"Gown came back" {"condition": "Good" | "Needs Repair"}. Needs "Report gowns not returned"."""
    refused = _refused(request, "report_not_returned")
    if refused:
        return refused
    data = _body(request)
    if data is None:
        return JsonResponse({"error": "Invalid request."}, status=400)
    try:
        item = not_returned.came_back(item_id, str(data.get("condition") or ""), user=request.user)
    except not_returned.ReportError as exc:
        return JsonResponse({"error": exc.message}, status=exc.status)
    booking = Reservation.objects.prefetch_related("items", "payments", "deductions", "receipt_records").get(pk=item.reservation_id)
    statement = ledger.statement(booking)
    return JsonResponse({"success": True, "owes": _amount(statement.balance_due) if statement.balance_due > 0 else "",
                         "back": _amount(statement.refund_available) if statement.refund_available > 0 else "", "bookingId": booking.pk})


@require_http_methods(["POST"])
@audited("customer.unblock", "Customers", audit_describe.customer_unblock, sensitive=True)
def not_returned_unblock_view(request, report_id):
    """"Allow bookings again": the owner only."""
    from arabela_admin.views import _is_owner

    refused = _refused(request)
    if refused:
        return refused
    if not _is_owner(request):
        return JsonResponse({"error": "Only the owner can allow this customer to book again."}, status=403)
    try:
        not_returned.unblock(report_id, user=request.user)
    except not_returned.ReportError as exc:
        return JsonResponse({"error": exc.message}, status=exc.status)
    return JsonResponse({"success": True})
