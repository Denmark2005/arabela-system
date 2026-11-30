"""Checking a gown back in ("Mark as returned" on Active Reservations): the common repairs, what staff typed, and the totals the window shows.

  REPAIRS                    the repair buttons and what the shop asks for each (the buttons fill the amount; staff may type another one)
  repair_details(...)        the charge and the words to keep, checked; raises ReturnError with a sentence for staff
  figures(...)               the booking's money if this gown came back today, before any repair charge: the page and the window carry these, and the
                             browser works the totals out from them (partials/return_totals.html), so they change the moment staff tap
  preview(...)               the booking's money AS IF this gown came back today with that charge -- the same calculation Payments uses
                             (reservations/ledger.statement). The browser's totals must equal these (arabela_admin/test_return_totals).
Nothing here saves anything: the check-in view works the money out again and saves it.
"""
from decimal import Decimal, InvalidOperation

from django.utils import timezone

from reservations import ledger
from reservations.models import Reservation, ReservationItem
from reservations.payments import REASON_MAX

REPAIRS = (("Tear / Rip", 500), ("Stain Cleaning", 300), ("Zipper Repair", 800), ("Beadwork Repair", 1500), ("Hem Repair", 400))
REPAIR_NAMES = tuple(name for name, _ in REPAIRS)
NOTE_MAX = 90                       # what staff may add in their own words (the repair names come on top; together they fit REASON_MAX)
CHARGE_MAX = Decimal("100000")


class ReturnError(Exception):
    """The return can't be saved as typed. `message` is written for staff; nothing has been changed."""

    def __init__(self, message):
        super().__init__(message)
        self.message = message


