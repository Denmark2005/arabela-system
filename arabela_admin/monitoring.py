"""Gown Monitoring (Inventory Management): what staff have to do with the gowns on the days they pick. It took the Gown Board's place.

  To prepare   the gowns customers collect on those days, still waiting in the shop -- and, on a view that includes today, the ones whose pick-up day
               passed but whose return date has not (coming late is allowed, and a gown is only handed over once it is marked ready):
                 TO PREPARE   steam it, check it, hang it on the ready rack
                 PROBLEM      it can't be ready: it needs repair, it is Out-of-Stock, another customer still has it, or it is blocked that day
                 READY        staff marked it (the customer with a website account is told, once per pick-up day)
  For return   the gowns still to come back: OVERDUE ones (on every date) and the ones DUE on those days.
  Blocked      what a customer can't be given: gowns needing repair, Out-of-Stock or not returned, and the date blocks covering those days (the rest
               days added after every rental, and blocks staff add). "Coming up" lists the blocks that start later, and "Released" the blocks staff gave back
               (gowns.ReleasedBlock, written by the Release button: arabela_admin/release_log.py).

The days: Today, Tomorrow, Next 3 days, All, or Custom dates (any two days, past ones too). Every list is asked for a start and an end day, so All is just a
very wide range (ALL_FIRST to ALL_LAST) and the old days run the very same queries as before.

What the page changes: the "ready" mark; blocking and releasing dates (the same endpoints and rules as Gown Catalog); and putting a gown back once it is
repaired or available again. Pick-ups, returns and money are recorded in Active Reservations (each line links to its booking), where the condition,
balance and late-fee rules are. Everything else is read from the bookings, the gowns and their blocked days, so it can never disagree with them."""
import json
from collections import defaultdict
from datetime import date, timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from accounts import customer_emails
from accounts.audit import audited
from accounts.models import CustomerMessage
from accounts.roles import staff_display_name
from arabela_admin import audit_describe, gown_photo
from gowns.models import TAG_COLOR_HEX, Gown, GownUnavailability, ReleasedBlock, SiteSettings
from gowns.photos import sized
from reservations import pickup_rules, reminders
from reservations.models import NotReturnedReport, Reservation, ReservationItem

from .rental_report import FIRST_YEAR, LAST_YEAR, MISSING_DATES, WRONG_ORDER
from .views import (_NON_RENTAL_STATUSES, _OUT_STAGES, _SCHEDULED_STATUSES, _days_late, _is_admin_staff, _item_gown_tag, _require_admin_staff)

STAGE = ReservationItem.Stage
NEXT_DAYS = 3                  # "Next 3 days" = today and the two days after it
READY_AHEAD_DAYS = 2           # a gown can be marked ready on its pick-up day or up to 2 days before (earlier it could still go out to someone else)
MAX_DAYS_AHEAD = 366 * 3       # a single ?date= typed or linked further ahead than this shows today instead
ALL_DAYS, CUSTOM_DAYS = "all", "custom"
ALL_FIRST, ALL_LAST = date(FIRST_YEAR, 1, 1), date(LAST_YEAR, 12, 31)      # "All" is these two days: wider than any booking, so every query keeps its start and end
MAX_ENDED = 200                # a view that reaches back lists this many finished blocks at most (the newest): every rental leaves one behind
MAX_RELEASED = 200             # and this many released ones (the latest releases)
THUMB_WIDTH = 200
PICKUP_HOURS = "1:00 PM to 7:00 PM only"
PREPARE, PROBLEM, READY = "prepare", "problem", "ready"
LATE, DUE = "late", "due"
STATUS_WORDS = {PREPARE: "To prepare", PROBLEM: "Problem", READY: "Ready", LATE: "Overdue", DUE: "Due"}
# One line of the Blocked list: its kind, the word on its chip, and where it comes in the list.
REPAIR_NEEDED, FIX, CLEAN, ALTER, OTHER, REST, LOST, OUT = "needsrepair", "repair", "cleaning", "alteration", "other", "rest", "lost", "out"
KIND_WORDS = {REPAIR_NEEDED: "Needs repair", FIX: "Repair", CLEAN: "Cleaning", ALTER: "Alteration", OTHER: "Blocked", REST: "Resting",
              LOST: "Not returned", OUT: "Out-of-Stock"}
KIND_ORDER = {REPAIR_NEEDED: 0, FIX: 1, CLEAN: 2, ALTER: 2, OTHER: 2, REST: 3, LOST: 4, OUT: 5}
REASON_KIND = {
    GownUnavailability.Reason.COOLDOWN: REST, GownUnavailability.Reason.CLEANING: CLEAN, GownUnavailability.Reason.REPAIR: FIX,
    GownUnavailability.Reason.ALTERATION: ALTER, GownUnavailability.Reason.OTHER: OTHER,
}
BLOCK_WORDS = {
    GownUnavailability.Reason.COOLDOWN: "Resting after its last rental", GownUnavailability.Reason.CLEANING: "Being cleaned",
    GownUnavailability.Reason.REPAIR: "In repair", GownUnavailability.Reason.ALTERATION: "Being altered", GownUnavailability.Reason.OTHER: "Blocked",
}
# What the "ready" message to the customer starts and continues with: the same message is found again (and brought up to date) by these words.
READY_OPENING = "Good news! "
READY_MIDDLE = " ready for pick-up at Arabela on "


# ---------------------------------------------------------------- the days chosen
def _short(day, today):
    """'Nov 28', with the year when it is not this year's."""
    return f"{day:%b} {day.day}" + ("" if day.year == today.year else f", {day.year}")


