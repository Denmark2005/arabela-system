"""The admin's New Booking page and the "Check availability" answers it shares with Gown Catalog.

Staff (and the owner) record a booking for a customer who walked into the shop (it didn't come through the website).
Everything that decides and saves is reservations/staff_booking.py; the availability rules are gowns/availability.py (the
same ones the customer website and checkout use). This module is only the web side: the page, its small JSON lookups, and
turning the form into a call to staff_booking.record_booking.
"""
import json
import logging
import re
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils.http import urlencode
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from accounts.audit import audited
from arabela_admin import audit_describe

from arabela_admin.views import (
    _is_admin_staff,
    _is_owner,
    _require_admin_staff,
    _staff_display_name,
)
from gowns import availability, deposit, late_fee, online_checkout, typed_payment, walkin_payment
from gowns.models import TAG_COLOR_HEX, Gown, SiteSettings
from gowns.photos import sized
from reservations import marks as reservation_marks
from reservations import not_returned as reservation_not_returned
from reservations import didit, gateway, identity, ledger, staff_booking
from reservations.models import PaymentAttempt, Reservation

logger = logging.getLogger(__name__)

THUMB_WIDTH = 160
SEARCH_LIMIT = 15            # how many a search answers with when the page does not say (the Check a date pop-up relies on this)
SEARCH_PAGE_MAX = 50         # the most a single request may ask for


def _peso(amount):
    return f"₱{amount:,.0f}" if amount == int(amount) else f"₱{amount:,.2f}"


def _day(day):
    return f"{day:%b} {day.day}, {day.year}" if day else ""


def _gown_card(gown, tag_colors):
    """What the page shows about one physical gown: enough for staff to match it to the dress in their hands."""
    color = tag_colors.get(gown.category, "")
    return {
        "id": gown.id,
        "gownId": gown.gown_id,
        "name": gown.name,
        "category": gown.category,
        "size": gown.size,
        "color": gown.color_name,
        "price": _peso(gown.rental_price),
        "priceValue": float(gown.rental_price),
        "photo": sized(gown.photo_url, THUMB_WIDTH) if gown.photo_url else "",
        "status": gown.status,
        "outOfStock": gown.status == Gown.Status.OUT_OF_STOCK,
        "tagColor": color,
        "tagHex": TAG_COLOR_HEX.get(color, ""),
        "number": gown.tracking_number,
    }


def _backdate_days(request):
    return availability.OWNER_BACKDATE_DAYS if _is_owner(request) else 0


# ---------------------------------------------------------------- the page
@_require_admin_staff
def new_booking_view(request):
    today = availability.now_local().date()
    # The ID pictures of a walk-in check that never became a booking go 12 hours after it (reservations/identity.py). The shop has no scheduler, so the clean-up rides on the
    # staff's visits: this is the page staff open for every walk-in. It runs at most once an hour per server process and never stops the page from opening.
    try:
        identity.run_cleanup_if_due()
    except Exception:
        logger.exception("The ID picture clean-up could not run")
    return render(request, "arabela_admin/new-booking.html", {
        "page": "new-booking",
        "today_iso": today.isoformat(),
        "is_owner": _is_owner(request),
        "draft_user": request.user.pk,                    # the unsaved booking a tab keeps is kept under this member of staff
        "owner_backdate_days": availability.OWNER_BACKDATE_DAYS,
        "deposit_per_gown": deposit.per_gown(),
        "late_fee_per_day": late_fee.per_day(),
        "max_gowns": staff_booking.MAX_GOWNS,
        "note_max": staff_booking.NOTE_MAX,
        "id_required": identity.required_walkin(),
        "id_scan_available": didit.enabled(),
        "id_scan_test": didit.is_test(),
        "id_types": identity.kind_list(identity.COUNTER_KINDS),         # the seven kinds Didit offers, then "Other" (counter only: it cannot be scanned)
        "id_counter_consent": identity.COUNTER_CONSENT_TEXT,
        "online_enabled": gateway.enabled(),
        "online_label": gateway.label(),
        "online_max": int(min(online_checkout.MAX_ONLINE_AMOUNT, Decimal(gateway.max_amount()))) if gateway.enabled() else 0,
        "online_minutes": walkin_payment.WALKIN_MINUTES,
        # The picker's category filter: only categories that really have gowns, so the filter never leads to an empty list.
        "gown_categories": sorted(set(Gown.objects.order_by().values_list("category", flat=True))),
    })


