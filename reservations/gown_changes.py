"""Changing the gown of a booking before pick-up: the ONE set of rules and the ONE way of saving it, for the customer's website and the admin.

  blocked_reason(...)   why this gown line can't be changed now ('' when it can)
  taken(...)            which gowns are not free for the line's days (the rule date changes use: date_changes.schedule_conflict)
  money_with(...)       what the booking's money would be with another price (reservations/ledger.statement, changed in memory only)
  change(...)           checks everything again with the booking and the gowns locked, saves the change, frees the old gown and makes the slip

The dates never change here. The security deposit never changes. A dearer gown leaves a balance; money paid over the new rental is held for
the customer and goes back with the deposit (reservations/ledger.py). Old receipts are never touched: the Gown Change Slip says what changed."""
from collections import Counter
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone

from accounts.roles import staff_display_name
from gowns.models import COOLDOWN_DAYS, Gown, GownUnavailability
from reservations import cancel_requests, date_changes, date_requests, gateway, ledger, payments
from reservations.ledger import ZERO, money, peso
from reservations.models import (
    CancelRequest, DateChangeRequest, GownChange, GownChangeSequence, PaymentAttempt, Reservation, ReservationItem, ReservationStatusEvent,
)

CUSTOMER_LIMIT = 2              # changes a customer may make online, for each gown of a booking
CUSTOMER_DAYS_BEFORE = 3        # ... up to this many days before its pick-up
CHANGED_LABEL = "Gown changed"
STAFF_NOTE_LABEL = "Gown changed by staff"
RUNNING = (Reservation.Status.CONFIRMED, Reservation.Status.ACTIVE, Reservation.Status.OVERDUE)
TAKEN_FOR_CUSTOMER = "That gown was just taken for your dates. Please choose another one."


class ChangeError(Exception):
    """The gown can't be changed; nothing has been changed. `message` is written for whoever asked."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


def _short(day):
    return f"{day:%b} {day.day}"


def customer_changes(item):
    """How many times the customer has already changed this gown line online."""
    return GownChange.objects.filter(item_id=item.pk, by=GownChange.By.CUSTOMER).count()


def customer_last_day(item):
    """The last day the customer may change this line online."""
    return item.rental_date - timedelta(days=CUSTOMER_DAYS_BEFORE)


def blocked_reason(reservation, item, *, customer=False, today=None, used=None):
    """Why this gown line can't be changed now, in words for whoever asks, or '' when it can. `used`: the customer's changes so far, when the
    caller has counted them already."""
    today = today or timezone.localdate()
    if item.stage == ReservationItem.Stage.CANCELLED:
        return "This gown was cancelled."
    if reservation.status not in RUNNING:
        return "Only a confirmed booking can have its gown changed."
    if item.stage != ReservationItem.Stage.PICKUP:
        return "The gown has already been picked up, so it can't be changed."
    if item.return_date < today:
        return ("The rental days have passed. Please call the shop." if customer
                else "The rental days have passed. Change the dates first.")
    if customer:
        if (used if used is not None else customer_changes(item)) >= CUSTOMER_LIMIT:
            return f"You have used your {CUSTOMER_LIMIT} gown changes for this gown. Please call the shop."
        if today > customer_last_day(item):
            return f"Online gown changes close {CUSTOMER_DAYS_BEFORE} days before the pick-up. Please call the shop."
    if date_requests.waiting(reservation.pk) is not None:
        return ("A date change is waiting for payment. Pay it, or call the shop, before changing the gown." if customer
                else "A date change is waiting for payment. Finish or cancel it first.")
    if cancel_requests.pending_for(reservation) is not None:
        return ("The shop is checking this booking. Please call the shop." if customer
                else "A cancel request is waiting for an answer. Answer it first.")
    return ""


def customer_offer(reservation, item, today=None):
    """What the customer's booking page says about changing this gown: None for a line that is not waiting for pick-up, else
    {"allowed", "why", "left", "limit", "until"}."""
    if item.stage != ReservationItem.Stage.PICKUP:
        return None
    used = customer_changes(item)
    why = blocked_reason(reservation, item, customer=True, today=today, used=used)
    return {"allowed": not why, "why": why, "left": max(CUSTOMER_LIMIT - used, 0), "limit": CUSTOMER_LIMIT, "until": customer_last_day(item)}


def open_to_customer(reservations, today=None):
    """The ids of these bookings' gown lines their customer may change online now (what blocked_reason(customer=True) allows), in a few queries
    for the whole list. The bookings' items must be loaded."""
    today = today or timezone.localdate()
    ids = [r.pk for r in reservations]
    if not ids:
        return set()
    used = Counter(GownChange.objects.filter(reservation_id__in=ids, by=GownChange.By.CUSTOMER).values_list("item_id", flat=True))
    busy = set(DateChangeRequest.objects.filter(reservation_id__in=ids, status=DateChangeRequest.Status.WAITING, expires_at__gt=timezone.now())
               .values_list("reservation_id", flat=True))
    busy |= set(CancelRequest.objects.filter(reservation_id__in=ids, status=CancelRequest.Status.PENDING).values_list("reservation_id", flat=True))
    allowed = set()
    for r in reservations:
        if r.status not in RUNNING or r.pk in busy:
            continue
        for item in r.items.all():
            if (item.stage == ReservationItem.Stage.PICKUP and item.return_date >= today and used[item.pk] < CUSTOMER_LIMIT
                    and today <= customer_last_day(item)):
                allowed.add(item.pk)
    return allowed