def _long(day):
    """'Saturday, November 28, 2026'."""
    return f"{day:%A}, {day:%B} {day.day}, {day.year}"


def _day_word(day, today):
    """'Today', 'Tomorrow', else 'Nov 28'."""
    if day == today:
        return "Today"
    if day == today + timedelta(days=1):
        return "Tomorrow"
    return _short(day, today)


def _typed_day(text):
    """A day typed in a From / To box, or None. Years 2000 to 2100 only: a slip such as 0202 is not a date anyone means."""
    try:
        day = date.fromisoformat(str(text or "").strip()[:10])
    except ValueError:
        return None
    return day if FIRST_YEAR <= day.year <= LAST_YEAR else None


def selection_for(params, today):
    """The days the page shows, from the address: ?date=YYYY-MM-DD (one exact day), ?when=tomorrow / next3 / all, or ?when=custom&from=&to= (any two days,
    past ones too); nothing means today. A ?date= that is wrong, in the past or years away shows today, and so do Custom dates that are missing or in the wrong
    order (the reason comes back in "error"), so a typed or old link can never break the page.
    Returns {"mode": today|tomorrow|next3|date|all|custom, "start", "end", "label", "words" (for "nothing ..." sentences), "query" (to keep it in links),
    "back" (the days reach back before today), "error", "typed_from" / "typed_to" (what the From / To boxes show)}."""
    raw = (params.get("date") or "").strip()
    when = (params.get("when") or "").strip()
    tomorrow = today + timedelta(days=1)
    mode, start, end = "today", today, today
    error, typed_from, typed_to = "", "", ""
    if raw:
        try:
            day = date.fromisoformat(raw)
        except ValueError:
            day = None
        if day is not None and today <= day <= today + timedelta(days=MAX_DAYS_AHEAD):
            start = end = day
            mode = "today" if day == today else "tomorrow" if day == tomorrow else "date"
    elif when == "tomorrow":
        mode, start, end = "tomorrow", tomorrow, tomorrow
    elif when == "next3":
        mode, start, end = "next3", today, today + timedelta(days=NEXT_DAYS - 1)
    elif when == ALL_DAYS:
        mode, start, end = ALL_DAYS, ALL_FIRST, ALL_LAST
    elif when == CUSTOM_DAYS:
        typed_from, typed_to = (params.get("from") or "").strip()[:10], (params.get("to") or "").strip()[:10]
        first, last = _typed_day(typed_from), _typed_day(typed_to)
        if first is None or last is None:
            error = MISSING_DATES
            typed_from, typed_to = first.isoformat() if first else "", last.isoformat() if last else ""
        elif last < first:
            error = WRONG_ORDER
            typed_from, typed_to = first.isoformat(), last.isoformat()
        else:
            mode, start, end = CUSTOM_DAYS, first, last
    if mode in (CUSTOM_DAYS, "date"):
        typed_from, typed_to = start.isoformat(), end.isoformat()
    if mode == "next3":
        label, words, query = f"Next {NEXT_DAYS} days · {_short(start, today)} – {_short(end, today)}", f"in the next {NEXT_DAYS} days", {"when": "next3"}
    elif mode == "tomorrow":
        label, words, query = f"Tomorrow · {_long(start)}", "tomorrow", {"when": "tomorrow"}
    elif mode == "date":
        label, words, query = _long(start), f"on {_short(start, today)}", {"date": start.isoformat()}
    elif mode == ALL_DAYS:
        label, words, query = "All dates", "on any date", {"when": ALL_DAYS}
    elif mode == CUSTOM_DAYS:
        query = {"when": CUSTOM_DAYS, "from": start.isoformat(), "to": end.isoformat()}
        if start == end:
            label, words = _long(start), f"on {_short(start, today)}"
        else:
            label, words = f"Custom dates · {_span(start, end, today)}", f"from {_short(start, today)} to {_short(end, today)}"
    else:
        label, words, query = f"Today · {_long(start)}", "today", {}
    return {"mode": mode, "start": start, "end": end, "label": label, "words": words, "query": query,
            "back": start < today, "error": error, "typed_from": typed_from, "typed_to": typed_to}


def page_url(tab="prepare", query=None, show="now"):
    params = {} if tab == "prepare" else {"tab": tab}
    if tab == "blocked" and show in ("soon", "released"):
        params["show"] = show
    params |= query or {}
    return reverse("arabela_admin:gown_monitoring") + (("?" + urlencode(params)) if params else "")


# ---------------------------------------------------------------- one line
def _booking_link(reservation):
    """Where "View booking" goes: a booking waiting for an answer is in Pending Approval; one still running is in Active Reservations (it leaves that
    page once every gown is back or cancelled); anything else is in All Bookings. Expects reservation.items loaded."""
    running = reservation.status in _SCHEDULED_STATUSES and any(other.stage not in ReservationItem.FINISHED_STAGES for other in reservation.items.all())
    name = ("pending_approval" if reservation.status == Reservation.Status.PENDING else
            "active_reservations" if running else "reservation_records")
    return f"{reverse('arabela_admin:' + name)}?{urlencode({'search': reservation.reference_code})}"


def _line(item, tag_colors):
    """Everything about one booked gown that the pick-up and return lists show. Expects reservation__customer__profile, gown and reservation__items
    loaded."""
    code, color, hex_color = _item_gown_tag(item, tag_colors)
    reservation = item.reservation
    photo = gown_photo.photo_url(item)
    size = (item.size or "").strip()
    return {
        "id": item.id, "gown": item.gown_name, "code": code, "code_words": code.split(), "tag_color": color, "tag_hex": hex_color,
        "size": "" if size in ("-", "TBD") else size,
        "photo": photo, "thumb": sized(photo, THUMB_WIDTH) if photo else "", "window_sub": gown_photo.subtitle(item, color),
        "side": gown_photo.other_views(item)[0], "back": gown_photo.other_views(item)[1],
        "customer": reservation.display_customer_name, "phone": (reservation.phone or "").strip(), "booking": reservation.reference_code,
        "booking_url": _booking_link(reservation),
    }


