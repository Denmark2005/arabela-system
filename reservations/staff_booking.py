"""Bookings that staff record in the admin's New Booking page: a customer who walked into the shop. The web side (the form, the
gown search, the availability check) is arabela_admin/new_booking.py; this is everything that decides and saves.

A recorded booking is an ordinary Reservation -- the same booking number series, the same gown lines, the same automatic rest
days -- so Active Reservations, the Rental Schedule, Security Deposits, All Bookings and the customer website's calendar
all treat it exactly like an online one. What is different:
  * the customer may have no website account (Reservation.customer is empty): the name and phone are the customer;
  * it says how it came in (Reservation.channel) and who recorded it (Reservation.recorded_by);
  * staff pick the exact physical gown the customer chose (online, the system picks a free one of the design itself);
  * payment is taken at the shop, and a walk-in always pays something: "Paid in full" (rental + deposit) or "Deposit only". Either
    one confirms the booking at once. The payment is RECORDED here, in the same transaction as the booking (reservations/payments.py): how
    it was paid (Cash here; an online payment comes from the QR code), the amount the staff member confirmed, and a numbered Payment Receipt that
    prints right away. A deposit-only booking shows its rental balance in the Payments page, where the rest is recorded later. There are no
    receipt photos any more.
"""
import re
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.utils import timezone

from gowns import availability, deposit, late_fee
from gowns.models import COOLDOWN_DAYS, Gown, GownUnavailability
from reservations import ledger, not_returned, payments
from reservations.models import IdentityCheck, Payment, Reservation, ReservationItem, ReservationStatusEvent

DEPOSIT_PER_GOWN = Decimal("2000")          # only the starting default: the amount really used is the owner's setting (gowns/deposit.py)
MAX_GOWNS = 10
NOTE_MAX = 200

PAYMENT_FULL = "full"           # the rental and the deposit were paid
PAYMENT_DEPOSIT = "deposit"     # only the deposit was paid; the rental is still to pay
PAYMENTS = (PAYMENT_FULL, PAYMENT_DEPOSIT)

RECORDED_LABEL = "Booking recorded at the shop"            # the customer's timeline (if they have an account)
STAFF_NOTE_LABEL = "Booking recorded by staff"              # staff-only: who, how it came in, payment, note
APPROVED_LABEL = "Reservation approved"                     # the same line Approve writes (and the same email, if any)

STAFF_CHANNELS = (Reservation.Channel.WALK_IN,)


class BookingError(Exception):
    """The booking can't be saved. `message` is written for staff; nothing has been changed."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


# ---------------------------------------------------------------- the customer
def clean_name(raw) -> str:
    name = re.sub(r"\s+", " ", str(raw or "")).strip()
    if not name:
        raise BookingError("Please type the customer's name.")
    if len(name) > 120:
        raise BookingError("The customer's name is too long (120 characters at most).")
    if not re.search(r"[^\W\d_]", name):
        raise BookingError("Please type the customer's real name (letters, not only numbers).")
    return name


def clean_phone(raw) -> str:
    """A Philippine mobile number in one form, 09XXXXXXXXX ('0917 123 4567', '+63 917 123 4567', '639171234567' all work)."""
    digits = re.sub(r"\D", "", str(raw or ""))
    if not digits:
        raise BookingError("Please type the customer's mobile number.")
    if digits.startswith("63") and len(digits) == 12:
        digits = "0" + digits[2:]
    elif digits.startswith("9") and len(digits) == 10:
        digits = "0" + digits
    if not (len(digits) == 11 and digits.startswith("09")):
        raise BookingError("That mobile number doesn't look right. Type it like 0917 123 4567.")
    return digits


def phone_display(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 11 and digits.startswith("09"):
        return f"{digits[:4]} {digits[4:7]} {digits[7:]}"
    return phone or ""


def clean_city(raw) -> str:
    """Optional. The town or city, as typed (100 characters at most, the same limit the website's checkout keeps)."""
    city = re.sub(r"\s+", " ", str(raw or "")).strip()
    if len(city) > 100:
        raise BookingError("The city is too long (100 characters at most).")
    return city


def clean_postal_code(raw) -> str:
    """Optional. Letters, digits, spaces and dashes, 10 characters at most (the website's postal box keeps 10)."""
    code = re.sub(r"\s+", " ", str(raw or "")).strip()
    if len(code) > 10:
        raise BookingError("The postal code is too long (10 characters at most).")
    if code and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 -]*", code):
        raise BookingError("The postal code can only have letters, numbers, spaces and dashes.")
    return code


