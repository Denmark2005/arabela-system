"""What the Dashboard says about money and today's work. Everything is READ from the payments ledger and the bookings (nothing is stored), so it can never
disagree with the pages it links to.

  latest_transactions()   the newest movements of money (received, extra charge, deposit handed back), of any dates or of the ones asked for, each with how it
                          was paid, who paid, the rental and the amount
  day_transactions(day)   every movement of money of one day with its totals (Active Reservations: "Paid")
  day_bookings(day)       the bookings made on one day, and the ones with money that day
  shop_today(today)       three small counts: bookings made today, pick-ups in the next 2 days that still owe money, and what needs a look (overdue gowns, online payments)
  alerts(shop_today)      the warning line under the greeting: pick-ups that still owe money and online payments (late bookings have their own box)
  income_figures(...)     Rental Income of some dates: the gown rental paid then, and the fees and deductions the shop kept (never the security deposits)
  greeting(hour)          "Good morning" / "Good afternoon" / "Good evening" for an hour of the shop's clock
"""
from datetime import datetime, time, timedelta

from django.db.models import Prefetch
from django.urls import reverse
from django.utils import timezone

from reservations import cancellation, ledger
from reservations.models import Payment, PaymentAttempt, Reservation, ReservationItem, ReservationStatusEvent

LATEST = 5
PICKUP_DAYS = 2             # "pick-ups with a balance" looks at today and the next 2 days
LIVE_STATUSES = (Reservation.Status.CONFIRMED, Reservation.Status.ACTIVE, Reservation.Status.OVERDUE, Reservation.Status.RETURNED)
CORE_PURPOSES = (Payment.Purpose.DEPOSIT, Payment.Purpose.FULL, Payment.Purpose.BALANCE)

M = Payment.Method
# "Money by method": every way a payment can be made, under the name people count it by ("Other": an old booking's money, or an unknown online way).
METHOD_GROUPS = ("Cash", "GCash", "Maya", "QR Ph", "Other")
_METHOD_GROUP = {M.CASH: "Cash", M.GCASH: "GCash", M.ONLINE_GCASH: "GCash", M.PM_GCASH: "GCash", M.PM_MAYA: "Maya", M.PM_QRPH: "QR Ph"}
CANCEL_LABELS = (cancellation.CUSTOMER_CANCEL_LABEL, cancellation.SHOP_CANCEL_LABEL)     # the history line a cancelled booking carries


def method_group(method):
    return _METHOD_GROUP.get(method, "Other")


def methods_of(group):
    """The stored payment methods that make up one group (GCash: GCash, GCash online, PayMongo GCash)."""
    return [method for method, name in _METHOD_GROUP.items() if name == group]


def known_methods():
    """Every stored payment method that belongs to a named group; whatever else is paid with is "Other"."""
    return list(_METHOD_GROUP)


def returned_split(statement):
    """(security deposit, extra money): of the money handed back besides gown rental, how much was the deposit and how much was extra money
    going back -- an extra charge that is no longer owed, or money held from a gown change (counted first, before the deposit is touched)."""
    back = max(statement.refunded - statement.rental_returned, ledger.ZERO)
    extra = min(back, statement.extra_credit + statement.change_held - statement.held_used)
    return back - extra, extra


def cancel_events():
    """The prefetch cancelled_on() reads."""
    return Prefetch("status_events", queryset=ReservationStatusEvent.objects.filter(label__in=CANCEL_LABELS).order_by("occurred_at", "id"),
                    to_attr="cancel_lines")


def cancelled_on(reservation):
    """The day a cancelled booking was cancelled (its history line; an old one without it: the day it last changed)."""
    lines = getattr(reservation, "cancel_lines", None)
    if lines is None:
        lines = list(reservation.status_events.filter(label__in=CANCEL_LABELS).order_by("occurred_at", "id"))
    return timezone.localtime(lines[0].occurred_at if lines else reservation.updated_at).date()


def payment_days(reservation):
    """The days money moved on this booking (the same payments money_between adds up), as sorted ISO days."""
    return sorted({timezone.localtime(row["paid_at"]).date().isoformat() for row in _money_rows(reservation)})


