"""The customer's "Pay online" button on their booking page: what the booking still owes, paid on the online payment page.

The same engine as every other online payment (gowns/online_checkout.py), as a PaymentAttempt of the customer's own with the booking on it:

  * START (`start_customer`). The amount is the system's own, never typed: the rental still unpaid, or -- once the rental is paid -- the fees and
    charges over the deposit. Nothing is recorded. One page per booking at a time: an older one (the shop's QR code too) is closed first, or,
    when it turns out to be paid, shown instead.
  * CONFIRM. online_checkout.confirm_attempt asks the payment service, then `record` writes the payment like one received at the shop (its own
    numbered receipt). A payment the booking no longer needs (paid at the shop meanwhile, the gown changed to a cheaper one) is sent back.

The screens only DISPLAY what the attempt says; nothing the browser sends is believed about money."""
import logging
import secrets
from datetime import timedelta

from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from accounts import rate_limit
from gowns import counter_payment, online_checkout, walkin_payment
from reservations import date_requests, gateway, ledger, payments
from reservations.ledger import money, peso
from reservations.models import Payment, PaymentAttempt, Reservation, ReservationItem

logger = logging.getLogger(__name__)

MINUTES = walkin_payment.WALKIN_MINUTES             # the payment page stays open this long
START_LIMIT = (10, 10 * 60)                         # presses of Pay per account per 10 minutes
A = PaymentAttempt.Status
MONEY_IN = (A.PAID, A.BOOKED, A.REFUNDED, A.FLAGGED, A.HANDLED)
_NAMES = {PaymentAttempt.Purpose.BALANCE: "Rental balance", PaymentAttempt.Purpose.EXTRA: "Fees over the deposit"}
_RECORD_AS = {PaymentAttempt.Purpose.BALANCE: Payment.Purpose.BALANCE, PaymentAttempt.Purpose.EXTRA: Payment.Purpose.EXTRA}


def owed(statement):
    """(purpose, amount) the booking page can take online now, or None. The deposit is paid when booking, so it is never asked here."""
    if not statement.tracked or statement.cancelled or statement.deposit_unpaid > 0:
        return None
    if statement.rental_unpaid > 0:
        return PaymentAttempt.Purpose.BALANCE, statement.rental_unpaid
    if statement.extra_owed > 0:
        return PaymentAttempt.Purpose.EXTRA, statement.extra_owed
    return None


def offer(reservation, statement):
    """What the booking page shows beside the balance: None (nothing to pay online), {"amount"} (the button) or {"why"} (why it can't be paid
    online right now)."""
    due = owed(statement) if reservation.customer_id is not None else None
    if due is None or not gateway.enabled():
        return None
    _purpose, amount = due
    if date_requests.waiting(reservation.pk) is not None:
        return {"why": "Pay your date change request first. Then you can pay the rest online."}
    if amount < 1 or amount > counter_payment.max_amount():
        return {"why": "This amount can't be paid online, so please pay it at the shop."}
    return {"amount": amount}


def _due_now(reservation_id):
    """(booking, purpose, amount) under the booking's row lock; raises payments.PaymentError when nothing can be paid online now."""
    with transaction.atomic():
        list(Reservation.objects.select_for_update(of=("self",)).filter(pk=reservation_id))
        booking = Reservation.objects.prefetch_related("items", "payments", "deductions", "receipt_records").get(pk=reservation_id)
        due = owed(ledger.statement(booking))
    if due is None:
        raise payments.PaymentError("Nothing is left to pay online on this booking. Please refresh the page.", status=409)
    if date_requests.waiting(reservation_id) is not None:
        raise payments.PaymentError("Pay your date change request first. Then you can pay the rest online.", status=409)
    purpose, amount = due
    if amount < 1:
        raise payments.PaymentError("The smallest online payment is ₱1.00. Please pay this one at the shop.")
    if amount > counter_payment.max_amount():
        raise payments.PaymentError(f"At most {peso(counter_payment.max_amount())} can be paid online at once. Please pay this one at the shop.")
    return booking, purpose, amount


