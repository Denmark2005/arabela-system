"""The Payments page: what every booking still owes, its date change and overdue fees and the deposit it can give back; recording a payment, handing the deposit back,
deductions, voiding a mistake, and the printed Payment Receipts. The rules live in reservations/ledger.py (the arithmetic) and
reservations/payments.py (what is accepted); this file is only the web side.

  staff, manager, owner   GET  payments/                              the list of bookings with their balances
                          GET  api/payments/booking/<id>/             one booking's whole money picture (the window)
                          POST api/payments/booking/<id>/record/      a CASH payment received (an open QR code of the booking is closed first)
                          POST api/payments/booking/<id>/pay/start/   "Pay online": a QR code for what the booking owes (gowns/counter_payment.py)
                          GET  api/payments/pay/<token>/status/       has the customer paid? (asked every few seconds)
                          POST api/payments/pay/<token>/cancel/       close the QR code
                          POST api/payments/booking/<id>/return-deposit/   "Pay online" (back to the account they paid with) or Cash
                          GET  payments/receipt/<id>/                 the printed Payment Receipt (counts as a print)
                          POST api/payments/<id>/send/                send the receipt to the customer again
  owner, or staff allowed "Void receipts and add deductions":
                          POST api/payments/booking/<id>/deduction/   take an amount off the deposit
                          POST api/payments/<id>/void/                void a receipt that was a mistake
                          POST api/deductions/<id>/void/              remove a deduction
  staff, manager, owner   GET  payments/online/                       payments made on PayMongo's page that need a look (and all of them)
  owner, or staff allowed "Void receipts and add deductions":
                          POST api/payments/online/<id>/refund/       send a paid-but-not-booked online payment back to the customer
                          POST api/payments/online/<id>/handled/      note that a person sorted such a payment out by hand
  owner only              GET  payments/receipts/                     every receipt, with search
                          POST api/late-fee/                          the overdue / date change fee per gown per day (profile page)

Kept out of views.py on purpose: it is a self-contained feature, and views.py is already very large."""
import json
import logging
from datetime import datetime, time, timedelta
from types import SimpleNamespace

from django.core.paginator import Paginator
from django.db.models import Count, Q, Sum
from django.http import Http404, JsonResponse
from django.template.loader import render_to_string
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_http_methods

from accounts.audit import audited
from gowns import counter_payment, late_fee, online_checkout, typed_payment
from gowns.models import SiteSettings
from reservations import cancellation, gateway, ledger, payments
from reservations.models import Deduction, Payment, PaymentAttempt, Reservation, ReservationItem

from . import audit_describe, dashboard_money
from . import payments_lists as lists
from .money_views import booking_days, boxes, row_money, tracked_bookings
from .views import _can, _is_admin_staff, _is_owner, _permission_error, _require_admin_staff, _require_owner

logger = logging.getLogger(__name__)