# How a payment was made, as a name and a colour class (the page's CSS knows gcash / maya / qrph / cash / other). Names only, no logos.
_METHOD_BADGE = {
    M.CASH: ("Cash", "cash"),
    M.GCASH: ("GCash", "gcash"), M.ONLINE_GCASH: ("GCash", "gcash"), M.PM_GCASH: ("GCash", "gcash"),
    M.PM_MAYA: ("Maya", "maya"), M.PM_QRPH: ("QR Ph", "qrph"), M.PM_OTHER: ("Online", "other"), M.OLD: ("Earlier", "other"),
}


def _kind(payment):
    """(what happened, the purpose in small words)."""
    if payment.direction == Payment.Direction.OUT:
        return "Refund" if payment.is_over_return else "Deposit returned", ""
    if payment.purpose == Payment.Purpose.EXTRA:
        return "Extra charge received", ""
    return "Payment received", payment.get_purpose_display()


def _rental(reservation):
    """(the gown(s) in words, the rental dates in words) of one booking, from its prefetched gowns; a gown the shop cancelled is left out unless it is all there is."""
    items = list(reservation.items.all())
    live = [i for i in items if i.stage != ReservationItem.Stage.CANCELLED] or items
    if not live:
        return "", ""
    gown = live[0].gown_name + (f" + {len(live) - 1} more" if len(live) > 1 else "")
    first, last = min(i.rental_date for i in live), max(i.return_date for i in live)
    if first == last:
        dates = f"{first:%b} {first.day}, {first.year}"
    elif first.year == last.year:
        dates = f"{first:%b} {first.day} - {last:%b} {last.day}, {last.year}"
    else:
        dates = f"{first:%b} {first.day}, {first.year} - {last:%b} {last.day}, {last.year}"
    return gown, dates


def _transaction_rows():
    """The payments the shop recorded, newest first. Rows from before the Payments page (is_legacy) are left out: they have no receipt and no
    real date of their own."""
    return (
        Payment.objects.filter(is_legacy=False)
        .select_related("reservation__customer__profile")
        .prefetch_related("reservation__items")
        .order_by("-paid_at", "-id")
    )


def _transaction_row(p):
    """One payment as the lists show it."""
    reservation = p.reservation
    when = timezone.localtime(p.paid_at)
    what, purpose = _kind(p)
    method, method_kind = _METHOD_BADGE.get(p.method, (p.get_method_display(), "other"))
    gown, dates = _rental(reservation)
    is_out = p.direction == Payment.Direction.OUT
    return {
        "id": p.pk, "booking_id": reservation.pk, "code": reservation.reference_code, "customer": reservation.display_customer_name,
        "day": f"{when:%b} {when.day}, {when.year}", "time": f"{when:%I:%M %p}".lstrip("0"),
        "what": what, "purpose": purpose, "method": method, "method_kind": method_kind,
        "gown": gown, "dates": dates,
        "amount": f"{ledger.money(p.amount):,.2f}", "sign": "-" if is_out else "+", "is_out": is_out,
        "void": p.is_void, "status": "Void" if p.is_void else "Success",
        # A practice or test payment never moved real money (the online payment writes it in the note); it is marked so nobody counts it.
        "test": "TEST PAYMENT" in (p.note or ""),
        "receipt": p.receipt_number or "",
    }


def _plain_amount(amount):
    """"1,500", or "1,500.50" when there are centavos (the way the booking lines write money)."""
    return f"{amount:,.0f}" if amount == amount.to_integral_value() else f"{amount:,.2f}"


