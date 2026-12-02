"""What one booking on Active Reservations SHOWS: its money pill and the two lists behind it, the date that matters next, and each gown's
free days.

Nothing here is a rule. Every peso comes from reservations/ledger.statement() (the same figures as Payments and the receipts), only arranged so
that the lines on screen add up to the ledger's balance; every date comes from the booking itself. test_active_booking_list checks the sums.
"""
from datetime import timedelta
from decimal import Decimal

from reservations import ledger
from reservations.models import ReservationItem

ZERO = Decimal("0")
Stage = ReservationItem.Stage

# The longest run of day boxes drawn for one gown; a longer booking shows its free days only (its extra days are listed with their cost).
STRIP_DAYS = 11


def _line(label, amount, *, sub="", minus=False, fee=False):
    return {"label": label, "amount": amount, "sub": sub, "minus": minus, "fee": fee}


def _days(count):
    return f"{count} day{'' if count == 1 else 's'}"


def _day_name(day, today):
    """'Dec 2', with the year when it is not this year's."""
    return f"{day:%b} {day.day}" + ("" if day.year == today.year else f", {day.year}")


def money(statement, deductions, planned, several_gowns):
    """`statement` = ledger.statement(booking); `deductions` = the booking's deductions that still count; `planned` = {fee kind: pesos} the
    page works out for the dates as they stand (an older booking can have a fee that is planned but not charged yet)."""
    s = statement
    against = s.late_fee + s.deductions_total                    # everything that comes out of the deposit
    from_deposit = min(against, s.deposit_paid)
    from_held = s.held_used                                       # ... then out of the money held from a gown change
    once_paid = max(against - from_deposit - from_held - s.overflow, ZERO)   # booked days an unpaid deposit will cover once it is paid
    paid_over = min(s.extra_received, s.overflow)                # already paid for the part above the deposit

    fees = []
    for fee in s.fee_lines:
        sub = f"{_days(fee['days'])} × ₱{fee['rate']:,.0f}"
        if several_gowns:
            sub = f"{fee['gown']} · {sub}"
        fees.append(_line(fee["label"], fee["amount"], sub=sub, fee=True))
    fees += [_line("Deduction", d.amount, sub=d.reason, fee=True) for d in deductions]

    breakdown = list(fees)
    breakdown += [line for line in (
        _line("Taken from the deposit", from_deposit, minus=True),
        _line("Taken from the gown change money", from_held, minus=True),
        _line("Comes out of the deposit once paid", once_paid, minus=True),
        _line("Already paid over the deposit", paid_over, minus=True),
        _line("Gown rental not paid yet", s.rental_unpaid),
        _line("Security deposit not paid yet", s.deposit_unpaid),
    ) if line["amount"] > 0]

    column = [_line("Gown rental", s.rental), _line("Security deposit", s.deposit)] + fees
    column += [line for line in (_line("Covered by the deposit", from_deposit + once_paid, minus=True),) if line["amount"] > 0]
    # "Paid" is everything the customer paid, held money included; what of it is still theirs is added back on its own line.
    column.append(_line("Paid", s.deposit_paid + s.rental_paid + paid_over + s.change_held, minus=True))
    if s.change_held > from_held:
        column.append(_line("Held for the customer", s.change_held - from_held))

    charged = {ledger.EARLY_FEE: s.early_fee, ledger.LATER_FEE: s.later_fee, ledger.CHANGE_FEE: s.change_fee, ledger.OVERDUE_FEE: s.overdue_fee}
    still_planned = [_line(ledger.FEE_LABELS[kind], amount - charged[kind], fee=True)
                     for kind, amount in planned.items() if amount > charged[kind]]

    if not s.tracked:
        kind, amount = "none", ZERO
    elif s.balance_due > 0:
        kind, amount = "collect", s.balance_due
    elif from_deposit > 0:
        kind, amount = "deposit", from_deposit + from_held
    elif s.rental_to_return > 0:
        kind, amount = "giveback", s.rental_to_return
    else:
        kind, amount = "paid", ZERO

    count = len(fees) + len(still_planned)
    if kind == "none":
        more = ""
    elif count:
        word = "item" if deductions else "fee"
        more = f"{count} {word}{'' if count == 1 else 's'}"
    else:
        more = "Details" if kind in ("collect", "giveback") else ""

    return {
        "kind": kind, "amount": amount, "more": more, "tracked": s.tracked,
        "breakdown": breakdown, "column": column, "planned": still_planned,
        "owes": s.balance_due, "give_back": s.rental_to_return, "paid_extra_back": s.extra_credit,
        "deposit_left": max(s.deposit_paid - against, ZERO) if against > 0 else ZERO,
        "owes_over": s.extra_owed,
        "held_left": s.change_held - s.held_used,                # held from a gown change: goes back with the deposit
        # a fee that another day adds to (a gown out past its return date)
        "growing_rate": s.late_rate if any(fee["growing"] for fee in s.fee_lines) else ZERO,
    }