def taken(item, gown_ids, *, today=None):
    """{gown id: (why, first day, last day)} for those of `gown_ids` that can't take this line: its days from the pick-up (or today, when that
    has passed) to the return must touch no booking, block or held date change of the gown, and a LATER booking must not start inside the rest
    days after the return. The same rule as date_changes.schedule_conflict (a test keeps them in step), for many gowns at once.
    why: "booked", "rest", "held" or "blocked"."""
    today = today or timezone.localdate()
    start, end = max(item.rental_date, today), item.return_date
    rest_end = end + timedelta(days=COOLDOWN_DAYS)
    gown_ids = list(gown_ids)
    found = {}
    if not gown_ids:
        return found
    for gown_id, first, last in (date_changes.holding_items(gown_ids).filter(rental_date__lte=rest_end, return_date__gte=start)
                                 .exclude(id=item.id).order_by("rental_date").values_list("gown_id", "rental_date", "return_date")):
        found.setdefault(gown_id, ("rest" if first > end else "booked", first, last))
    for gown_id, first, last in (date_changes.held_requests(gown_ids).filter(hold_start__lte=rest_end, hold_end__gte=start)
                                 .exclude(item_id=item.id).order_by("hold_start").values_list("gown_id", "hold_start", "hold_end")):
        found.setdefault(gown_id, ("held", first, last))
    for gown_id, first, last in (GownUnavailability.objects.filter(gown_id__in=gown_ids, start_date__lte=end, end_date__gte=start)
                                 .exclude(auto_for_item_id=item.id).order_by("start_date").values_list("gown_id", "start_date", "end_date")):
        found.setdefault(gown_id, ("blocked", first, last))
    return found


def taken_words(entry):
    """What staff read beside a gown that can't be chosen: "Taken Nov 28 - Nov 30"."""
    why, first, last = entry
    span = _short(first) if first == last else f"{_short(first)} – {_short(last)}"
    if why == "rest":
        return f"Booked again {_short(first)} (no rest days)"
    if why == "held":
        return f"Held {span}"
    if why == "blocked":
        return f"Blocked {span}"
    return f"Taken {span}"


def new_rental(booking, item, price):
    """The booking's gown rental once `item` costs `price` instead."""
    rental = ledger.rental_due(booking) - money(item.rental_price) + money(price)
    if rental < 0:
        raise ChangeError("The rental of this booking doesn't add up, so the gown can't be changed here. Please contact the developer.", 409)
    return rental