def booking_money_days(payments):
    """For Active Reservations' "Paid" button: the days ONE booking had money, newest first, each with the words under the customer's name:
    [{"day", "at": the latest moment of that day, "lines": [{"text": "Paid Nov 29 · ₱1,500", "how": "Cash · 3:10 PM", "out": False}]}]. What
    came in and what was handed back are separate lines.
    The same payments the day's totals count: cancelled receipts and rows from before the Payments page are left out."""
    days = {}
    for p in payments:
        if p.is_void or p.is_legacy:
            continue
        when = timezone.localtime(p.paid_at)
        days.setdefault(when.date(), {}).setdefault(p.direction == Payment.Direction.OUT, []).append((when, p))
    out = []
    this_year = timezone.localdate().year
    for day in sorted(days, reverse=True):
        named = f"{day:%b} {day.day}" + (f", {day.year}" if day.year != this_year else "")
        lines = []
        for is_out in (False, True):
            rows = sorted(days[day].get(is_out, []), key=lambda row: row[0])
            if not rows:
                continue
            total = sum((ledger.money(p.amount) for _, p in rows), ledger.ZERO)
            methods = dict.fromkeys(_METHOD_BADGE.get(p.method, (p.get_method_display(), ""))[0] for _, p in rows)      # each name once, in order
            last = f"{len(rows)} payments" if len(rows) > 1 else f"{rows[0][0]:%I:%M %p}".lstrip("0")
            lines.append({"out": is_out, "text": f"{'Handed back' if is_out else 'Paid'} {named} · ₱{_plain_amount(total)}", "how": f"{', '.join(methods)} · {last}"})
        latest = max(when for rows in days[day].values() for when, _ in rows)
        out.append({"day": day, "at": f"{latest:%Y-%m-%dT%H:%M:%S}", "lines": lines})
    return out


def latest_transactions(limit=LATEST, within=None):
    """The newest `limit` payments the shop recorded (a voided one stays in the list, marked Void), newest first; `within`: a Q narrowing them to some dates."""
    rows = _transaction_rows() if within is None else _transaction_rows().filter(within)
    return [_transaction_row(p) for p in rows[:limit]]


def _day_span(day):
    """The first moment of one day on the shop's own clock, and of the next."""
    start = timezone.make_aware(datetime.combine(day, time.min), timezone.get_current_timezone())
    return start, start + timedelta(days=1)


def day_bookings(day):
    """{"booked": the bookings made on that day, "paid": the bookings with money that day} -- the same payments day_transactions counts."""
    start, end = _day_span(day)
    money = Payment.objects.filter(is_legacy=False, status=Payment.Status.RECORDED, paid_at__gte=start, paid_at__lt=end)
    return {
        "booked": Reservation.objects.filter(created_at__gte=start, created_at__lt=end),
        "paid": Reservation.objects.filter(pk__in=money.values("reservation_id")),
    }


def day_transactions(day):
    """Every payment recorded on one day of the shop's own clock, newest first -- whatever stage its booking is at -- and what they add up to:
    {"rows", "count", "received", "returned", "net", "methods"} (amounts as text). A voided one is listed and counted nowhere."""
    start, end = _day_span(day)
    rows, count = [], 0
    received = returned = ledger.ZERO
    by_method = {name: ledger.ZERO for name in METHOD_GROUPS}
    for p in _transaction_rows().filter(paid_at__gte=start, paid_at__lt=end):
        rows.append(_transaction_row(p))
        if p.is_void:
            continue
        count += 1
        amount = ledger.money(p.amount)
        if p.direction == Payment.Direction.OUT:
            returned += amount
            by_method[method_group(p.method)] -= amount
        else:
            received += amount
            by_method[method_group(p.method)] += amount
    return {"rows": rows, "count": count, "received": f"{received:,.2f}", "returned": f"{returned:,.2f}", "net": f"{received - returned:,.2f}",
            "methods": method_lines(by_method)}