# ---------------------------------------------------------------- lookups
def _int_param(raw, default, low, high):
    """A whole number from the address, kept inside [low, high]; the default when it is missing or not a number."""
    try:
        return max(low, min(high, int(raw)))
    except (TypeError, ValueError):
        return default


def booking_gown_search_view(request):
    """Gowns for the New Booking picker. With text: gowns matching the gown ID, tag number, name, color or category. With NO text: every
    gown, grouped by category, so staff who forgot the name can browse the whole list. `category` narrows either to one category, and
    `offset` / `limit` page through it (the answer says `hasMore`). Out-of-Stock gowns are listed (so staff aren't left wondering) but
    marked, and can't be booked."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    query = (request.GET.get("q") or "").strip()
    category = (request.GET.get("category") or "").strip()
    offset = _int_param(request.GET.get("offset"), 0, 0, 10000)
    limit = _int_param(request.GET.get("limit"), SEARCH_LIMIT, 1, SEARCH_PAGE_MAX)
    gowns = Gown.objects.all()
    if category:
        gowns = gowns.filter(category=category)
    if query:
        match = (Q(gown_id__icontains=query) | Q(name__icontains=query) | Q(color_name__icontains=query)
                 | Q(category__icontains=query))
        if query.isdigit():
            # "12" finds the gown whose tag number is 12 ("...-012"), not only IDs that happen to contain "12".
            match |= Q(gown_id__endswith=f"-{int(query):03d}") | Q(gown_id__endswith=f"-{query}")
        gowns = gowns.filter(match).order_by("status", "category", "name", "gown_id")
    else:
        gowns = gowns.order_by("category", "name", "gown_id")
    rows = list(gowns[offset:offset + limit + 1])          # one extra row tells us whether there is a next page
    tag_colors = SiteSettings.load().tag_colors()
    return JsonResponse({"results": [_gown_card(g, tag_colors) for g in rows[:limit]], "hasMore": len(rows) > limit})


def _check_payload(gown, result, *, now, tag_colors, with_extras=True):
    payload = {
        "ok": result["ok"],
        "reason": result["reason"],
        "message": availability.check_message(gown, result),
        # The same answer without the list of what's in the way: shown above that list on screen.
        "headline": availability.check_message(gown, result, with_names=not result["conflicts"]),
        "gown": _gown_card(gown, tag_colors),
        "pickup": result["pickup"].isoformat() if result["pickup"] else "",
        "pickupText": _day(result["pickup"]),
        "event": result["event"].isoformat(),
        "eventText": _day(result["event"]),
        "returnDate": result["return_date"].isoformat(),
        "returnText": _day(result["return_date"]),
        "restUntil": result["rest_until"].isoformat(),
        "restUntilText": _day(result["rest_until"]),
        "conflicts": [
            {"kind": c["kind"], "label": c["label"], "reference": c["reference"],
             "start": c["start"].isoformat(), "end": c["end"].isoformat(),
             "text": f"{c['label']}, {_day(c['start'])} – {_day(c['end'])}",
             "url": (reverse("arabela_admin:reservation_records") + "?" + urlencode({"search": c["reference"]}))
             if c["reference"] else ""}
            for c in result["conflicts"]
        ],
        "nextFree": "",
        "nextFreeText": "",
        "alternatives": [],
        # A customer who takes the gown earlier than 2 days before the event, or keeps it past 2 days after it, pays for those days out of the
        # security deposit (reservations/ledger.py); what the deposit does not cover is paid with the booking.
        "extraDays": 0, "extraFee": 0, "extraText": "",
        # The return day staff may choose: from 2 days after the event up to the latest day this gown is free ("" until the gown can be booked).
        # returnOpen: nothing else is booked after it (the latest day is only the one-year limit).
        "returnMin": "", "returnMax": "", "returnMaxText": "", "returnOpen": False,
    }
    latest = result.get("latest_return")
    if latest:
        payload.update(returnMin=availability.free_days(result["event"])[1].isoformat(), returnMax=latest.isoformat(), returnMaxText=_day(latest),
                       returnOpen=latest >= availability.last_return_day((now or availability.now_local()).date(), result["event"]))
    if result["ok"] and result["pickup"]:
        early, later = availability.extra_days(result["event"], result["pickup"], result["return_date"])
        rate = late_fee.per_day()
        if early + later > 0 and rate > 0:
            free_from, free_until = availability.free_days(result["event"])
            words = []
            if early > 0:
                words.append(f"Early pick-up fee: {early} day{'s' if early != 1 else ''} × ₱{rate:,} = ₱{early * rate:,} (the free days start {_day(free_from)}).")
            if later > 0:
                words.append(f"Later return fee: {later} day{'s' if later != 1 else ''} × ₱{rate:,} = ₱{later * rate:,} (the free days end {_day(free_until)}).")
            words.append("Taken from the security deposit; anything over the deposit is paid with this booking.")
            payload.update(extraDays=early + later, extraFee=(early + later) * rate, extraText=" ".join(words))
    if with_extras and not result["ok"] and result["reason"] in ("booked", "rest"):
        nxt = availability.next_free_event(gown, result["event"], now=now)
        payload["nextFree"] = nxt.isoformat() if nxt else ""
        payload["nextFreeText"] = _day(nxt)
        # Other gowns of the same design (any size) that ARE free on this exact date -- the other option to offer.
        for other in (Gown.objects.filter(category=gown.category, name__iexact=gown.name)
                      .exclude(id=gown.id).exclude(status=Gown.Status.OUT_OF_STOCK).order_by("gown_id")[:12]):
            other_result = availability.check_unit(
                other, result["event"], picked_up_on=result.get("picked_up_on"), now=now,
                backdate_days=result.get("backdate_days", 0),
            )
            if other_result["ok"]:
                payload["alternatives"].append(_gown_card(other, tag_colors))
    return payload


def availability_check_view(request):
    """GET ?gown=<id>&event=YYYY-MM-DD[&takes_now=1[&picked_up_on=YYYY-MM-DD]][&return=YYYY-MM-DD] -> can this exact gown be booked?
    Read-only: nothing is saved. Used by New Booking and by Gown Catalog's "Check availability". `return`: a later return day staff chose."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    try:
        gown = Gown.objects.get(id=int(request.GET.get("gown") or 0))
    except (Gown.DoesNotExist, TypeError, ValueError):
        return JsonResponse({"error": "That gown wasn't found. Search for it again."}, status=404)
    event = staff_booking._date(request.GET.get("event"))
    if event is None:
        return JsonResponse({"error": "Choose the event date."}, status=400)
    now = availability.now_local()
    picked_up_on = None
    if request.GET.get("takes_now") in ("1", "true", "on"):
        picked_up_on = staff_booking._date(request.GET.get("picked_up_on")) or now.date()
        if picked_up_on != now.date() and not _is_owner(request):
            picked_up_on = now.date()        # staff can only record today's pick-up; the form never offers more
    backdate = _backdate_days(request)
    result = availability.check_unit(gown, event, picked_up_on=picked_up_on, now=now, backdate_days=backdate)
    result = availability.check_return(gown, result, staff_booking._date(request.GET.get("return")), now=now)
    result["picked_up_on"], result["backdate_days"] = picked_up_on, backdate
    return JsonResponse(_check_payload(gown, result, now=now, tag_colors=SiteSettings.load().tag_colors()))


