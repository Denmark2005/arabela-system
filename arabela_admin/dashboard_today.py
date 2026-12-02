"""The Dashboard's "Today": four boxes (Pick-ups today, Returns today, To prepare, Late) and Today's schedule under them.

Nothing is stored, and nothing is counted a second way, so every number is the one the page it opens shows:
  pick-ups / returns today   the bookings Active Reservations lists for today's date (a gown picked up or due today; due back or brought back today)
  late                       the bookings in that page's "Missed pick-up" and "Overdue" filters (views._booking_state)
  to prepare                 the gowns on Gown Monitoring's To prepare list for the next 3 days that are not ready yet, judged by that page's own
                             rules (monitoring.gown_problem_details and the "ready" mark)
A gown the shop cancelled is no longer part of its booking, and a booking whose every gown is back has left Active Reservations."""
from datetime import timedelta
from urllib.parse import urlencode

from django.db.models import Prefetch, Q
from django.urls import reverse

from arabela_admin import monitoring
from arabela_admin.views import _SCHEDULED_STATUSES, _all_back, _booking_state, _days_late, _effective_stage
from reservations import ledger, pickup_rules
from reservations.models import Reservation, ReservationItem

STAGE = ReservationItem.Stage
ROWS = 6                      # the schedule lists this many bookings per tab; the rest are one click away

# One word for where a booking stands in a list, in the order the list shows them (the work first, what is done last).
PICKUP_ORDER = ("problem", "missed", "prepare", "owing", "ready", "done")
RETURN_ORDER = ("due", "waiting", "lost", "done")
# the colour of each status chip (the page's CSS knows these)
TONE = {"problem": "bad", "missed": "bad", "prepare": "warn", "owing": "ok", "ready": "ok", "done": "muted", "due": "info", "waiting": "bad",
        "lost": "bad", "overdue": "bad"}


def _count(number, one, many=None):
    return f"{number} {one if number == 1 else (many or one + 's')}"


def _peso(amount):
    return f"₱{amount:,.2f}"


def _active(**params):
    return reverse("arabela_admin:active_reservations") + ("?" + urlencode(params) if params else "")


def _running(today):
    """The bookings Active Reservations reads that can matter today -- one with a gown not back yet, or a gown brought back today -- with what is needed
    to say where they stand. The same number of questions however many there are, and long-finished rentals are not loaded."""
    open_or_back_today = ReservationItem.objects.filter(
        Q(returned_on=today) | ~Q(stage__in=ReservationItem.FINISHED_STAGES)).values("reservation_id")
    return list(
        Reservation.objects.filter(status__in=_SCHEDULED_STATUSES, pk__in=open_or_back_today)
        .select_related("customer__profile")
        .prefetch_related(Prefetch("items", queryset=ReservationItem.objects.select_related("gown").order_by("rental_date", "id")),
                          "payments", "deductions", "receipt_records")
    )


def _row(booking, gowns, today, *, key, word, detail="", lead=None):
    """One booking's line in the schedule. `gowns`: the gowns this line is about; `lead`: the one it names (default the first)."""
    lead = lead or gowns[0]
    owed = ledger.statement(booking, today).balance_due
    return {
        "booking_id": booking.pk, "code": booking.reference_code, "customer": booking.display_customer_name,
        "gown": lead.gown_name, "more": len(gowns) - 1, "owed": _peso(owed) if owed > 0 else "", "key": key, "word": word, "detail": detail,
        "tone": TONE[key], "url": _active(search=booking.reference_code),
    }


def _pickup_line(booking, gowns, today, problems):
    """Where a booking's pick-up of today stands. `gowns`: its gowns booked or taken today."""
    waiting = [g for g in gowns if g.stage == STAGE.PICKUP]
    if not waiting:
        return _row(booking, gowns, today, key="done", word="Picked up")
    if any(pickup_rules.missed_days(g) for g in waiting):                        # pick-up time ended and the gown is still here
        lead = next(g for g in waiting if pickup_rules.missed_days(g))
        return _row(booking, gowns, today, key="missed", word="Missed pick-up", detail="Pick-up time ended", lead=lead)
    troubled = next((g for g in waiting if g.id in problems), None)
    if troubled is not None:
        word, why = problems[troubled.id]
        return _row(booking, gowns, today, key="problem", word=word, detail=why if why != word else "", lead=troubled)
    unready = next((g for g in waiting if not g.is_ready_for_pickup), None)
    if unready is not None:
        return _row(booking, gowns, today, key="prepare", word="To prepare", lead=unready)
    row = _row(booking, gowns, today, key="ready", word="Ready")
    if row["owed"]:
        row["key"] = "owing"                                                     # ready, but the money comes first
    return row