def shop_today(today):
    """{"new_bookings", "pickups_owing", "late_gowns", "online_attention", "needs_look"}."""
    new_bookings = Reservation.objects.filter(status__in=LIVE_STATUSES, created_at__date=today).count()

    # Bookings with a gown still waiting to go out in the next few days whose balance is not paid yet (collected at the counter).
    soon = today + timedelta(days=PICKUP_DAYS)
    waiting = (
        Reservation.objects.filter(
            status__in=(Reservation.Status.CONFIRMED, Reservation.Status.ACTIVE, Reservation.Status.OVERDUE),
            items__stage=ReservationItem.Stage.PICKUP, items__rental_date__gte=today, items__rental_date__lte=soon,
        )
        .distinct()
        .prefetch_related("items", "payments", "deductions", "receipt_records")
    )
    pickups_owing = sum(1 for r in waiting if ledger.statement(r, today).balance_due > 0)

    late_gowns = ReservationItem.objects.filter(
        reservation__status__in=(Reservation.Status.CONFIRMED, Reservation.Status.ACTIVE, Reservation.Status.OVERDUE),
        stage__in=ledger.OUT_STAGES, return_date__lt=today,
    ).count()
    online_attention = PaymentAttempt.objects.filter(PaymentAttempt.attention_filter()).count()
    return {
        "new_bookings": new_bookings, "pickups_owing": pickups_owing, "late_gowns": late_gowns, "online_attention": online_attention,
        "needs_look": late_gowns + online_attention,
    }


def alerts(shop_today):
    """The warning line under the greeting, as [{"text", "url"}]: one piece per thing that needs a person, nothing when nothing does. Each piece opens the
    page with the details. Overdue bookings are not here: the Dashboard's "Overdue" box counts them (arabela_admin/dashboard_today.py)."""
    if not shop_today:
        return []
    out = []
    owing = shop_today.get("pickups_owing") or 0
    if owing:
        out.append({"text": f"{owing} pick-up{'s' if owing != 1 else ''} in the next {PICKUP_DAYS} days still {'have' if owing != 1 else 'has'} a balance",
                    "url": reverse("arabela_admin:payments")})
    online = shop_today.get("online_attention") or 0
    if online:
        out.append({"text": f"{online} online payment{'s need' if online != 1 else ' needs'} a look", "url": reverse("arabela_admin:payment_online")})
    return out


def greeting(hour):
    """For an hour (0-23) of the shop's own clock: "Good morning" from 5:00, "Good afternoon" from 12:00, "Good evening" from 18:00 (and through the night).
    The page's own script uses the same three steps, so the words change by themselves while the page stays open."""
    if 5 <= hour < 12:
        return "Good morning"
    if 12 <= hour < 18:
        return "Good afternoon"
    return "Good evening"


def _money_rows(reservation):
    """The booking's payments, oldest first: the same money ledger.statement adds up (the recorded payments that are not voided; for an old booking that
    has none, the ones ledger.legacy_rows derives from what it carries). Each is {"direction", "purpose", "amount", "paid_at", "method",
    "payment" (the stored Payment, or None for an old one), "over" (the part of a deposit payment that paid booked days over the deposit),
    "rental_back" (money handed back: the part of it that is gown rental)}."""
    stored = sorted(reservation.payments.all(), key=lambda p: (p.paid_at, p.pk))
    if stored:
        return [{"direction": p.direction, "purpose": p.purpose, "amount": ledger.money(p.amount), "paid_at": p.paid_at, "method": p.method, "payment": p,
                 "over": ledger.money(p.extra_part) if p.direction == Payment.Direction.IN and p.purpose in CORE_PURPOSES else ledger.ZERO,
                 "rental_back": ledger.money(p.rental_part) if p.direction == Payment.Direction.OUT else ledger.ZERO}
                for p in stored if not p.is_void]
    rows = ledger.legacy_rows(reservation)
    return [{"direction": r["direction"], "purpose": r["purpose"], "amount": ledger.money(r["amount"]), "paid_at": r["paid_at"], "method": r["method"], "payment": None,
             "over": ledger.ZERO, "rental_back": ledger.ZERO}
            for r in sorted(rows, key=lambda r: r["paid_at"])]