def money_with(booking, item, price, today=None):
    """The booking's Statement as if `item` (one of booking.items.all()) cost `price`. Changed in memory only, then put back."""
    kept = (item.rental_price, booking.rental_subtotal, booking.total_amount, booking.gown_changed)
    rental = new_rental(booking, item, price)
    item.rental_price, booking.rental_subtotal = money(price), rental
    booking.total_amount, booking.gown_changed = rental + money(booking.security_deposit), True
    try:
        return ledger.statement(booking, today)
    finally:
        item.rental_price, booking.rental_subtotal, booking.total_amount, booking.gown_changed = kept


def money_words(statement):
    """The money after a change in one short sentence: what is still to pay and what is held or comes back."""
    parts = []
    if statement.balance_due > 0:
        parts.append(f"Still to pay: {peso(statement.balance_due)}.")
    if statement.change_held > 0:
        parts.append(f"{peso(statement.change_held)} is held and returned with the security deposit.")
    if statement.rental_to_return > 0:
        parts.append(f"{peso(statement.rental_to_return)} is to be given back.")
    return " ".join(parts) or "Nothing more to pay."


def loaded(reservation_id):
    return Reservation.objects.prefetch_related("items", "payments", "deductions", "receipt_records").get(pk=reservation_id)


def twins(gown, exclude_id=None):
    """The physical gowns a customer cannot tell apart from `gown` (same name, category, size and price) that may be rented, oldest first."""
    units = Gown.objects.filter(name__iexact=gown.name, category=gown.category, size=gown.size, rental_price=gown.rental_price)
    units = units.exclude(status=Gown.Status.OUT_OF_STOCK).order_by("id")
    return [u for u in units if u.pk != exclude_id]


def same_to_a_customer(item, gown):
    """Whether `gown` looks like the one already booked on this line (same name, size and price)."""
    return item.gown_name.casefold() == gown.name.casefold() and item.size == gown.size and money(item.rental_price) == money(gown.rental_price)


def _close_payment_pages(reservation_id):
    """A payment page left open would be paid at the old price: close every one first. Refuses when money has just come in, or a page can't be closed."""
    from gowns import counter_payment

    if counter_payment.close_open(reservation_id):
        raise ChangeError("An online payment of this booking just arrived. Please look at the amounts again, then try once more.", 409)
    if counter_payment.open_pages(reservation_id).filter(status=PaymentAttempt.Status.CREATED).exists():
        raise ChangeError("An open payment page of this booking could not be closed just now. Please try again in a moment.", 409)


def _slip(number, booking, old, new, item, before, after, *, by_name, pay_online):
    local = timezone.localtime(timezone.now())
    return {
        "title": "GOWN CHANGE SLIP", "number": number, "shop": payments._shop(),
        "when": f"{local:%b} {local.day}, {local.year} {local.hour % 12 or 12}:{local:%M} {'AM' if local.hour < 12 else 'PM'}",
        "booking": booking.reference_code, "customer": booking.display_customer_name, "phone": booking.phone, "served_by": by_name,
        "gowns": [], "method": "", "reference": "",
        "slip": {
            "old": old, "new": new,
            "dates": {"event": ledger.long_day(item.effective_event_date), "pickup": ledger.long_day(item.rental_date),
                      "return": ledger.long_day(item.return_date)},
            "rental_before": f"{before.rental:.2f}", "rental": f"{after.rental:.2f}", "deposit": f"{after.deposit:.2f}",
            "fees": f"{after.total_deduction:.2f}", "paid": f"{after.paid_net:.2f}", "to_pay": f"{after.balance_due:.2f}",
            "held": f"{after.change_held:.2f}", "give_back": f"{after.rental_to_return:.2f}", "pay_online": pay_online,
        },
    }