def clean_address(raw) -> str:
    address = re.sub(r"\s+", " ", str(raw or "")).strip()
    if len(address) > 255:
        raise BookingError("The address is too long (255 characters at most).")
    return address


def clean_notebook_number(raw) -> str:
    """Optional. Capital letters, digits, spaces, dashes, slashes and #; at most 30 characters."""
    number = re.sub(r"\s+", " ", str(raw or "")).strip().upper()
    if not number:
        return ""
    if len(number) > 30:
        raise BookingError("The notebook number is too long (30 characters at most).")
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9 /#-]*", number):
        raise BookingError("The notebook number can only have letters, numbers, spaces, dashes (-), slashes (/) and #.")
    return number


def notebook_number_owner(number, exclude_id=None):
    """The booking already using this notebook number, or None."""
    if not number:
        return None
    qs = Reservation.objects.filter(notebook_number=number)
    if exclude_id:
        qs = qs.exclude(id=exclude_id)
    return qs.first()


def find_account(account_id):
    """A customer's website account to link the booking to (never a staff or owner account, never a deactivated one)."""
    if not account_id:
        return None
    try:
        account_id = int(account_id)
    except (TypeError, ValueError):
        raise BookingError("That website account wasn't found. Search for it again.")
    user = get_user_model().objects.filter(id=account_id, is_staff=False, is_superuser=False, is_active=True).first()
    if user is None:
        raise BookingError("That website account wasn't found. Search for it again.")
    return user


def same_customer_hint(name="", phone="", limit=3):
    """Earlier bookings that look like the same person (same phone, or the very same name), newest first -- shown before
    saving so one customer isn't typed in two different ways."""
    from django.db.models import Q
    query = Q()
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) >= 10:
        query |= Q(phone__endswith=digits[-10:])
    name = re.sub(r"\s+", " ", name or "").strip()
    if len(name) >= 3:
        query |= Q(customer_name__iexact=name)
    if not query:
        return []
    return list(
        Reservation.objects.filter(query).select_related("customer__profile").order_by("-created_at")[:limit]
    )


# ---------------------------------------------------------------- what to book
def parse_lines(raw_lines, *, today, is_owner):
    """[{gown, event, takes_now, picked_up_on}] from the form, with the gown rows loaded -> list of dicts."""
    if not isinstance(raw_lines, list) or not raw_lines:
        raise BookingError("Add at least one gown.")
    if len(raw_lines) > MAX_GOWNS:
        raise BookingError(f"One booking can have at most {MAX_GOWNS} gowns.")
    lines, seen = [], set()
    for raw in raw_lines:
        if not isinstance(raw, dict):
            raise BookingError("Something in the gown list is wrong. Please refresh the page and try again.")
        try:
            gown_id = int(raw.get("gown"))
        except (TypeError, ValueError):
            raise BookingError("Choose a gown for every line.")
        gown = Gown.objects.filter(id=gown_id).first()
        if gown is None:
            raise BookingError("One of the gowns no longer exists. Please search for it again.")
        if gown.id in seen:
            raise BookingError(f"{gown.name} ({gown.gown_id}) is in the list twice. One gown can only be booked once.")
        seen.add(gown.id)
        event = _date(raw.get("event"))
        if event is None:
            raise BookingError(f"Choose the event date for {gown.name}.")
        takes_now = bool(raw.get("takes_now"))
        picked_up_on = None
        if takes_now:
            picked_up_on = _date(raw.get("picked_up_on")) or today
            if picked_up_on != today and not is_owner:
                raise BookingError("Staff record a gown taken now with today's date. Only the owner can enter an earlier day.")
        chosen_return = None
        if str(raw.get("return") or "").strip():
            chosen_return = _date(raw.get("return"))
            if chosen_return is None:
                raise BookingError(f"Choose the return date for {gown.name} again.")
        lines.append({"gown": gown, "event": event, "takes_now": takes_now, "picked_up_on": picked_up_on, "chosen_return": chosen_return})
    return lines