def next_date(live_items, state, today):
    """The day this booking is waiting for: {"day", "kind": "pickup"/"return", "late", "when"}. A booking with a late gown: the earliest return
    date a gown has missed. Otherwise the nearest of the pick-ups still to come and the returns of the gowns that are out. None when the booking
    has nothing left to wait for."""
    waiting = [i for i in live_items if i.stage != Stage.RETURNED]
    overdue = [i for i in waiting if getattr(i, "effective_stage", i.stage) == Stage.OVERDUE]
    if overdue:
        day, kind = min(i.return_date for i in overdue), "return"
    else:
        days = [(i.rental_date, 0, "pickup") if i.stage == Stage.PICKUP else (i.return_date, 1, "return") for i in waiting]
        if not days:
            return None
        day, _, kind = min(days)
    ahead = (day - today).days
    late = ahead < 0 and (bool(overdue) or kind == "pickup")
    if ahead == 0:
        when = "Today"
    elif ahead == 1:
        when = "Tomorrow"
    elif ahead > 1:
        when = f"In {ahead} days"
    elif late:
        when = f"{_days(-ahead)} late"
    else:
        when = "Yesterday" if ahead == -1 else f"{-ahead} days ago"
    return {"day": day, "kind": kind, "late": late, "when": when}


def collect_when(statement, live_items, today):
    """When the balance due is to be paid -- {"words" (under the amount, and in the opened booking), "late"} -- or None when nothing is
    owed. A gown leaves the shop only once everything is paid, so while one is still waiting, its pick-up is the moment."""
    if not statement.tracked or statement.balance_due <= 0:
        return None

    def told(words, late=False):
        return {"words": words, "late": late}

    waiting = [i.rental_date for i in live_items if i.stage == Stage.PICKUP]
    if waiting:
        day = min(waiting)
        name = _day_name(day, today)
        if day > today:
            return told(f"Pay at pick-up, {name}")
        if day == today:
            return told("Pay at pick-up today")
        return told(f"Pick-up was {name}: pay now", late=True)
    if any(i.stage != Stage.RETURNED for i in live_items):
        if statement.rental_unpaid > 0 or statement.deposit_unpaid > 0:
            return told("Pay now: gown is out", late=True)
        return told("Pay at return")
    return told("Pay now", late=True)


def fee_rows(item, days, rate, today):
    """The fees under one gown's dates, one row per kind that has days: [{"label", "dates": 'Dec 1 – Dec 2', "days": '2 days', "amount",
    "over"}]. `days` = ledger.fee_days(item, today, planned=True), the count every page uses; `rate` = pesos a day. Each kind's days are one
    run, so its dates start where that run starts: the early pick-up on the pick-up day, the later return the day after the free days, a date
    change the day after the return first booked (or after the free days, when that is later), overdue the day after the agreed return."""
    free = item.uses_free_days
    booked = item.original_return_date or item.return_date
    rows = []
    for kind in ledger.FEE_KINDS:
        count = days.get(kind, 0)
        if count <= 0 or rate <= 0:
            continue
        if kind == ledger.EARLY_FEE:
            before = item.rental_date - timedelta(days=1) if item.rental_date else None
        elif kind == ledger.LATER_FEE:
            before = item.free_return_date
        elif kind == ledger.CHANGE_FEE:
            before = max(booked, item.free_return_date) if free and booked else booked
        else:
            before = ledger.agreed_return(item)
        dates = ""
        if before is not None:
            first, last = before + timedelta(days=1), before + timedelta(days=count)
            dates = _day_name(first, today) if count == 1 else f"{_day_name(first, today)} – {_day_name(last, today)}"
        rows.append({"label": ledger.FEE_LABELS[kind], "dates": dates, "days": _days(count), "amount": Decimal(count * rate),
                     "over": kind == ledger.OVERDUE_FEE})
    return rows


def day_strip(item):
    """The boxes under one gown's dates, for a booking with free days: each day from the first to the last, marked free, charged (booked and
    outside the free days) or neither, and whether it is the event day. None for an older booking (it has no free days)."""
    if not item.uses_free_days or item.rental_date is None or item.return_date is None:
        return None
    first = min(item.rental_date, item.free_pickup_date)
    last = max(item.return_date, item.free_return_date)
    cut = (last - first).days >= STRIP_DAYS
    if cut:
        first, last = item.free_pickup_date, item.free_return_date
    days, day = [], first
    while day <= last and len(days) < STRIP_DAYS:
        if item.free_pickup_date <= day <= item.free_return_date:
            kind = "free"
        elif item.rental_date <= day <= item.return_date:
            kind = "paid"
        else:
            kind = "none"
        days.append({"day": day, "kind": kind, "event": day == item.effective_event_date, "month": not days or day.day == 1})
        day += timedelta(days=1)
    event = item.effective_event_date
    return {"days": days, "cut": cut, "free_from": item.free_pickup_date, "free_until": item.free_return_date,
            "charged": any(d["kind"] == "paid" for d in days), "event_outside": not item.free_pickup_date <= event <= item.free_return_date}


def last_reminder(timeline, item):
    """When the customer was last reminded about this gown (the booking's history, newest first), or None."""
    for event in timeline:
        if event.label.startswith("Reminder sent") and event.item_id in (None, item.id):
            return event.occurred_at
    return None
