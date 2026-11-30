"""Active Reservations' "Change gown" window: the gowns to choose from, the chosen gown's calendar, and the change itself. Every rule is in
reservations/gown_changes.py (the same one the customer's website uses); any admin staff may change a gown, and it is written to the Audit Log."""
import json
from datetime import date, timedelta

from django.db.models import Q
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_http_methods

from accounts.audit import audited
from arabela_admin import audit_describe
from arabela_admin.new_booking import SEARCH_LIMIT, SEARCH_PAGE_MAX, _gown_card, _int_param
from arabela_admin.views import _SCHEDULED_STATUSES, _is_admin_staff, _require_admin_staff
from gowns import availability
from gowns.models import COOLDOWN_DAYS, Gown, SiteSettings
from reservations import gown_changes, ledger
from reservations.models import GownChange, ReservationItem

MONTHS_AHEAD = 18


def _line_or_error(request, item_id):
    """(booking, gown line, None) for a line staff may look at, else (None, None, the JSON answer)."""
    if not _is_admin_staff(request):
        return None, None, JsonResponse({"error": "Unauthorized"}, status=401)
    row = ReservationItem.objects.filter(pk=item_id).values_list("reservation_id", "reservation__status").first()
    if row is None:
        return None, None, JsonResponse({"error": "That gown line was not found."}, status=404)
    if row[1] not in _SCHEDULED_STATUSES:
        return None, None, JsonResponse({"error": "Only a confirmed booking can have its gown changed."}, status=409)
    booking = gown_changes.loaded(row[0])
    item = next(i for i in booking.items.all() if i.pk == item_id)
    reason = gown_changes.blocked_reason(booking, item)
    if reason:
        return None, None, JsonResponse({"error": reason}, status=409)
    return booking, item, None


def _money(booking, item, price, today):
    """What the booking's money would be with a gown at `price`, as the window words it."""
    try:
        after = gown_changes.money_with(booking, item, price, today)
    except gown_changes.ChangeError:
        return None
    return {
        "rental": f"{after.rental:,.2f}", "pay": f"{after.balance_due:,.2f}" if after.balance_due > 0 else "",
        "held": f"{after.change_held:,.2f}" if after.change_held > 0 else "",
        "giveBack": f"{after.rental_to_return:,.2f}" if after.rental_to_return > 0 else "",
    }


def _dates(item):
    def words(day):
        return f"{day:%b} {day.day}, {day.year}"

    return {"pickup": item.rental_date.isoformat(), "event": item.effective_event_date.isoformat(), "returnDate": item.return_date.isoformat(),
            "pickupText": words(item.rental_date), "eventText": words(item.effective_event_date), "returnText": words(item.return_date),
            "restDays": COOLDOWN_DAYS}


@require_http_methods(["GET"])
def gown_change_options_view(request, item_id):
    """The window's list: ?q=&category=&offset= -> the gowns (like New Booking's search), each with whether it can take this line's days and
    what the money would be; plus the line as it is now."""
    booking, item, error = _line_or_error(request, item_id)
    if error:
        return error
    today = timezone.localdate()
    query = (request.GET.get("q") or "").strip()
    category = (request.GET.get("category") or "").strip()
    offset = _int_param(request.GET.get("offset"), 0, 0, 10000)
    limit = _int_param(request.GET.get("limit"), SEARCH_LIMIT, 1, SEARCH_PAGE_MAX)
    gowns = Gown.objects.all()
    if item.gown_id:
        gowns = gowns.exclude(pk=item.gown_id)
    if category:
        gowns = gowns.filter(category=category)
    if query:
        match = Q(gown_id__icontains=query) | Q(name__icontains=query) | Q(color_name__icontains=query) | Q(category__icontains=query)
        if query.isdigit():
            match |= Q(gown_id__endswith=f"-{int(query):03d}") | Q(gown_id__endswith=f"-{query}")
        gowns = gowns.filter(match).order_by("status", "category", "name", "gown_id")
    else:
        gowns = gowns.order_by("category", "name", "gown_id")
    rows = list(gowns[offset:offset + limit + 1])
    page = rows[:limit]
    busy = gown_changes.taken(item, [g.pk for g in page], today=today)
    tag_colors = SiteSettings.load().tag_colors()
    results = []
    for gown in page:
        card = _gown_card(gown, tag_colors)
        if card["outOfStock"]:
            free, why = False, "Out-of-Stock"
        elif gown.pk in busy:
            free, why = False, gown_changes.taken_words(busy[gown.pk])
        else:
            free, why = True, "Available"
        card.update(free=free, why=why, money=_money(booking, item, gown.rental_price, today),
                    priceExact=f"{gown.rental_price:.2f}")
        results.append(card)
    return JsonResponse({
        "results": results, "hasMore": len(rows) > limit,
        "line": {
            "gown": item.gown_name, "size": item.size, "price": f"{item.rental_price:,.2f}", "customer": booking.display_customer_name,
            "code": booking.reference_code, **_dates(item),
        },
    })