def _items():
    return ReservationItem.objects.select_related("reservation__customer__profile", "gown").prefetch_related("reservation__items")


# ---------------------------------------------------------------- to prepare
def gown_problems(items, today):
    """{item id: why this gown can't be ready for its pick-up}, for gowns still waiting to go out. Two queries however many gowns there are.
    Another customer who has it only counts when they are late, or when their rental still runs on the pick-up day."""
    return {item_id: why for item_id, (_word, why) in gown_problem_details(items, today).items()}


def gown_problem_details(items, today):
    """gown_problems with a short word for each as well (the Dashboard's chip): {item id: (word, why)}."""
    linked = [i for i in items if i.gown_id]
    if not linked:
        return {}
    gown_ids = {i.gown_id for i in linked}
    day_of = {i.id: max(i.rental_date, today) for i in linked}          # the day it would go out: today, for a pick-up day that already passed
    held = defaultdict(list)
    for other in (ReservationItem.objects.filter(gown_id__in=gown_ids, stage__in=_OUT_STAGES).exclude(reservation__status__in=_NON_RENTAL_STATUSES)
                  .select_related("reservation__customer__profile").order_by("return_date", "id")):
        held[other.gown_id].append(other)
    first, last = min(day_of.values()), max(day_of.values())
    blocks = defaultdict(list)
    for block in GownUnavailability.objects.filter(gown_id__in=gown_ids, start_date__lte=last, end_date__gte=first).order_by("-end_date", "id"):
        blocks[block.gown_id].append(block)
    problems = {}
    for item in linked:
        gown, others = item.gown, [o for o in held[item.gown_id] if o.id != item.id]
        late = next((o for o in others if o.return_date < today), None)
        busy = next((o for o in others if o.return_date >= day_of[item.id]), None)
        block = next((b for b in blocks[item.gown_id] if b.start_date <= day_of[item.id] <= b.end_date and b.auto_for_item_id != item.id), None)
        if gown.condition == Gown.Condition.NEEDS_REPAIR:
            word, why = "Needs repair", "Needs repair"
        elif gown.status == Gown.Status.OUT_OF_STOCK:
            word, why = "Out-of-Stock", "Marked Out-of-Stock"
        elif late is not None:
            word, why = "Not back yet", f"Not returned: {late.reservation.display_customer_name} was due {_short(late.return_date, today)}"
        elif busy is not None:
            word, why = "With another customer", f"With {busy.reservation.display_customer_name} until {_short(busy.return_date, today)}"
        elif block is not None:
            word = KIND_WORDS[REASON_KIND.get(block.reason, OTHER)]          # the Blocked list's own word for this reason
            why = f"{BLOCK_WORDS.get(block.reason, 'Blocked')} until {_short(block.end_date, today)}"
        else:
            continue
        problems[item.id] = (word, why)
    return problems


def prepare_rows(selection, today, tag_colors):
    """The gowns waiting to be collected on the chosen days, the earliest day first: a problem, then to prepare, then ready. A view that includes today
    also lists the gowns late for pick-up that are still inside their dates, at the top."""
    due = Q(rental_date__gte=selection["start"], rental_date__lte=selection["end"])
    if selection["start"] <= today <= selection["end"]:
        due |= Q(rental_date__lt=today, return_date__gte=today)
    items = list(_items().select_related("ready_by").filter(due, stage=STAGE.PICKUP, reservation__status__in=_SCHEDULED_STATUSES)
                 .order_by("rental_date", "id"))
    problems = gown_problems(items, today)
    rows = []
    for item in items:
        why = problems.get(item.id, "")
        status = PROBLEM if why else READY if item.is_ready_for_pickup else PREPARE
        row = _line(item, tag_colors)
        detail = why
        if status == READY:
            when = timezone.localtime(item.ready_at)
            clock = when.strftime("%I:%M %p").lstrip("0")
            when_text = clock if when.date() == today else f"{_short(when.date(), today)}, {clock}"
            detail = (f"by {staff_display_name(item.ready_by)}, " if item.ready_by else "") + when_text
        elif status == PROBLEM and item.is_ready_for_pickup:
            detail = f"{why} (it was marked ready)"
        mark_from = item.rental_date - timedelta(days=READY_AHEAD_DAYS)
        late_days = pickup_rules.days_late(item, today) if item.rental_date < today else 0       # the count Active Reservations shows
        row.update({
            "status": status, "status_word": STATUS_WORDS[status], "detail": detail, "day": item.rental_date,
            "date_label": "Pick-up was" if late_days > 0 else "Pick-up", "date_text": _day_word(item.rental_date, today),
            "date_note": f"{_days(late_days)} late" if late_days > 0 else "",                         # in red under the pick-up date
            "date_is_today": item.rental_date == today,
            "event_text": _short(item.effective_event_date, today),
            # a pick-up from a past day whose return date has passed can't be marked ready (the server refuses it): the list says so instead of offering it
            "can_ready": status == PREPARE and today >= mark_from and item.return_date >= today,
            "ready_from": "" if status != PREPARE or today >= mark_from else _short(mark_from, today),
            "closed": item.return_date < today,
            "told": item.ready_told_for == item.rental_date and item.reservation.customer_id is not None,
        })
        rows.append(row)
    order = {PROBLEM: 0, PREPARE: 1, READY: 2}
    rows.sort(key=lambda r: (r["day"], order[r["status"]], r["customer"].lower(), r["id"]))
    return rows