def _return_line(booking, gowns, today):
    """Where a booking's return of today stands. `gowns`: its gowns due or brought back today."""
    out = [g for g in gowns if g.stage in ledger.OUT_STAGES and g.return_date == today]
    if out:
        word = "Due today" if pickup_rules.hours_over() else "Due by 7 PM"
        return _row(booking, gowns, today, key="due", word=word, lead=out[0])
    waiting = [g for g in gowns if g.stage == STAGE.PICKUP]
    if waiting:
        return _row(booking, gowns, today, key="waiting", word="Not picked up", detail="Due back today", lead=waiting[0])
    lost = [g for g in gowns if g.not_returned]
    if lost:
        return _row(booking, gowns, today, key="lost", word="Not returned", lead=lost[0])
    return _row(booking, gowns, today, key="done", word="Returned")


def _late_line(booking, items, live, today, state):
    """A booking in Active Reservations' "Overdue" or "Missed pick-up" filter, with its days."""
    if state == "overdue":
        gowns = sorted((g for g in items if _effective_stage(g, today) == STAGE.OVERDUE), key=lambda g: -(_days_late(g, today) or 0))
        days = _days_late(gowns[0], today) or 0
        row = _row(booking, gowns, today, key="overdue", word=f"Overdue {_count(days, 'day')}", detail=f"Was due {monitoring._short(gowns[0].return_date, today)}")
    else:
        gowns = sorted((g for g in live if g.stage == STAGE.PICKUP and pickup_rules.missed_days(g)), key=lambda g: -pickup_rules.missed_days(g))
        days = pickup_rules.missed_days(gowns[0])
        row = _row(booking, gowns, today, key="missed", word=f"Missed pick-up {_count(days, 'day')}",
                   detail=f"Pick-up was {monitoring._short(gowns[0].rental_date, today)}")
    row["days"] = days
    return row


def _ordered(rows, order):
    return sorted(rows, key=lambda r: (order.index(r["key"]), r["customer"].casefold(), r["booking_id"]))


def _tally(rows, *keys):
    return sum(1 for r in rows if r["key"] in keys)


def _parts(*pairs):
    """[{"text", "tone"}] of the counts that are not zero: _parts((2, "{} ready", "ok"), ...)."""
    return [{"text": words.format(number), "tone": tone} for number, words, tone in pairs if number]