CALENDAR_MONTHS_AHEAD = 36       # how far forward the event-date calendar can be paged


def _short_day(day):
    return f"{day:%b} {day.day}"


def _calendar_why(result):
    """One short line for a day that can't be booked -- what staff read when they point at it."""
    reason = result["reason"]
    if reason == availability.OUT_OF_STOCK:
        return "This gown is Out-of-Stock."
    if reason == availability.PAST:
        return "Already passed"
    if reason == availability.CLOSED:
        return (f"Today's pick-up time ended at {availability.PICKUP_CLOSES.strftime('%I:%M %p').lstrip('0')}. "
                "If the customer is here, tick \"Customer takes the gown now\".")
    if reason == availability.PICKUP_IN_FUTURE:
        return "The gown leaves today, so the pick-up day can't be later than today."
    if reason == availability.PICKUP_AFTER_EVENT:
        return "The pick-up day can't be after the event date."
    parts = []
    for c in result["conflicts"][:2]:
        if c["kind"] == "booking":
            parts.append(f"{c['label']} has this gown {_short_day(c['start'])} – {_short_day(c['end'])}")
        else:
            parts.append(f"{c['label']} ({_short_day(c['start'])} – {_short_day(c['end'])})")
    if len(result["conflicts"]) > 2:
        parts.append(f"and {len(result['conflicts']) - 2} more")
    names = "; ".join(parts)
    if reason == "rest":
        return "Its rest days would run into the next booking" + (f": {names}" if names else ".")
    return names or "Already taken"