# ---------------------------------------------------------------- for return
def return_rows(selection, today, tag_colors):
    """The gowns still to come back: overdue ones first (the most days overdue on top), then the ones due back on the chosen days. What happens to a
    gown once it is back (its rest days, a repair) is on the Blocked list."""
    start, end = selection["start"], selection["end"]
    rows = []

    def add(item, status, date_note, date_label, date_text, sort_key):
        row = _line(item, tag_colors)
        row.update({"status": status, "status_word": STATUS_WORDS[status], "detail": "", "date_label": date_label, "date_text": date_text,
                    "date_note": date_note, "date_is_today": date_text == "Today", "event_text": _short(item.effective_event_date, today),
                    "sort": sort_key})
        rows.append(row)

    # Out with a customer: overdue (whatever day is shown), or due back on the chosen days.
    for item in _items().filter(stage__in=_OUT_STAGES, return_date__lte=end, reservation__status__in=_SCHEDULED_STATUSES).order_by("return_date", "id"):
        if item.return_date < today:
            days = _days_late(item, today) or 0
            add(item, LATE, f"{_days(days)} overdue", "Was due", _short(item.return_date, today), (0, -days))
        elif item.return_date >= start:
            add(item, DUE, "", "Return", _day_word(item.return_date, today), (1, item.return_date.toordinal()))
    rows.sort(key=lambda r: (r["sort"], r["customer"].lower(), r["id"]))
    return rows


# ---------------------------------------------------------------- blocked
def _days(count):
    return f"{count} day{'' if count == 1 else 's'}"


def _span(first, last, today):
    """'Dec 6', or 'Dec 6 – Dec 10'."""
    return _short(first, today) if first == last else f"{_short(first, today)} – {_short(last, today)}"


def _unbroken_span(first, last, today):
    """_span for a narrow column: the month stays with its day, and the dash with the first date, so a range breaks between its two dates only."""
    name = lambda day: _short(day, today).replace(" ", "\u00a0", 1)
    return name(first) if first == last else f"{name(first)}\u00a0– {name(last)}"


def _timing(block, today):
    """('5 days', 'Starts in 3 days'): how long the block is, and when it starts or ends ('Ended Nov 5' once it is over)."""
    if block.end_date < today:
        when = "Ended yesterday" if (today - block.end_date).days == 1 else f"Ended {_short(block.end_date, today)}"
    elif block.start_date > today:
        ahead = (block.start_date - today).days
        when = "Starts tomorrow" if ahead == 1 else f"Starts in {_days(ahead)}"
    else:
        left = (block.end_date - today).days
        when = "Ends today" if left <= 0 else "Ends tomorrow" if left == 1 else f"Ends in {_days(left)}"
    return _days((block.end_date - block.start_date).days + 1), when


def _gown_line(gown, tag_colors):
    """Everything about one gown that the Blocked list shows."""
    color = tag_colors.get(gown.category, "")
    photo = (gown.photo_url or "").strip()
    size = (gown.size or "").strip()
    size = "" if size in ("-", "TBD") else size
    return {
        "gown_id": gown.id, "gown": gown.name, "code": gown.gown_id, "code_words": gown.gown_id.split(), "tag_color": color,
        "tag_hex": TAG_COLOR_HEX.get(color, ""), "size": size, "photo": photo, "thumb": sized(photo, THUMB_WIDTH) if photo else "",
        "side": (gown.side_photo_url or "").strip(), "back": (gown.back_photo_url or "").strip(),
        "window_sub": " · ".join(part for part in (f"{color} tag" if color else "", gown.gown_id, size) if part),
        # filled in by the caller: where it comes from, and what can be done about it
        "customer": "", "phone": "", "booking": "", "booking_url": "", "booking_title": "Open this booking", "from_title": "", "from_sub": "",
        "date_text": "", "date_shown": "", "date_sub": "", "date_when": "", "detail": "", "release_url": "", "preview_url": "", "release_range": "", "reason": "",
        "back_url": "", "back_action": "", "ended": False,
    }


def _from_booking(item, today):
    """The booking behind a rest block (or a damaged return): who, where to open it, and where the gown stands. Expects reservation.items loaded."""
    reservation = item.reservation
    if item.stage == STAGE.RETURNED and item.returned_on:
        where = f"Returned {_short(item.returned_on, today)}"
    elif item.stage in _OUT_STAGES:
        where = (f"Not back: was due {_short(item.return_date, today)}" if item.return_date < today
                 else f"Due back {_short(item.return_date, today)}")
    elif item.stage == STAGE.PICKUP:
        where = (f"Not picked up: pick-up was {_short(item.rental_date, today)}" if item.rental_date < today
                 else f"Pick-up {_short(item.rental_date, today)}, back {_short(item.return_date, today)}")
        if reservation.status == Reservation.Status.PENDING:
            where += " (waiting for approval)"
    else:
        where = ""
    return {"customer": reservation.display_customer_name, "phone": (reservation.phone or "").strip(), "booking": reservation.reference_code,
            "booking_url": _booking_link(reservation), "from_sub": where}


def _blocks():
    return (GownUnavailability.objects.select_related("gown", "auto_for_item__reservation__customer__profile")
            .prefetch_related("auto_for_item__reservation__items"))


