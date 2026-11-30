"""What staff should know about a customer from earlier bookings: no-shows and gowns not returned. A website account is matched by account, a
walk-in by the phone number. Read for a whole list at once (one question for the gowns, one for old cancellations)."""
from django.db.models import Q
from django.utils import timezone

from reservations.models import CancellationRecord, ReservationItem


def phone_key(phone):
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    return digits[-10:] if len(digits) >= 10 else ""


def _day(value):
    return f"{value:%b} {value.day}" if value else ""


def _events(customer_ids, phones):
    """[(kind, booking id, code, customer id, phone key, day)] of every mark belonging to one of these accounts or phone numbers."""
    who = Q()
    if customer_ids:
        who |= Q(reservation__customer_id__in=customer_ids)
    for key in phones:
        who |= Q(reservation__phone__endswith=key)
    if not who:
        return []
    found = {}
    rows = ReservationItem.objects.filter(who, Q(no_show=True) | Q(not_returned=True)).values_list(
        "no_show", "not_returned", "reservation_id", "reservation__reference_code", "reservation__customer_id", "reservation__phone",
        "returned_on", "updated_at")
    for no_show, lost, booking, code, customer, phone, back, updated in rows:
        if no_show:
            found.setdefault(("no_show", booking), (code, customer, phone_key(phone), timezone.localtime(updated).date()))
        if lost:
            found.setdefault(("not_returned", booking), (code, customer, phone_key(phone), back))
    # a booking cancelled as "not picked up" before no-shows were marked gown by gown
    old = CancellationRecord.objects.filter(who, reason=CancellationRecord.Reason.NOT_PICKED_UP).values_list(
        "reservation_id", "reservation__reference_code", "reservation__customer_id", "reservation__phone", "cancelled_at")
    for booking, code, customer, phone, when in old:
        found.setdefault(("no_show", booking), (code, customer, phone_key(phone), timezone.localtime(when).date()))
    return [(kind, booking, *facts) for (kind, booking), facts in found.items()]


def _words(kind, rows):
    count = len(rows)
    latest = max(rows, key=lambda r: (r[5] is not None, r[5] or timezone.localdate()))
    name = "No-show" if kind == "no_show" else "Gown not returned"
    return f"{name}: {count} time{'' if count == 1 else 's'} ({latest[2]}{', ' + _day(latest[5]) if latest[5] else ''})"


def marks_for(reservations):
    """{booking id: [words]} for these bookings, from their customers' OTHER bookings."""
    reservations = list(reservations)
    events = _events({r.customer_id for r in reservations if r.customer_id}, {phone_key(r.phone) for r in reservations if phone_key(r.phone)})
    out = {}
    for r in reservations:
        mine = {}
        for event in events:
            kind, booking, code, customer, phone, day = event
            if booking == r.pk:
                continue
            if (r.customer_id and customer == r.customer_id) or (phone_key(r.phone) and phone == phone_key(r.phone)):
                mine.setdefault(kind, []).append((kind, booking, code, customer, phone, day))
        if mine:
            out[r.pk] = [_words(kind, mine[kind]) for kind in ("no_show", "not_returned") if kind in mine]
    return out


def marks_of(customer_id=None, phone=""):
    """The words for one person about to be booked (New Booking)."""
    key = phone_key(phone)
    events = _events({customer_id} if customer_id else set(), {key} if key else set())
    mine = {}
    for event in events:
        mine.setdefault(event[0], []).append(event)
    return [_words(kind, mine[kind]) for kind in ("no_show", "not_returned") if kind in mine]
