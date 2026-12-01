"""Late pick-up, no-show and cancelling: what the shop keeps of the SECURITY DEPOSIT (the shop's rules of 2026-11-30).

  * A day is MISSED when pick-up time ends (7:00 PM) on a pick-up day of a gown that is still in the shop.
  * LATE PICK-UP -- the customer comes on a later day: the booking's fee per day for every pick-up day that passed before the day they take the
    gown, per gown, never more than that gown's share of the deposit. A day another fee charges is not charged again: a booked extra day, or a day
    past the return date (the late return fee).
  * CANCELLING (the rental and everything else paid always goes back):
      - within 24 hours of booking, before any pick-up time ended: the whole deposit goes back;
      - booked 10 or more days before the first pick-up: none of it goes back;
      - booked 9 days or fewer before: all of it goes back before the pick-up day; from the pick-up day on, the fee per day for each pick-up day
        (the pick-up day itself counts), per gown.
  * NO-SHOW (staff mark it): booked 10 or more days before, the gown's whole share; else the fee per day for each missed day, up to the share.
  * The shop's fault: the whole deposit goes back.

Pure arithmetic: the caller loads the booking and saves the outcome (reservations/cancellation.py keeps it on the booking, so it never changes later)."""
from datetime import timedelta
from decimal import ROUND_DOWN, Decimal

from django.utils import timezone

from gowns.availability import PICKUP_CLOSES
from reservations.models import ReservationItem

ZERO = Decimal("0.00")
LONG_NOTICE_DAYS = 10                      # booked this many days (or more) before pick-up: the deposit is not refunded on a cancel or no-show
GRACE = timedelta(hours=24)                # cancelled this soon after booking: everything goes back

# which part of the rule decided (CancellationRecord.rule)
DAY_ONE, EARLY, LONG_NOTICE, DAILY, NO_SHOW, SHOP = "day_one", "early", "long_notice", "daily", "no_show", "shop"


def _local(now=None):
    return timezone.localtime(now or timezone.now())


def _days(count):
    return f"{count} day{'' if count == 1 else 's'}"


def booked_day(reservation):
    return timezone.localtime(reservation.created_at).date()


def lead_days(reservation, items):
    """How many days before the first pick-up (as first booked) the booking was made."""
    firsts = [i.original_rental_date or i.rental_date for i in items]
    return (min(firsts) - booked_day(reservation)).days if firsts else 0


def long_notice(reservation, items):
    return lead_days(reservation, items) >= LONG_NOTICE_DAYS


def hours_over(now=None):
    """Today's pick-up (and return) time has ended: it is 7:00 PM or later on the shop's clock."""
    return _local(now).time() >= PICKUP_CLOSES


def missed_days(item, now=None):
    """The pick-up days of this (still waiting) gown whose pick-up time has ended."""
    now = _local(now)
    days = (now.date() - item.rental_date).days + (1 if now.time() >= PICKUP_CLOSES else 0)
    return max(days, 0)


def days_late(item, today):
    """How late the pick-up of a waiting gown is, as the lists word it. Today: the missed days (today counts once 7 PM passed), the same
    number the money is worked out from; for another day, the days between."""
    return missed_days(item) if today == timezone.localdate() else max((today - item.rental_date).days, 0)


def is_missed(item, now=None):
    return item.stage == ReservationItem.Stage.PICKUP and missed_days(item, now) > 0


def gown_share(reservation, items):
    """One gown's part of the booking's deposit (every gown booked counts, also one cancelled since)."""
    count = len(items) or 1
    return (Decimal(reservation.security_deposit or 0) / count).quantize(Decimal("0.01"), rounding=ROUND_DOWN)


def _rate(reservation):
    return Decimal(int(reservation.late_fee_per_day or 0))