def change(*, item_id, gown_id, user, by, expected_price=None, request_id="", today=None):
    """Change the gown of one booking line. `by`: GownChange.By (a customer may only change their own booking, within their limits; they get any
    free unit that looks like the one they chose). `expected_price`: the price the screen showed -- a price changed since is refused.
    Returns the GownChange (an earlier one when `request_id` was already used). ChangeError: nothing was changed."""
    by_customer = by == GownChange.By.CUSTOMER
    request_id = (request_id or "")[:40] or None
    lines = ReservationItem.objects.filter(pk=item_id)
    if by_customer:
        lines = lines.filter(reservation__customer=user)
    reservation_id = lines.values_list("reservation_id", flat=True).first()
    if reservation_id is None:
        raise ChangeError("That booking was not found.", 404)

    def earlier():
        found = GownChange.objects.filter(request_id=request_id).first() if request_id else None
        if found is not None and found.item_id != item_id:
            raise ChangeError("Please refresh the page and try again.", 409)
        return found

    done = earlier()
    if done is not None:
        return done
    booking = loaded(reservation_id)
    line = next(i for i in booking.items.all() if i.pk == item_id)
    reason = blocked_reason(booking, line, customer=by_customer, today=today)
    if reason:                                  # said before any payment page is touched; checked again under the lock
        raise ChangeError(reason, 409)
    _close_payment_pages(reservation_id)

    try:
        with transaction.atomic():
            return _save(reservation_id, item_id, gown_id, user=user, by=by, expected_price=expected_price, request_id=request_id,
                         today=today or timezone.localdate(), earlier=earlier)
    except IntegrityError:
        done = earlier()
        if done is not None:
            return done
        raise ChangeError("This change could not be saved just now. Please try again.", 409)


