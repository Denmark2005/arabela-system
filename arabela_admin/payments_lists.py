"""The Payments page's two lists that the SERVER filters and pages: All receipts and Online payments.

Both tabs work the same way. The buttons under the search box are real links whose address holds every filter (so Back, a refresh, a bookmark and an old
link keep working), the three cards, the number on every button and the list all come from ONE set of filters, so no number can contradict another, and
a button's own number counts what the other filters leave (like the status buttons of the Bookings tab).

This file holds only the rules (what a filter means, what is counted, how the links are written); payments_views.py draws the tabs.

  All receipts   q, kind (in / out), status (ok / void), method (cash gcash maya qrph other), from, to, page
  Online         q, show (attention booked waiting sent handled notpaid; no value = all), by (gcash paymaya qrph other), from, to, page
"""
from datetime import datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from urllib.parse import urlencode

from django.db.models import Count, Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone

from gowns import online_checkout
from reservations import gateway, ledger
from reservations.models import Payment, PaymentAttempt

from . import dashboard_money, rental_report

PER_PAGE = 25
M = Payment.Method
ONLINE_METHODS = frozenset({M.ONLINE_GCASH, M.PM_GCASH, M.PM_MAYA, M.PM_QRPH, M.PM_OTHER})


# ---------------------------------------------------------------- dates and links (both tabs)
def read_dates(params):
    """(From as typed, To as typed, From, To, the problem in words). A date that is not a date clears both, a To before the From is a problem."""
    start, end = (params.get("from") or "").strip(), (params.get("to") or "").strip()
    try:
        first = datetime.strptime(start, "%Y-%m-%d").date() if start else None
        last = datetime.strptime(end, "%Y-%m-%d").date() if end else None
    except ValueError:
        start = end = ""
        first = last = None
    problem = "The To date can't be before the From date." if first and last and last < first else ""
    return start, end, first, last, problem


def in_dates(rows, field, first, last, problem):
    """`rows` whose `field` falls on or between the two days (shop time); nothing at all while the dates are wrong."""
    if problem:
        return rows.none()
    zone = timezone.get_current_timezone()
    if first:
        rows = rows.filter(**{f"{field}__gte": timezone.make_aware(datetime.combine(first, time.min), zone)})
    if last:
        rows = rows.filter(**{f"{field}__lt": timezone.make_aware(datetime.combine(last + timedelta(days=1), time.min), zone)})
    return rows