def money_between(start=None, end=None, today=None, reservations=None):
    """The money of every tracked booking between two days (both counted; None = no limit), by the day it was PAID. The Dashboard's month and the
    Reservation Report both come from here, so they can never disagree. The security deposits are never income: a deposit is the customer's money and
    goes back to them, until a fee or a deduction keeps part of it.

      income      the gown-rental part of every payment received. A payment covers the deposit first and then the rental (the rule of the Payments
                  page, reservations/ledger.py), so a "Paid in full" counts only its rental part and a deposit-only payment counts nothing.
                  Rental given back (a cancelled booking or gown) comes off on the day it is returned.
      by_booking  {booking id: its income}, for the bookings that income came from (or was given back to).
      rental_back the rental given back in these days.
      kept        the fees and deductions the shop kept: what they took out of the deposit of a booking whose last gown came back in these days (only
                  then are the fees final), plus an extra charge paid on top of a deposit in these days (less any part the fees no longer ask for,
                  which goes back to the customer: ledger.extra_credit).
      collected   the security-deposit part of the payments received.
      returned    the money handed back besides rental, split into returned_deposit and returned_extra (returned_split).
      kept_cancelled  the security deposits kept from bookings cancelled in these days (not given back by the owner).
      by_method   {method group: money received less money handed back, deposits included}: what to count in the cash drawer and the e-wallets.
      payments    every payment in these days, oldest first: {"reservation", "row" (see _money_rows), "day", "rental", "deposit", "extra", "other"}
                  ("other" = money paid beyond what the booking asks, e.g. for a gown cancelled afterwards). Each also says what it added to the
                  other totals: "kept" (an extra charge the shop keeps), "back_deposit" and "back_extra" (money handed back).
      deposit_kept    [{"reservation", "day", "amount", "statement"}] the part of "kept" that came out of a security deposit.
      cancel_kept     [{"reservation", "day", "amount", "statement"}] what "kept_cancelled" is made of.

    Only bookings whose money is tracked count (approved, running, finished, or cancelled after approval), like everywhere else. Amounts are Decimals.
    `reservations`: bookings the caller already loaded the same way (the Payments page: money_views.tracked_bookings), so they are not read twice."""
    today = today or timezone.localdate()

    def inside(day):
        return day is not None and (start is None or day >= start) and (end is None or day <= end)

    zero = ledger.ZERO
    income = kept = collected = returned = rental_back = zero
    returned_deposit = returned_extra = kept_cancelled = zero
    by_method = {name: zero for name in METHOD_GROUPS}
    by_booking, payments = {}, []
    deposit_kept, cancel_kept = [], []
    candidates = reservations if reservations is not None else (
        Reservation.objects.filter(status__in=LIVE_STATUSES + (Reservation.Status.CANCELLED,))
        .select_related("customer__profile")
        .prefetch_related("items", "payments", "deductions", "receipt_records", cancel_events())
    )
    for reservation in candidates:
        if not ledger.counts_as_tracked(reservation):
            continue
        deposit_due, rental_due = ledger.money(reservation.security_deposit), ledger.rental_due(reservation)
        received = earned = zero
        rows = _money_rows(reservation)
        statement = ledger.statement(reservation, today)
        # The part of the extra charges that goes back with the deposit (dates moved back after it was paid), taken off the latest ones first.
        give_back, not_kept = statement.extra_credit, {}
        for index in reversed(range(len(rows))):
            paid_extra = rows[index]["amount"] if rows[index]["purpose"] == Payment.Purpose.EXTRA else rows[index]["over"]
            if give_back > 0 and rows[index]["direction"] == Payment.Direction.IN and paid_extra > 0:
                not_kept[index] = min(paid_extra, give_back)
                give_back -= not_kept[index]
        # extra money going back (an extra charge, money held from a gown change) is counted before the deposit (returned_split)
        extra_to_return = statement.extra_credit + statement.change_held - statement.held_used
        for index, row in enumerate(rows):
            day = timezone.localtime(row["paid_at"]).date()
            amount = row["amount"]
            parts = {"rental": zero, "deposit": zero, "extra": zero, "other": zero, "kept": zero, "back_deposit": zero, "back_extra": zero}
            if inside(day):
                sign = 1 if row["direction"] == Payment.Direction.IN else -1
                by_method[method_group(row["method"])] += sign * amount
            if row["direction"] != Payment.Direction.IN:
                back = row["rental_back"]
                parts["rental"] = -back
                extra_part = min(amount - back, extra_to_return)
                extra_to_return -= extra_part
                parts["back_extra"], parts["back_deposit"] = extra_part, amount - back - extra_part
                if inside(day):
                    returned += amount - back
                    returned_extra += extra_part
                    returned_deposit += amount - back - extra_part
                    rental_back += back
                    earned -= back
            elif row["purpose"] == Payment.Purpose.EXTRA:
                parts["extra"] = amount
                parts["kept"] = amount - not_kept.get(index, zero)
                if inside(day):
                    kept += parts["kept"]
            elif row["purpose"] in CORE_PURPOSES:
                deposit_before = min(received, deposit_due)
                rental_before = min(max(received - deposit_due, zero), rental_due)
                core = amount - row["over"]                  # without the booked days over the deposit paid in the same payment
                received += core
                parts["deposit"] = min(received, deposit_due) - deposit_before
                parts["rental"] = min(max(received - deposit_due, zero), rental_due) - rental_before
                parts["extra"] = row["over"]
                parts["other"] = core - parts["deposit"] - parts["rental"]
                parts["kept"] = row["over"] - not_kept.get(index, zero)
                if inside(day):
                    earned += parts["rental"]
                    collected += parts["deposit"]
                    kept += parts["kept"]
            else:
                parts["other"] = amount
            if inside(day):
                payments.append({"reservation": reservation, "row": row, "day": day, **parts})
        if earned != 0:
            income += earned
            by_booking[reservation.pk] = earned
        used = statement.deposit_used + statement.held_used       # what the fees took out of the deposit (and out of held gown change money)
        if statement.all_returned and used > 0:
            back = [i.returned_on for i in reservation.items.all() if i.stage == ReservationItem.Stage.RETURNED and i.returned_on]
            if back and inside(max(back)):
                kept += used
                deposit_kept.append({"reservation": reservation, "day": max(back), "amount": used, "statement": statement})
        # A cancelled booking keeps its security deposit (unless the owner gives all or part of it back): the shop's money from the day it
        # was cancelled.
        if statement.cancelled and inside(cancelled_on(reservation)):
            held_back = max(statement.deposit_paid - max(returned_split(statement)[0], statement.deposit_return), zero)
            kept_cancelled += held_back
            if held_back > 0:
                cancel_kept.append({"reservation": reservation, "day": cancelled_on(reservation), "amount": held_back, "statement": statement})
    payments.sort(key=lambda p: (p["row"]["paid_at"], p["row"]["payment"].pk if p["row"]["payment"] is not None else 0, p["reservation"].pk))
    return {"income": income, "by_booking": by_booking, "kept": kept, "collected": collected, "returned": returned, "rental_back": rental_back,
            "returned_deposit": returned_deposit, "returned_extra": returned_extra, "kept_cancelled": kept_cancelled, "by_method": by_method,
            "payments": payments, "deposit_kept": deposit_kept, "cancel_kept": cancel_kept}


def method_lines(by_method):
    """[(name, "1,500.00")] for the boxes: Cash and GCash always, the others when money moved that way."""
    return [(name, f"{by_method[name]:,.2f}") for name in METHOD_GROUPS if name in ("Cash", "GCash", "Maya", "QR Ph") or by_method[name]]


def today_money(today):
    """"Today's Money" (what staff without "See rental income" see instead): all money in today less money handed back, by method."""
    money = money_between(today, today, today)
    net = sum(money["by_method"].values(), ledger.ZERO)
    return {"net": f"{net:,.2f}", "methods": method_lines(money["by_method"])}


def month_money(today):
    """income_figures over the calendar month of `today`."""
    first = today.replace(day=1)
    return income_figures(first, (first + timedelta(days=32)).replace(day=1) - timedelta(days=1), today)


def income_figures(start, end, today):
    """The Dashboard's Rental Income: money_between over these dates (None = no limit), as text ("84,500.00")."""
    money = money_between(start, end, today)
    paid = sum(1 for value in money["by_booking"].values() if value > 0)
    return {"income": f"{money['income']:,.2f}", "bookings": paid, "kept": f"{money['kept']:,.2f}",
            "kept_cancelled": f"{money['kept_cancelled']:,.2f}"}