def availability_calendar_view(request):
    """GET ?gown=<id>&month=YYYY-MM[&takes_now=1[&picked_up_on=YYYY-MM-DD]] -> every event date of that month for that exact gown,
    judged by the same rules as the check made after a date is chosen. Read-only: nothing is saved. Feeds New Booking's calendar."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    try:
        gown = Gown.objects.get(id=int(request.GET.get("gown") or 0))
    except (Gown.DoesNotExist, TypeError, ValueError):
        return JsonResponse({"error": "That gown wasn't found. Search for it again."}, status=404)
    month = re.fullmatch(r"(\d{4})-(\d{2})", request.GET.get("month") or "")
    try:
        first = date(int(month.group(1)), int(month.group(2)), 1) if month else None
    except ValueError:
        first = None
    now = availability.now_local()
    today = now.date()
    backdate = _backdate_days(request)
    horizon = today + timedelta(days=31 * CALENDAR_MONTHS_AHEAD)
    if first is None or first > horizon or first < (today - timedelta(days=backdate)).replace(day=1):
        return JsonResponse({"error": "That month can't be shown."}, status=400)
    last = (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    picked_up_on = None
    if request.GET.get("takes_now") in ("1", "true", "on"):
        picked_up_on = staff_booking._date(request.GET.get("picked_up_on")) or today
        if picked_up_on != today and not _is_owner(request):
            picked_up_on = today        # the same rule as the check made after a date is chosen
    results = availability.calendar_days(gown, first, last, picked_up_on=picked_up_on, now=now, backdate_days=backdate)
    days = {}
    for day, result in results.items():
        if result["ok"]:
            days[day.isoformat()] = {"ok": True, "pickup": result["pickup"].isoformat(),
                                     "returnDate": result["return_date"].isoformat(), "restUntil": result["rest_until"].isoformat()}
        else:
            days[day.isoformat()] = {"ok": False, "reason": result["reason"], "why": _calendar_why(result)}
    return JsonResponse({"month": first.strftime("%Y-%m"), "today": today.isoformat(), "days": days,
                         "gown": f"{gown.name} ({gown.gown_id})"})


def booking_customer_hint_view(request):
    """GET ?name=&phone= -> earlier bookings that look like the same customer (same phone, or exactly the same name)."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    phone = request.GET.get("phone") or ""
    matches = staff_booking.same_customer_hint(request.GET.get("name") or "", phone)
    account = request.GET.get("account") or ""
    account_id = int(account) if account.isdigit() else None
    blocked = reservation_not_returned.blocking_report(account_id, phone) is not None
    return JsonResponse({"marks": reservation_marks.marks_of(account_id, phone), "blocked": reservation_not_returned.BLOCKED_STAFF if blocked else "",
                         "results": [
        {
            "reference": r.reference_code,
            "customer": r.display_customer_name,
            "phone": staff_booking.phone_display(r.phone),
            "channel": r.get_channel_display(),
            "status": r.status,
            "booked": _day(r.created_at.date()),
            "url": reverse("arabela_admin:reservation_records") + "?" + urlencode({"search": r.reference_code}),
        }
        for r in matches
    ]})