def late_pickup_days(item, today):
    """Pick-up days that passed before `today`, the day the gown is taken, that no other fee charges. A free-days booking: only the passed days inside
    its free days, because the booked days outside them are extra days and the days past the return date are late return days. An older booking: the
    passed days up to the return date first booked, because the days after it are the date change or late return fee."""
    first, last = item.rental_date, today - timedelta(days=1)
    if item.uses_free_days:
        first = max(first, item.free_pickup_date)
        last = min(last, item.free_return_date, item.return_date)
    else:
        last = min(last, item.original_return_date or item.return_date)
    return max((last - first).days + 1, 0)


def late_pickup_charge(reservation, item, items, today=None):
    """(days, amount) taken from the deposit when this gown is picked up `today`."""
    days = late_pickup_days(item, today or timezone.localdate())
    amount = min(days * _rate(reservation), gown_share(reservation, items))
    return (days, amount) if amount > 0 else (0, ZERO)


def no_show_charges(reservation, gowns, items, now=None):
    """[{"item", "days", "keeps"}] for gowns marked as a no-show (`gowns`: waiting ones; `items`: every gown of the booking)."""
    long = long_notice(reservation, items)
    share, rate = gown_share(reservation, items), _rate(reservation)
    out = []
    for item in gowns:
        days = missed_days(item, now)
        keeps = (share if long else min(days * rate, share)) if days > 0 else ZERO
        out.append({"item": item, "days": days, "keeps": keeps})
    return out


def cancel_outcome(reservation, gowns, items, *, reason, available, now=None):
    """What cancelling does to the deposit when it ends the whole booking. `gowns`: the ones being cancelled (none picked up); `items`: every gown
    of the booking; `available`: the deposit paid that nothing has been taken from yet. -> {"rule", "days", "kept", "back"} (kept + back =
    available). `reason`: "shop", "no_show", or anything else (the customer's own choice to cancel)."""
    now = _local(now)
    available = max(Decimal(available or 0), ZERO)
    rate, share = _rate(reservation), gown_share(reservation, items)

    def outcome(rule, kept, days=0):
        kept = min(max(kept, ZERO), available)
        return {"rule": rule, "days": days, "kept": kept, "back": available - kept}

    if reason == "shop":
        return outcome(SHOP, ZERO)
    missed = max((missed_days(i, now) for i in gowns), default=0)
    if reason == "no_show" and missed > 0:
        charges = no_show_charges(reservation, gowns, items, now)
        kept = available if long_notice(reservation, items) else sum((c["keeps"] for c in charges), ZERO)
        return outcome(NO_SHOW, kept, missed)
    if missed == 0 and reservation.created_at and now - timezone.localtime(reservation.created_at) <= GRACE:
        return outcome(DAY_ONE, ZERO)
    if long_notice(reservation, items):
        return outcome(LONG_NOTICE, available, missed)
    today = now.date()
    due = [i for i in gowns if today >= i.rental_date]
    if not due:
        return outcome(EARLY, ZERO)
    per_gown = [max(missed_days(i, now), 1) for i in due]
    return outcome(DAILY, sum((min(days * rate, share) for days in per_gown), ZERO), max(per_gown))


def rule_words(rule, days=0, rate=0, *, customer=False):
    """One short sentence saying why: the same words on the cancel window, the messages and the admin."""
    you = "You" if customer else "The customer"
    if rule == DAY_ONE:
        return "Cancelled within 24 hours of booking: the deposit goes back."
    if rule == EARLY:
        return "Booked 9 days or fewer before pick-up and cancelled before the pick-up day: the deposit goes back."
    if rule == LONG_NOTICE:
        return f"{you} booked {LONG_NOTICE_DAYS} or more days before pick-up, so the deposit is not refunded."
    if rule == DAILY:
        return f"₱{int(rate or 0):,} per gown is kept for each pick-up day ({_days(days)})."
    if rule == NO_SHOW:
        return f"Not picked up: {_days(days)} missed."
    if rule == SHOP:
        return "The shop could not give the gown: the whole deposit goes back."
    return ""
