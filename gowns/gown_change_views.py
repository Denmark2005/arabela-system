"""The customer's "Change gown": the page with only the gowns free on their dates, the change itself, and the Gown Change Slip. Every rule is in
reservations/gown_changes.py (the same one staff use). A customer only ever sees and changes their OWN booking."""
import json
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace

from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from accounts import rate_limit
from gowns import balance_payment
from gowns.models import Gown
from gowns.photos import GRID_WIDTH, PAGE_WIDTH, sized
from gowns.views import _signed_in_or_json
from reservations import gown_changes, ledger, receipt_pdf
from reservations.models import GownChange, ReservationItem

PAGE_SIZE = 24
CHANGE_LIMIT = (10, 10 * 60)        # presses of Confirm per account per 10 minutes
LOOK_LIMIT = (120, 60)              # loading the list


def _own_line(request, item_id):
    """(booking, line) of this customer's own booking, else a plain 404 whatever number they type."""
    reservation_id = (ReservationItem.objects.filter(pk=item_id, reservation__customer=request.user)
                      .values_list("reservation_id", flat=True).first())
    if reservation_id is None:
        raise Http404("That booking was not found.")
    booking = gown_changes.loaded(reservation_id)
    return booking, next(i for i in booking.items.all() if i.pk == item_id)


def _photo(item, width):
    live = item.gown.photo_url if item.gown_id else ""
    saved = live or item.gown_photo_url
    return sized(saved, width) if saved else ""


def _sizes_in_order(found):
    order = list(Gown.Size.values)
    return sorted({s for s in found if s}, key=lambda s: order.index(s) if s in order else len(order))


@login_required(login_url="accounts:login")
@never_cache
@require_http_methods(["GET"])
def change_gown_page(request, item_id):
    booking, line = _own_line(request, item_id)
    offer = gown_changes.customer_offer(booking, line)
    if offer is None:
        return redirect("gowns:reservation_item_detail", item_id=item_id)
    units = Gown.objects.exclude(status=Gown.Status.OUT_OF_STOCK).values_list("category", "size")
    categories, sizes = sorted({c for c, _s in units}), _sizes_in_order(s for _c, s in units)
    return render(request, "change_gown.html", {
        "reservation": booking, "item": line, "offer": offer, "money": ledger.statement(booking), "photo": _photo(line, PAGE_WIDTH),
        "categories": categories, "sizes": sizes, "back_url": reverse("gowns:reservation_item_detail", args=[item_id]),
    })


def _difference(price, current):
    change = price - current
    if change > 0:
        return {"kind": "more", "text": f"+PHP {change:,.2f}"}
    if change < 0:
        return {"kind": "less", "text": f"−PHP {-change:,.2f}"}
    return {"kind": "same", "text": "Same price"}


@_signed_in_or_json
@never_cache
@require_http_methods(["GET"])
def change_gown_options(request, item_id):
    """?category=&size=&q=&offset= -> only the gowns that can take this line's days, one per name, size and price, with what the money would be."""
    if not rate_limit.allowed(f"gownlook:{request.user.pk}", *LOOK_LIMIT):
        return JsonResponse({"success": False, "error": "That was a lot of searching. Please wait a minute."}, status=429)
    booking, line = _own_line(request, item_id)
    why = gown_changes.blocked_reason(booking, line, customer=True)
    if why:
        return JsonResponse({"success": False, "error": why}, status=409)
    category = (request.GET.get("category") or "").strip()
    size = (request.GET.get("size") or "").strip()
    query = (request.GET.get("q") or "").strip()[:60]
    try:
        offset = max(0, min(int(request.GET.get("offset") or 0), 10000))
    except ValueError:
        offset = 0
    units = Gown.objects.exclude(status=Gown.Status.OUT_OF_STOCK).filter(rental_price__gt=0)
    if line.gown_id:
        units = units.exclude(pk=line.gown_id)
    if category:
        units = units.filter(category=category)
    if size:
        units = units.filter(size=size)
    if query:
        units = units.filter(name__icontains=query)
    units = list(units.order_by("category", "name", "id"))
    busy = gown_changes.taken(line, [u.pk for u in units])
    order = list(Gown.Size.values)
    looks = {}
    for unit in units:
        if unit.pk in busy or gown_changes.same_to_a_customer(line, unit):
            continue
        looks.setdefault((unit.category, unit.name.casefold(), order.index(unit.size) if unit.size in order else len(order), unit.rental_price), unit)
    ranked = [looks[key] for key in sorted(looks)]
    results = []
    for unit in ranked[offset:offset + PAGE_SIZE]:
        after = gown_changes.money_with(booking, line, unit.rental_price)
        results.append({
            "id": unit.pk, "name": unit.name, "category": unit.category, "size": unit.size, "price": f"{unit.rental_price:,.2f}",
            "priceExact": f"{unit.rental_price:.2f}", "photo": sized(unit.photo_url, GRID_WIDTH) if unit.photo_url else "",
            "difference": _difference(ledger.money(unit.rental_price), ledger.money(line.rental_price)),
            "rental": f"{after.rental:,.2f}", "pay": f"{after.balance_due:,.2f}" if after.balance_due > 0 else "",
            "held": f"{after.change_held:,.2f}" if after.change_held > 0 else "",
            "giveBack": f"{after.rental_to_return:,.2f}" if after.rental_to_return > 0 else "",
        })
    return JsonResponse({"success": True, "results": results, "total": len(ranked), "hasMore": offset + PAGE_SIZE < len(ranked)})