def booking_account_search_view(request):
    """GET ?q= -> customers' website accounts (never staff or owner accounts) to link a booking to."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    query = (request.GET.get("q") or "").strip()
    if len(query) < 2:
        return JsonResponse({"results": []})
    users = (
        get_user_model().objects.filter(is_staff=False, is_superuser=False, is_active=True)
        .filter(Q(email__icontains=query) | Q(first_name__icontains=query) | Q(last_name__icontains=query)
                | Q(profile__display_name__icontains=query))
        .select_related("profile").order_by("first_name", "last_name", "id")[:8]
    )
    results = []
    for user in users:
        profile = getattr(user, "profile", None)
        name = (profile.display_name if profile and profile.display_name else "") or user.get_full_name() or user.email
        current = identity.valid_check(user)
        results.append({"id": user.id, "name": name, "email": user.email, "idVerified": current is not None,
                        "idUntil": f"{current.expires_at:%b} {current.expires_at.day}, {current.expires_at.year}" if current is not None else ""})
    return JsonResponse({"results": results})


# ---------------------------------------------------------------- the customer pays on their phone (QR code)
@require_http_methods(["POST"])
@audited("booking.pay_start", "Bookings", audit_describe.booking_pay_start)
def booking_pay_start_view(request):
    """Save pressed with "Pay online": nothing is booked yet. The form is checked like a cash booking, a payment page is opened for the exact amount and its
    QR code is answered; the booking is made by itself (gowns/walkin_payment.py) once Xendit confirms the money."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    post = request.POST
    is_owner = _is_owner(request)
    now = availability.now_local()
    try:
        name = staff_booking.clean_name(post.get("name"))
        phone = staff_booking.clean_phone(post.get("phone"))
        address = staff_booking.clean_address(post.get("address"))
        city = staff_booking.clean_city(post.get("city"))
        postal_code = staff_booking.clean_postal_code(post.get("postal_code"))
        notebook_number = staff_booking.clean_notebook_number(post.get("notebook_number"))
        account = staff_booking.find_account(post.get("account"))
        try:
            raw_lines = json.loads(post.get("lines") or "[]")
        except json.JSONDecodeError:
            raise staff_booking.BookingError("Something in the gown list is wrong. Please refresh the page and try again.")
        lines = staff_booking.parse_lines(raw_lines, today=now.date(), is_owner=is_owner)
        id_check = identity.walkin_requirement(account=account, phone=phone, token=(post.get("id_check") or "").strip())
        payment = (post.get("payment") or "").strip()
        expected = typed_payment.parse_amount(post.get("expected_amount") or "") if (post.get("expected_amount") or "").strip() else None
        result = walkin_payment.start(
            request=request, staff=request.user, staff_name=_staff_display_name(request.user), is_owner=is_owner, name=name, phone=phone,
            address=address, city=city, postal_code=postal_code, account=account, notebook_number=notebook_number, lines=lines, payment=payment,
            note=re.sub(r"\s+", " ", post.get("note") or "").strip()[:staff_booking.NOTE_MAX], request_id=(post.get("request_id") or "").strip(),
            expected_amount=expected, id_check=id_check)
    except identity.IdentityError as exc:
        return JsonResponse({"error": exc.message, **exc.extra}, status=exc.status)
    except staff_booking.BookingError as exc:
        return JsonResponse({"error": exc.message}, status=exc.status)
    except Exception:
        logger.exception("The walk-in payment page could not be opened")
        return JsonResponse({"error": "The payment page could not be opened just now. Nothing was booked or charged. Please try again."}, status=500)
    return JsonResponse(result)


def _walkin_attempt(token):
    return PaymentAttempt.objects.filter(token=token, source=PaymentAttempt.Source.WALKIN).select_related("reservation").first()


@never_cache
@require_http_methods(["GET"])
def booking_pay_status_view(request, token):
    """The staff screen asks every few seconds: has the customer paid? (Xendit is asked, never the screen.)"""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    attempt = _walkin_attempt(token)
    if attempt is None:
        return JsonResponse({"error": "That payment was not found."}, status=404)
    attempt, state = walkin_payment.refreshed_state(attempt)
    return JsonResponse({"success": True, **state})