def build(today):
    """{"boxes": [the four boxes], "tabs": [the schedule's three lists]} for the shop's own `today`."""
    running = _running(today)
    pickups, returns, late, completed = [], [], [], 0
    for booking in running:
        items = list(booking.items.all())
        live = [g for g in items if g.stage != STAGE.CANCELLED]
        if _all_back(live):
            completed += any(g.returned_on == today and not g.not_returned for g in live)
            continue
        out_today = [g for g in live if today in (g.rental_date, g.picked_up_on)]
        if out_today:
            pickups.append((booking, out_today))
        back_today = [g for g in live if today in (g.return_date, g.returned_on)]
        if back_today:
            returns.append((booking, back_today))
        state = _booking_state(items, today)
        if state in ("overdue", "missed"):
            late.append(_late_line(booking, items, live, today, state))

    # The gowns collected today and the two days after it that are still in the shop -- and the ones late for pick-up still inside their dates, as Gown
    # Monitoring lists them -- and what keeps any of them from being ready, asked once, by its rules (today's waiting pick-ups are among them).
    last_day = today + timedelta(days=monitoring.NEXT_DAYS - 1)
    soon = [g for booking in running for g in booking.items.all()
            if g.stage == STAGE.PICKUP and (today <= g.rental_date <= last_day or g.rental_date < today <= g.return_date)]
    problems = monitoring.gown_problem_details(soon, today)
    pickup_rows = _ordered([_pickup_line(booking, gowns, today, problems) for booking, gowns in pickups], PICKUP_ORDER)
    return_rows = _ordered([_return_line(booking, gowns, today) for booking, gowns in returns], RETURN_ORDER)
    late_rows = sorted(late, key=lambda r: (-r["days"], r["key"] != "overdue", r["customer"].casefold(), r["booking_id"]))

    troubled = sum(1 for g in soon if g.id in problems)
    ready = sum(1 for g in soon if g.id not in problems and g.is_ready_for_pickup)
    not_ready = len(soon) - ready

    missed, overdue = _tally(late_rows, "missed"), _tally(late_rows, "overdue")
    attention = _tally(pickup_rows, "problem", "prepare", "owing")
    late_parts = []                                    # each count opens its own filter of Active Reservations
    if missed:
        late_parts.append({"text": _count(missed, "missed pick-up"), "tone": "bad", "url": _active(state="missed")})
    if overdue:
        late_parts.append({"text": f"{overdue} overdue", "tone": "bad", "url": _active(state="overdue")})
    day = today.isoformat()
    pickups_url, returns_url = _active(date=day, kind="pickup"), _active(date=day, kind="return")
    due_words = "{} due today" if pickup_rules.hours_over() else "{} due by 7 PM"
    completed_part = _parts((completed, "{} completed", "muted"))

    boxes = [
        {"key": "pickups", "title": "Pick-ups today", "number": len(pickup_rows), "url": pickups_url, "day": "pickup",
         "empty": "No pick-ups today",
         "parts": _parts((_tally(pickup_rows, "ready"), "{} ready", "ok"), (attention, "{} needs attention" if attention == 1 else "{} need attention", "warn"),
                         (_tally(pickup_rows, "missed"), "{} missed", "bad"), (_tally(pickup_rows, "done"), "{} picked up", "muted")),
         "hint": "Bookings with a pick-up today. Opens them in Active Reservations."},
        {"key": "returns", "title": "Returns today", "number": len(return_rows), "url": returns_url, "day": "return",
         "empty": "No returns left today" if completed else "No returns today",
         "parts": _parts((_tally(return_rows, "due"), due_words, "info"), (_tally(return_rows, "done"), "{} partly returned", "muted"),
                         (_tally(return_rows, "waiting"), "{} not picked up", "bad"), (_tally(return_rows, "lost"), "{} not returned", "bad")) + completed_part,
         "hint": "Bookings with a return today. Opens them in Active Reservations."},
        {"key": "prepare", "title": "To prepare", "number": not_ready, "url": monitoring.page_url("prepare", {"when": "next3"}), "day": "",
         "empty": "Nothing in the next 3 days",
         "parts": _parts((troubled, "{} with a problem", "bad"), (ready, "{} ready", "ok")),
         "lead": "Not ready, next 3 days" if soon else "",
         "hint": "Gowns to be picked up in the next 3 days, or late for pick-up, that are not ready yet. Opens Gown Monitoring."},
        {"key": "late", "title": "Late", "number": len(late_rows),
         "url": _active(state="overdue") if overdue else _active(state="missed") if missed else _active(), "day": "",
         "empty": "Nobody is late",
         "parts": late_parts,
         "hint": "Bookings with a missed pick-up or an overdue gown. Opens them in Active Reservations."},
    ]

    def tab(key, label, rows, empty, links):
        return {"key": key, "label": label, "count": len(rows), "rows": rows[:ROWS], "more": max(len(rows) - ROWS, 0), "empty": empty, "links": links}

    tabs = [
        tab("pickups", "Pick-ups", pickup_rows, "No pick-ups today.", [{"text": "See all in Active Reservations", "url": pickups_url, "day": "pickup"}]),
        tab("returns", "Returns", return_rows,
            f"No returns left today. {_count(completed, 'booking')} completed today." if completed else "No returns today.",
            [{"text": "See all in Active Reservations", "url": returns_url, "day": "return"}]),
        tab("late", "Late", late_rows, "Nobody is late.",
            ([{"text": "See overdue", "url": _active(state="overdue"), "day": ""}] if overdue else [])
            + ([{"text": "See missed pick-ups", "url": _active(state="missed"), "day": ""}] if missed else [])),
    ]
    return {"boxes": boxes, "tabs": tabs}