def _date(raw):
    from datetime import date
    try:
        return date.fromisoformat(str(raw or "").strip())
    except ValueError:
        return None


def check_line(line, *, now, is_owner):
    """availability.check_unit for one form line, with the later return day staff chose for it (if any)."""
    result = availability.check_unit(
        line["gown"], line["event"], picked_up_on=line["picked_up_on"], now=now,
        backdate_days=availability.OWNER_BACKDATE_DAYS if is_owner else 0,
    )
    if line.get("chosen_return") is None:
        return result
    return availability.check_return(line["gown"], result, line["chosen_return"], now=now)


def lock_and_check(lines, *, now, is_owner):
    """Locks the chosen gowns (in the same order record_booking and checkout lock them) and judges every line; sets line["pickup"] and
    line["return_date"]. MUST run inside transaction.atomic(). Raises BookingError (409) for the first gown that cannot be booked."""
    ordered = sorted(lines, key=lambda line: (line["gown"].name.casefold(), line["gown"].id))
    for line in ordered:
        line["gown"] = Gown.objects.select_for_update().get(id=line["gown"].id)
        result = check_line(line, now=now, is_owner=is_owner)
        if not result["ok"]:
            raise BookingError(availability.check_message(line["gown"], result), status=409)
        line["pickup"] = result["pickup"]
        line["return_date"] = result["return_date"]


# ---------------------------------------------------------------- payment
def check_not_blocked(account, phone, is_owner):
    """A customer whose rented gown was not returned, and who was blocked, can be booked only by the owner (reservations/not_returned.py)."""
    if not is_owner and not_returned.blocking_report(account.pk if account is not None else None, phone) is not None:
        raise BookingError(not_returned.BLOCKED_STAFF, status=403)


def booked_fee(lines, rate) -> Decimal:
    """What the booked days outside the free days cost for these judged lines (lock_and_check): an early pick-up and a later return."""
    return Decimal(sum(sum(availability.extra_days(line["event"], line["pickup"], line["return_date"])) for line in lines) * int(rate))


def purpose_for(payment) -> str:
    """What the payment recorded with the booking is for: decided by the Payment choice, never asked for separately."""
    return Payment.Purpose.FULL if payment == PAYMENT_FULL else Payment.Purpose.DEPOSIT


def check_payment(*, payment, lines):
    """Raises BookingError when the payment choice doesn't fit the booking. (The amount, the method and the GCash number are checked by
    reservations/payments.py when the payment is recorded, inside the booking's transaction.)"""
    if payment not in PAYMENTS:
        raise BookingError("Choose \"Paid in full\" or \"Deposit only\". If this page has been open for a while, refresh it.")
    if payment != PAYMENT_FULL and any(line["takes_now"] for line in lines):
        raise BookingError("A gown can only leave the shop once the rental is paid. Choose \"Paid in full\", or untick "
                           "\"Customer takes the gown now\".")


# ---------------------------------------------------------------- saving
def _online_method(attempt):
    """The booking's "how it was paid" label for a payment that came in online (the same labels the website's checkout writes); '' for a counter payment."""
    if attempt is None:
        return ""
    return {"gcash": Reservation.PaymentMethod.GCASH, "paymaya": Reservation.PaymentMethod.MAYA, "qrph": Reservation.PaymentMethod.QRPH}.get(attempt.channel, "")