@require_http_methods(["POST"])
@audited("booking.pay_cancel", "Bookings", audit_describe.booking_pay_cancel)
def booking_pay_cancel_view(request, token):
    """Staff close the QR code (the customer changed their mind, or something was typed wrong). A payment that already arrived is honoured instead."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    attempt = _walkin_attempt(token)
    if attempt is None:
        return JsonResponse({"error": "That payment was not found."}, status=404)
    attempt = online_checkout.cancel_attempt(attempt.pk) or attempt
    return JsonResponse({"success": True, **walkin_payment.state(attempt)})


# ---------------------------------------------------------------- saving
@require_http_methods(["POST"])
@audited("booking.create", "Bookings", audit_describe.booking_create)
def booking_create_view(request):
    """Save the booking and the cash taken for it (the form's fields, `lines` as JSON, and the payment: choice, method "Cash", amount). An online payment goes
    through booking_pay_start_view instead."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    post = request.POST
    is_owner = _is_owner(request)
    now = availability.now_local()
    try:
        name = staff_booking.clean_name(post.get("name"))
        phone = staff_booking.clean_phone(post.get("phone"))
        address = staff_booking.clean_address(post.get("address"))
        city = staff_booking.clean_city(post.get("city"))
        postal_code = staff_booking.clean_postal_code(post.get("postal_code"))
        notebook_number = staff_booking.clean_notebook_number(post.get("notebook_number"))
        account = staff_booking.find_account(post.get("account"))
        try:
            raw_lines = json.loads(post.get("lines") or "[]")
        except json.JSONDecodeError:
            raise staff_booking.BookingError("Something in the gown list is wrong. Please refresh the page and try again.")
        lines = staff_booking.parse_lines(raw_lines, today=now.date(), is_owner=is_owner)
        # The customer's valid ID (reservations/identity.py): a verified check made for this customer's number, or a verified website account. The owner can switch the rule off.
        id_check = identity.walkin_requirement(account=account, phone=phone, token=(post.get("id_check") or "").strip())
        payment = (post.get("payment") or "").strip()      # "full" or "deposit": check_payment refuses anything else
        method = (post.get("method") or "").strip()         # Cash: reservations/staff_booking.py refuses anything else
        reference = (post.get("reference") or "").strip()
        amount = typed_payment.parse_amount(post.get("amount") or "")
        if amount is None:
            raise staff_booking.BookingError("Type the amount received, as numbers only, like 2000 or 5,500.")

        reservation = staff_booking.record_booking(
            recorded_by=request.user,
            is_owner=is_owner,
            staff_name=_staff_display_name(request.user),
            channel=(post.get("channel") or Reservation.Channel.WALK_IN).strip(),
            name=name,
            phone=phone,
            account=account,
            address=address,
            city=city,
            postal_code=postal_code,
            notebook_number=notebook_number,
            lines=lines,
            payment=payment,
            method=method,
            reference=reference,
            amount=amount,
            note=post.get("note") or "",
            request_id=(post.get("request_id") or "").strip(),
            now=now,
            identity_check=id_check,
        )
    except identity.IdentityError as exc:
        return JsonResponse({"error": exc.message, **exc.extra}, status=exc.status)
    except staff_booking.BookingError as exc:
        return JsonResponse({"error": exc.message}, status=exc.status)
    except Exception:
        logger.exception("New Booking could not be saved")
        return JsonResponse({"error": "The booking couldn't be saved just now. Nothing was booked. Please try again."},
                            status=500)

    # A recorded booking always has something paid, so it is confirmed and on the calendar at once. The receipt of that payment is ready to print.
    receipt = reservation.first_payment
    balance = ledger.statement(Reservation.objects.get(pk=reservation.pk)).balance_due
    return JsonResponse({
        "receiptUrl": reverse("arabela_admin:payment_receipt_print", args=[receipt.pk]),
        "receiptNumber": receipt.receipt_number,
        "balance": f"{balance:,.2f}",
        "paymentsUrl": reverse("arabela_admin:payments") + "?" + urlencode({"open": reservation.pk}),
        "success": True,
        "reference_code": reservation.reference_code,
        "status": reservation.status,
        "url": reverse("arabela_admin:active_reservations") + "?" + urlencode({"search": reservation.reference_code}),
        "where": "Active Reservations",
        "depositOnly": payment == staff_booking.PAYMENT_DEPOSIT,
    })
