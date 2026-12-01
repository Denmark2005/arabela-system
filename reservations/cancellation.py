"""Cancelling a booking, or just some of its gowns: what the admin's "Cancel booking" and "Cancel gown" do, and how a cancelled
booking is described on All Bookings.

Only a gown nobody has picked up yet can be cancelled. Two ways:
  * the WHOLE booking (cancel_by_staff) -- only while no gown in it has gone out, like the customer's own Cancel;
  * one or more GOWNS (cancel_gowns_by_staff) -- for a booking where some gowns went out or were returned and the rest never
    got collected. The cancelled gowns stop holding anything, and the booking carries on with the others. When the last gown
    left in a booking is cancelled, the whole booking becomes Cancelled, exactly as if it had been cancelled whole.
The refund rule (reservations/ledger.py): when a whole booking is cancelled everything the customer paid besides the security deposit
(rental, extra days) is to be given back from the Payments page (Reservation.refunds_rental); how much of the DEPOSIT goes back is decided by
the cancellation rule (reservations/pickup_rules.py: when they booked, when they cancel, a no-show, the shop's fault), saved on the booking as
Reservation.deposit_rule_back; staff may give back more. When only some gowns are cancelled, their rental is no longer counted and any of it
already paid goes back (ReservationItem.rental_dropped); the deposit stays on the booking and is settled with the gowns that really went out
(Reservation.deposit_returned_on) -- less the charge of a gown marked as a no-show (a Deduction). Who cancelled and when are read back from the
booking's own status log (ReservationStatusEvent); WHY is saved in the booking's CancellationRecord, together with the customer's request to
get the rest of the deposit back: they may ask while cancelling or in the ASK_DAYS days after, once; asking is never a promise -- staff answer
(reservations/payments.py decide_deposit)."""
from datetime import datetime, time, timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from django.utils.formats import date_format

from accounts.models import CustomerMessage
from accounts.services import sync_cancellation_flag
from gowns.models import Gown, GownUnavailability
from reservations import date_requests, ledger, pickup_rules
from reservations.models import CancellationRecord, Deduction, Reservation, ReservationItem, ReservationStatusEvent

# Written when the CUSTOMER cancels on the website (gowns.views.reservation_item_cancel).
CUSTOMER_CANCEL_LABEL = "Reservation cancelled"
# Written when STAFF cancel. The customer sees this one on their timeline, and it is what sends them the email.
SHOP_CANCEL_LABEL = "Reservation cancelled by Arabela"
# Staff-only twin of the line above: which staff member did it, and the reason in the shop's own words.
STAFF_NOTE_LABEL = "Booking cancelled by staff"
# Written when staff cancel only some gowns of a booking (the customer is emailed for it; the label decides the wording).
GOWN_CANCEL_LABEL = "Gown cancelled by Arabela"
GOWNS_CANCEL_LABEL = "Gowns cancelled by Arabela"
GOWN_STAFF_NOTE_LABEL = "Gown cancelled by staff"
DEPOSIT_SETTLED_LABEL = "Security deposit settled"

# key -> (what staff read in the shop's records, what the customer is told). "other" is told whatever staff wrote in the note.
REASONS = {
    "no_show": ("The gown was not picked up", "The gown was not picked up."),
    "customer_asked": ("The customer asked to cancel", "You asked us to cancel."),
    "shop": ("The shop could not give the gown", "We could not give you your gown."),
    "other": ("Another reason", ""),
}
NOTE_MAX = 150

# What the customer may choose when cancelling on the website, in the order the list shows them. The first one offers Change gown instead
# (templates/partials/cancel_dialog.html).
CUSTOMER_REASONS = ((CancellationRecord.Reason.DIFFERENT_GOWN.value, "I want a different gown"),) + tuple(
    (choice.value, choice.label) for choice in (
        CancellationRecord.Reason.EVENT_CANCELLED, CancellationRecord.Reason.BETTER_GOWN, CancellationRecord.Reason.CHANGED_DATE,
        CancellationRecord.Reason.UNEXPECTED_COST, CancellationRecord.Reason.OTHER,
    ))
DAILY_LIMIT = 5                 # cancellations a customer may make online in one day (the shop's own clock); a gown change is not one
ASK_DAYS = 3                    # days after the day of cancelling in which the customer may still ask for the deposit
ASKED_EVENT = "Asked for the security deposit back"
NO_REASON = "No reason recorded"