def start_customer(request, item_id):
    """The Pay online button -> the address to go to (the payment page, or the page that shows a payment already made)."""
    if not gateway.enabled():
        raise payments.PaymentError("Online payment is not available right now. Please pay at the shop.", status=503)
    # Somebody else's booking (or a number that does not exist) answers the same.
    reservation_id = ReservationItem.objects.filter(pk=item_id, reservation__customer=request.user).values_list("reservation_id", flat=True).first()
    if reservation_id is None:
        raise payments.PaymentError("That booking was not found.", status=404)
    if not rate_limit.allowed(f"balancepay:{request.user.pk}", *START_LIMIT):
        raise payments.PaymentError("That was a lot of tries in a short time. Please wait a minute and try again.", status=429)
    booking, purpose, amount = _due_now(reservation_id)

    now = timezone.now()
    # The same press again (a double tap, the Back button): the page that is still open for the same money.
    mine = (PaymentAttempt.objects.filter(
        reservation_id=reservation_id, source=PaymentAttempt.Source.ONLINE, customer=request.user, status=A.CREATED, purpose=purpose, amount=amount,
        date_change__isnull=True, expires_at__gt=now + timedelta(minutes=1)).exclude(checkout_url="").order_by("-id").first())
    if mine is not None:
        return mine.checkout_url
    for other in counter_payment.open_pages(reservation_id).filter(status=A.CREATED).order_by("id"):
        closed = online_checkout.cancel_attempt(other.pk)
        if closed is not None and closed.status in MONEY_IN:
            if closed.customer_id == request.user.pk:
                return reverse("gowns:payment_return", args=[closed.token])
            raise payments.PaymentError("A payment of this booking just arrived. Please refresh the page.", status=409)
        if closed is not None and closed.status == A.CREATED:
            raise payments.PaymentError("An earlier payment page could not be closed just now. Please try again in a moment.", status=409)
    paying = counter_payment.open_pages(reservation_id).filter(status=A.PAID, paid_at__gte=now - counter_payment.PAID_WAIT).order_by("-id").first()
    if paying is not None:
        if paying.customer_id == request.user.pk:
            return reverse("gowns:payment_return", args=[paying.token])
        raise payments.PaymentError("A payment of this booking is being recorded. Please try again in a moment.", status=409)

    booking, purpose, amount = _due_now(reservation_id)          # again: something may have been recorded while the old pages closed
    with transaction.atomic():
        # Two presses at the same moment: the booking's lock lets only one of them open a page.
        list(Reservation.objects.select_for_update(of=("self",)).filter(pk=reservation_id))
        if counter_payment.open_pages(reservation_id).filter(status=A.CREATED).exists():
            raise payments.PaymentError("The payment page is opening. Please wait a moment.", status=409)
        attempt = PaymentAttempt.objects.create(
            token=secrets.token_urlsafe(24), source=PaymentAttempt.Source.ONLINE, customer=request.user, purpose=purpose, amount=amount,
            customer_name=booking.display_customer_name[:120], reservation_id=reservation_id, livemode=not gateway.is_test(),
            payload={"booking_balance": reservation_id, "item": item_id, "code": booking.reference_code},
            expires_at=now + timedelta(minutes=MINUTES))
    try:
        session = gateway.create_checkout_session(
            amount=amount, name=_NAMES[purpose], description=f"Arabela Gown Rental: booking {booking.reference_code}", reference_number=attempt.token,
            success_url=online_checkout.absolute(request, reverse("gowns:payment_return", args=[attempt.token])),
            cancel_url=online_checkout.absolute(request, reverse("gowns:payment_cancel", args=[attempt.token])),
            metadata={"attempt": attempt.pk, "purpose": attempt.purpose, "booking_balance": reservation_id}, customer_name=attempt.customer_name,
            customer_email=request.user.email or "", expires_minutes=MINUTES)
    except gateway.GatewayError as exc:
        logger.warning("%s payment page could not be opened for booking balance attempt %s: %s", gateway.label(), attempt.pk, exc)
        PaymentAttempt.objects.filter(pk=attempt.pk, status=A.CREATED).update(
            status=A.EXPIRED, note=f"{gateway.label()} would not open a payment page.", finished_at=timezone.now())
        raise payments.PaymentError("We could not open the payment page just now. Nothing was charged. Please try again in a moment.", status=502)
    PaymentAttempt.objects.filter(pk=attempt.pk).update(session_id=session.id, checkout_url=session.checkout_url)
    return session.checkout_url


def record(attempt):
    """Writes the payment of a paid attempt on its booking. Runs inside online_checkout._make_booking's transaction; raises
    online_checkout.BookingUnavailable (nothing written) when the booking can no longer take this money -- the payment then goes back."""
    reservation = Reservation.objects.select_for_update(of=("self",)).filter(pk=attempt.reservation_id).first()
    if reservation is None:
        raise online_checkout.BookingUnavailable("The booking no longer exists.")
    try:
        payments.record_online_booking_payment(
            reservation=reservation, purpose=_RECORD_AS[attempt.purpose], amount=money(attempt.paid_amount), channel=attempt.channel,
            provider_ref=attempt.provider_payment_id, paid_at=attempt.paid_at, livemode=attempt.livemode, request_id=f"pm-{attempt.pk}",
            note="Paid from the booking page.")
    except payments.PaymentError as exc:
        logger.warning("The online payment of booking balance attempt %s is not needed any more: %s", attempt.pk, exc.message)
        raise online_checkout.BookingUnavailable(counter_payment.NOT_NEEDED)
    return reservation