def record_booking(*, recorded_by, is_owner, staff_name, channel, name, phone, account, address, notebook_number,
                   lines, payment, method, reference, amount, note, request_id="", now=None, city="", postal_code="", online_attempt=None, identity_check=None,
                  fee_per_day=None):
    """Save the booking AND the payment taken for it. Everything is checked again inside one transaction with the gowns locked, so neither
    another staff member nor an online customer can take the same gown in between: either the whole booking (with its receipt) is saved,
    or nothing. `method` is Cash for a counter payment, `amount` is what the staff member confirmed was received (it must be exactly what the choice
    asks for). Returns the new Reservation, with the Payment on `reservation.first_payment`.

    `online_attempt`: the customer paid on their phone from the shop's QR code (gowns/walkin_payment.py). The booking is made exactly the same
    way, but the payment recorded with it is that online payment (method, amount and reference come from the PaymentAttempt, not from staff typing).

    `identity_check`: the customer's valid-ID check this booking rests on (reservations/identity.py), kept with the booking. A check made for ONE walk-in (a QR scan or a check at
    the counter) can back only one booking."""
    now = now or availability.now_local()
    if channel not in STAFF_CHANNELS:
        raise BookingError("Only walk-in bookings can be recorded here. Bookings from the website come in by themselves.")
    note = re.sub(r"\s+", " ", note or "").strip()[:NOTE_MAX]
    check_payment(payment=payment, lines=lines)
    if online_attempt is None:                  # (one paid online was checked before its payment page opened)
        check_not_blocked(account, phone, is_owner)
    if online_attempt is None and method != Payment.Method.CASH:
        raise BookingError("Choose Cash or Pay online. If this page has been open for a while, refresh it.")
    if notebook_number:
        taken = notebook_number_owner(notebook_number)
        if taken:
            raise BookingError(f"Notebook number {notebook_number} is already on {taken.reference_code} "
                               f"({taken.display_customer_name}). Check the number.", status=409)

    try:
        with transaction.atomic():
            # Lock the chosen gowns one by one in the same order checkout locks gowns (by name), so this can never deadlock
            # with an online checkout for the same gowns; whoever is second waits, then sees the first one's booking.
            lock_and_check(lines, now=now, is_owner=is_owner)
            if identity_check is not None and identity_check.source in (IdentityCheck.Source.WALKIN, IdentityCheck.Source.COUNTER):
                # Two staff using the same check at the same moment: the row is locked, so the second finds the first's booking and stops.
                if IdentityCheck.objects.select_for_update().get(pk=identity_check.pk).reservations.exists():
                    if online_attempt is None:
                        raise BookingError("That ID check was already used for another booking. Check the customer's ID again.", status=409)
                    identity_check = None            # the customer has already paid: the booking is still made, just without that link

            rental_subtotal = sum((line["gown"].rental_price for line in lines), Decimal("0"))
            security_deposit = deposit.for_gowns(len(lines))
            rate = late_fee.per_day() if online_attempt is None or fee_per_day is None else fee_per_day
            reservation = Reservation.objects.create(
                customer=account,
                customer_name=name,
                phone=phone,
                address=(address or "")[:255],
                city=(city or "")[:100],
                postal_code=(postal_code or "")[:10],
                payment_method=_online_method(online_attempt),
                identity_check=identity_check,
                status=Reservation.Status.CONFIRMED,        # something was paid at the shop, so it is confirmed at once
                rental_subtotal=rental_subtotal,
                security_deposit=security_deposit,
                late_fee_per_day=rate,
                total_amount=rental_subtotal + security_deposit,
                # Booked days outside the free days that cost more than the deposit are paid now, with it.
                pays_over_deposit=True,
                upfront_extra=ledger.over_deposit(booked_fee(lines, rate), security_deposit),
                reviewed_at=timezone.now(),
                channel=channel,
                recorded_by=recorded_by,
                notebook_number=notebook_number,
            )
            for line in lines:
                gown = line["gown"]
                item = ReservationItem.objects.create(
                    reservation=reservation,
                    gown=gown,
                    gown_name=gown.name[:150],
                    gown_slug=gown.slug,
                    gown_photo_url=(gown.photo_url or "")[:500],        # kept on the booking: the gown link is cleared if the gown is ever deleted
                    size=gown.size,
                    rental_price=gown.rental_price,
                    rental_date=line["pickup"],
                    event_date=line["event"],
                    return_date=line["return_date"],
                    original_rental_date=line["pickup"],
                    original_return_date=line["return_date"],
                    # The free days (2 before the event, 2 after it), like a website booking: a customer who takes the gown earlier than
                    # them pays the early pick-up fee out of the deposit (reservations/ledger.py).
                    free_pickup_date=availability.free_days(line["event"])[0],
                    free_return_date=availability.free_days(line["event"])[1],
                    stage=ReservationItem.Stage.RESERVED if line["takes_now"] else ReservationItem.Stage.PICKUP,
                    picked_up_on=line["pickup"] if line["takes_now"] else None,
                )
                line["item"] = item
                # The same automatic rest days checkout adds (see gowns.views.reservation_submit).
                GownUnavailability.objects.create(
                    gown=gown,
                    start_date=line["return_date"] + timedelta(days=1),
                    end_date=line["return_date"] + timedelta(days=COOLDOWN_DAYS),
                    reason=GownUnavailability.Reason.COOLDOWN,
                    note="Auto-added post-rental cooldown. Shorten or release it once "
                         "the gown's checked and ready to go out again.",
                    auto_for_item=item,
                )
                # Paid = approved (Approve does the same): the catalog shows the gown as Reserved for this booking.
                if gown.status == Gown.Status.AVAILABLE:
                    gown.status = Gown.Status.RESERVED
                    gown.save(update_fields=["status", "updated_at"])

            channel_text = reservation.get_channel_display()
            ReservationStatusEvent.record(
                reservation, RECORDED_LABEL,
                detail=f"{channel_text} booking recorded by the shop.",
                actor=ReservationStatusEvent.Actor.STAFF,
            )
            full = payment == PAYMENT_FULL
            payment_text = "Paid in full." if full else "Deposit paid; the rental is still to pay."
            if online_attempt is not None:
                payment_text = "Paid online on the customer's phone (QR code). " + payment_text
            ReservationStatusEvent.record(
                reservation, STAFF_NOTE_LABEL,
                detail=f"{staff_name}: {channel_text}. {payment_text}" + (f" Note: {note}" if note else ""),
                actor=ReservationStatusEvent.Actor.STAFF, staff_only=True,
            )
            ReservationStatusEvent.record(
                reservation, APPROVED_LABEL,
                detail=("Paid at the shop. Your booking is confirmed." if full else "Deposit paid at the shop. Your booking is confirmed.")
                if online_attempt is None else "Your payment was received. Your booking is confirmed.",
                actor=ReservationStatusEvent.Actor.STAFF,
            )
            for line in lines:
                if line["takes_now"]:
                    ReservationStatusEvent.record(
                        reservation, f"{line['item'].gown_name} picked up", item=line["item"],
                        detail="The gown is now with the customer.",
                        actor=ReservationStatusEvent.Actor.STAFF,
                    )

            # The payment taken at the counter: recorded with its numbered receipt in this same transaction. A refusal (a wrong amount, a GCash
            # number that was already used) undoes the whole booking, so nothing is half-saved.
            try:
                if online_attempt is None:
                    reservation.first_payment = payments.record_payment(
                        reservation_id=reservation.pk, purpose=purpose_for(payment), amount=amount, method=method, reference=reference,
                        user=recorded_by, request_id=request_id, now=timezone.now())
                else:
                    reservation.first_payment = payments.record_online_payment(
                        reservation=reservation, purpose=purpose_for(payment), amount=online_attempt.paid_amount, channel=online_attempt.channel,
                        provider_ref=online_attempt.provider_payment_id, paid_at=online_attempt.paid_at, livemode=online_attempt.livemode,
                        request_id=f"pm-{online_attempt.pk}", served_by_user=recorded_by)
                    ReservationStatusEvent.record(
                        reservation, "Booked and paid online",
                        detail=(f"{staff_name} started the payment at the shop; the customer paid on their phone and it was confirmed automatically. "
                                f"Payment {online_attempt.provider_payment_id}." + ("" if online_attempt.livemode else " TEST PAYMENT: no real money moved.")),
                        actor=ReservationStatusEvent.Actor.SYSTEM, staff_only=True)
            except payments.PaymentError as exc:
                raise BookingError(exc.message, status=exc.status)
    except IntegrityError:
        # Two staff typing the same notebook number at the very same moment: the database refuses the second one.
        taken = notebook_number_owner(notebook_number)
        if taken:
            raise BookingError(f"Notebook number {notebook_number} is already on {taken.reference_code} "
                               f"({taken.display_customer_name}). Check the number.", status=409)
        raise BookingError("The booking couldn't be saved just now. Please try again.", status=500)
    return reservation