def _block_row(block, today, tag_colors):
    """One blocked date range: the rest days after a rental (with its booking), or a block staff added."""
    kind = REASON_KIND.get(block.reason, OTHER)
    row = _gown_line(block.gown, tag_colors)
    span = _span(block.start_date, block.end_date, today)
    length, when = _timing(block, today)
    ended = block.end_date < today                  # only a view that reaches back lists these: nothing is left to release, and the newest come first
    row.update({
        "key": f"block-{block.id}", "kind": kind, "status_word": KIND_WORDS[kind], "date_text": span, "date_sub": length, "date_when": when,
        "date_shown": _unbroken_span(block.start_date, block.end_date, today),
        "reason": "Rest days" if kind == REST else block.get_reason_display(), "release_range": span, "ended": ended,
        "release_url": "" if ended else reverse("arabela_admin:gown_block_delete", args=[block.id]),
        "preview_url": "" if ended else reverse("arabela_admin:gown_block_release_preview", args=[block.id]),
        "sort": ((KIND_ORDER[kind], -block.end_date.toordinal(), block.gown.gown_id, block.id) if ended
                 else (KIND_ORDER[kind], block.end_date.toordinal(), block.gown.gown_id, block.id)),
    })
    item = block.auto_for_item if block.auto_for_item_id else None
    if item is not None:                       # added by the system for a booking: its own note is for the records, not for this line
        row.update(_from_booking(item, today))
        # Rest days: the chip and where the booking stands ("Returned Dec 1") say it all; the sentence is only for a line without that.
        row["detail"] = ("" if row["from_sub"] else "Rest days after this rental") if kind == REST else block.note
    else:
        added = timezone.localtime(block.created_at).date()
        row.update({"from_title": "Added automatically" if kind == REST else "Added by staff", "from_sub": f"on {_short(added, today)}",
                    "detail": "Rest days after a rental" if kind == REST else block.note})
    return row


def _state_rows(today, tag_colors):
    """The gowns off for a reason with no end date: needing repair, Out-of-Stock, or reported as not returned. At most four questions to the
    database however many there are."""
    gowns = list(Gown.objects.filter(Q(condition=Gown.Condition.NEEDS_REPAIR) | Q(status=Gown.Status.OUT_OF_STOCK)).order_by("gown_id"))
    if not gowns:
        return []
    lost = {report.item.gown_id: report for report in NotReturnedReport.objects
            .filter(item__gown_id__in=[g.id for g in gowns], came_back_at__isnull=True)
            .select_related("item__reservation__customer__profile").prefetch_related("item__reservation__items").order_by("reported_at", "id")}
    broken = [g.id for g in gowns if g.condition == Gown.Condition.NEEDS_REPAIR]
    damaged = {}
    if broken:
        for item in (_items().filter(gown_id__in=broken, stage=STAGE.RETURNED, return_condition=ReservationItem.ReturnCondition.NEEDS_REPAIR)
                     .exclude(reservation__status__in=_NON_RENTAL_STATUSES).order_by("returned_on", "id")):
            damaged[item.gown_id] = item                       # the latest one wins
    rows = []
    for gown in gowns:
        row = _gown_line(gown, tag_colors)
        off = gown.status == Gown.Status.OUT_OF_STOCK
        report = lost.get(gown.id) if off else None
        item = damaged.get(gown.id)
        if report is not None:
            kind = LOST
            row.update(_from_booking(report.item, today))
            row.update({"from_sub": f"Reported {_short(timezone.localtime(report.reported_at).date(), today)}", "date_when": "Until it is back",
                        "booking_url": f"{reverse('arabela_admin:rental_history')}?{urlencode({'q': report.item.reservation.reference_code})}",
                        "booking_title": "Open in Rental History", "detail": "Press “Gown came back” in Rental History when it returns"})
        elif gown.condition == Gown.Condition.NEEDS_REPAIR:
            kind = REPAIR_NEEDED
            # the booking it came back damaged from, only when that was its last return
            if item is not None and item.returned_on == gown.last_returned_at:
                row.update(_from_booking(item, today))
                row["from_sub"] = f"Came back damaged {_short(item.returned_on, today)}"
            else:
                row.update({"from_title": "Marked by staff", "from_sub": "Condition: Needs Repair"})
            row.update({"date_when": "Until repaired", "detail": "Customers can’t book it" if off else "Customers can still book it",
                        "back_url": reverse("arabela_admin:gown_put_back", args=[gown.id]), "back_action": "repaired"})
        else:
            kind = OUT
            row.update({"from_title": "Marked Out-of-Stock", "date_when": "Until marked available", "detail": "Customers can’t book it",
                        "back_url": reverse("arabela_admin:gown_put_back", args=[gown.id]), "back_action": "available"})
        row.update({"key": f"gown-{gown.id}", "off_the_website": off, "kind": kind, "status_word": KIND_WORDS[kind],
                    "date_text": "No end date" if off else "Not blocked", "date_sub": "", "sort": (KIND_ORDER[kind], 0, gown.gown_id, 0)})
        rows.append(row)
    return rows


def _already_back(day):
    """The rest days of a gown that is back by `day`. They start the day after the return, but it can't be given to anyone else before them, so they
    count as blocked from the day it came back."""
    return Q(reason=GownUnavailability.Reason.COOLDOWN, auto_for_item__stage=STAGE.RETURNED, auto_for_item__returned_on__lte=day)


def _in_range(selection, blocks):
    """The blocks of `blocks` that touch the chosen days (the rest days of a gown already back count from the day it came back)."""
    start, end = selection["start"], selection["end"]
    return blocks.filter(Q(start_date__lte=end) | _already_back(end), end_date__gte=start)