def _save(reservation_id, item_id, gown_id, *, user, by, expected_price, request_id, today, earlier):
    by_customer = by == GownChange.By.CUSTOMER
    # The booking's row first (the order payments, pick-ups and date changes lock in).
    list(Reservation.objects.select_for_update(of=("self",)).filter(pk=reservation_id))
    done = earlier()
    if done is not None:
        return done
    booking = loaded(reservation_id)
    item = next(i for i in booking.items.all() if i.pk == item_id)
    reason = blocked_reason(booking, item, customer=by_customer, today=today)
    if reason:
        raise ChangeError(reason, 409)
    chosen = Gown.objects.filter(pk=gown_id).first()
    if chosen is None:
        raise ChangeError("That gown wasn't found. Please look for it again.", 404)
    if by_customer and same_to_a_customer(item, chosen):
        raise ChangeError("That is the gown you already have. Please choose a different one.")
    candidates = twins(chosen, exclude_id=item.gown_id) if by_customer else [chosen]
    # Lock the gowns one by one in the shop's order (name, then number), like New Booking and checkout, so nothing can deadlock; whoever is
    # second waits here and then sees the first one's booking.
    wanted = {g.pk for g in candidates} | ({item.gown_id} if item.gown_id else set())
    locked = {}
    for row in sorted(Gown.objects.filter(pk__in=wanted), key=lambda g: (g.name.casefold(), g.pk)):
        locked[row.pk] = Gown.objects.select_for_update().get(pk=row.pk)
    busy = taken(item, [g.pk for g in candidates], today=today)
    new = next((locked[g.pk] for g in candidates if locked[g.pk].status != Gown.Status.OUT_OF_STOCK and g.pk not in busy), None)
    if new is None:
        if by_customer:
            raise ChangeError(TAKEN_FOR_CUSTOMER, 409)
        why = busy.get(chosen.pk)
        raise ChangeError(f"{chosen.name} ({chosen.gown_id}) can't be chosen: {taken_words(why).lower() if why else 'it is Out-of-Stock'}.", 409)
    if new.pk == item.gown_id:
        raise ChangeError("That gown is already booked on this line.")
    price = money(new.rental_price)
    if price <= 0:
        raise ChangeError("That gown has no rental price yet. Set its price in Gown Catalog first.", 409)
    if expected_price is not None and money(expected_price) != price:
        raise ChangeError("The price of this gown changed. Please look at it again.", 409)

    payments.ensure_rows(booking)
    booking = loaded(reservation_id)
    item = next(i for i in booking.items.all() if i.pk == item_id)
    before = ledger.statement(booking, today)
    rental_after = new_rental(booking, item, price)
    old_gown = locked.get(item.gown_id)
    old = {"name": item.gown_name, "size": item.size, "price": f"{money(item.rental_price):.2f}", "code": old_gown.gown_id if old_gown else ""}
    old_name, old_price = item.gown_name, money(item.rental_price)

    # The old gown never left the shop: its days and its rest days are free at once (its catalog status too, unless another booking needs it).
    if old_gown is not None and old_gown.status == Gown.Status.RESERVED and not item.gown_held_by_another_active_item:
        old_gown.status = Gown.Status.AVAILABLE
        old_gown.save(update_fields=["status", "updated_at"])
    GownUnavailability.objects.filter(auto_for_item_id=item.pk).delete()

    ReservationItem.objects.filter(pk=item.pk).update(
        gown=new, gown_name=new.name[:150], gown_slug=new.slug, gown_photo_url=(new.photo_url or "")[:500], size=new.size, rental_price=price,
        ready_at=None, ready_by=None, ready_for=None, ready_told_for=None, updated_at=timezone.now())
    Reservation.objects.filter(pk=reservation_id).update(
        rental_subtotal=rental_after, total_amount=rental_after + money(booking.security_deposit), gown_changed=True, updated_at=timezone.now())
    GownUnavailability.objects.create(
        gown=new, start_date=item.return_date + timedelta(days=1), end_date=item.return_date + timedelta(days=COOLDOWN_DAYS),
        reason=GownUnavailability.Reason.COOLDOWN,
        note="Auto-added post-rental cooldown. Shorten or release it once the gown's checked and ready to go out again.", auto_for_item_id=item.pk)
    if new.status == Gown.Status.AVAILABLE:
        new.status = Gown.Status.RESERVED
        new.save(update_fields=["status", "updated_at"])

    booking = loaded(reservation_id)
    item = next(i for i in booking.items.all() if i.pk == item_id)
    after = ledger.statement(booking, today)
    if after.refunded > after.refundable_total or after.deposit_given > after.deposit_refundable:
        raise ChangeError("Money was already handed back on this booking, so this change can't be saved. Cancel that receipt first, or ask the owner.", 409)

    by_name = "Online (customer)" if by_customer else staff_display_name(user)
    number = GownChangeSequence.next_number(timezone.localtime(timezone.now()).year)
    new_facts = {"name": item.gown_name, "size": item.size, "price": f"{price:.2f}", "code": new.gown_id}
    pay_online = booking.customer_id is not None and gateway.enabled()
    saved = GownChange.objects.create(
        reservation_id=reservation_id, item_id=item.pk, slip_number=number, by=by, changed_by=user if getattr(user, "pk", None) else None,
        changed_by_name=by_name, old_gown_name=old_name, new_gown_name=item.gown_name, old_price=old_price, new_price=price,
        request_id=request_id, snapshot=_slip(number, booking, old, new_facts, item, before, after, by_name=by_name, pay_online=pay_online))

    words = money_words(after)
    ReservationStatusEvent.record(
        booking, CHANGED_LABEL, item=item, detail=f"{old_name} changed to {item.gown_name}. Rental now {peso(after.rental)}. {words} Slip {number}.",
        actor=ReservationStatusEvent.Actor.CUSTOMER if by_customer else ReservationStatusEvent.Actor.STAFF)
    if not by_customer:
        ReservationStatusEvent.record(
            booking, STAFF_NOTE_LABEL, item=item, detail=f"Changed by {by_name}: {old.get('code') or old_name} to {new.gown_id}.",
            actor=ReservationStatusEvent.Actor.STAFF, staff_only=True)
    payments._notify(
        booking, None, f"The gown of {booking.reference_code} was changed from {old_name} to {item.gown_name}. Rental now {peso(after.rental)}. {words} "
        f"Gown Change Slip {number}.", subject=f"Your gown was changed - {booking.reference_code}", heading="Your gown was changed")
    return saved