@_signed_in_or_json
@require_http_methods(["POST"])
def change_gown_confirm(request, item_id):
    """{"gown", "expected_price", "request_id"} -> the change, saved, and what to do next."""
    if not rate_limit.allowed(f"gownchange:{request.user.pk}", *CHANGE_LIMIT):
        return JsonResponse({"success": False, "error": "That was a lot of tries. Please wait a few minutes."}, status=429)
    try:
        data = json.loads(request.body or b"{}")
        gown_id = int(data.get("gown"))
        expected = Decimal(str(data.get("expected_price")))
        if not expected.is_finite():
            raise ValueError
    except (ValueError, TypeError, AttributeError, UnicodeDecodeError, InvalidOperation):
        return JsonResponse({"success": False, "error": "Please choose a gown again."}, status=400)
    try:
        change = gown_changes.change(item_id=item_id, gown_id=gown_id, user=request.user, by=GownChange.By.CUSTOMER, expected_price=expected,
                                     request_id=str(data.get("request_id") or ""))
    except gown_changes.ChangeError as exc:
        return JsonResponse({"success": False, "error": exc.message}, status=exc.status)
    booking = gown_changes.loaded(change.reservation_id)
    money = ledger.statement(booking)
    offer = balance_payment.offer(booking, money) or {}
    return JsonResponse({
        "success": True, "slip": change.slip_number, "old": change.old_gown_name, "new": change.new_gown_name,
        "words": gown_changes.money_words(money), "balance": f"{money.balance_due:,.2f}" if money.balance_due > 0 else "",
        "held": f"{money.change_held:,.2f}" if money.change_held > 0 else "",
        "payAmount": f"{offer['amount']:,.2f}" if offer.get("amount") else "", "payWhy": offer.get("why", ""),
        "payUrl": reverse("gowns:balance_pay_start", args=[item_id]),
        "viewUrl": reverse("gowns:gown_slip_view", args=[change.pk]), "downloadUrl": reverse("gowns:gown_slip_download", args=[change.pk]),
        "bookingUrl": reverse("gowns:reservation_item_detail", args=[item_id]),
    })


def _own_slip(request, pk):
    change = GownChange.objects.filter(pk=pk, reservation__customer=request.user).first()
    if change is None:
        raise Http404("That slip was not found.")
    return change


@login_required(login_url="accounts:login")
@never_cache
@require_http_methods(["GET"])
def gown_slip_view(request, pk):
    change = _own_slip(request, pk)
    return render(request, "receipt_view.html", {
        "payment": SimpleNamespace(is_void=False, provider="", voided_at=None, voided_by_name="", void_reason=""),
        "r": change.snapshot, "reprint": 0, "copy_label": "CUSTOMER COPY",
        "back_url": reverse("gowns:reservation_item_detail", args=[change.item_id]) + "#payments",
        "download_url": reverse("gowns:gown_slip_download", args=[change.pk]), "download_words": "Download slip (PDF)",
    })


@login_required(login_url="accounts:login")
@never_cache
@require_http_methods(["GET"])
def gown_slip_download(request, pk):
    change = _own_slip(request, pk)
    response = HttpResponse(receipt_pdf.build_slip(change), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{receipt_pdf.slip_file_name(change)}"'
    response["X-Content-Type-Options"] = "nosniff"
    return response