def _newest_ended(found, selection, today):
    """Finished blocks pile up (every rental leaves one), so a view that reaches back lists the newest MAX_ENDED of them, and every block that is not
    finished. `found` is the blocks of those days."""
    edge = list(_in_range(selection, GownUnavailability.objects).filter(end_date__lt=today)
                .order_by("-end_date", "-id").values_list("end_date", "id")[MAX_ENDED - 1:MAX_ENDED])
    if not edge:
        return found
    last_day, last_id = edge[0]
    return found.filter(Q(end_date__gte=today) | Q(end_date__gt=last_day) | Q(end_date=last_day, id__gte=last_id))


def blocked_rows(selection, today, tag_colors):
    """What a customer can't be given on the chosen days: gowns needing repair, Out-of-Stock or not returned, the date blocks covering any of those
    days, and the rest days of gowns already back. A gown that is off the website has its rest days left out (they change nothing while it is off);
    one marked Needs Repair that can still be booked keeps showing them. Days that are all in the past show the blocks of those days only: the gowns
    off for a reason with no end date are today's news."""
    state = [] if selection["end"] < today else _state_rows(today, tag_colors)
    off = {row["gown_id"] for row in state if row["off_the_website"]}
    found = _in_range(selection, _blocks())
    if selection["start"] < today:
        found = _newest_ended(found, selection, today)
    dated = [_block_row(block, today, tag_colors) for block in found
             if not (block.reason == GownUnavailability.Reason.COOLDOWN and block.gown_id in off)]
    return sorted(state + dated, key=lambda row: (row["ended"], row["sort"]))


def _released_row(record, today, tag_colors):
    """One released block: what it was, for which days, and who gave the days back and when."""
    kind = REASON_KIND.get(record.reason, OTHER)
    row = _gown_line(record.gown, tag_colors)
    when = timezone.localtime(record.released_at)
    clock = when.strftime("%I:%M %p").lstrip("0")
    row.update({
        "key": f"released-{record.id}", "kind": "released", "status_word": "Released",
        "date_text": _span(record.start_date, record.end_date, today), "date_shown": _unbroken_span(record.start_date, record.end_date, today),
        "date_sub": _days((record.end_date - record.start_date).days + 1), "date_when": f"{_day_word(when.date(), today)}, {clock}",
        "reason": "Rest days" if kind == REST else record.get_reason_display(),
        "detail": " · ".join(part for part in (KIND_WORDS[kind], f"by {record.released_by_name}" if record.released_by_name else "", record.note) if part),
        "sort": (0, 0, "", 0),
    })
    if record.booking_reference:
        row.update({"from_title": "Rest days after a rental", "from_sub": record.booking_reference,
                    "booking_url": f"{reverse('arabela_admin:reservation_records')}?{urlencode({'search': record.booking_reference})}"})
    else:
        added = timezone.localtime(record.blocked_at).date() if record.blocked_at else None
        row.update({"from_title": "Added by staff", "from_sub": f"on {_short(added, today)}" if added else ""})
    return row


def released_rows(selection, today, tag_colors):
    """The blocks staff released that touched the chosen days, the latest release first. A released block is gone from the lists above; this keeps what it
    was. It reads nothing (and the page works as before) while the table is missing, until `migrate` has been run."""
    try:
        with transaction.atomic():
            found = list(ReleasedBlock.objects.select_related("gown")
                         .filter(start_date__lte=selection["end"], end_date__gte=selection["start"]).order_by("-released_at", "-id")[:MAX_RELEASED])
    except DatabaseError:
        return []
    return [_released_row(record, today, tag_colors) for record in found]


def _coming_up(selection):
    return GownUnavailability.objects.filter(start_date__gt=selection["end"]).exclude(_already_back(selection["end"]))


def coming_up_rows(selection, today, tag_colors):
    """The date blocks that start after the chosen days, the soonest first: mostly the rest days of gowns that are still booked."""
    found = (_coming_up(selection).select_related("gown", "auto_for_item__reservation__customer__profile")
             .prefetch_related("auto_for_item__reservation__items").order_by("start_date", "gown__gown_id", "id"))
    return [_block_row(block, today, tag_colors) for block in found]


def _tally(rows, *statuses):
    return {status: sum(1 for r in rows if r["status"] == status) for status in statuses}


def _tally_kinds(rows):
    """The Blocked tile's words: how many need repair (or are in repair), are resting, are blocked for something else, or are off the website."""
    count = lambda *kinds: sum(1 for r in rows if r["kind"] in kinds)
    return {"repair": count(REPAIR_NEEDED, FIX), "resting": count(REST), "other": count(CLEAN, ALTER, OTHER), "out": count(OUT, LOST)}