@require_http_methods(["GET"])
def gown_change_calendar_view(request, item_id):
    """?gown=<id>&month=YYYY-MM -> that month for the chosen gown: which days others hold it, and this booking's own days marked; plus the
    answer for the whole stretch (the same check the change makes)."""
    booking, item, error = _line_or_error(request, item_id)
    if error:
        return error
    try:
        gown = Gown.objects.get(pk=int(request.GET.get("gown") or 0))
    except (Gown.DoesNotExist, TypeError, ValueError):
        return JsonResponse({"error": "That gown wasn't found. Search for it again."}, status=404)
    today = timezone.localdate()
    try:
        year, month = (int(x) for x in (request.GET.get("month") or "").split("-"))
        first = date(year, month, 1)
    except (ValueError, TypeError):
        first = item.rental_date.replace(day=1)
    low, high = today.replace(day=1), today + timedelta(days=31 * MONTHS_AHEAD)
    low = min(low, item.rental_date.replace(day=1))
    first = min(max(first, low), high.replace(day=1))
    last = (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    bookings, blocks = availability.unit_busy(gown.pk, first, last)
    busy = []
    for start, end, row in bookings:
        if getattr(row, "pk", None) == item.pk and isinstance(row, ReservationItem):
            continue
        if getattr(row, "item_id", None) == item.pk and not isinstance(row, ReservationItem):
            continue
        busy.append((start, end, availability._conflict(start, end, row)["label"]))
    for start, end, row in blocks:
        if row.auto_for_item_id != item.pk:
            busy.append((start, end, availability._conflict(start, end, row)["label"]))
    rest_end = item.return_date + timedelta(days=COOLDOWN_DAYS)
    days, day = [], first
    while day <= last:
        held = next((label for start, end, label in busy if start <= day <= end), "")
        days.append({
            "date": day.isoformat(), "past": day < today, "busy": bool(held), "why": held,
            "mine": item.rental_date <= day <= item.return_date, "event": day == item.effective_event_date,
            "rest": item.return_date < day <= rest_end,
        })
        day += timedelta(days=1)
    entry = gown_changes.taken(item, [gown.pk], today=today).get(gown.pk)
    if gown.status == Gown.Status.OUT_OF_STOCK:
        free, words = False, "Out-of-Stock: this gown can't be booked."
    elif entry:
        free, words = False, f"Not available. {gown_changes.taken_words(entry)}."
    else:
        free, words = True, "Available for these dates."
    return JsonResponse({
        "month": f"{first:%Y-%m}", "title": f"{first:%B} {first.year}", "days": days, "free": free, "words": words,
        "hasPrev": first > low, "hasNext": first < high.replace(day=1),
    })


@require_http_methods(["POST"])
@audited("item.gown_change", "Bookings", audit_describe.gown_change)
def gown_change_view(request, item_id):
    """{"gown": id, "expected_price": "4500.00", "request_id"} -> the change, saved (or why not). Nothing is changed when it can't be done."""
    if not _is_admin_staff(request):
        return JsonResponse({"error": "Unauthorized"}, status=401)
    try:
        data = json.loads(request.body or b"{}")
        gown_id = int(data.get("gown"))
    except (ValueError, TypeError, AttributeError):
        return JsonResponse({"error": "Choose a gown first."}, status=400)
    expected = str(data.get("expected_price") or "").replace(",", "") or None
    try:
        if expected is not None:
            expected = ledger.money(expected)
    except ArithmeticError:
        return JsonResponse({"error": "Please refresh the page and try again."}, status=400)
    try:
        change = gown_changes.change(item_id=item_id, gown_id=gown_id, user=request.user, by=GownChange.By.STAFF, expected_price=expected,
                                     request_id=str(data.get("request_id") or ""))
    except gown_changes.ChangeError as exc:
        return JsonResponse({"error": exc.message}, status=exc.status)
    money = ledger.statement(gown_changes.loaded(change.reservation_id))
    payments_url = reverse("arabela_admin:payments") + f"?open={change.reservation_id}"
    return JsonResponse({
        "success": True, "changeId": change.pk, "bookingId": change.reservation_id, "slip": change.slip_number,
        "old": change.old_gown_name, "new": change.new_gown_name, "oldPrice": f"{change.old_price:,.2f}", "newPrice": f"{change.new_price:,.2f}",
        "words": gown_changes.money_words(money), "balance": f"{money.balance_due:,.2f}" if money.balance_due > 0 else "",
        "held": f"{money.change_held:,.2f}" if money.change_held > 0 else "",
        "slipUrl": reverse("arabela_admin:payment_gown_slip", args=[change.pk]),
        "cashUrl": payments_url + "&pay=cash", "paymentsUrl": payments_url,
    })


# Shown inside the Receipt window (an iframe on the SAME site), like a receipt.
@xframe_options_sameorigin
@_require_admin_staff
def payment_gown_slip_view(request, pk):
    """One Gown Change Slip on the receipt paper (printing it counts nothing: no money moved)."""
    change = GownChange.objects.filter(pk=pk).first()
    if change is None:
        raise Http404("No such slip")
    from types import SimpleNamespace

    response = render(request, "arabela_admin/receipt_print.html", {
        "payment": SimpleNamespace(is_void=False, provider="", voided_at=None, voided_by_name="", void_reason=""),
        "r": change.snapshot, "reprint": 0, "copy_label": "", "embed": request.GET.get("embed") == "1",
        "back_url": reverse("arabela_admin:payments") + "?open=" + str(change.reservation_id),
    })
    response["Cache-Control"] = "no-store"
    return response