def quick_dates(today=None):
    """The days behind the Today and This month buttons, as YYYY-MM-DD."""
    today = today or timezone.localdate()
    month_end = (today.replace(day=1) + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    return {"today": today.isoformat(), "month_start": today.replace(day=1).isoformat(), "month_end": month_end.isoformat()}


def date_pick(start, end, today=None):
    """Which Dates button is on: all, today, month or range."""
    if not start and not end:
        return "all"
    days = quick_dates(today)
    if start == end == days["today"]:
        return "today"
    if start == days["month_start"] and end == days["month_end"]:
        return "month"
    return "range"


def date_words(first, last):
    """'Dec 1 to Dec 4, 2026' / 'Dec 4, 2026' / 'from Dec 1, 2026' / 'until Dec 4, 2026' ('' when no dates are chosen)."""
    if first and last:
        return rental_report.span_text(first, last)
    if first:
        return "from " + rental_report.short_day(first)
    if last:
        return "until " + rental_report.short_day(last)
    return ""


def link(values, defaults, **changes):
    """The address of a button: the filters as they are now with `changes` put over them, without the ones that say nothing, back on page 1."""
    merged = {**values, **changes}
    pairs = [(name, value) for name, value in merged.items() if value not in ("", None) and value != defaults.get(name)]
    return "?" + urlencode(pairs)


def plural(count, word):
    return f"{count} {word}" + ("" if count == 1 else "s")


# ---------------------------------------------------------------- All receipts
RECEIPT_DEFAULTS = {"kind": "all", "status": "all", "method": "all"}
METHOD_KEYS = {"Cash": "cash", "GCash": "gcash", "Maya": "maya", "QR Ph": "qrph", "Other": "other"}
KEY_GROUPS = {key: group for group, key in METHOD_KEYS.items()}


def receipt_filters(params):
    start, end, first, last, problem = read_dates(params)
    kind, status, method = params.get("kind"), params.get("status"), params.get("method")
    return SimpleNamespace(
        q=(params.get("q") or "").strip(),
        kind=kind if kind in ("in", "out") else "all",
        status=status if status in ("ok", "void") else "all",
        method=method if method in KEY_GROUPS else "all",
        start=start, end=end, first=first, last=last, problem=problem)


def receipt_values(f):
    """The filters as they sit in the address."""
    return {"q": f.q, "kind": f.kind, "status": f.status, "method": f.method, "from": f.start, "to": f.end}


def by_method(rows, group):
    """The receipts paid in one way (Cash, GCash, Maya, QR Ph, or Other: any way not named). Online GCash counts as GCash."""
    if group == "Other":
        return rows.exclude(method__in=dashboard_money.known_methods())
    return rows.filter(method__in=dashboard_money.methods_of(group))


def receipt_rows(f, skip=()):
    """Every receipt the filters allow, leaving out the filters named in `skip` (a button's own number counts what the OTHER filters leave)."""
    rows = Payment.objects.filter(is_legacy=False, receipt_number__isnull=False)
    if f.q and "q" not in skip:
        q = f.q
        # The name on the booking and the name the customer's profile shows now (what the list prints).
        rows = rows.filter(Q(receipt_number__icontains=q) | Q(reservation__reference_code__icontains=q) | Q(reservation__customer_name__icontains=q) |
                           Q(reservation__customer__profile__display_name__icontains=q) |
                           Q(reference__icontains=q.replace(" ", "")) | Q(recorded_by_name__icontains=q))
    if f.kind != "all" and "kind" not in skip:
        rows = rows.filter(direction=Payment.Direction.IN if f.kind == "in" else Payment.Direction.OUT)
    if "status" not in skip:
        if f.status == "void":
            rows = rows.filter(status=Payment.Status.VOID)
        elif f.status == "ok":
            rows = rows.filter(status=Payment.Status.RECORDED)
    if f.method != "all" and "method" not in skip:
        rows = by_method(rows, KEY_GROUPS[f.method])
    if "dates" not in skip:
        rows = in_dates(rows, "paid_at", f.first, f.last, f.problem)
    return rows


def receipt_counts(f):
    """What the cards and the buttons show.

    cards      count (receipts in the list, voided ones included), voided (how many of them), received and returned (money; voided receipts are never
               counted). The cards follow every filter but the Type one, so picking Received does not empty Returned.
    status     all / ok / void: how many each button holds.
    methods    all and each way of paying."""
    zero = ledger.ZERO
    received = returned = zero
    shown = voided = 0
    for line in receipt_rows(f, skip=("kind",)).order_by().values("direction", "status").annotate(total=Sum("amount"), number=Count("id")):
        outgoing = line["direction"] == Payment.Direction.OUT
        if f.kind == "all" or (f.kind == "out") == outgoing:
            shown += line["number"]
            if line["status"] == Payment.Status.VOID:
                voided += line["number"]
        if line["status"] == Payment.Status.VOID:
            continue
        if outgoing:
            returned += ledger.money(line["total"])
        else:
            received += ledger.money(line["total"])
    status = {"all": 0, "ok": 0, "void": 0}
    for line in receipt_rows(f, skip=("status",)).order_by().values("status").annotate(number=Count("id")):
        status["all"] += line["number"]
        status["void" if line["status"] == Payment.Status.VOID else "ok"] += line["number"]
    methods = {"all": 0, **{key: 0 for key in KEY_GROUPS}}
    for line in receipt_rows(f, skip=("method",)).order_by().values("method").annotate(number=Count("id")):
        methods["all"] += line["number"]
        methods[METHOD_KEYS[dashboard_money.method_group(line["method"])]] += line["number"]
    return {"cards": {"count": shown, "voided": voided, "received": f"{received:,.2f}", "returned": f"{returned:,.2f}"}, "status": status, "methods": methods}


def receipt_summary(f, count):
    """The line above the list: what is on screen, in words."""
    parts = [plural(count, "receipt")]
    parts.append({"in": "Payments received", "out": "Money returned"}.get(f.kind, ""))
    parts.append({"ok": "Not voided", "void": "Voided"}.get(f.status, ""))
    parts.append(KEY_GROUPS.get(f.method, "") and ("Paid by " + KEY_GROUPS[f.method]))
    parts.append((f.q and f"matching “{f.q}”") or "")
    parts.append(date_words(f.first, f.last) and ("paid " + date_words(f.first, f.last)))
    return " · ".join(part for part in parts if part)


# ---------------------------------------------------------------- Online payments
ONLINE_DEFAULTS = {"show": "all", "by": "all"}
ONLINE_STATES = ("attention", "booked", "waiting", "sent", "handled", "notpaid")
CHANNEL_KEYS = {key: label for key, label in gateway.CHANNEL_LABELS.items()}        # gcash, paymaya, qrph


def online_filters(params):
    start, end, first, last, problem = read_dates(params)
    show, by = params.get("show"), params.get("by")
    return SimpleNamespace(
        q=(params.get("q") or "").strip(),
        show=show if show in ONLINE_STATES else "all",
        by=by if by in (*CHANNEL_KEYS, "other") else "all",
        start=start, end=end, first=first, last=last, problem=problem)


def online_values(f):
    return {"q": f.q, "show": f.show, "by": f.by, "from": f.start, "to": f.end}


def state_filter(state, now):
    """The attempts in one group of the status buttons, as a query filter. Every attempt is in exactly one group (a test keeps that true), the same
    way payments_views._online_row words its chip."""
    attention = PaymentAttempt.attention_filter(now)
    S = PaymentAttempt.Status
    stale = Q(status=S.CREATED, expires_at__lt=now - online_checkout.SWEEP_GRACE)       # a checkout nobody paid, shown as "Not paid"
    if state == "attention":
        return attention
    if state == "booked":
        return Q(status=S.BOOKED)
    if state == "waiting":
        return (Q(status=S.CREATED) & ~stale | Q(status=S.PAID)) & ~attention
    if state == "sent":
        return Q(status=S.REFUNDED) & ~attention
    if state == "handled":
        return Q(status=S.HANDLED)
    return Q(status__in=[S.EXPIRED, S.CANCELLED]) | stale                               # notpaid


def online_rows(f, now, skip=()):
    rows = PaymentAttempt.objects.all()
    if f.q and "q" not in skip:
        q = f.q
        rows = rows.filter(Q(customer_name__icontains=q) | Q(reservation__reference_code__icontains=q) | Q(provider_payment_id__icontains=q)
                           | Q(session_id__icontains=q) | Q(token__startswith=q) | Q(note__icontains=q))
    if f.show != "all" and "show" not in skip:
        rows = rows.filter(state_filter(f.show, now))
    if f.by != "all" and "by" not in skip:
        rows = rows.exclude(channel__in=CHANNEL_KEYS) if f.by == "other" else rows.filter(channel=f.by)
    if "dates" not in skip:
        rows = in_dates(rows, "created_at", f.first, f.last, f.problem)
    return rows


def online_counts(f, now):
    """The cards and the buttons: how many attempts each status button holds (and, for the cards, the money paid online that became a booking and the
    money sent back), and how many each way of paying holds."""
    conditions = {state: state_filter(state, now) for state in ONLINE_STATES}
    sums = online_rows(f, now, skip=("show",)).aggregate(
        all=Count("id"), **{state: Count("id", filter=condition) for state, condition in conditions.items()},
        paid_money=Sum(Coalesce("paid_amount", "amount"), filter=conditions["booked"]),
        back_money=Sum(Coalesce("refund_amount", "paid_amount", "amount"), filter=conditions["sent"]))
    by = {"all": 0, "other": 0, **{key: 0 for key in CHANNEL_KEYS}}
    for line in online_rows(f, now, skip=("by",)).order_by().values("channel").annotate(number=Count("id")):
        by["all"] += line["number"]
        by[line["channel"] if line["channel"] in CHANNEL_KEYS else "other"] += line["number"]
    zero = Decimal("0")
    return {
        "status": {"all": sums["all"], **{state: sums[state] for state in ONLINE_STATES}},
        "paid_money": f"{ledger.money(sums['paid_money'] or zero):,.2f}", "back_money": f"{ledger.money(sums['back_money'] or zero):,.2f}",
        "by": by,
    }


def online_summary(f, count):
    words = {"attention": "Needs a look", "booked": "Booked", "waiting": "Waiting", "sent": "Sent back", "handled": "Handled", "notpaid": "Not paid"}
    parts = [plural(count, "online payment"), words.get(f.show, ""), CHANNEL_KEYS.get(f.by, "") or ("Other" if f.by == "other" else ""),
             (f.q and f"matching “{f.q}”") or "", date_words(f.first, f.last)]
    return " · ".join(part for part in parts if part)