# ---------------------------------------------------------------- the page
@_require_admin_staff
def gown_monitoring_view(request):
    today = timezone.localdate()
    selection = selection_for(request.GET, today)
    tab = request.GET.get("tab")
    tab = tab if tab in ("return", "blocked") else "prepare"
    asked_show = request.GET.get("show")
    show = asked_show if tab == "blocked" and asked_show in ("soon", "released") else "now"
    tag_colors = SiteSettings.load().tag_colors()
    prepare = prepare_rows(selection, today, tag_colors)
    returns = return_rows(selection, today, tag_colors)
    blocked = blocked_rows(selection, today, tag_colors)
    # All five lists are drawn into the page, which switches between them itself (no reload). The one asked for comes first.
    soon = coming_up_rows(selection, today, tag_colors)
    released = released_rows(selection, today, tag_colors)
    view = show if show in ("soon", "released") else tab
    lists = {"prepare": prepare, "return": returns, "blocked": blocked, "soon": soon, "released": released}
    rows = lists[view]
    panels = [{"key": key, "rows": lists[key], "blocked": key in ("blocked", "soon", "released")} for key in sorted(lists, key=lambda key: key != view)]
    tally = _tally_kinds(blocked)
    return render(request, "arabela_admin/gown-monitoring.html", {
        "page": "gown-monitoring", "tab": tab, "show": show, "selection": selection, "rows": rows, "view": view, "panels": panels,
        "prepare_count": len(prepare), "prepare_tally": _tally(prepare, PROBLEM, PREPARE, READY),
        "return_count": len(returns), "return_tally": _tally(returns, LATE, DUE),
        "blocked_count": len(blocked), "blocked_tally": tally,
        "soon_count": len(soon), "released_count": len(released),
        # a list that reached its limit says so (a view that reaches back can hold years of finished blocks)
        "ended_capped": sum(1 for row in blocked if row["ended"]) >= MAX_ENDED, "released_capped": len(released) >= MAX_RELEASED,
        "max_ended": MAX_ENDED, "max_released": MAX_RELEASED,
        "prepare_url": page_url("prepare", selection["query"]), "return_url": page_url("return", selection["query"]),
        "blocked_url": page_url("blocked", selection["query"]), "soon_url": page_url("blocked", selection["query"], "soon"),
        "released_url": page_url("blocked", selection["query"], "released"),
        "today_url": page_url(tab, None, show), "tomorrow_url": page_url(tab, {"when": "tomorrow"}, show),
        "next_url": page_url(tab, {"when": "next3"}, show), "all_url": page_url(tab, {"when": ALL_DAYS}, show),
        "date_value": "" if selection["mode"] == "next3" else selection["start"].isoformat(),
        "today_iso": today.isoformat(), "last_iso": (today + timedelta(days=MAX_DAYS_AHEAD)).isoformat(),
        "first_day_iso": ALL_FIRST.isoformat(), "last_day_iso": ALL_LAST.isoformat(),
        "custom_open": selection["mode"] in (CUSTOM_DAYS, "date") or bool(selection["error"]),
        "next_days": NEXT_DAYS, "ready_ahead_days": READY_AHEAD_DAYS, "pickup_hours": PICKUP_HOURS,
        # Rest days are added by the system after a rental; staff never pick that reason (the same list as Gown Catalog).
        "block_reasons": [r for r in GownUnavailability.Reason.values if r != GownUnavailability.Reason.COOLDOWN],
    })


@_require_admin_staff
def gown_board_redirect_view(request):
    """The old Gown Board address: Gown Monitoring took its place (a date in the old link is kept)."""
    raw = (request.GET.get("date") or "").strip()
    return redirect(page_url("prepare", {"date": raw} if raw else None))


# ---------------------------------------------------------------- the ready mark
def tell_customer_ready(reservation, item):
    """The bell message (and the email, when customer emails are on) that a booking's gowns are ready: ONE message per booking and pick-up day, naming every
    gown of that day staff marked ready -- marking the next gown brings the same message up to date (unread again) instead of adding another."""
    ready = [i for i in ReservationItem.objects.filter(reservation=reservation, rental_date=item.rental_date).order_by("id") if i.is_ready_for_pickup]
    names = reminders._gown_list(ready)
    day = _long(max(item.rental_date, timezone.localdate()))               # a late pick-up is ready from today, not on the day that passed
    body = f"{READY_OPENING}{names} {'is' if len(ready) == 1 else 'are'}{READY_MIDDLE}{day} ({PICKUP_HOURS}). Reference: {reservation.reference_code}."
    earlier = CustomerMessage.objects.filter(
        recipient_id=reservation.customer_id, category=CustomerMessage.Category.GENERAL, body__startswith=READY_OPENING,
        body__contains=f"{READY_MIDDLE}{day} (", body__endswith=f"Reference: {reservation.reference_code}.",
    ).order_by("-id").first()
    if earlier is not None:
        CustomerMessage.objects.filter(pk=earlier.pk).update(body=body, is_read=False, created_at=timezone.now())
    else:
        CustomerMessage.objects.create(recipient_id=reservation.customer_id, category=CustomerMessage.Category.GENERAL, body=body)
    if getattr(settings, "CUSTOMER_EMAILS_ENABLED", False):
        reservation_id = reservation.pk
        transaction.on_commit(lambda: customer_emails._guarded(_send_ready_email, reservation_id, body))


def _send_ready_email(reservation_id, body):
    reservation = Reservation.objects.select_related("customer").get(pk=reservation_id)
    customer_emails._deliver(reservation.customer, customer_emails.GOWN_READY, customer_emails._reservation_data(reservation, text=body))


def _locked(item_id):
    """The booking and its gown line, both locked (booking first), or (None, None). Two staff pressing at once go one after the other."""
    reservation_id = ReservationItem.objects.filter(pk=item_id).values_list("reservation_id", flat=True).first()
    if reservation_id is None:
        return None, None
    reservation = Reservation.objects.select_for_update(of=("self",)).filter(pk=reservation_id).first()
    item = ReservationItem.objects.select_for_update(of=("self",)).filter(pk=item_id).first()
    return reservation, item


def _refuse(message, status=409):
    return JsonResponse({"error": message}, status=status)