class CannotCancel(Exception):
    """The booking can't be cancelled right now. `message` is written for staff; `status` is the HTTP answer to give."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


def _peso(amount):
    return f"₱{amount:,.2f}"


def _day(moment):
    return date_format(timezone.localtime(moment), "M j, Y")


def _join_names(names):
    """'A', 'A and B', 'A, B and C'."""
    names = list(names)
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def _compact_names(items, limit=3):
    """Short enough for a one-line timeline entry (300 characters): the first few gowns by name, then 'and N more'."""
    names = [item.gown_name for item in items]
    if len(names) <= limit:
        return _join_names(names)
    return f"{', '.join(names[:2])} and {len(names) - 2} more"


def _reason_or_error(reason_key, note):
    """(reason pair, trimmed note) for a valid reason, else CannotCancel -- the same two checks for both ways of cancelling."""
    reason = REASONS.get(reason_key)
    if reason is None:
        raise CannotCancel("Choose why this is being cancelled.")
    note = (note or "").strip()[:NOTE_MAX]
    if reason_key == "other" and not note:
        raise CannotCancel("Please write the reason in the note.")
    return reason, note


def can_cancel(reservation, items):
    """True when the admin may cancel this booking as a whole: approved, and every gown still part of it is waiting for pick-up.
    A gown the shop already cancelled is no longer part of the booking, so it counts neither for nor against."""
    live = [item for item in items if item.stage != ReservationItem.Stage.CANCELLED]
    return (
        reservation.status in (Reservation.Status.CONFIRMED, Reservation.Status.ACTIVE)
        and bool(live)
        and all(item.stage == ReservationItem.Stage.PICKUP for item in live)
    )


def can_cancel_gowns(reservation):
    """True when this booking is one whose gowns staff may cancel one by one (approved, not cancelled/rejected/pending)."""
    return reservation.status in (
        Reservation.Status.CONFIRMED, Reservation.Status.ACTIVE, Reservation.Status.OVERDUE,
    )


def _with_money(reservation):
    """The booking with everything a statement reads: itself when a list page already loaded it, else read fresh (one booking)."""
    loaded = getattr(reservation, "_prefetched_objects_cache", {})
    if {"items", "payments", "deductions", "receipt_records"} <= set(loaded):
        return reservation
    return Reservation.objects.prefetch_related("items", "payments", "deductions", "receipt_records").get(pk=reservation.pk)


def money_back(reservation):
    """The money a CANCELLED booking is still to get back: everything paid besides the security deposit (rental, extra days), and the deposit
    too when the owner gives it back; an older cancelled booking only what it paid over the deposit. 0 for most."""
    if not (reservation.pays_over_deposit or reservation.refunds_rental):
        return ledger.ZERO
    booking = _with_money(reservation)
    if booking.status != Reservation.Status.CANCELLED:
        return ledger.ZERO
    statement = ledger.statement(booking)
    if statement.tracked:
        return statement.refund_available
    # Cancelled before the shop checked the payment (the screenshot checkout): what was said to be paid over the deposit.
    return booking.upfront_extra if booking.payment_proof_url else ledger.ZERO


def outcome_if_cancelled(booking, statement=None, *, reason="customer_asked", now=None):
    """What the cancellation rule would do to the deposit if the whole booking were cancelled `now` (pickup_rules.cancel_outcome). `booking`
    with its items, payments, deductions and receipts loaded."""
    statement = statement or ledger.statement(booking)
    items = list(booking.items.all())
    live = [i for i in items if i.stage != ReservationItem.Stage.CANCELLED]
    available = max(statement.deposit_paid - statement.deductions_total, ledger.ZERO)
    return pickup_rules.cancel_outcome(booking, live, items, reason=reason, available=available, now=now)


def back_if_cancelled(reservation):
    """For a booking the customer or the shop may still cancel: (what would be returned, what of the deposit would stay with the shop, the
    rule's outcome -- None for a screenshot payment not checked yet)."""
    booking = _with_money(reservation)
    statement = ledger.statement(booking)
    if statement.tracked:
        outcome = outcome_if_cancelled(booking, statement)
        others = max(statement.received - statement.deposit_paid - statement.refunded, ledger.ZERO)
        return others + outcome["back"], outcome["kept"], outcome
    if not booking.payment_proof_url:
        return ledger.ZERO, ledger.ZERO, None
    return booking.upfront_extra, booking.security_deposit, None          # a screenshot payment the shop has not checked yet


def cancel_window(reservation):
    """What the customer's "Cancel reservation" window says about money: {"back", "kept" (texts like "2,500.00", '' when none), "can_ask",
    "note"}. A screenshot payment the shop has not checked yet only says what was paid over the deposit."""
    back, kept, outcome = back_if_cancelled(reservation)
    if not reservation.reviewed_at:
        note = (f"The PHP {back:,.2f} you paid over the security deposit will be returned to you: please contact the shop." if back > 0 else "")
        return {"back": "", "kept": "", "can_ask": False, "note": note}
    why = pickup_rules.rule_words(outcome["rule"], outcome["days"], reservation.late_fee_per_day, customer=True) if outcome else ""
    return {
        "back": f"{back:,.2f}" if back > 0 else "", "kept": f"{kept:,.2f}" if kept > 0 else "", "can_ask": kept > 0,
        "note": why.replace("₱", "PHP "),
    }


def money_story(reservation, statement, *, customer=False):
    """For a CANCELLED booking: one row per kind of money, in plain words -- what happened to the rental, the extra days and the deposit.
    `customer`: the words the customer reads. Each row: {"label", "amount", "note", "tone"} (tone: due, done, kept, muted)."""
    if not statement.cancelled:
        return []
    rows = []
    back_word = "Coming back to you" if customer else "To give back"
    done_word = "Returned to you" if customer else "Returned"
    kept_word = "Kept by the shop (not refunded)" if customer else "Kept by the shop"
    left = statement.refunded                       # handed back goes against the rental first, then the extra days, then the deposit

    def share(amount):
        nonlocal left
        part = min(left, amount)
        left -= part
        return part

    def row(label, amount, note, tone):
        rows.append({"label": label, "amount": f"{amount:,.2f}", "note": note, "tone": tone})

    def returning(label, amount, extra=""):
        done = share(amount)
        if done >= amount:
            row(label, amount, done_word + extra, "done")
        else:
            row(label, amount, back_word + extra + (f" ({ledger.peso(done)} returned)" if done > 0 else ""), "due")

    paid_rental = max(statement.received - statement.extra_received - statement.deposit_paid, ledger.ZERO)
    full_rental = ledger.rental_due(reservation)
    if paid_rental > 0 and statement.refunds_rental:
        returning("Gown rental paid", paid_rental)
    elif paid_rental > 0:
        row("Gown rental paid", paid_rental, "Please contact the shop" if customer else "Cancelled before refunds: handled at the shop", "muted")
    if full_rental > paid_rental:
        unpaid = full_rental - paid_rental
        row("Gown rental not paid", unpaid, "Nothing to pay" if customer else "Will not be collected", "muted")
    if statement.extra_received > 0:
        if statement.refunds_rental or reservation.pays_over_deposit:
            returning("Extra days paid", statement.extra_received)
        else:
            row("Extra days paid", statement.extra_received, kept_word, "kept")
    if statement.deposit_paid > 0:
        if statement.deposit_back_too:
            returning("Security deposit", statement.deposit_return)
            if statement.deposit_return < statement.deposit_paid:
                row("Security deposit, the rest", statement.deposit_paid - statement.deposit_return, kept_word, "kept")
        else:
            row("Security deposit", statement.deposit_paid, kept_word, "kept")
    elif statement.deposit > 0:
        row("Security deposit", statement.deposit, "Not paid", "muted")
    return rows


def rental_back_if_gowns_cancelled(statement, items):
    """How much MORE rental would have to be returned if these gowns of a running booking were cancelled (their rental stops counting)."""
    price = sum((ledger.money(item.rental_price) for item in items), ledger.ZERO)
    paid = statement.received - statement.extra_received - statement.deposit
    before = max(paid - statement.rental, ledger.ZERO)
    after = max(paid - max(statement.rental - price, ledger.ZERO), ledger.ZERO)
    return after - before


def tell_money_back(reservation):
    """After the CUSTOMER cancelled: the message about what comes back to them, when there is anything."""
    amount = money_back(reservation)
    record = record_of(reservation)
    asked = bool(record and record.asked_at)
    may_ask, kept = False, ledger.ZERO
    booking = _money_booking(reservation.pk)
    statement = ledger.statement(booking)
    if statement.tracked:
        kept = max(statement.deposit_paid - statement.deposit_return, ledger.ZERO)
    if record is not None and not asked:
        may_ask = can_ask(booking, statement)
    if (amount <= 0 and kept <= 0 and not asked and not may_ask) or not reservation.has_account:
        return
    how = "the shop will send it back" if reservation.reviewed_at else "please contact the shop"
    why = pickup_rules.rule_words(record.rule, record.missed_days, reservation.late_fee_per_day, customer=True) if record and record.rule else ""
    none_of_it = statement.tracked and kept > 0 and statement.deposit_return <= 0
    about_back = f" {ledger.peso(amount)}{' you paid besides it' if none_of_it else ''} will be returned to you: {how}." if amount > 0 else ""
    if asked:
        deposit = " You asked the shop to consider returning your security deposit; it will answer you."
    elif kept > 0:
        deposit = f" {ledger.peso(kept)} of the security deposit is not refunded."
        if may_ask:
            deposit += f" You can ask the shop to consider returning it until {date_format(ask_until(record), 'M j')}: open the reservation."
    else:
        deposit = ""
    CustomerMessage.objects.create(
        recipient_id=reservation.customer_id, category=CustomerMessage.Category.PAYMENT,
        body=f"You cancelled {reservation.reference_code}.{' ' + why if why else ''}{about_back}{deposit}"[:500])


def _release_gowns(items):
    """These booking lines never went out, so their physical gowns are free again -- unless another live booking still needs the
    same gown -- and the automatic 5-day rest after a rental is dropped with them (there was no rental to rest from)."""
    for item in items:
        if item.gown_id and item.gown.status == Gown.Status.RESERVED and not item.gown_held_by_another_active_item:
            item.gown.status = Gown.Status.AVAILABLE
            item.gown.save(update_fields=["status", "updated_at"])
    GownUnavailability.objects.filter(auto_for_item__in=items).delete()


def _cancel_whole(reservation, items, *, staff_name, reason_key, note, before, all_items, now=None):
    """Everything that makes a booking Cancelled. `items` = the gowns still part of it (never picked up), `all_items` every gown booked,
    `before` the money statement while it was still running. `now`: the moment the cancellation counts from (a request approved later counts
    from when it was asked). Must run inside the caller's transaction, with the booking row locked."""
    reason = REASONS[reason_key]
    available = max(before.deposit_paid - before.deductions_total, ledger.ZERO)
    outcome = pickup_rules.cancel_outcome(reservation, items, all_items, reason=reason_key, available=available, now=now)
    reservation.status = Reservation.Status.CANCELLED
    reservation.refunds_rental = True          # everything paid besides the deposit goes back (reservations/ledger.py)
    reservation.deposit_rule_back = outcome["back"]          # ... and this much of the deposit (reservations/pickup_rules.py)
    reservation.save(update_fields=["status", "refunds_rental", "deposit_rule_back", "updated_at"])
    _save_record(reservation, by=CancellationRecord.By.STAFF, reason=reason_key, note=note, rule=outcome["rule"], missed_days=outcome["days"])
    if outcome["rule"] == pickup_rules.NO_SHOW:
        missed = [item.pk for item in items if pickup_rules.missed_days(item, now) > 0]
        ReservationItem.objects.filter(pk__in=missed).update(no_show=True, updated_at=timezone.now())

    shop_reason = reason[0] + (f" - {note}" if note else "")
    customer_reason = reason[1] or note
    ReservationStatusEvent.record(
        reservation, SHOP_CANCEL_LABEL, detail=customer_reason, actor=ReservationStatusEvent.Actor.STAFF,
    )
    ReservationStatusEvent.record(
        reservation, STAFF_NOTE_LABEL, detail=f"{staff_name}: {shop_reason}",
        actor=ReservationStatusEvent.Actor.STAFF, staff_only=True,
    )

    _release_gowns(items)
    # A date change still waiting for payment is no longer needed.
    date_requests.close(reservation.pk, note="The booking was cancelled.", tell_customer=False)
    back = money_back(reservation)

    # A booking recorded for a walk-in with no website account has nobody to message: staff tell them in person or by phone.
    if reservation.has_account:
        gowns = ", ".join(item.gown_name for item in items)
        CustomerMessage.objects.create(
            recipient=reservation.customer,
            category=CustomerMessage.Category.GENERAL,
            body=(
                f"Your reservation {reservation.reference_code} ({gowns}) was cancelled by Arabela"
                + (f". {customer_reason}" if customer_reason else ".")
                + (f" {ledger.peso(outcome['kept'])} of your security deposit is not refunded." if outcome["kept"] > 0 else "")
                + ((f" The {ledger.peso(back)} you paid besides it will be returned to you." if outcome["kept"] > 0 and outcome["back"] <= 0
                    else f" {ledger.peso(back)} will be returned to you.") if back > 0 else "")
                + " If you would like to book again, please contact the shop."
            )[:500],
        )


def cancel_by_staff(reservation_id, *, staff_name, reason_key, note, typed_code, as_of=None):
    """Cancel the booking, release its gowns, tell the customer. Raises CannotCancel (nothing is changed) when it can't be done.

    Safe against a double click or two staff at once: the booking row is locked, so the second one finds it already Cancelled."""
    _reason_or_error(reason_key, note)
    note = (note or "").strip()[:NOTE_MAX]

    with transaction.atomic():
        # of=("self",): lock only the booking row. The customer is an outer join now (a walk-in booking may have no
        # account), and PostgreSQL refuses FOR UPDATE on the nullable side of an outer join.
        reservation = Reservation.objects.select_for_update(of=("self",)).select_related("customer").filter(id=reservation_id).first()
        if reservation is None:
            raise CannotCancel("Reservation not found.", 404)
        if reservation.status == Reservation.Status.CANCELLED:
            raise CannotCancel("This booking was already cancelled. Please refresh the page.", 409)
        if reservation.status == Reservation.Status.PENDING:
            raise CannotCancel("This booking is still waiting for approval. Use Reject in Pending Approval instead.")
        if reservation.status not in (Reservation.Status.CONFIRMED, Reservation.Status.ACTIVE):
            raise CannotCancel(f"This booking can't be cancelled because its status is {reservation.status}.")
        items = list(reservation.items.select_related("gown"))
        if not can_cancel(reservation, items):
            raise CannotCancel(
                "A gown in this booking has already gone out, so the booking can't be cancelled as a whole. "
                "Cancel the gowns nobody picked up one by one instead, or mark the gown returned.")
        if (typed_code or "").strip().upper() != reservation.reference_code.upper():
            raise CannotCancel("The booking code you typed doesn't match. Type it exactly as shown.")

        live = [item for item in items if item.stage != ReservationItem.Stage.CANCELLED]
        before = ledger.statement(_with_money(reservation))
        _cancel_whole(reservation, live, staff_name=staff_name, reason_key=reason_key, note=note, before=before, all_items=items, now=as_of)

    # Counts toward the customer's cancellation limits like any cancelled reservation (see accounts.services) -- never the shop's own fault.
    if reason_key != CancellationRecord.Reason.SHOP:
        sync_cancellation_flag(reservation.customer)
    return reservation


class GownCancelResult:
    """What cancel_gowns_by_staff did: the gowns cancelled, and whether that ended the whole booking (every gown cancelled) or
    finished it (every gown left is back)."""

    def __init__(self, reservation, cancelled, booking_cancelled, booking_complete):
        self.reservation = reservation
        self.cancelled = cancelled
        self.booking_cancelled = booking_cancelled
        self.booking_complete = booking_complete


def _gowns_to_cancel(all_items, item_ids):
    """The booking lines to cancel: exactly `item_ids`, each of which must belong to the booking and still be waiting for pick-up."""
    wanted = list(dict.fromkeys(item_ids))
    if not wanted:
        raise CannotCancel("Choose which gown to cancel.")
    by_id = {item.id: item for item in all_items}
    chosen = []
    for item_id in wanted:
        item = by_id.get(item_id)
        if item is None:
            raise CannotCancel("That gown is not part of this booking.", 404)
        if item.stage == ReservationItem.Stage.CANCELLED:
            raise CannotCancel(f"{item.gown_name} was already cancelled. Please refresh the page.", 409)
        if item.stage == ReservationItem.Stage.RETURNED:
            raise CannotCancel(f"{item.gown_name} was already returned, so it can't be cancelled.", 409)
        if item.stage != ReservationItem.Stage.PICKUP:
            raise CannotCancel(f"{item.gown_name} has already gone out, so it can't be cancelled. Mark it returned instead.")
        chosen.append(item)
    return chosen


def cancel_gowns_by_staff(reservation_id, item_ids, *, staff_name, reason_key, note, as_of=None):
    """Cancel some gowns of an approved booking -- the ones nobody picked up -- and leave the rest of the booking alone.

    `item_ids` = the booking lines to cancel (the exact gowns the staff member confirmed). Each cancelled gown is freed on the
    calendar (and its automatic rest block dropped), the customer is told which gowns and why, and nothing else about the booking
    changes. Raises CannotCancel (nothing is changed) when it can't be done. Safe against a double click or two staff at once: the
    booking row is locked and each gown is claimed with one conditional UPDATE, so a gown can only be cancelled once -- and never
    once somebody has marked it picked up."""
    reason, note = _reason_or_error(reason_key, note)

    with transaction.atomic():
        reservation = Reservation.objects.select_for_update(of=("self",)).select_related("customer").filter(id=reservation_id).first()
        if reservation is None:
            raise CannotCancel("Reservation not found.", 404)
        if reservation.status == Reservation.Status.CANCELLED:
            raise CannotCancel("This booking was already cancelled. Please refresh the page.", 409)
        if reservation.status == Reservation.Status.PENDING:
            raise CannotCancel("This booking is still waiting for approval. Use Reject in Pending Approval instead.")
        if not can_cancel_gowns(reservation):
            raise CannotCancel(f"This booking can't be changed because its status is {reservation.status}.")

        all_items = list(reservation.items.select_related("gown").order_by("rental_date", "id"))
        chosen = _gowns_to_cancel(all_items, item_ids)

        before = ledger.statement(_with_money(reservation))
        rental_back = rental_back_if_gowns_cancelled(before, chosen)
        claimed = ReservationItem.objects.filter(
            id__in=[item.id for item in chosen], stage=ReservationItem.Stage.PICKUP,
        ).update(stage=ReservationItem.Stage.CANCELLED, rental_dropped=True, updated_at=timezone.now())
        if claimed != len(chosen):
            raise CannotCancel("A gown in this booking changed while you were working. Please refresh the page.", 409)
        for item in chosen:
            item.stage = ReservationItem.Stage.CANCELLED
            item.rental_dropped = True

        remaining = [item for item in all_items if item.stage != ReservationItem.Stage.CANCELLED]
        if not remaining:
            # Nothing is left of the booking: it is cancelled as a whole, written up exactly like a whole-booking cancel.
            _cancel_whole(reservation, chosen, staff_name=staff_name, reason_key=reason_key, note=note, before=before, all_items=all_items,
                          now=as_of)
            result = GownCancelResult(reservation, chosen, booking_cancelled=True, booking_complete=False)
        else:
            customer_reason = (
                ("The gown was not picked up." if len(chosen) == 1 else "The gowns were not picked up.")
                if reason_key == "no_show" else (reason[1] or note)
            )
            shop_reason = reason[0] + (f" - {note}" if note else "")
            ReservationStatusEvent.record(
                reservation, GOWN_CANCEL_LABEL if len(chosen) == 1 else GOWNS_CANCEL_LABEL,
                detail=f"{_compact_names(chosen)}: {customer_reason}", actor=ReservationStatusEvent.Actor.STAFF,
            )
            ReservationStatusEvent.record(
                reservation, GOWN_STAFF_NOTE_LABEL, detail=f"{staff_name}: {_compact_names(chosen)} - {shop_reason}",
                actor=ReservationStatusEvent.Actor.STAFF, staff_only=True,
            )

            _release_gowns(chosen)
            date_requests.close(reservation.pk, note="That gown was cancelled.", item_ids=[item.id for item in chosen])
            taken = _charge_no_show(reservation, chosen, all_items, before, staff_name=staff_name, now=as_of) if reason_key == "no_show" else ledger.ZERO

            if reservation.has_account:
                price = sum((ledger.money(item.rental_price) for item in chosen), ledger.ZERO)
                if taken > 0:
                    about_money = f"{ledger.peso(taken)} is kept from your security deposit. "
                else:
                    about_money = ""
                if rental_back > 0:
                    about_money += f"The {ledger.peso(rental_back)} rental you paid for it will be returned to you. "
                elif price > 0 and before.tracked:
                    about_money += f"You no longer pay its {ledger.peso(price)} rental. "
                CustomerMessage.objects.create(
                    recipient=reservation.customer,
                    category=CustomerMessage.Category.GENERAL,
                    body=(
                        f"Arabela cancelled {_join_names(item.gown_name for item in chosen)} from your reservation "
                        f"{reservation.reference_code}. {customer_reason} The rest of your reservation is unchanged. {about_money}"
                        "If you have any questions about your payment, please contact the shop."
                    ),
                )

            # Every gown left is already back: the booking is finished. The deposit is "settled" only once nothing is left to hand back or to pay --
            # the same line (and the same single email) the last gown's Mark Returned writes (reservations.payments.sync_settled).
            complete = all(item.stage == ReservationItem.Stage.RETURNED for item in remaining)
            if complete:
                from reservations import payments

                payments.sync_settled(reservation.pk)
            result = GownCancelResult(reservation, chosen, booking_cancelled=False, booking_complete=complete)

    if result.booking_cancelled and reason_key != CancellationRecord.Reason.SHOP:
        # Counts toward the customer's cancellation limits like any cancelled reservation (see accounts.services).
        sync_cancellation_flag(reservation.customer)
    return result


def _charge_no_show(reservation, chosen, all_items, before, *, staff_name, now=None):
    """Some gowns of a booking that carries on were not picked up: each one's no-show charge comes out of the deposit (never more than what is
    paid and still free), and the gown is remembered as a no-show. Returns what was taken."""
    from reservations import payments

    free = max(before.deposit_paid - before.deductions_total, ledger.ZERO)
    total = ledger.ZERO
    for charge in pickup_rules.no_show_charges(reservation, chosen, all_items, now):
        item = charge["item"]
        if charge["days"] <= 0:
            continue
        ReservationItem.objects.filter(pk=item.pk).update(no_show=True, updated_at=timezone.now())
        amount = min(charge["keeps"], free - total)
        if amount <= 0:
            continue
        why = (f"booked {pickup_rules.LONG_NOTICE_DAYS} or more days before pick-up" if pickup_rules.long_notice(reservation, all_items)
               else f"{charge['days']} day{'' if charge['days'] == 1 else 's'} missed")
        payments.add_deduction(reservation_id=reservation.pk, amount=amount, reason=f"No-show: {item.gown_name} ({why})", kind=Deduction.Kind.NO_SHOW,
                               item=item, by_name=staff_name, quiet=True)
        total += amount
    return total


def deposit_line(reservation):
    """The plain sentence staff read on a cancelled booking about the deposit."""
    if reservation.reviewed_at:
        back = money_back(reservation)
        part = reservation.deposit_return_amount
        some = f"{_peso(part)} of it" if part is not None and part < reservation.security_deposit else "it"
        by_rule = reservation.deposit_rule_back or ledger.ZERO
        if reservation.deposit_refund_reason:
            fate = f"Staff give {some} back: {reservation.deposit_refund_reason.rstrip('.')}."
        elif by_rule >= reservation.security_deposit:
            fate = "All of it goes back (cancellation rule)."
        elif by_rule > 0:
            fate = f"{_peso(by_rule)} goes back (cancellation rule); the rest is not refunded."
        else:
            fate = "It is not refunded."
        return (f"Deposit {_peso(reservation.security_deposit)} was paid and verified on {_day(reservation.reviewed_at)}. "
                f"{fate}" + (f" {_peso(back)} still has to be given back (Payments)." if back > 0 else ""))
    return "Cancelled before the payment was verified."


def cancellation_facts(reservation, events):
    """{'by', 'when', 'why', 'deposit'} for a Cancelled booking. `events` = that booking's ReservationStatusEvent rows."""
    cancel = next((e for e in reversed(events) if e.label in (CUSTOMER_CANCEL_LABEL, SHOP_CANCEL_LABEL)), None)
    note = next((e for e in reversed(events) if e.label == STAFF_NOTE_LABEL), None)
    record = record_of(reservation)
    by, why = "Customer", reason_text(record)
    if cancel is not None and cancel.label == SHOP_CANCEL_LABEL:
        name, _, shop_reason = (note.detail if note else "").partition(": ")
        by = f"Staff ({name})" if name and shop_reason else "Staff"
        why = shop_reason or cancel.detail or NO_REASON
    return {
        "by": by,
        "when": _day(cancel.occurred_at) if cancel else "",
        "why": why,
        "reason": record.get_reason_display() if record else NO_REASON,        # the short name the lists filter and count by
        "request": request_line(record),
        "waiting": bool(record and record.waiting),
        "deposit": deposit_line(reservation),
    }


def record_of(reservation):
    """The booking's CancellationRecord, or None. Load lists with select_related("cancel_record") so this costs no question per booking."""
    try:
        return reservation.cancel_record
    except CancellationRecord.DoesNotExist:
        return None


def reason_text(record):
    """'Event cancelled', 'Other: my family moved', or "No reason recorded" for a booking cancelled before reasons were asked for."""
    if record is None:
        return NO_REASON
    label = record.get_reason_display()
    return f"{label}: {record.note}" if record.note else label


def request_line(record):
    """One plain sentence about the customer's request for the deposit ('' when they never asked)."""
    if record is None or record.asked_at is None:
        return ""
    said = f' They wrote: "{record.ask_note}"' if record.ask_note else ""
    asked = f"Asked for the deposit back on {_day(record.asked_at)}.{said}"
    if record.waiting:
        return f"{asked} Waiting for the owner's answer."
    return f"{asked} Answered on {_day(record.decided_at)}." if record.decided_at else asked


def deposit_outcome(reservation, statement):
    """A few words for lists: what became of a cancelled booking's security deposit."""
    record = record_of(reservation)
    if not statement.tracked:
        return "Never verified"
    if statement.deposit_paid <= 0:
        return "No deposit paid"
    if record is not None and record.waiting:
        return "Asked back: waiting for the owner"
    if statement.deposit_back_too:
        back = statement.deposit_return
        # money handed back goes against the rental first, then the extra days, then the deposit (like money_story)
        before = max(statement.received - statement.extra_received - statement.deposit_paid, ledger.ZERO) + statement.extra_received
        done = min(max(statement.refunded - before, ledger.ZERO), back)
        words = f"{_peso(back)} returned" if done >= back else f"{_peso(back)} to return"
        return words + (f", {_peso(statement.deposit_paid - back)} kept" if back < statement.deposit_paid else "")
    return f"{_peso(statement.deposit_paid)} kept"


def _save_record(reservation, *, by, reason, note, rule="", missed_days=0):
    record, _ = CancellationRecord.objects.update_or_create(
        reservation=reservation,
        defaults={"by": by, "reason": reason, "note": note, "cancelled_at": timezone.now(), "rule": rule, "missed_days": missed_days})
    reservation.cancel_record = record
    return record


# ---------------------------------------------------------------- the customer cancels, and may ask for the deposit
def customer_reason_or_error(reason_key, note):
    """The trimmed note of a reason the customer may choose, else CannotCancel."""
    if reason_key not in dict(CUSTOMER_REASONS):
        raise CannotCancel("Please choose why you are cancelling. If you do not see the list, refresh the page.")
    note = " ".join(str(note or "").split())[:NOTE_MAX]
    if reason_key == CancellationRecord.Reason.OTHER and not note:
        raise CannotCancel("Please write your reason.")
    return note


def cancelled_today(user, today=None):
    """How many bookings this customer cancelled online today."""
    today = today or timezone.localdate()
    start = timezone.make_aware(datetime.combine(today, time.min))
    return CancellationRecord.objects.filter(by=CancellationRecord.By.CUSTOMER, reservation__customer=user,
                                             cancelled_at__gte=start, cancelled_at__lt=start + timedelta(days=1)).count()


def cancels_left(user, today=None):
    """How many more bookings this customer may cancel online today (0 to DAILY_LIMIT)."""
    return max(DAILY_LIMIT - cancelled_today(user, today), 0)


DAILY_LIMIT_MESSAGE = f"You have used your {DAILY_LIMIT} cancellations today. You can cancel again tomorrow, or call the shop."


def cancel_by_customer(item_id, user, *, reason_key, note, ask_deposit=False):
    """The customer's "Cancel reservation": the whole booking of one of THEIR gowns. Raises CannotCancel (nothing is changed) when it can't be
    done. Safe against a double tap or the shop working on the same booking: the booking row is locked and everything is checked again.

    `note`: their own words -- the reason when they chose "Other", else (only when they ask for the deposit) why the shop should consider it."""
    with transaction.atomic():
        found = ReservationItem.objects.filter(id=item_id, reservation__customer=user).values_list("reservation_id", flat=True).first()
        if found is None:
            raise CannotCancel("Reservation not found.", 404)
        # The account's row first: two cancellations at the same moment are counted one after the other, so the day's limit holds.
        get_user_model().objects.select_for_update().filter(pk=user.pk).first()
        Reservation.objects.select_for_update(of=("self",)).filter(pk=found).first()
        item = ReservationItem.objects.select_related("reservation", "gown").get(id=item_id)
        if not item.can_customer_cancel:
            raise CannotCancel("This reservation can no longer be cancelled.")
        note = customer_reason_or_error(reason_key, note)
        if cancels_left(user) <= 0:
            raise CannotCancel(DAILY_LIMIT_MESSAGE, 429)
        reservation = item.reservation
        outcome = outcome_if_cancelled(_money_booking(reservation.pk))          # worked out while the booking is still running
        reservation.status = Reservation.Status.CANCELLED
        reservation.refunds_rental = True          # everything paid besides the deposit goes back (reservations/ledger.py)
        reservation.deposit_rule_back = outcome["back"]          # ... and this much of the deposit (reservations/pickup_rules.py)
        reservation.save(update_fields=["status", "refunds_rental", "deposit_rule_back", "updated_at"])
        is_other = reason_key == CancellationRecord.Reason.OTHER
        record = _save_record(reservation, by=CancellationRecord.By.CUSTOMER, reason=reason_key, note=note if is_other else "",
                              rule=outcome["rule"], missed_days=outcome["days"])
        # Reservation-wide, not per-item: cancelling one item cancels the whole booking (see ReservationItem.can_customer_cancel), so the
        # event must not be filed under the single gown the customer happened to click Cancel on.
        ReservationStatusEvent.record(
            reservation, CUSTOMER_CANCEL_LABEL, detail=f"Cancelled by the customer. Reason: {reason_text(record)}"[:300],
            actor=ReservationStatusEvent.Actor.CUSTOMER)

        # The gowns are free again (the reverse of approving: only those still Reserved, and never one another live booking still needs),
        # and the automatic 5-day rest after each rental goes too: a cancelled booking never had a rental to rest from.
        live = [sibling for sibling in reservation.items.select_related("gown").all() if sibling.stage != ReservationItem.Stage.CANCELLED]
        _release_gowns(live)
        GownUnavailability.objects.filter(auto_for_item__reservation=reservation).delete()
        # A date change still waiting for payment is no longer needed.
        date_requests.close(reservation.pk, note="The booking was cancelled.", tell_customer=False)
        if ask_deposit and _deposit_paid(reservation.pk) > 0 and outcome["kept"] > 0:
            _ask(reservation, record, "" if is_other else note)
        tell_money_back(reservation)

    # Counts toward the customer's cancellation limits like any cancelled reservation (see accounts.services).
    sync_cancellation_flag(user)
    return reservation


def _money_booking(reservation_id):
    """A booking freshly read with everything a statement and its record need."""
    return Reservation.objects.select_related("cancel_record").prefetch_related(
        "items", "payments", "deductions", "receipt_records").get(pk=reservation_id)


def _deposit_paid(reservation_id):
    """The security deposit the shop has verified as paid on this booking."""
    statement = ledger.statement(_money_booking(reservation_id))
    return statement.deposit_paid if statement.tracked else ledger.ZERO


def _ask(reservation, record, note):
    record.asked_at = timezone.now()
    record.ask_note = " ".join(str(note or "").split())[:NOTE_MAX]
    record.save(update_fields=["asked_at", "ask_note"])
    ReservationStatusEvent.record(
        reservation, ASKED_EVENT, detail=record.ask_note or "The shop will answer. Asking does not mean it is approved.",
        actor=ReservationStatusEvent.Actor.CUSTOMER)


def ask_until(record):
    """The last day on which this cancellation's deposit may still be asked for."""
    return timezone.localtime(record.cancelled_at).date() + timedelta(days=ASK_DAYS)


def can_ask(reservation, statement, today=None):
    """True while the CUSTOMER may still ask for the deposit of a booking they cancelled themselves."""
    record = record_of(reservation)
    return bool(
        record is not None and record.by == CancellationRecord.By.CUSTOMER and record.asked_at is None and not record.decision
        and reservation.status == Reservation.Status.CANCELLED and reservation.refunds_rental and statement.tracked
        and statement.deposit_paid > statement.deposit_return and not reservation.deposit_refund_reason
        and (today or timezone.localdate()) <= ask_until(record))


def ask_deposit(item_id, user, *, note=""):
    """"Ask for my deposit back" after cancelling. Once per booking, within ASK_DAYS days. Raises CannotCancel when it can't be done."""
    with transaction.atomic():
        found = ReservationItem.objects.filter(id=item_id, reservation__customer=user).values_list("reservation_id", flat=True).first()
        if found is None:
            raise CannotCancel("Reservation not found.", 404)
        Reservation.objects.select_for_update(of=("self",)).filter(pk=found).first()
        reservation = _money_booking(found)
        record = record_of(reservation)
        if record is not None and record.asked_at is not None:
            raise CannotCancel("You already asked. The shop will answer you.", 409)
        if not can_ask(reservation, ledger.statement(reservation)):
            raise CannotCancel("The deposit of this reservation can no longer be asked for here. Please contact the shop.", 409)
        _ask(reservation, record, note)
    return reservation