def parse_charge(raw):
    """The typed repair charge as money: nothing typed is 0. Refuses anything that is not a plain amount from 0 to CHARGE_MAX with centavos at most."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return ledger.ZERO
    if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
        raise ReturnError("Type the repair charge as a number.")
    try:
        value = Decimal(str(raw).strip().replace(",", "").replace("₱", ""))
    except InvalidOperation:
        raise ReturnError("Type the repair charge as a number.")
    if not value.is_finite() or value < 0:
        raise ReturnError("Type the repair charge as a number.")
    if value > CHARGE_MAX:
        raise ReturnError(f"That repair charge is too large (at most ₱{CHARGE_MAX:,.0f}).")
    if value != value.quantize(ledger.CENT):
        raise ReturnError("Use at most two decimals for the repair charge.")
    return value.quantize(ledger.CENT)


def repair_details(data, *, gown_name, several_gowns, needs_repair):
    """(charge, reason, words) from what the window sent: `words` = the chosen repairs and the description; `reason` = what the charge is saved
    under and every receipt prints (with several gowns it starts with this gown's name). A gown returned in good condition has none of it."""
    charge = parse_charge(data.get("repair_charge"))
    if not needs_repair:
        if charge > 0:
            raise ReturnError("A repair charge goes with Needs repair.")
        return ledger.ZERO, "", ""
    chosen = data.get("repairs") or []
    if not isinstance(chosen, list) or any(not isinstance(name, str) or name not in REPAIR_NAMES for name in chosen):
        raise ReturnError("That repair is not on the list. Please refresh the page.")
    note = data.get("note") or ""
    if not isinstance(note, str):
        raise ReturnError("Describe the damage in words.")
    note = " ".join(note.split())
    if len(note) > NOTE_MAX:
        raise ReturnError(f"Please shorten the description (at most {NOTE_MAX} letters).")
    words = ", ".join(name for name in REPAIR_NAMES if name in chosen)
    if note:
        words = f"{words}: {note}" if words else note
    if charge > 0 and len(words) < 3:
        raise ReturnError("Choose a repair or describe the damage.")
    reason = words
    if several_gowns and words:
        reason = f"{gown_name[:max(REASON_MAX - len(words) - 3, 0)]} - {words}"
    return charge, reason[:REASON_MAX], words


def _text(amount):
    """"1,500", or "1,500.50" when there are centavos."""
    return f"{amount:,.0f}" if amount == amount.to_integral_value() else f"{amount:,.2f}"


def _statement_if_back(booking, item, today, charge=ledger.ZERO):
    """ledger.statement of the booking as if `item` (one of booking.items.all()) came back today. The change is in memory only and is undone."""
    stage, returned_on = item.stage, item.returned_on
    item.stage, item.returned_on = ReservationItem.Stage.RETURNED, today
    try:
        return ledger.statement(booking, today, pending_charge=charge)
    finally:
        item.stage, item.returned_on = stage, returned_on


def _centavos(amount):
    return int(ledger.money(amount) * 100)


def _day(value):
    return f"{value:%b} {value.day}" if value else ""


def figures(booking, item, today, booked_again=None):
    """What the browser works the window's totals out from: the money if this gown came back today with no repair charge yet, in whole centavos.
    `booking` has its items, payments, deductions and receipt records loaded (no query is made here)."""
    s = _statement_if_back(booking, item, today)
    return {
        "deposit": _centavos(s.deposit_paid), "extra": _centavos(s.extra_received), "late": _centavos(s.late_fee),
        "earlier": _centavos(s.deductions_total), "covered": _centavos(s.covered_when_paid), "given": _centavos(s.deposit_given),
        "rentalBack": _centavos(s.rental_to_return), "unpaid": _centavos(s.balance_core), "change": _centavos(s.change_held),
        "tracked": s.tracked, "allBack": s.all_returned, "max": _centavos(CHARGE_MAX), "bookedAgain": _day(booked_again),
    }


def waiting_pickups(reservations, today):
    """{gown id: [(pick-up day, item id), ...] soonest first}: who has each gown next, among bookings already loaded."""
    days = {}
    for reservation in reservations:
        for item in reservation.items.all():
            if item.gown_id and item.stage == ReservationItem.Stage.PICKUP and item.rental_date and item.rental_date >= today:
                days.setdefault(item.gown_id, []).append((item.rental_date, item.pk))
    for entries in days.values():
        entries.sort()
    return days


def next_pickup(waiting, item):
    """The day another booking collects this gown next (from waiting_pickups), or None."""
    return next((day for day, pk in waiting.get(item.gown_id, ()) if pk != item.pk), None)


def preview(item_id, reservation_id, *, charge=ledger.ZERO, needs_repair=False, today=None, listed_statuses=()):
    """The totals for one charge: {"rows": [{"label", "amount", "sign": "" / "plus" / "minus"}], "total": {"label", "amount", "tone": "back" /
    "pay" / "hold"}, "more": [{"label", "amount"}], "note", "bookedAgain", "figures"}. The gown is treated as back today only in memory."""
    today = today or timezone.localdate()
    booking = Reservation.objects.prefetch_related("items", "payments", "deductions", "receipt_records").get(pk=reservation_id)
    item = next(i for i in booking.items.all() if i.pk == item_id)
    s = _statement_if_back(booking, item, today, charge)

    rows = [{"label": "Security deposit", "amount": _text(s.deposit_paid), "sign": ""}]

    def row(label, amount, sign):
        rows.append({"label": label, "amount": _text(amount), "sign": sign})

    if s.change_held > 0:
        row("Gown change difference", s.change_held, "plus")
    if s.extra_received > 0:
        row("Paid over the deposit", s.extra_received, "plus")
    row("Early pick-up and late return fees", s.late_fee, "minus")
    if s.deductions_total - charge > 0:
        row("Earlier charges", s.deductions_total - charge, "minus")
    if needs_repair:
        row("Repair charge", charge, "minus")
    if s.deposit_given > 0:
        row("Handed back before", s.deposit_given, "minus")
    if s.balance_core > 0:
        row("Rental and deposit not yet paid", s.balance_core, "")

    more, note = [], ""
    if s.balance_due > 0:
        total = {"label": "Customer pays", "amount": _text(s.balance_due), "tone": "pay"}
        if s.refund_available > 0:
            more.append({"label": "Also give back", "amount": _text(s.refund_available)})
    elif s.all_returned:
        total = {"label": "Refund to customer", "amount": _text(s.refund_available), "tone": "back"}
    else:
        total = {"label": "Deposit left", "amount": _text(s.deposit_refundable), "tone": "hold"}
        note = "Held until all gowns are back"
        if s.rental_to_return > 0:
            more.append({"label": "Give back now", "amount": _text(s.rental_to_return)})

    again = None
    if item.gown_id:
        again = (ReservationItem.objects
                 .filter(gown_id=item.gown_id, stage=ReservationItem.Stage.PICKUP, rental_date__gte=today, reservation__status__in=listed_statuses)
                 .exclude(pk=item.pk).order_by("rental_date").first())
    again_day = again.rental_date if again else None
    return {"rows": rows, "total": total, "more": more, "note": note, "bookedAgain": _day(again_day),
            "figures": figures(booking, item, today, again_day)}