@require_http_methods(["POST"])
@audited('item.ready', 'Bookings', audit_describe.item_ready)
@transaction.atomic
def reservation_item_ready_view(request, item_id):
    """Mark a gown ready for its pick-up: from READY_AHEAD_DAYS before the pick-up day until the return date (a customer may come late), and only when
    nothing keeps it from being ready. Used by Gown Monitoring and by Active Reservations; a gown is only handed over once it is marked."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    reservation, item = _locked(item_id)
    if item is None or reservation is None:
        return _refuse("That gown was not found. The list will refresh.", status=404)
    if reservation.status not in _SCHEDULED_STATUSES or item.stage != STAGE.PICKUP:
        return _refuse("This gown is no longer waiting for pick-up. The list will refresh.")
    today = timezone.localdate()
    if item.return_date < today:
        return _refuse("Its return date has passed. Set a new return date in Active Reservations first.")
    if item.rental_date > today + timedelta(days=READY_AHEAD_DAYS):
        return _refuse(f"It can be marked ready from {_short(item.rental_date - timedelta(days=READY_AHEAD_DAYS), today)}, "
                       f"{READY_AHEAD_DAYS} days before its pick-up.", status=400)
    if item.is_ready_for_pickup:
        who = f" by {staff_display_name(item.ready_by)}" if item.ready_by else ""
        return _refuse(f"It is already marked ready{who}. The list will refresh.")
    why = gown_problems([item], today).get(item.id)
    if why:
        return _refuse(f"It can't be marked ready yet: {why}.")
    tell = reservation.customer_id is not None and item.ready_told_for != item.rental_date
    item.ready_at, item.ready_by, item.ready_for = timezone.now(), request.user, item.rental_date
    if tell:
        item.ready_told_for = item.rental_date
    item.save(update_fields=["ready_at", "ready_by", "ready_for", "ready_told_for", "updated_at"])
    if tell:
        tell_customer_ready(reservation, item)
    if tell:
        message = f"{item.gown_name} is ready. {reservation.display_customer_name} was told."
    elif reservation.customer_id is not None:
        message = f"{item.gown_name} is ready. The customer was already told about this pick-up."
    else:
        message = f"{item.gown_name} is ready. This customer has no website account, so let them know yourself."
    return JsonResponse({"success": True, "told": tell, "message": message})


@require_http_methods(["POST"])
@audited('item.unready', 'Bookings', audit_describe.item_unready)
@transaction.atomic
def reservation_item_unready_view(request, item_id):
    """Take the ready mark back (a mistake, or the gown turned out not to be ready). Nothing is sent to the customer."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    reservation, item = _locked(item_id)
    if item is None or reservation is None:
        return _refuse("That gown was not found. The list will refresh.", status=404)
    if not item.is_ready_for_pickup:
        return _refuse("This gown isn't marked ready any more. The list will refresh.")
    told = item.ready_told_for == item.rental_date and reservation.customer_id is not None
    item.ready_at, item.ready_by, item.ready_for = None, None, None
    item.save(update_fields=["ready_at", "ready_by", "ready_for"])
    message = f"{item.gown_name} is back to To prepare."
    if told:
        message += " The customer was already told it was ready, so let them know."
    return JsonResponse({"success": True, "told": told, "message": message})


# ---------------------------------------------------------------- a gown put back
@require_http_methods(["POST"])
@audited('gown.put_back', 'Gowns', audit_describe.gown_put_back, before=audit_describe.before_gown_put_back)
@transaction.atomic
def gown_put_back_view(request, gown_id):
    """{"action": "repaired"}: the gown's condition becomes Good, and one that was Out-of-Stock goes back on the website. {"action": "available"}:
    an Out-of-Stock gown goes back. Back means Reserved while an approved booking holds it, else Available. Blocked dates are left as they are."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    try:
        data = json.loads(request.body or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        data = None
    action = data.get("action") if isinstance(data, dict) else None
    if action not in ("repaired", "available"):
        return _refuse("Choose what to do with this gown.", status=400)
    gown = Gown.objects.select_for_update().filter(pk=gown_id).first()
    if gown is None:
        return _refuse("That gown was not found. The list will refresh.", status=404)
    if gown.status == Gown.Status.OUT_OF_STOCK and NotReturnedReport.objects.filter(item__gown_id=gown.pk, came_back_at__isnull=True).exists():
        return _refuse("This gown was reported as not returned. When it comes back, press “Gown came back” in Rental History.")
    if action == "repaired":
        if gown.condition != Gown.Condition.NEEDS_REPAIR:
            return _refuse("This gown is no longer marked as needing repair. The list will refresh.")
        gown.condition = Gown.Condition.GOOD
    elif gown.status != Gown.Status.OUT_OF_STOCK:
        return _refuse("This gown is no longer Out-of-Stock. The list will refresh.")
    elif gown.condition == Gown.Condition.NEEDS_REPAIR:
        return _refuse("This gown needs repair. Use Mark repaired. The list will refresh.")
    if gown.status == Gown.Status.OUT_OF_STOCK:
        # The same rule as a check-in (ReservationItem.gown_held_by_another_active_item): only an approved booking makes a gown Reserved.
        held = (ReservationItem.objects.filter(gown_id=gown.pk).exclude(stage__in=ReservationItem.FINISHED_STAGES)
                .exclude(reservation__status__in=[Reservation.Status.PENDING, *_NON_RENTAL_STATUSES]).exists())
        gown.status = Gown.Status.RESERVED if held else Gown.Status.AVAILABLE
    gown.save(update_fields=["condition", "status", "updated_at"])
    today = timezone.localdate()
    message = f"{gown.name} ({gown.gown_id}) is " + ("marked repaired." if action == "repaired" else "back on the website.")
    if gown.status == Gown.Status.RESERVED:
        message += " A booking holds it, so it shows as Reserved."
    block = GownUnavailability.objects.filter(gown=gown, start_date__lte=today, end_date__gte=today).order_by("-end_date", "id").first()
    if block is not None:
        why = "rest days" if block.reason == GownUnavailability.Reason.COOLDOWN else block.get_reason_display().lower()
        message += f" It is still blocked until {_short(block.end_date, today)} ({why}). Release those days if it is ready."
    return JsonResponse({"success": True, "status": gown.status, "message": message})