def _body(request):
    try:
        data = json.loads(request.body or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _php(value):
    return ledger.peso(value)


def _gown_text(items):
    live = [i for i in items if i.stage != ReservationItem.Stage.CANCELLED] or list(items)
    if not live:
        return "No gowns"
    return live[0].gown_name if len(live) == 1 else f"{live[0].gown_name} + {len(live) - 1} more"


def _deposit_text(s):
    if s.cancelled:
        kept = (("Deposit partly returned (cancelled)" if s.deposit_return < s.deposit_paid else "Deposit returned (cancelled)")
                if s.deposit_back_too else "Deposit kept (cancelled)")
        if s.refund_available > 0:
            return f"{kept}, give back {_php(s.refund_available)}"
        if s.refunded > 0:
            return f"{kept}, {_php(s.refunded)} returned"
        return kept
    if s.rental_to_return > 0:
        return f"Give back {_php(s.rental_to_return)} rental"
    if s.deposit_unpaid > 0:
        return "Not paid yet"
    if s.refunded > 0 and s.refund_available <= 0 and s.all_returned:
        return f"Returned {_php(s.refunded)}"
    if s.refund_available > 0:
        return f"Give back {_php(s.refund_available)}"
    if s.all_returned:
        return "Used for fees" if s.deposit_used > 0 else "Settled"
    return "Held"


def _deposit_lines(text):
    """The Deposit cell in two short lines for a cancelled booking's long words ("Give back ₱3,500.00" over "Kept (cancelled)"), without
    repeating the column's name; anything else stays as it is. The whole sentence shows on hover."""
    first, split, rest = text.partition("), ")
    if not split:
        return [text]
    return [rest[:1].upper() + rest[1:], first.replace("Deposit ", "", 1).capitalize() + ")"]


def _fee_parts(s):
    """What the Fees column names: [{"name", "amount", "growing"}] for the booking's date fees that are above zero, the overdue fee first.
    "growing": a gown is still out past its date, so the amount goes up each day."""
    parts = (("Overdue", s.overdue_fee, s.overdue_now), ("Date change", s.change_fee, False), ("Extra days", s.extra_days_fee, False))
    return [{"name": name, "amount": amount, "growing": growing} for name, amount, growing in parts if amount > 0]


def _bar_dates(reservation, items, s):
    """The days the date bar finds a booking by: every gown's pick-up, return and event days and the days money was paid or handed back (the
    same days the "Balance Due" box counts, money_views.booking_days); and -- for the Overdue filter -- those of the gowns that are overdue right
    now (the same gowns the statement counts). Space separated; no gown days for a cancelled booking."""
    from .views import _focus_dates

    late_ids = {line["item_id"] for line in s.fee_lines if line["kind"] == ledger.OVERDUE_FEE and not line["back"]}
    every = booking_days(reservation)
    late = _focus_dates(reservation, [i for i in items if i.id in late_ids])
    marks = {f"d_{kind}": " ".join(days) for kind, days in every.items()}
    for kind in ("pickup", "return", "event"):
        marks[f"late_{kind}"] = " ".join(late[f"dates{kind.title()}"])
    marks["late_paid"] = marks["d_paid"] if late_ids else ""
    return marks


# ---------------------------------------------------------------- the page
@_require_admin_staff
def payments_view(request):
    today = timezone.localdate()
    rows = []
    counts = {"all": 0, ledger.BALANCE: 0, ledger.REFUND: 0, "late": 0, "asked": 0}
    bookings = list(tracked_bookings().order_by("-created_at", "-id"))
    see_income = _can(request, "see_income")
    amounts = row_money(bookings, today, see_income)             # each booking's money, once: the boxes and the list's buttons add these up
    days = {}
    for reservation in bookings:
        s = ledger.statement(reservation, today)
        if not s.tracked:
            continue
        items = list(reservation.items.all())
        live = [i for i in items if i.stage != ReservationItem.Stage.CANCELLED] or items
        reservation.stmt = s
        reservation.gown_text = _gown_text(items)
        reservation.span_start = min((i.rental_date for i in live), default=None)
        reservation.span_end = max((i.return_date for i in live), default=None)
        reservation.deposit_text = _deposit_text(s)
        reservation.deposit_lines = _deposit_lines(reservation.deposit_text)
        record = cancellation.record_of(reservation)
        reservation.deposit_asked = bool(s.cancelled and record and record.waiting)      # the customer waits for the owner's answer
        if reservation.deposit_asked:
            counts["asked"] += 1
        reservation.fees = _fee_parts(s)
        reservation.fee_note = " · ".join(f"{p['name']} {_php(p['amount'])}{' so far' if p['growing'] else ''}" for p in reservation.fees)
        reservation.bar = _bar_dates(reservation, items, s)
        days[reservation.pk] = {kind: reservation.bar[f"d_{kind}"].split() for kind in ("pickup", "return", "event", "paid")}
        reservation.money_json = json.dumps(amounts[reservation.pk], separators=(",", ":"))
        reservation.search_text = " ".join([reservation.reference_code, reservation.display_customer_name, reservation.phone or ""] +
                                           [i.gown_name for i in items]).lower()
        counts["all"] += 1
        if s.state == ledger.BALANCE:
            counts[ledger.BALANCE] += 1
        if s.refund_available > 0:                  # "Refund due": every booking with money to give back, also one that still owes something
            counts[ledger.REFUND] += 1
        if s.overdue_now:
            counts["late"] += 1
        rows.append(reservation)
    return render(request, "arabela_admin/payments.html", {
        "page": "payments", "mode": "bookings", "rows": rows, "counts": counts,
        "money": boxes({r.pk: amounts[r.pk] for r in rows}, days, request.GET, today, see_income),
        "is_owner": _is_owner(request), "can_void": _can(request, "void_receipts"),
        "late_fee_per_day": late_fee.per_day(), "open_id": request.GET.get("open", ""), "online_attention": online_attention_count(),
        # "Customer needs to pay" after a return: the booking's window opens with cash chosen, or shows the QR code at once.
        "open_pay": request.GET.get("pay", "") if request.GET.get("pay") in ("cash", "qr") else "",
        "payment_provider": gateway.label(), "paymongo_mode": gateway.mode(), "paymongo_demo": gateway.is_demo(),
        "online_enabled": gateway.enabled(), "online_max": int(counter_payment.max_amount()) if gateway.enabled() else 0,
        "online_minutes": counter_payment.MINUTES,
    })


# ---------------------------------------------------------------- one booking's window
def _payment_json(payment, request):
    from gowns import typed_payment as tp
    return {
        "id": payment.pk, "receiptNumber": payment.receipt_number or "", "amount": f"{ledger.money(payment.amount):,.2f}",
        "rawAmount": f"{ledger.money(payment.amount):.2f}",
        "direction": payment.direction, "purpose": payment.purpose, "purposeLabel": payment.get_purpose_display(),
        "method": payment.get_method_display(), "reference": tp.format_reference(payment.reference) if payment.reference else "",
        "when": timezone.localtime(payment.paid_at).strftime("%b %d, %Y %I:%M %p").replace(" 0", " "),
        "by": payment.recorded_by_name, "note": payment.note, "status": payment.status, "void": payment.is_void,
        "voidReason": payment.void_reason, "voidedBy": payment.voided_by_name, "legacy": payment.is_legacy,
        "printUrl": reverse("arabela_admin:payment_receipt_print", args=[payment.pk]) if payment.receipt_number else "",
        "reprints": payment.reprint_count, "notified": payment.customer_notified_at is not None,
        # "Cancel wrong receipt": not for one already cancelled, from before the Payments page, or whose money moved online (the server refuses it too)
        "canCancel": bool(payment.receipt_number) and not payment.is_void and not payment.is_legacy and not payments.online_money_reason(payment),
        "onlineKeeps": "" if payment.is_void else payments.online_money_reason(payment),
    }


def _cancel_info(reservation):
    record = cancellation.record_of(reservation)
    line = next(iter(getattr(reservation, "cancel_lines", None) or []), None)
    by_shop = record.by == record.By.STAFF if record else bool(line and line.label == cancellation.SHOP_CANCEL_LABEL)
    day = dashboard_money.cancelled_on(reservation)
    return {
        "by": "shop" if by_shop else "customer", "when": f"{day:%b} {day.day}, {day.year}", "reason": cancellation.reason_text(record),
        "request": cancellation.request_line(record), "waiting": bool(record and record.waiting),
        "answer": (f"Your answer: {record.get_decision_display().lower()}" + (f' - "{record.decision_note}"' if record.decision_note else "")
                   + (f" ({record.decided_by_name})" if record.decided_by_name else "")) if record and record.decision else "",
    }


def _detail(reservation, request):
    s = ledger.statement(reservation)
    items = list(reservation.items.all())
    stored = list(reservation.payments.all())
    if stored:
        rows = [_payment_json(p, request) for p in stored]
    else:                      # an old booking the backfill has not reached: show what its statement is made of
        rows = [{"id": 0, "receiptNumber": "", "amount": f"{r['amount']:,.2f}", "rawAmount": f"{r['amount']:.2f}", "direction": r["direction"],
                 "purpose": r["purpose"], "purposeLabel": Payment.Purpose(r["purpose"]).label, "method": Payment.Method(r["method"]).label,
                 "reference": r["reference"], "when": "", "by": "Before the Payments page", "note": r["note"], "status": "Recorded", "void": False,
                 "voidReason": "", "voidedBy": "", "legacy": True, "printUrl": "", "reprints": 0, "notified": False} for r in ledger.legacy_rows(reservation)]
    stmt = s.as_dict()
    stmt.pop("late_lines", None)
    stmt.pop("fee_lines", None)
    return {
        "id": reservation.pk, "code": reservation.reference_code, "customer": reservation.display_customer_name, "phone": reservation.phone or "",
        "channel": reservation.get_channel_display(), "status": reservation.status, "hasAccount": reservation.customer_id is not None,
        "gowns": [{"name": i.gown_name, "size": i.size, "pickup": f"{i.rental_date:%b} {i.rental_date.day}", "return": f"{i.return_date:%b} {i.return_date.day}",
                   "stage": i.stage} for i in items],
        "s": stmt,
        "peso": {k: f"{getattr(s, k):,.2f}" for k in ("rental", "deposit", "total", "received", "refunded", "deposit_paid", "rental_paid", "late_fee",
                                                       "early_fee", "later_fee", "change_fee", "overdue_fee", "deductions_total", "total_deduction",
                                                       "refundable_total", "refund_available", "balance_due", "extra_owed", "extra_received",
                                                       "rental_dropped", "rental_returned", "rental_to_return", "kept",
                                                       "deposit_given", "deposit_available", "deposit_refundable", "paid_net", "deposit_return",
                                                       "change_held", "held_used", "deposit_rule_back")}
        | {"deposit_stays": f"{max(s.deposit_paid - s.deposit_return, ledger.ZERO):,.2f}"},     # a cancelled booking: the part the shop keeps
        # what happened to the money of a cancelled booking (or cancelled gown), in words the window shows
        "money": cancellation.money_story(reservation, s),
        "depositReason": reservation.deposit_refund_reason,
        # a cancelled booking: who cancelled it and why, the customer's request for the deposit, and what the owner can decide
        "cancelInfo": _cancel_info(reservation) if s.cancelled else None,
        # nothing is left to decide when the cancellation rule already returns the whole deposit (reservations/pickup_rules.py)
        "canDecide": bool(s.cancelled and s.refunds_rental and s.deposit_paid > 0
                          and (s.deposit_rule_back < s.deposit_paid or getattr(cancellation.record_of(reservation), "waiting", False))),
        "feeLines": [{**{k: l[k] for k in ("kind", "label", "gown", "days", "back", "growing", "booked", "agreed", "due", "returned", "pickup", "free_from", "free_until", "until")},
                      "rate": f"{l['rate']:,.0f}", "amount": f"{l['amount']:,.2f}"} for l in s.fee_lines],
        "choices": payments.choices(s),
        "onlineRefund": payments.online_refund_choice(reservation, s),
        "payments": rows,
        "slips": [{"number": c.slip_number, "from": c.old_gown_name, "to": c.new_gown_name, "by": c.changed_by_name,
                   "when": f"{timezone.localtime(c.created_at):%b} {timezone.localtime(c.created_at).day}",
                   "url": reverse("arabela_admin:payment_gown_slip", args=[c.pk])} for c in reservation.gown_changes.all()]
        if reservation.gown_changed else [],
        "deductions": [{"id": d.pk, "amount": f"{ledger.money(d.amount):,.2f}", "reason": d.reason, "by": d.recorded_by_name, "void": d.is_void,
                        "voidReason": d.void_reason, "when": timezone.localtime(d.created_at).strftime("%b %d, %Y").replace(" 0", " ")}
                       for d in reservation.deductions.all()],
        "canReturn": bool(s.refund_available > 0),
        "canDeduct": bool(s.tracked and not s.cancelled),
        "statementUrl": reverse("arabela_admin:payment_statement", args=[reservation.pk]) if payments.statement_ready(reservation, s) else "",
    }


def _get_booking(pk):
    booking = tracked_bookings().filter(pk=pk).first()
    if booking is None:
        return None
    return booking


@require_http_methods(["GET"])
def payment_detail_view(request, pk):
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    if _get_booking(pk) is None:
        return JsonResponse({"error": "That booking's payments are not tracked (it is still waiting for approval, or it was rejected)."}, status=404)
    try:
        qr = counter_payment.window_state(pk)               # first: a payment that came in is recorded by this look, so the numbers below include it
    except Exception:                                       # noqa: BLE001 -- the booking's window must open even when the payment service can't be asked
        logger.exception("The open payment QR code of booking %s could not be checked", pk)
        qr = None
    data = _detail_for(pk, request)
    data["pay"] = qr
    return JsonResponse(data)


def _detail_for(reservation_id, request):
    """The window's data for one booking, as this person may use it; None when its payments are not tracked."""
    booking = _get_booking(reservation_id)
    if booking is None:
        return None
    data = _detail(booking, request)
    data["canVoid"] = _can(request, "void_receipts")
    # Any staff may hand back a cancelled booking's money; after a rental it is the owner, or staff the owner allowed (the server checks).
    data["canReturnMoney"] = booking.status == Reservation.Status.CANCELLED or _can(request, "return_money")
    data["isOwner"] = _is_owner(request)
    return data


def _answer(reservation_id, request, **extra):
    out = {"success": True, "detail": _detail_for(reservation_id, request)}
    out.update(extra)
    return JsonResponse(out)


def _fail(exc):
    return JsonResponse({"error": exc.message}, status=exc.status)


def _amount(raw):
    amount = typed_payment.parse_amount(str(raw if raw is not None else ""))
    if amount is None:
        raise payments.PaymentError("Please type the amount as numbers only, like 2000 or 2,000.50.")
    return amount


# ---------------------------------------------------------------- the actions
@require_http_methods(["POST"])
@audited("payment.record", "Payments", audit_describe.payment_record)
def payment_record_view(request, pk):
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    data = _body(request)
    if data is None:
        return JsonResponse({"error": "Invalid request."}, status=400)
    if str(data.get("method") or "") != Payment.Method.CASH:
        return JsonResponse({"error": "Choose Cash or Pay online. If this page has been open for a while, refresh it."}, status=400)
    try:
        amount = _amount(data.get("amount"))
    except payments.PaymentError as exc:
        return _fail(exc)
    if counter_payment.close_open(pk):                      # a QR code of this booking was open and the money came in: look before taking cash too
        return JsonResponse({"error": "The customer's online payment just arrived. Check the amounts before recording cash.", "refresh": True}, status=409)
    try:
        payment = payments.record_payment(
            reservation_id=pk, purpose=str(data.get("purpose") or ""), amount=amount, method=Payment.Method.CASH,
            note=str(data.get("note") or ""), user=request.user, request_id=str(data.get("request_id") or ""), in_full=True)
    except payments.PaymentError as exc:
        return _fail(exc)
    return _answer(pk, request, payment=_payment_json(payment, request))


@require_http_methods(["POST"])
@audited("payment.return_deposit", "Payments", audit_describe.deposit_return, sensitive=True)
def deposit_return_view(request, pk):
    """Money handed back to a customer: a CANCELLED booking's money by any staff; the deposit or a cancelled gown's rental of a running
    booking by the owner, or staff the owner allowed."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    if Reservation.objects.filter(pk=pk).values_list("status", flat=True).first() != Reservation.Status.CANCELLED:
        refused = _permission_error(request, "return_money")
        if refused:
            return refused
    data = _body(request)
    if data is None:
        return JsonResponse({"error": "Invalid request."}, status=400)
    method = str(data.get("method") or "")
    try:
        if method == "PayMongo":
            # Sent back automatically, through PayMongo, to the account the customer paid with.
            payment = payments.return_deposit_online(
                reservation_id=pk, amount=_amount(data.get("amount")), note=str(data.get("note") or ""), user=request.user,
                request_id=str(data.get("request_id") or ""))
        elif method in (Payment.Method.CASH, Payment.Method.GCASH):
            # Cash at the counter, or sent from the shop's own GCash (its 13-digit reference number is kept).
            payment = payments.return_deposit(
                reservation_id=pk, amount=_amount(data.get("amount")), method=method, reference=str(data.get("reference") or ""),
                note=str(data.get("note") or ""), user=request.user, request_id=str(data.get("request_id") or ""))
        else:
            return JsonResponse({"error": "Choose Cash, the shop's GCash or Pay online. If this page has been open for a while, refresh it."}, status=400)
    except payments.PaymentError as exc:
        return _fail(exc)
    return _answer(pk, request, payment=_payment_json(payment, request))


@require_http_methods(["POST"])
@audited("payment.deposit_exception", "Payments", audit_describe.deposit_exception, sensitive=True)
def deposit_exception_view(request, pk):
    """Any staff decides about a cancelled booking's security deposit: {"choice": "all" | "part" | "keep", "amount", "message"}
    (reservations/payments.py decide_deposit). The older form {"give", "reason"} still works: all of it, or keep it again."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    data = _body(request)
    if data is None:
        return JsonResponse({"error": "Invalid request."}, status=400)
    try:
        if "choice" in data:
            choice = str(data.get("choice") or "")
            payments.decide_deposit(
                reservation_id=pk, choice=choice, amount=_amount(data.get("amount")) if choice == "part" else None,
                message=str(data.get("message") or ""), user=request.user)
        else:
            reason = str(data.get("reason") or "").strip()
            if data.get("give") and not reason:
                return JsonResponse({"error": "Please write why the deposit goes back."}, status=400)
            payments.set_deposit_return(reservation_id=pk, reason=reason if data.get("give") else "", user=request.user)
    except payments.PaymentError as exc:
        return _fail(exc)
    return _answer(pk, request)


# ---------------------------------------------------------------- "Pay online": a QR code for what the booking owes
@require_http_methods(["POST"])
@audited("payment.pay_start", "Payments", audit_describe.payment_pay_start)
def payment_pay_start_view(request, pk):
    """"Show payment QR" in the booking's window: the amount is checked like cash at the counter, a payment page is opened and its QR code answered. Nothing is
    recorded until Xendit confirms the money (gowns/counter_payment.py)."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    data = _body(request)
    if data is None:
        return JsonResponse({"error": "Invalid request."}, status=400)
    try:
        result = counter_payment.start(
            request=request, staff=request.user, staff_name=payments.staff_display_name(request.user), reservation_id=pk,
            purpose=str(data.get("purpose") or ""), amount=_amount(data.get("amount")), note=str(data.get("note") or ""),
            request_id=str(data.get("request_id") or ""))
    except payments.PaymentError as exc:
        return _fail(exc)
    except Exception:                                       # noqa: BLE001
        logger.exception("The payment QR code of booking %s could not be opened", pk)
        return JsonResponse({"error": "The payment page could not be opened just now. Nothing was recorded or charged. Please try again."}, status=500)
    if result.get("state") == "recorded":
        result["detail"] = _detail_for(pk, request)
    return JsonResponse(result)


def _counter_attempt(token):
    return PaymentAttempt.objects.filter(token=token, source=PaymentAttempt.Source.SHOP).first()


def _pay_answer(attempt, now_state, request):
    out = {"success": True, "token": attempt.token, "bookingId": attempt.reservation_id, **now_state}
    if now_state["state"] == "recorded":
        out["detail"] = _detail_for(attempt.reservation_id, request)
    return JsonResponse(out)


@never_cache
@require_http_methods(["GET"])
def payment_pay_status_view(request, token):
    """The window asks every few seconds: has the customer paid? (Xendit is asked, never the screen.)"""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    attempt = _counter_attempt(token)
    if attempt is None:
        return JsonResponse({"error": "That payment was not found."}, status=404)
    attempt, now_state = counter_payment.refreshed_state(attempt)
    return _pay_answer(attempt, now_state, request)


@require_http_methods(["POST"])
@audited("payment.pay_cancel", "Payments", audit_describe.payment_pay_cancel)
def payment_pay_cancel_view(request, token):
    """Staff close the QR code (the customer pays another way, or the amount was wrong). A payment that already arrived is honoured instead."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    attempt = _counter_attempt(token)
    if attempt is None:
        return JsonResponse({"error": "That payment was not found."}, status=404)
    attempt = online_checkout.cancel_attempt(attempt.pk) or attempt
    return _pay_answer(attempt, counter_payment.state(attempt), request)


@require_http_methods(["POST"])
@audited("payment.deduction", "Payments", audit_describe.deduction_add, sensitive=True)
def deduction_add_view(request, pk):
    refused = _permission_error(request, "void_receipts")
    if refused:
        return refused
    data = _body(request)
    if data is None:
        return JsonResponse({"error": "Invalid request."}, status=400)
    try:
        deduction = payments.add_deduction(
            reservation_id=pk, amount=_amount(data.get("amount")), reason=str(data.get("reason") or ""), user=request.user,
            request_id=str(data.get("request_id") or ""))
    except payments.PaymentError as exc:
        return _fail(exc)
    return _answer(pk, request, deduction={"id": deduction.pk, "amount": f"{ledger.money(deduction.amount):,.2f}"})


@require_http_methods(["POST"])
@audited("payment.void", "Payments", audit_describe.payment_void, sensitive=True)
def payment_void_view(request, payment_id):
    refused = _permission_error(request, "void_receipts")
    if refused:
        return refused
    data = _body(request)
    if data is None:
        return JsonResponse({"error": "Invalid request."}, status=400)
    try:
        payment = payments.void_payment(payment_id=payment_id, reason=str(data.get("reason") or ""), user=request.user)
    except payments.PaymentError as exc:
        return _fail(exc)
    return _answer(payment.reservation_id, request, payment=_payment_json(payment, request))


@require_http_methods(["POST"])
@audited("payment.deduction_void", "Payments", audit_describe.deduction_void, sensitive=True)
def deduction_void_view(request, deduction_id):
    refused = _permission_error(request, "void_receipts")
    if refused:
        return refused
    data = _body(request)
    if data is None:
        return JsonResponse({"error": "Invalid request."}, status=400)
    try:
        deduction = payments.void_deduction(deduction_id=deduction_id, reason=str(data.get("reason") or ""), user=request.user)
    except payments.PaymentError as exc:
        return _fail(exc)
    return _answer(deduction.reservation_id, request)


@require_http_methods(["POST"])
@audited("payment.send", "Payments", audit_describe.receipt_send)
def receipt_send_view(request, payment_id):
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    try:
        sent = payments.send_receipt_again(payment_id)
    except payments.PaymentError as exc:
        return _fail(exc)
    except Payment.DoesNotExist:
        return JsonResponse({"error": "That receipt was not found."}, status=404)
    if not sent:
        return JsonResponse({"error": "This booking has no website account, so there is nobody to send it to. Print it for the customer."}, status=409)
    return JsonResponse({"success": True})


# ---------------------------------------------------------------- the printed receipt
# Shown inside the Receipt window (an iframe on the SAME site), so it may be framed by this site and nobody else; the rest of the shop stays unframeable.
@xframe_options_sameorigin
@_require_admin_staff
def payment_receipt_print_view(request, payment_id):
    payment = Payment.objects.select_related("reservation__customer__profile").filter(pk=payment_id).first()
    if payment is None or not payment.receipt_number:
        raise Http404("No such receipt")
    # `?look=1` shows the paper without counting a print (the Receipts list preview); every other open counts: the first is the original.
    reprint = 0 if request.GET.get("look") else payments.mark_printed(payment.pk)
    payment.refresh_from_db()
    return render(request, "arabela_admin/receipt_print.html", {
        # `embed` = inside the Receipt preview window: just the paper, no toolbar.
        "payment": payment, "r": payment.snapshot, "reprint": reprint, "copy_label": "", "embed": bool(request.GET.get("embed")),
        "back_url": reverse("arabela_admin:payments") + "?open=" + str(payment.reservation_id),
    })


# The deposit statement: the fees and charges used the deposit exactly, so no money moved and no receipt was made.
@xframe_options_sameorigin
@_require_admin_staff
def payment_statement_view(request, pk):
    booking = (Reservation.objects.select_related("customer__profile").prefetch_related("items", "payments", "deductions", "receipt_records")
               .filter(pk=pk).first())
    if booking is None:
        raise Http404("No such booking")
    money = ledger.statement(booking)
    if not payments.statement_ready(booking, money):
        raise Http404("This booking has no deposit statement: its money has receipts, or is still to move.")
    return render(request, "arabela_admin/receipt_print.html", {
        "payment": SimpleNamespace(is_void=False, provider="", voided_at=None, voided_by_name="", void_reason=""),
        "r": payments.deposit_statement(booking, money), "reprint": 0, "copy_label": "", "embed": False,
        "back_url": reverse("arabela_admin:payments") + "?open=" + str(booking.pk),
    })


# ---------------------------------------------------------------- one booking's receipts (the Receipt preview window)
def _receipt_pill(payment):
    """The status pill of one receipt: Void, Deposit returned or Refund, Paid, or Partly paid (with what is still to pay at that moment)."""
    if payment.is_void:
        return {"kind": "void", "text": "Void"}
    if payment.direction == Payment.Direction.OUT:
        return {"kind": "returned", "text": "Refund" if payment.is_over_return else "Deposit returned"}
    try:
        balance = ledger.money((payment.snapshot or {}).get("balance_after") or "0")
    except Exception:       # noqa: BLE001 -- an odd snapshot must not break the window
        balance = ledger.ZERO
    if balance > 0:
        return {"kind": "partly", "text": f"Partly paid \u00b7 {ledger.peso(balance)} to pay"}
    return {"kind": "paid", "text": "Paid"}


def _receipt_item(payment):
    out = payment.direction == Payment.Direction.OUT
    label = ("Refund" if payment.is_over_return else "Deposit return") if out else payment.get_purpose_display()
    amount = ledger.money(payment.amount)
    base = reverse("arabela_admin:payment_receipt_print", args=[payment.pk])
    return {
        "id": payment.pk, "number": payment.receipt_number, "label": label, "direction": payment.direction,
        "signed": ("-" if out else "+") + ledger.peso(amount), "amount": f"{amount:.2f}", "method": payment.get_method_display(),
        "when": timezone.localtime(payment.paid_at).strftime("%b %d, %Y %I:%M %p").replace(" 0", " "), "by": payment.recorded_by_name or "",
        "void": payment.is_void, "pill": _receipt_pill(payment),
        # The preview shows the paper without counting a print; pressing Print Receipt opens the other address, which counts like the Payments page's Print.
        "lookUrl": base + "?look=1&embed=1", "printUrl": base + "?embed=1",
    }


def _slip_item(change):
    """A Gown Change Slip as one line of the Receipt window (a negative id: it can never be mistaken for a payment's)."""
    address = reverse("arabela_admin:payment_gown_slip", args=[change.pk])
    return {
        "id": -change.pk, "number": change.slip_number, "label": "Gown change", "direction": "Slip", "signed": "", "amount": "0.00",
        "method": "No money moved", "when": timezone.localtime(change.created_at).strftime("%b %d, %Y %I:%M %p").replace(" 0", " "),
        "by": change.changed_by_name, "byWord": "Changed by", "void": False, "pill": {"kind": "paid", "text": "Slip"},
        "lookUrl": address + "?embed=1", "printUrl": address + "?embed=1",
    }


@require_http_methods(["GET"])
def receipt_list_view(request, pk):
    """The receipts of one booking, newest first, for the Receipt preview window (any admin account that can open the page it is pressed on)."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    reservation = Reservation.objects.select_related("customer__profile").prefetch_related("payments").filter(pk=pk).first()
    if reservation is None:
        return JsonResponse({"error": "That booking was not found."}, status=404)
    dated = [(p.paid_at, _receipt_item(p)) for p in payments.printable_receipts(reservation)]
    if reservation.gown_changed:                      # the Gown Change Slips sit among the receipts (no money moved on them)
        dated += [(c.created_at, _slip_item(c)) for c in reservation.gown_changes.all()]
    receipts = [item for _when, item in sorted(dated, key=lambda pair: (pair[0], pair[1]["id"]), reverse=True)]
    return JsonResponse({"booking": {"id": reservation.pk, "code": reservation.reference_code, "customer": reservation.display_customer_name}, "receipts": receipts})


# ---------------------------------------------------------------- every receipt (owner)
def _chip(key, label, number, current, url, **extra):
    return {"key": key, "label": label, "n": number, "on": current == key, "url": url, **extra}


def _hidden(values, defaults, leave_out):
    """The filters a form carries along as hidden fields (every one but the field(s) the form itself is for)."""
    return [(name, value) for name, value in values.items() if name not in leave_out and value not in ("", None) and value != defaults.get(name)]


def _dates_buttons(values, defaults, start, end):
    """(which button is on, the ready-made addresses of All / Today / This month)."""
    days = lists.quick_dates()
    return lists.date_pick(start, end), [
        {"key": "all", "label": "All", "url": lists.link(values, defaults, **{"from": "", "to": ""})},
        {"key": "today", "label": "Today", "url": lists.link(values, defaults, **{"from": days["today"], "to": days["today"]})},
        {"key": "month", "label": "This month", "url": lists.link(values, defaults, **{"from": days["month_start"], "to": days["month_end"]})},
    ]


def _receipts_context(params):
    """Everything the All receipts tab (and its in-page answer) draws, worked out from ONE set of filters."""
    f = lists.receipt_filters(params)
    values, defaults = lists.receipt_values(f), lists.RECEIPT_DEFAULTS
    counts = lists.receipt_counts(f)
    rows = lists.receipt_rows(f).select_related("reservation__customer__profile")
    page = Paginator(rows.order_by("-paid_at", "-id"), lists.PER_PAGE).get_page(params.get("page"))
    for p in page:
        p.customer_name = p.reservation.display_customer_name
        p.group = dashboard_money.method_group(p.method)
        p.is_online_method = p.method in lists.ONLINE_METHODS
        p.out = p.direction == Payment.Direction.OUT
        p.what = ("Refund" if p.is_over_return else "Deposit returned") if p.out else p.get_purpose_display()
    link = lambda **changes: lists.link(values, defaults, **changes)       # noqa: E731 -- a button's address: these filters with a change
    cards, number = counts["cards"], counts["methods"]
    pick, dates = _dates_buttons(values, defaults, f.start, f.end)
    methods = [_chip("all", "All", number["all"], f.method, link(method="all"))]
    for group, key in lists.METHOD_KEYS.items():
        if group != "Other" or number[key] or f.method == key:
            methods.append(_chip(key, group, number[key], f.method, link(method=key)))
    status = [_chip("all", "All", counts["status"]["all"], f.status, link(status="all")),
              _chip("ok", "Not voided", counts["status"]["ok"], f.status, link(status="ok")),
              _chip("void", "Voided", counts["status"]["void"], f.status, link(status="void"), dot="pm-dot--settled")]
    return {
        "f": f, "receipts": page, "totals": cards,
        "card_links": {"all": link(kind="all"), "in": link(kind="all" if f.kind == "in" else "in"), "out": link(kind="all" if f.kind == "out" else "out")},
        "status_chips": status, "method_chips": methods, "date_buttons": dates, "date_pick": pick, "date_error": f.problem,
        "hidden_search": _hidden(values, defaults, ("q",)), "hidden_range": _hidden(values, defaults, ("from", "to")),
        "summary": lists.receipt_summary(f, page.paginator.count), "filtered": any(value not in ("", None) and value != defaults.get(name) for name, value in values.items()),
        "page_links": {"previous": link(page=page.previous_page_number()) if page.has_previous() else "",
                       "next": link(page=page.next_page_number()) if page.has_next() else ""},
    }


@_require_owner
def payment_receipts_view(request):
    context = _receipts_context(request.GET)
    if request.GET.get("part") == "list":
        return JsonResponse({"html": render_to_string("arabela_admin/partials/pay_receipts_region.html", context)})
    return render(request, "arabela_admin/payments.html", {
        "page": "payments", "mode": "receipts", **context,
        "is_owner": True, "can_void": True, "online_attention": online_attention_count(), "payment_provider": gateway.label(), "paymongo_mode": gateway.mode(),
        "paymongo_demo": gateway.is_demo(),
    })


# ---------------------------------------------------------------- payments made on PayMongo's page
ONLINE_PER_PAGE = 25
_CHIP = {                       # attempt status -> (the Payments page's chip colour, its words)
    PaymentAttempt.Status.CREATED: ("refund", "Waiting for payment"),
    PaymentAttempt.Status.PAID: ("refund", "Making the booking"),
    PaymentAttempt.Status.BOOKED: ("paid", "Booked"),
    PaymentAttempt.Status.REFUNDED: ("settled", "Sent back"),
    PaymentAttempt.Status.FLAGGED: ("balance", "Needs a look"),
    PaymentAttempt.Status.HANDLED: ("settled", "Handled"),
    PaymentAttempt.Status.EXPIRED: ("cancelled", "Not paid"),
    PaymentAttempt.Status.CANCELLED: ("cancelled", "Not paid"),
}


def online_attention_count():
    """How many online payments need a person (the tab's badge and the bell)."""
    return PaymentAttempt.objects.filter(PaymentAttempt.attention_filter()).count()


def _online_row(attempt, now):
    chip, words = _CHIP.get(attempt.status, ("settled", attempt.get_status_display()))
    attention = attempt.needs_a_look
    if attention:
        chip, words = "balance", ("Refund failed" if attempt.status == PaymentAttempt.Status.REFUNDED else "Needs a look")
    elif attempt.status == PaymentAttempt.Status.REFUNDED:
        words = "Sent back" if attempt.refund_status in ("succeeded", "") else f"Sent back ({attempt.refund_status})"
    elif attempt.status == PaymentAttempt.Status.CREATED and attempt.expires_at < now - online_checkout.SWEEP_GRACE:
        chip, words = "cancelled", "Not paid"
    attempt.chip, attempt.chip_words, attempt.attention = chip, words, attention
    attempt.kind_label = "Date change" if attempt.date_change_id else attempt.get_purpose_display()
    attempt.channel_label = gateway.CHANNEL_LABELS.get(attempt.channel, attempt.channel or "-")
    attempt.who = attempt.customer_name or (attempt.customer.get_username() if attempt.customer_id else "-")
    attempt.booking_code = attempt.reservation.reference_code if attempt.reservation_id else ""
    at_shop = attempt.source in (PaymentAttempt.Source.WALKIN, PaymentAttempt.Source.SHOP)
    attempt.staff_label = (attempt.payload or {}).get("staff_name", "") if at_shop else ""
    if not attention and attempt.status == PaymentAttempt.Status.BOOKED:
        if attempt.date_change_id:
            attempt.chip_words = "Dates changed"
        elif attempt.source == PaymentAttempt.Source.SHOP:
            attempt.chip_words = "Recorded"              # the booking existed already: the money was recorded on it
    elif not attention and attempt.date_change_id and attempt.status == PaymentAttempt.Status.PAID:
        attempt.chip_words = "Saving the new dates"
    attempt.can_refund = attempt.attention and attempt.refund_can_be_asked
    attempt.can_handle = attempt.attention
    return attempt


def _online_context(params, *, see_money):
    """Everything the Online payments tab (and its in-page answer) draws, worked out from ONE set of filters."""
    now = timezone.now()
    f = lists.online_filters(params)
    values, defaults = lists.online_values(f), lists.ONLINE_DEFAULTS
    counts = lists.online_counts(f, now)
    rows = lists.online_rows(f, now).select_related("reservation", "customer")
    page = Paginator(rows.order_by("-created_at", "-id"), lists.PER_PAGE).get_page(params.get("page"))
    for attempt in page:
        _online_row(attempt, now)
    link = lambda **changes: lists.link(values, defaults, **changes)       # noqa: E731
    state, by = counts["status"], counts["by"]
    pick, dates = _dates_buttons(values, defaults, f.start, f.end)
    chips = [_chip("all", "All", state["all"], f.show, link(show="all")),
             _chip("attention", "Needs a look", state["attention"], f.show, link(show="attention"), hot=bool(state["attention"]), dot="pm-dot--balance"),
             _chip("booked", "Booked", state["booked"], f.show, link(show="booked"), dot="pm-dot--paid"),
             _chip("waiting", "Waiting", state["waiting"], f.show, link(show="waiting"), dot="pm-dot--refund"),
             _chip("sent", "Sent back", state["sent"], f.show, link(show="sent"), dot="pm-dot--settled")]
    if state["handled"] or f.show == "handled":
        chips.append(_chip("handled", "Handled", state["handled"], f.show, link(show="handled"), dot="pm-dot--settled"))
    chips.append(_chip("notpaid", "Not paid", state["notpaid"], f.show, link(show="notpaid"), dot="pm-dot--cancelled"))
    methods = [_chip("all", "All", by["all"], f.by, link(by="all"))]
    for key, label in lists.CHANNEL_KEYS.items():
        methods.append(_chip(key, label, by[key], f.by, link(by=key)))
    if by["other"] or f.by == "other":
        methods.append(_chip("other", "Other", by["other"], f.by, link(by="other")))

    def card(key, label, number, money=None):
        """A card: a count (money=None), or the money, which only who may see earnings ("See rental income") gets; everyone else is told how many."""
        if money is None:
            shown = str(number)
        elif see_money:
            shown = f"₱{money}"
        else:
            shown = lists.plural(number, "payment")
        return {"key": key, "label": label, "value": shown, "long": len(shown) > 11, "on": f.show == key, "n": number,
                "url": link(show="all" if f.show == key else key)}

    return {
        "f": f, "attempts": page, "show": f.show, "q": f.q,
        "cards": [card("attention", "Needs a look", state["attention"]), card("booked", "Paid online", state["booked"], counts["paid_money"]),
                  card("sent", "Sent back", state["sent"], counts["back_money"])],
        "status_chips": chips, "method_chips": methods, "date_buttons": dates, "date_pick": pick, "date_error": f.problem,
        "hidden_search": _hidden(values, defaults, ("q",)), "hidden_range": _hidden(values, defaults, ("from", "to")),
        "summary": lists.online_summary(f, page.paginator.count), "nothing_needs_a_look": not state["attention"],
        "filtered": any(value not in ("", None) and value != defaults.get(name) for name, value in values.items()),
        "page_links": {"previous": link(page=page.previous_page_number()) if page.has_previous() else "",
                       "next": link(page=page.next_page_number()) if page.has_next() else ""},
    }


@_require_admin_staff
def payment_online_view(request):
    context = _online_context(request.GET, see_money=_can(request, "see_income"))
    context.update(is_owner=_is_owner(request), can_void=_can(request, "void_receipts"), can_return=_can(request, "return_money"),
                   payment_provider=gateway.label())
    if request.GET.get("part") == "list":
        return JsonResponse({"html": render_to_string("arabela_admin/partials/pay_online_region.html", context)})
    return render(request, "arabela_admin/payments.html", {
        "page": "payments", "mode": "online", **context, "online_attention": online_attention_count(),
        "paymongo_mode": gateway.mode(), "paymongo_demo": gateway.is_demo(),
    })


def _online_attempt(attempt_id):
    attempt = PaymentAttempt.objects.select_related("reservation", "customer").filter(pk=attempt_id).first()
    if attempt is None:
        raise Http404("That online payment was not found.")
    return attempt


@require_http_methods(["POST"])
@audited("payment.online_refund", "Payments", audit_describe.online_refund, sensitive=True)
def payment_online_refund_view(request, attempt_id):
    refused = _permission_error(request, "return_money")
    if refused:
        return refused
    attempt = _online_attempt(attempt_id)
    if not attempt.refund_can_be_asked or not attempt.needs_a_look:
        return JsonResponse({"error": "This payment can't be sent back from here. Refresh the page."}, status=409)
    data = _body(request) or {}
    reason = (str(data.get("reason") or "").strip() or "The shop sent it back.")[:200]
    result = online_checkout.refund_attempt(attempt.pk, f"The shop checked this payment: {reason}")
    if result.refund_id:
        return JsonResponse({"success": True, "message": "The money is on its way back to the customer."})
    return JsonResponse({"error": f"{gateway.label()} would not send it back right now. Try again later, or refund it in {gateway.label()}'s dashboard and press Mark as handled."}, status=502)


@require_http_methods(["POST"])
@audited("payment.online_handled", "Payments", audit_describe.online_handled, sensitive=True)
def payment_online_handled_view(request, attempt_id):
    refused = _permission_error(request, "void_receipts")
    if refused:
        return refused
    attempt = _online_attempt(attempt_id)
    data = _body(request)
    if data is None:
        return JsonResponse({"error": "Invalid request."}, status=400)
    note = str(data.get("note") or "").strip()
    if len(note) < 3:
        return JsonResponse({"error": "Please write what was done, so the record explains itself."}, status=400)
    who = payments.staff_display_name(request.user)
    updated = PaymentAttempt.objects.filter(pk=attempt.pk).filter(PaymentAttempt.attention_filter()).update(
        status=PaymentAttempt.Status.HANDLED, note=f"{who}: {note}"[:300], finished_at=timezone.now())
    if not updated:
        return JsonResponse({"error": "This payment no longer needs a look. Refresh the page."}, status=409)
    return JsonResponse({"success": True})


# ---------------------------------------------------------------- the overdue / date change fee setting (owner, on the profile page)
@require_http_methods(["POST"])
@audited("settings.late_fee", "Settings", audit_describe.late_fee_setting, sensitive=True, before=audit_describe.before_settings_late_fee)
def late_fee_setting_update_view(request):
    """Save the fee per gown per day, for overdue days and moved return days (whole pesos, 0 to 10,000). Owner only. It applies to NEW bookings: every booking keeps the rate it was
    made with."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    if not _is_owner(request):
        return JsonResponse({"error": "Only the owner can change the overdue and date change fee."}, status=403)
    data = _body(request)
    if data is None:
        return JsonResponse({"error": "Invalid request."}, status=400)
    amount = late_fee.clean(data.get("amount"))
    if amount is None:
        return JsonResponse({"error": f"Enter a whole number of pesos from {late_fee.MIN_PER_DAY} to {late_fee.MAX_PER_DAY:,}, like 200."}, status=400)
    shop = SiteSettings.load()
    shop.late_fee_per_day = amount
    shop.save(update_fields=["late_fee_per_day", "updated_at"])
    return JsonResponse({"success": True, "amount": amount, "is_default": amount == late_fee.DEFAULT_PER_DAY})
