import functools
import hashlib
import json
import re
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.core.files.storage import default_storage
from django.core.paginator import Paginator
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Q
from django.http import Http404, HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_GET, require_http_methods

from accounts import rate_limit, terms
from accounts.models import CustomerMessage, SavedAddress, UserProfile
from accounts.services import (
    cancel_lockout_notice,
    proof_block_notice,
    record_abandoned_hold,
    record_rejected_proof,
)
from gowns.context_processors import (
    _RENAMED_COLLECTION_KEYS,
    all_categories,
    category_url,
    continue_shopping_links,
    _FALLBACK_IMG,
    clear_reservation_hold,
    RESERVATION_HOLD_MINUTES,
    get_reservation_hold_deadline,
    reservations_with_news_count,
    start_reservation_hold,
    unread_messages_total,
)
from gowns.models import (
    COOLDOWN_DAYS, EXTRA_SMALL_CATEGORY, SIZE_CODES, Gown, GownUnavailability, group_gowns_by_name, pick_representative_gown, size_codes_of,
)
from gowns import availability, deposit, design_details, late_fee, proof_image, receipt_check, receipt_tries, reservation_limits, typed_payment
from gowns.photos import GRID_WIDTH, PAGE_WIDTH, THUMB_WIDTH, sized
from gowns.size_guides import size_guide_for
from reservations import date_changes, date_requests, gateway, identity, ledger, reminders, timeline
from reservations import not_returned
from reservations import cancellation, gown_changes, receipt_pdf
from reservations.models import Payment, ProofRejection, Reservation, ReservationItem, ReservationStatusEvent



def _category_by_key(collection_key: str):
    """The category row (built-in or the owner's own) for a collection key, or None. A key a category used to
    have (Ball Gown's old "ball-gown") finds the category under its new key."""
    collection_key = _RENAMED_COLLECTION_KEYS.get(collection_key, collection_key)
    for category in all_categories():
        if category["key"] == collection_key:
            return category
    return None

# How far ahead the product calendar computes availability. Four months is well past
# any realistic booking lead time and keeps the per-day scan trivially cheap.
_AVAILABILITY_HORIZON_DAYS = availability.HORIZON_DAYS

# Every collection grid shows this many products per page.
_COLLECTION_PAGE_SIZE = 8

# A search longer than the longest possible gown name can never match one, so it is not searched at all.
_SEARCH_MAX_LENGTH = Gown._meta.get_field("name").max_length

# Limits that stop scripts spamming the shop (accounts/rate_limit.py). Each is far above what a real customer does:
# (how many, per how many seconds).
_SEARCH_LIMIT = (60, 60)          # searches per minute, per connection (IP address)
_SUBMIT_LIMIT = (10, 10 * 60)     # reservation submissions per 10 minutes, per account (retries after an error included)
# How many times one account, and one internet address, may have a receipt picture READ per hour and per day (it protects the shop's free Gemini
# quota: 500 requests a day per model). A real customer needs 1 to 3; the address allowance is higher because customers share a Wi-Fi or a phone carrier.
# Only pictures that actually reach the reader count (a box that needs fixing never does), retakes included.
_SCAN_LIMITS_ACCOUNT = ((10, 60 * 60), (25, 24 * 60 * 60))
_SCAN_LIMITS_ADDRESS = ((14, 60 * 60), (60, 24 * 60 * 60))
TOO_MANY_SCANS_MESSAGE = "Too many tries. Please wait, or message the shop on Facebook."
_HOLD_LIMIT = (20, 10 * 60)       # checkout holds started per 10 minutes, per account
_CART_SAVE_LIMIT = (60, 60)       # cart saves per minute, per account (the page saves after every change)


def _too_fast():
    return JsonResponse({"success": False, "rate_limited": True, "error": rate_limit.SLOW_DOWN}, status=429)


def _label_for(collection_key: str) -> str:
    category = _category_by_key(collection_key)
    return category["label"] if category else "Wedding Gown"


def _products_for_category(collection_key: str) -> list[dict]:
    """One card per PRODUCT (distinct gown name) in this category, not one per
    physical unit -- customers only ever browse actual inventory, but 3 identical
    dresses must never render as 3 identical cards. `available_count` is how many
    bookable units back that one card, shown to the customer as "3 available" so
    seeing one card never hides that more than one can be rented for the same dates.

    A category with no real gowns shows the templates' {% empty %} state ("No gowns
    available in this collection right now"). Out-of-Stock units are excluded before
    grouping, so a product whose units are all withdrawn disappears entirely rather
    than showing a 0-available card, and a product with some withdrawn and some not
    just shows a smaller count."""
    label = _label_for(collection_key)
    units = list(
        Gown.objects.filter(category=label)
        .exclude(status=Gown.Status.OUT_OF_STOCK)
        .order_by("color_code", "gown_id")
    )
    return _cards_for_units(units, collection_key)


def _products_by_category(categories) -> dict[str, list[dict]]:
    """The same cards as _products_for_category, for many categories at once with ONE gown query instead of one per category
    (the All page and Search list every category). Same filter, same order within each category, same grouping."""
    units_by_label = defaultdict(list)
    for gown in Gown.objects.exclude(status=Gown.Status.OUT_OF_STOCK).order_by("color_code", "gown_id"):
        units_by_label[gown.category].append(gown)
    busy = _busy_for([gown for units in units_by_label.values() for gown in units])   # every gown's bookings, read once
    return {
        category["key"]: _cards_for_units(units_by_label.get(category["label"], []), category["key"], busy)
        for category in categories
    }


def _busy_for(units):
    """(bookings_by_unit, blocks_by_unit, now) for these units -- two queries for a whole page of cards."""
    now = availability.now_local()
    bookings, blocks = availability.load_busy_ranges([unit.id for unit in units], now.date(), availability.HORIZON_DAYS)
    return bookings, blocks, now


def _cards_for_units(units, collection_key: str, busy=None) -> list[dict]:
    """One card per product from a category's bookable units (already ordered by color code, then gown ID).

    `busy` is _busy_for() of these units (or more); read here when not given."""
    bookings, blocks, now = busy if busy is not None else _busy_for(units)
    cards = []
    for group in group_gowns_by_name(units):
        rep = pick_representative_gown(group)
        # Worked out from the real bookings and dates -- the same function the gown page uses for its own label, so a card and
        # its page always agree. No label at all while the gown can be booked now.
        badge = availability.booking_badge(group, bookings, blocks, now)
        cards.append({
            "slug": rep.slug,
            "title": rep.name,
            # "price" stays a bare number -- the grid's onclick handler embeds it
            # unquoted as a JS literal; "price_display" is the text shown on the card.
            "price": int(rep.rental_price),
            "price_display": f"₱{rep.rental_price:,.0f}",
            "image": sized(rep.photo_url, GRID_WIDTH) or _FALLBACK_IMG,
            "collection_key": collection_key,
            "badge": badge["text"],                      # "", "Available from Oct 26" or "Fully booked for now"
            "can_add": badge["state"] != "full",         # quick-add only when some date can actually be booked
            "available_count": len(group),
        })
    return cards


def homepage(request):
    return render(request, 'home.html', {})


def faqs(request):
    return render(request, 'faqs.html', {})


def about(request):
    return render(request, 'about.html', {})


def how_it_works(request):
    return render(request, 'how_it_works.html', {})


def contact(request):
    return render(request, "contact.html", {})


def terms_and_conditions(request):
    return render(request, 'terms_and_conditions.html', {})


@require_GET
def terms_and_conditions_pdf(request):
    """The rental agreement as a PDF file to keep (gowns/terms_document.py). Public, like the page itself."""
    from gowns import terms_document                     # the PDF library is only needed here
    response = HttpResponse(terms_document.build(request), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{terms_document.file_name()}"'
    return response


def collections(request):
    return render(request, 'collections.html', {})


# The choices in the Sort by drawer (static/js/collection-sort.js uses the same names).
_SORT_MODES = ("az", "za", "priceAsc", "priceDesc")


def _sort_products(products, mode):
    """The WHOLE list in the order the customer picked (Sort by), before it is cut into pages -- so page 1 really holds the cheapest
    8 of the category, not just the cheapest of whatever 8 happened to be on screen. Equal titles / prices keep their normal order."""
    if mode == "az":
        return sorted(products, key=lambda item: item["title"].casefold())
    if mode == "za":
        return sorted(products, key=lambda item: item["title"].casefold(), reverse=True)
    if mode == "priceAsc":
        return sorted(products, key=lambda item: item["price"])
    if mode == "priceDesc":
        return sorted(products, key=lambda item: item["price"], reverse=True)
    return products


def _listing_context(request, products):
    """What a collection page (or All) needs: the chosen sort applied to the whole list, then 8 to a page. An unknown ?sort= is ignored
    and a missing/non-numeric/out-of-range ?page= clamps to a real page (get_page), so a stale or hand-edited link never errors."""
    mode = request.GET.get("sort")
    mode = mode if mode in _SORT_MODES else ""
    paginator = Paginator(_sort_products(products, mode), _COLLECTION_PAGE_SIZE)
    page_obj = paginator.get_page(request.GET.get("page"))
    # server_sort tells the sort drawer's script that THIS page is sorted by the server (the choice lives in the address, ?sort=)
    return {"products": page_obj.object_list, "page_obj": page_obj, "sort_mode": mode, "server_sort": True}


def _render_collection(request, template_name, collection_key):
    if _category_by_key(collection_key) is None:
        # A built-in category the owner removed: its page is gone with it.
        raise Http404("No such collection")
    context = _listing_context(request, _products_for_category(collection_key))
    context["label"] = _label_for(collection_key)
    return render(request, template_name, context)


def collection_wedding(request):
    return _render_collection(request, 'wedding.html', 'wedding')


def collection_evening_gown(request):
    return _render_collection(request, 'evening_gown.html', 'evening-gown')


def collection_long_gown(request):
    return _render_collection(request, 'long_gown.html', 'long-gown')


def collection_luxury_gown(request):
    return _render_collection(request, 'luxury_gown.html', 'luxury-gown')


def collection_mother_gown(request):
    return _render_collection(request, 'mother_gown.html', 'mother-gown')


def collection_suit(request):
    return _render_collection(request, 'suit.html', 'suit')


def collection_filipiniana(request):
    return _render_collection(request, 'filipiniana.html', 'filipiniana')


def collection_guest_gown(request):
    return _render_collection(request, 'guest_gown.html', 'guest-gown')


def collection_dresses(request):
    return _render_collection(request, 'dresses.html', 'dresses')


def collection_kids_gown(request):
    return _render_collection(request, 'kids_gown.html', 'kids-gown')


def collection_barong(request):
    return _render_collection(request, 'barong.html', 'barong')


def collection_ball_gown_tulle(request):
    return _render_collection(request, 'ball_gown_tulle.html', 'ball-gown-tulle')


def collection_bridesmaid_dresses(request):
    return _render_collection(request, 'bridesmaid_dresses.html', 'bridesmaid-dresses')


def collection_custom(request, key):
    """Collection page for a category the owner added in the admin (see all_categories())."""
    category = _category_by_key(key)
    if category is None or not category.get("custom"):
        raise Http404("No such collection")
    return _render_collection(request, "collection_custom.html", key)


def featured_men_collections(request):
    return render(request, 'featured_men_collections.html', {})


def featured_women_collections(request):
    return render(request, 'featured_women_collections.html', {})


def collection_all(request):
    """Rent → All: every product of every category together (the same cards, slugs and prices as each collection page), in the category
    order and each category's own order, 8 to a page with Previous / Next exactly like a collection page. (It used to show one category at
    a time behind a Next button, so a customer landing on All only saw the first category.)"""
    categories = all_categories()
    by_category = _products_by_category(categories)
    products = [item for category in categories for item in by_category[category["key"]]]
    context = _listing_context(request, products)
    context["label"] = ""
    return render(request, "all.html", context)


def _best_match_rank(title: str, needle: str) -> int:
    """How well a gown's name fits what the customer typed (needle is already lower-case):
    0 = the name starts with it, 1 = a word inside the name starts with it, 2 = it only appears inside a word."""
    name = title.lower()
    if name.startswith(needle):
        return 0
    if re.search(r"(?<!\w)" + re.escape(needle), name):
        return 1
    return 2


def search_results(request):
    """The page the search bar's "View all" opens: every gown, from EVERY category together, whose name contains
    what the customer typed -- the same rule the search overlay uses (capitals ignored), so View all shows the
    overlay's gowns and the rest of them. Same product list and grouping as the All page (one card per product,
    Out-of-Stock left out). Ordered Best Match first; the sort drawer can re-sort the whole mixed list."""
    query = str(request.GET.get("q") or "").strip()
    if not query:
        return redirect("gowns:collection_all")
    if not rate_limit.allowed(f"search:{rate_limit.client_ip(request)}", *_SEARCH_LIMIT):
        return render(request, "search_results.html", {
            "query": query, "results": [], "result_count": 0, "rate_limited": True, "show_best_match_sort": True,
        }, status=429)
    needle = query.lower()
    results: list[dict] = []
    if len(query) <= _SEARCH_MAX_LENGTH:
        categories = all_categories()
        products = _products_by_category(categories)
        for category in categories:
            results.extend(item for item in products[category["key"]] if needle in item["title"].lower())
        # Stable sort: gowns that tie keep their category order.
        results.sort(key=lambda item: (_best_match_rank(item["title"], needle), item["title"].lower()))
    return render(request, "search_results.html", {
        "query": query,
        "results": results,
        "result_count": len(results),
        # Turns on the 5th row ("Best match") in the sort drawer -- it only makes sense for a search.
        "show_best_match_sort": True,
    })


def legacy_wedding_product_url(request, slug: str):
    """Old path /collections/wedding/products/<slug>/ — redirect to routed product URL."""
    target = reverse("gowns:product_detail", kwargs={"collection": "wedding", "slug": slug})
    if request.path == target:
        return product_detail(request, "wedding", slug)
    if request.GET:
        target += "?" + request.GET.urlencode()
    return redirect(target)


_FALLBACK_IMG = (
    "https://lh3.googleusercontent.com/aida-public/"
    "AB6AXuDWwrpy8uS-dW3ZxUAzQRBag3p7bHigf95fvt9Qjq3GKrti53LrtFjCIU8hTk7NSu9Rcb56irXvF6VDm6k3QIv3PuwuatCEzUgKwt7OHD3rZc-Zlb7Ulhq3t6_MksIn2empBq_1O7rGoADAHQKDmz6jjTC-tJshsyApRfU_GsEP-b9g1RrBtelVWDnun2znYC7jER7ZFsCROeSDV_720shVeiCzDRohzWaPR-xAqaZJmFH_3ixXmZFbhQF0kUWvPu61-8C9RIKmXiA"
)


def _blocked_dates_for_category(label: str, name: str) -> list[str]:
    """Dates in the next _AVAILABILITY_HORIZON_DAYS where EVERY physical unit of THIS
    PRODUCT (same name, same category) is already spoken for, so that product's own
    calendar must grey them out.

    Scoped to one product's units, not the whole category -- pooling the WHOLE
    category here was a real, proven bug: a category with many different-named gowns
    almost never looks "full" as a whole, so a specific gown's own calendar kept
    showing a date as open even after ITS one unit was booked for it, only for
    checkout to then refuse it. Matching this to `_find_available_unit`'s own
    name-scoped pool (gowns/views.py) is what makes the calendar and checkout agree.

    Reads the same reservations.ReservationItem rows that drive the admin panel's
    Bookings & Schedule calendar (arabela_admin.views._calendar_events) -- one source of
    truth, so what staff see there is exactly what customers can't book here.

    Two things take a unit out of the pool on a given day:
      * an active booking -- occupied for its whole rental_date..return_date window,
        covering Pick-up, Reserved and Return. Only stage='Returned' (set by staff from
        the admin calendar) releases it, which is what makes admin the sole unlock.
        Rejected/Cancelled reservations never held real stock, so they're ignored.
      * an admin-declared GownUnavailability block -- the post-return cleaning/repair gap.

    It's quantity-aware: units are counted individually, so a date only becomes
    unavailable once the number of distinct spoken-for units reaches this product's
    total. Booking the same dates as someone else is fine while spare units remain.

    Tracking a SET of unit ids per day (rather than adding up counts) means a unit that
    is both booked and blocked on the same day is still just one unit off the pool.
    """
    units, bookings, blocks = _bookable_units_and_busy_ranges(label, name)
    busy = {unit.id: list(bookings.get(unit.id, ())) + list(blocks.get(unit.id, ())) for unit in units}
    return _days_every_unit_is_busy(units, busy)


def _bookable_units_and_busy_ranges(label: str, name: str):
    """This product's bookable units and, per unit id, its customer bookings and its blocks from today on
    (see gowns.availability.load_busy_ranges). The single source the calendar's fully-booked days, the gown page's
    per-size calendar and the admin's release reminder are all worked out from. Read as far as a return day can be chosen (a year), so a later
    return the page offers is checked against every booking it could run into, not only the ones inside the event calendar's four months."""
    units = availability.bookable_units(label, name)
    bookings, blocks = availability.load_busy_ranges(
        [unit.id for unit in units], timezone.localdate(), availability.LONGEST_RETURN_DAYS)
    return units, bookings, blocks


def _days_every_unit_is_busy(units, busy) -> list[str]:
    """ISO days (today .. the booking horizon) on which every one of `units` is spoken for."""
    total_units = len(units)
    # No bookable units of this product right now -- nothing to be full, never block
    # anything. Without this guard the "spoken for >= total" test would be 0 >= 0 and
    # black out every date. (product_detail() already sends unavailable products down
    # a separate "Currently Unavailable" path that never calls this at all.)
    if total_units == 0:
        return []
    today = timezone.localdate()
    horizon = today + timedelta(days=_AVAILABILITY_HORIZON_DAYS)
    spoken_for = defaultdict(set)
    for unit in units:
        for start, end in busy.get(unit.id, ()):
            day = max(start, today)
            last = min(end, horizon)
            while day <= last:
                spoken_for[day].add(unit.id)
                day += timedelta(days=1)
    return sorted(
        day.isoformat() for day, unit_set in spoken_for.items() if len(unit_set) >= total_units
    )


def _size_options(units):
    """The sizes staff gave this product's units, in button order: [{code, label, name, count}]."""
    options = []
    for code in size_codes_of(units):
        count = sum(1 for unit in units if SIZE_CODES.get(unit.size) == code)
        name = next(value for value, c in SIZE_CODES.items() if c == code)
        options.append({"code": code, "label": "Free Size" if code == "FREE" else code, "name": str(name), "count": count})
    return options


# The sizes the gown page always shows, smallest to largest. Only the ones staff really gave the gown can be chosen.
_SIZE_LADDER = ("S", "M", "L", "XL", "XXL")
# Kids Gown's ladder starts one size smaller (XS, greyed until staff add one) and has no greyed XXL (a child's chart ends at XL; an XXL still shows if staff ever gave one).
_KIDS_SIZE_LADDER = ("XS", "S", "M", "L", "XL", "XXL")
_KIDS_SHOWN_ONLY_WHEN_OFFERED = ("XXL",)


def _size_choices(options, category=""):
    """What the gown page draws: Small to Extra Extra Large every time, each with `offered` -- True only for a size staff gave this product's
    units in Gown Catalog (those are the clickable ones; the rest are shown greyed out). Free Size is added only when the gown comes in
    it, and a gown that comes in nothing but Free Size shows just that one button (a row of greyed S-XXL would mean nothing there).
    A Kids Gown also gets an Extra Small button in front (and no greyed XXL) -- no other category ever shows XS.
    `options` is _size_options(): the offered sizes, which stay the single list every other rule (bag, calendar, checkout) uses."""
    by_code = {option["code"]: option for option in options}
    if not by_code:
        return []
    if set(by_code) == {"FREE"}:
        return [dict(by_code["FREE"], offered=True)]
    kids = category == EXTRA_SMALL_CATEGORY
    ladder = _KIDS_SIZE_LADDER if kids else _SIZE_LADDER
    choices = []
    for code in (*ladder, "FREE"):
        if code in by_code:
            choices.append(dict(by_code[code], offered=True))
        elif code in ladder and not (kids and code in _KIDS_SHOWN_ONLY_WHEN_OFFERED):
            name = next(value for value, c in SIZE_CODES.items() if c == code)
            choices.append({"code": code, "label": code, "name": str(name), "count": 0, "offered": False})
    return choices


# --- Which physical unit does a cart item actually get? --------------------------
# Outcomes of _find_available_unit(). Strings rather than booleans so call sites read
# as prose. (The 4th outcome the original comment anticipated is now here.)
_UNIT_NO_INVENTORY = "no_inventory"   # no real Gown row carries this slug/name -> gown=None, exactly as before
_UNIT_ASSIGNED = "assigned"           # a specific free physical unit was picked
_UNIT_UNAVAILABLE = "unavailable"     # real bookable units exist but every one is taken for these dates
_UNIT_OUT_OF_STOCK = "out_of_stock"   # the slug/name IS a real gown, but every match is Out-of-Stock -> reject
# A size this product does not come in, and a product with several sizes asked for without one -- both refused with a
# message that sends the customer back to the gown page to choose one of its real sizes.
_UNIT_SIZE_NOT_OFFERED = "size_not_offered"
_UNIT_SIZE_REQUIRED = "size_required"
# An event date already gone, and today once the shop is closed for pick-ups (5:00 PM) -- see gowns.availability.
_UNIT_DATE_PASSED = "date_passed"
_UNIT_TODAY_CLOSED = "today_closed"

# products.html's size buttons emit 'S' / 'M' / 'L'; Gown.size stores 'Small' / 'Medium'
# / 'Large' / 'Extra Large' / 'Extra Extra Large' / 'Free Size' (and 'Extra Small', Kids Gown only). This bridges the two so size can act as a
# PREFERENCE between free units. It is deliberately never a filter: an unmapped, blank
# or mistyped size must never make a genuinely bookable gown look booked.
_SIZE_ALIASES = {
    "XS": Gown.Size.EXTRA_SMALL, "EXTRA SMALL": Gown.Size.EXTRA_SMALL,
    "S": Gown.Size.SMALL, "SMALL": Gown.Size.SMALL,
    "M": Gown.Size.MEDIUM, "MEDIUM": Gown.Size.MEDIUM,
    "L": Gown.Size.LARGE, "LARGE": Gown.Size.LARGE,
    "XL": Gown.Size.EXTRA_LARGE, "EXTRA LARGE": Gown.Size.EXTRA_LARGE,
    "XXL": Gown.Size.EXTRA_EXTRA_LARGE, "EXTRA EXTRA LARGE": Gown.Size.EXTRA_EXTRA_LARGE, "2XL": Gown.Size.EXTRA_EXTRA_LARGE,
    "FREE": Gown.Size.FREE_SIZE, "FREE SIZE": Gown.Size.FREE_SIZE,
}


def _normalize_size(raw: str) -> str:
    """'m' / 'M' / 'Medium' -> Gown.Size.MEDIUM; anything unrecognised -> ''."""
    return _SIZE_ALIASES.get((raw or "").strip().upper(), "")


def _find_available_unit(gown_name, rental_date, return_date, *, gown_slug="", size="", already_taken=frozenset(), rest_days=0):
    """Pick the specific physical Gown row a cart item should be booked against.

    MUST be called inside transaction.atomic(): it takes SELECT ... FOR UPDATE row
    locks on the candidate units and relies on the caller's transaction to hold them
    until the ReservationItem rows are committed. Two customers racing for the same
    last free unit are therefore serialized -- the loser re-reads and sees it taken.

    Occupancy of the bookable pool is the SAME rule as _blocked_dates_for_category()
    above -- keep the two in sync:
      * Out-of-Stock units are not in the bookable pool at all.
      * A ReservationItem whose window overlaps occupies its unit, unless its stage is
        'Returned' or 'Cancelled' (staff cancelled just that gown) or its reservation is Rejected/Cancelled.
      * A GownUnavailability whose [start_date, end_date] overlaps occupies its unit.
      * Gown.status == 'Reserved' does NOT disqualify anything -- that flag is set for
        the whole life of a booking (arabela_admin.views.reservation_approve_view), so
        a gown reserved for June is still bookable in August; the actual date-range
        occupancy comes from ReservationItem/GownUnavailability instead.

    already_taken: unit ids handed out earlier in the SAME submission, so one cart
    containing the same gown twice cannot be given the same physical unit twice.

    Returns (outcome, gown_or_None):
      (_UNIT_NO_INVENTORY, None)  -> placeholder-catalog product; caller books gown=None
      (_UNIT_ASSIGNED, <Gown>)    -> book this exact unit
      (_UNIT_UNAVAILABLE, None)   -> real units exist but all date-blocked; reject submission
      (_UNIT_OUT_OF_STOCK, None)  -> the slug/name IS a real gown, but every match is
                                    Out-of-Stock (withdrawn); reject submission
    """
    # The exact unit whose product page the customer opened. gown_slug is Gown.slug
    # (reservation.html's buildSubmitItems sends it.slug straight through). Looked up
    # WITHOUT the Out-of-Stock filter so a withdrawn real gown (must reject) is told
    # apart from "no such gown at all" (genuine placeholder -> harmless gown=None).
    preferred = None
    slug_is_out_of_stock = False
    if gown_slug:
        slug_gown = Gown.objects.filter(slug=gown_slug).first()
        if slug_gown is not None:
            if slug_gown.status == Gown.Status.OUT_OF_STOCK:
                slug_is_out_of_stock = True
            else:
                preferred = slug_gown

    # Interchangeable siblings = same product name. Narrowed to the preferred unit's
    # category when we know it, so two gowns that happen to share a name across
    # categories are never swapped for one another. Fetched WITHOUT excluding
    # Out-of-Stock so an all-withdrawn name can be reported as such; the OOS rows are
    # dropped from the bookable pool immediately below.
    name_qs = Gown.objects.filter(name__iexact=gown_name)
    if preferred is not None:
        name_qs = name_qs.filter(category=preferred.category)
    name_matches = list(name_qs)
    name_all_out_of_stock = bool(name_matches) and all(
        g.status == Gown.Status.OUT_OF_STOCK for g in name_matches
    )

    candidate_ids = {g.id for g in name_matches if g.status != Gown.Status.OUT_OF_STOCK}
    if preferred is not None:
        # The unit they actually chose is always in its own pool, even if staff
        # renamed it after it went into the customer's bag.
        candidate_ids.add(preferred.id)

    if not candidate_ids:
        # Nothing bookable under this slug/name -- two very different reasons:
        if slug_is_out_of_stock or name_all_out_of_stock:
            # A real gown, deliberately withdrawn. Caller must reject, NOT book gown=None.
            return (_UNIT_OUT_OF_STOCK, None)
        # No real inventory under this name at all -- the placeholder catalog
        # (_WEDDING_PRODUCTS et al). Same harmless gown=None as before this fix.
        return (_UNIT_NO_INVENTORY, None)

    # Lock the pool. Ordered by id so concurrent transactions always grab the same
    # rows in the same order and cannot deadlock against each other.
    candidates = list(
        Gown.objects.filter(id__in=candidate_ids)
        .select_for_update()
        .order_by("id")
    )
    if not candidates:
        return (_UNIT_NO_INVENTORY, None)

    # The customer books a SIZE, not just the gown: only units in the size they chose can be given to them. A size this
    # product doesn't come in (an old bag, a hand-made request) is refused rather than silently swapped for another
    # size, and a product that comes in several sizes needs one chosen. With a single size nothing is asked: that size
    # is the only possible answer, so a blank size (a quick-added bag line) still books exactly as before.
    offered_sizes = {gown.size for gown in candidates}
    wanted_size = _normalize_size(size)
    if wanted_size:
        if wanted_size not in offered_sizes:
            return (_UNIT_SIZE_NOT_OFFERED, None)
        candidates = [gown for gown in candidates if gown.size == wanted_size]
    elif len(offered_sizes) > 1:
        return (_UNIT_SIZE_REQUIRED, None)

    # Inclusive overlap on both ends: a booking 10th-12th collides with a request
    # 12th-14th, matching _blocked_dates_for_category's day-by-day inclusive occupy().
    busy = set(already_taken)
    busy.update(
        ReservationItem.objects.filter(
            gown_id__in=candidate_ids,
            rental_date__lte=return_date,
            return_date__gte=rental_date,
        )
        .exclude(stage__in=ReservationItem.FINISHED_STAGES)
        .exclude(
            reservation__status__in=[
                Reservation.Status.REJECTED,
                Reservation.Status.CANCELLED,
            ]
        )
        .values_list("gown_id", flat=True)
    )
    busy.update(
        GownUnavailability.objects.filter(
            gown_id__in=candidate_ids,
            start_date__lte=return_date,
            end_date__gte=rental_date,
        ).values_list("gown_id", flat=True)
    )

    # Days held while a date change waits for payment are taken like a booking (reservations/date_requests.py).
    busy.update(
        date_changes.held_requests(candidate_ids)
        .filter(hold_start__lte=return_date + timedelta(days=rest_days), hold_end__gte=rental_date)
        .values_list("gown_id", flat=True)
    )

    if rest_days:
        # The gown rests `rest_days` days after the return. Those days may overlap a staff block (it is being cleaned anyway)
        # but must never run into another customer's booking, or the next person would get it without its cleaning time.
        busy.update(
            ReservationItem.objects.filter(
                gown_id__in=candidate_ids,
                rental_date__lte=return_date + timedelta(days=rest_days),
                return_date__gte=return_date + timedelta(days=1),
            )
            .exclude(stage__in=ReservationItem.FINISHED_STAGES)
            .exclude(
                reservation__status__in=[
                    Reservation.Status.REJECTED,
                    Reservation.Status.CANCELLED,
                ]
            )
            .values_list("gown_id", flat=True)
        )

    free = [g for g in candidates if g.id not in busy]
    if not free:
        return (_UNIT_UNAVAILABLE, None)

    # `free` is already only the chosen size. 1st choice: the exact unit they browsed (when it is that size and free).
    # 2nd: the lowest-id free unit (stable, so repeated runs are reproducible).
    if preferred is not None:
        for gown in free:
            if gown.id == preferred.id:
                return (_UNIT_ASSIGNED, gown)

    return (_UNIT_ASSIGNED, free[0])


def _plan_pickup(gown_name, event_date, *, gown_slug="", size="", already_taken=frozenset(), now=None):
    """Book an EVENT date: -> (outcome, unit, pickup_date).

    The return is 2 days after the event and the gown then rests COOLDOWN_DAYS days. The pick-up is the earliest free day up to 2
    days before the event -- when those days are taken it is the event day itself -- and never a day the shop can no longer be
    visited (today after 5:00 PM). The same rules gowns.availability applies to the gown page calendar, here checked against the
    locked rows (MUST run inside transaction.atomic(), like _find_available_unit)."""
    now = now or availability.now_local()
    problem = availability.day_problem(event_date, now)
    if problem == "past":
        return (_UNIT_DATE_PASSED, None, None)
    if problem == "closed":
        return (_UNIT_TODAY_CLOSED, None, None)
    return_date = event_date + timedelta(days=availability.RETURN_DAYS)
    day = max(event_date - timedelta(days=availability.EARLY_PICKUP_DAYS), availability.earliest_pickup_day(now))
    while day <= event_date:
        outcome, unit = _find_available_unit(
            gown_name, day, return_date, gown_slug=gown_slug, size=size, already_taken=already_taken, rest_days=COOLDOWN_DAYS)
        if outcome != _UNIT_UNAVAILABLE:
            return (outcome, unit, day)
        day += timedelta(days=1)
    return (_UNIT_UNAVAILABLE, None, None)


def _copies_in(items, item):
    """How many lines of this same gown and size are in one checkout (each needs its own physical unit)."""
    return sum(1 for other in items if other["gown_name"].casefold() == item["gown_name"].casefold()
               and _normalize_size(other["size"]) == _normalize_size(item["size"]))


def resolve_item_dates(item, items, *, already_taken, now):
    """Checks ONE checkout line and finds the physical gown it books (MUST run inside transaction.atomic(): _find_available_unit locks).
    Shared by the GCash checkout (reservation_submit) and the online one (gowns/online_checkout.py), so both keep the same rules.

    The line carries the EVENT date and the pick-up and return days the customer chose on the gown page (event_date / rental_date /
    return_date). Those days are kept exactly as chosen -- never moved behind the customer's back: a day that was taken meanwhile is refused
    with a message that sends them back to choose again. A line from a bag saved before the customer chose all three dates has no event
    date: its event is worked out from the return (always 2 days after it then) and its pick-up planned the old way -- inside the free days.

    On success fills in item: matched_gown, event_date, rental_date (the pick-up), return_date (the day the gown is kept until: never before
    2 days after the event), planned_return_date (the customer's return when it is 1 day after the event, else None), free_pickup_date and
    free_return_date -- and returns None. Otherwise returns (message for the customer, HTTP status)."""
    name = item["gown_name"]
    event = item.get("event_date")
    if event is None:
        event = item["return_date"] - timedelta(days=availability.RETURN_DAYS)
        span = (item["return_date"] - item["rental_date"]).days
        if not availability.RETURN_DAYS <= span <= availability.RETURN_DAYS + availability.EARLY_PICKUP_DAYS:
            return (f"Please open {name} from your order summary and choose your dates again.", 400)
        outcome, unit, pickup = _plan_pickup(name, event, gown_slug=item["gown_slug"], size=item["size"], already_taken=already_taken, now=now)
        chosen_return = event + timedelta(days=availability.RETURN_DAYS)
    else:
        pickup, chosen_return = item["rental_date"], item["return_date"]
        problem = availability.day_problem(event, now)
        if problem == "past":
            outcome, unit = _UNIT_DATE_PASSED, None
        elif problem == "closed":
            outcome, unit = _UNIT_TODAY_CLOSED, None
        elif pickup < now.date():
            return (f"The pick-up day you chose for {name} ({pickup:%b %d, %Y}) has already passed. "
                    "Please open it from your order summary and choose new dates.", 400)
        elif pickup < availability.earliest_pickup_day(now):
            return (f"Today's pick-up closed at {availability.PICKUP_CLOSES.strftime('%I:%M %p').lstrip('0')}. "
                    f"Please open {name} from your order summary and choose another pick-up day.", 400)
        elif pickup > event or chosen_return <= event or chosen_return > availability.last_return_day(now.date(), event):
            return (f"The dates for {name} are not valid. Please open it from your order summary and choose them again.", 400)
        else:
            outcome, unit = _find_available_unit(
                name, pickup, availability.kept_until(event, chosen_return), gown_slug=item["gown_slug"], size=item["size"],
                already_taken=already_taken, rest_days=COOLDOWN_DAYS)

    if outcome in (_UNIT_DATE_PASSED, _UNIT_TODAY_CLOSED):
        # Nothing is written yet; the bag and the checkout hold are left alone so the customer only fixes the date.
        if outcome == _UNIT_DATE_PASSED:
            return (f"The date {event:%b %d, %Y} for {name} has already passed. Please open it from your order summary and choose new dates.", 400)
        return (f"Today's pick-up closed at {availability.PICKUP_CLOSES.strftime('%I:%M %p').lstrip('0')}. "
                f"Please open {name} from your order summary and choose another date.", 400)
    if outcome == _UNIT_UNAVAILABLE:
        # When the SAME gown is in the request more than once, that -- not the date -- is usually why: each one needs its own unit, so a
        # gown that exists once can only be booked once. Saying "no longer available" there sent customers hunting for a different date.
        copies = _copies_in(items, item)
        if copies > 1:
            return (f"{name} is in your selection {copies} times, but there aren't {copies} of it free for {event:%b %d, %Y}. "
                    "Please remove the extra ones from your selection and try again.", 400)
        if item.get("event_date") is not None:
            # The event itself may still be bookable with fewer days: say which it is, so the customer knows what to choose again.
            default_outcome, _unit, _pickup = _plan_pickup(name, event, gown_slug=item["gown_slug"], size=item["size"],
                                                          already_taken=already_taken, now=now)
            if default_outcome == _UNIT_ASSIGNED:
                return (f"Some of the days you chose for {name} ({pickup:%b %d} to {chosen_return:%b %d, %Y}) were just taken by another booking. "
                        "Please open it from your order summary and choose other pick-up and return days.", 400)
        return (f"{name} is no longer available for {event:%b %d, %Y}. Please choose a different date or another gown.", 400)
    if outcome == _UNIT_OUT_OF_STOCK:
        return (f"{name} is no longer available to rent -- it has been removed from the collection. "
                "Please take it out of your bag or choose another gown.", 400)
    if outcome in (_UNIT_SIZE_NOT_OFFERED, _UNIT_SIZE_REQUIRED):
        size_value = _normalize_size(item["size"])
        if outcome == _UNIT_SIZE_NOT_OFFERED:
            return (f"{name} doesn't come in {size_value}. Please open it from your order summary and choose one of its sizes.", 400)
        return (f"Please choose a size for {name}: open it from your order summary and pick one of its sizes.", 400)

    kept = availability.kept_until(event, chosen_return)
    free_pickup, free_return = availability.free_days(event)
    item.update({
        # None when this name has no real inventory (placeholder catalog): the item is still booked, just without a gown FK.
        "matched_gown": unit, "event_date": event, "rental_date": pickup, "return_date": kept,
        "planned_return_date": chosen_return if chosen_return < kept else None,
        "free_pickup_date": free_pickup, "free_return_date": free_return,
    })
    return None


def _extra_fee_changed(request, items):
    """None, or the 409 answer when the checkout page showed a different extra-days amount than the current fee per day gives (POST
    "expected_extra_fee"; an old page that sends nothing is let through)."""
    expected_raw = (request.POST.get("expected_extra_fee") or "").strip()
    if not expected_raw:
        return None
    try:
        expected = Decimal(expected_raw)
    except InvalidOperation:
        return None
    rate = late_fee.per_day()
    now_amount = extra_days_fee(items, rate)
    if expected == now_amount:
        return None
    return JsonResponse({
        "success": False, "extra_fee_changed": True, "late_fee_per_day": rate,
        "error": (f"The fee for each day outside the free days is now ₱{rate:,} per gown, so ₱{int(now_amount):,} will come out of your "
                  "security deposit. Please check your order summary and try again."),
    }, status=409)


def _over_changed(request, over):
    """None, or the 409 answer when booked days cost more than the security deposit (`over`, paid now with it) and the checkout page did not show
    that amount (POST "expected_over")."""
    raw = (request.POST.get("expected_over") or "").strip()
    try:
        shown = Decimal(raw) if raw else None
    except InvalidOperation:
        shown = None
    if (shown is None and over <= 0) or shown == over:
        return None
    if shown is None:
        message = (f"Your booked days cost ₱{over:,.2f} more than the security deposit, so that amount is now paid with it. "
                   "Please reload this page, check your order summary and try again. Nothing was booked or charged.")
    else:
        message = (f"The amount over your security deposit is now ₱{over:,.2f}. Please check your order summary and try again. "
                   "Nothing was booked or charged.")
    return JsonResponse({"success": False, "extra_fee_changed": True, "late_fee_per_day": late_fee.per_day(), "error": message}, status=409)


def extra_days_fee(items, rate):
    """The pesos that will come out of the deposit for the days outside the free days, for these checkout lines (each line one gown),
    worked out from the dates the customer chose -- what the checkout page showed and what the booking will be charged."""
    total = 0
    for item in items:
        event = item.get("event_date")
        if event is None:
            continue                                        # an older bag line: booked inside the free days
        before, after = availability.extra_days(event, item["rental_date"], availability.kept_until(event, item["return_date"]))
        total += (before + after) * int(rate)
    return Decimal(total)


def _authoritative_price(gown_name, gown_slug, matched_gown):
    """The ONLY trusted source for what a cart item costs -- the client's submitted
    price is never used, anywhere. Returns a Decimal, or None if the item can't be
    verified (caller must then reject the whole reservation, never guess)."""
    # Only real inventory has a price now that the placeholder catalog is retired. A
    # bag still holding an old "X One".."X Eight" item (saved in the browser before the
    # change) therefore fails verification and is refused at checkout with a clear
    # message, instead of quietly booking a gown the shop does not own.
    if matched_gown is not None:
        return matched_gown.rental_price  # real inventory: staff-maintained price
    return None


def _related_gowns(category_label: str, current_slug: str, limit: int = 4) -> list[dict]:
    """"You may also like" cards -- other REAL PRODUCTS from the same collection only
    (grouped by name, exactly like the collection grid), so a wedding page never
    suggests a suit, and a product with several physical units never ends up
    suggesting a SIBLING of itself -- the same dress the customer is already looking
    at, under a different unit's slug.

    The starting point rotates by the current gown's own position in the category, so
    two different products suggest two different sets instead of every page in the
    collection showing the same first four. Out-of-Stock gowns are skipped: suggesting
    something that can't be booked only wastes the customer's click.
    """
    current_name = (
        Gown.objects.filter(slug=current_slug).values_list("name", flat=True).first() or ""
    ).strip().lower()

    units = [
        g
        for g in Gown.objects.filter(category=category_label).order_by("color_code", "gown_id")
        if g.status != Gown.Status.OUT_OF_STOCK and g.name.strip().lower() != current_name
    ]
    if not units:
        return []

    groups = group_gowns_by_name(units)

    all_slugs = list(
        Gown.objects.filter(category=category_label)
        .order_by("color_code", "gown_id")
        .values_list("slug", flat=True)
    )
    start = 0
    if current_slug in all_slugs:
        after = set(all_slugs[all_slugs.index(current_slug) + 1:])
        for i, group in enumerate(groups):
            if any(g.slug in after for g in group):
                start = i
                break

    ordered = groups[start:] + groups[:start]
    suggestions = []
    for group in ordered[:limit]:
        rep = pick_representative_gown(group)
        suggestions.append({
            "slug": rep.slug,
            "title": rep.name,
            "price_display": f"₱{rep.rental_price:,.0f}",
            "image": sized(rep.photo_url, GRID_WIDTH) or _FALLBACK_IMG,
        })
    return suggestions


def _product_views(front, side, back):
    """The product page's pictures in order (Front, Side, Back), each as the big picture and its small one. Empty unless there is a front and at
    least one other view: a gown with only a front photo looks as it always did."""
    if not front or not (side or back):
        return []
    return [{"key": key, "label": label, "image": sized(url, PAGE_WIDTH), "thumb": sized(url, THUMB_WIDTH)}
            for key, label, url in (("front", "Front", front), ("side", "Side", side), ("back", "Back", back)) if url]


def product_detail(request, collection: str, slug: str):
    col = collection.strip().lower()
    category = _category_by_key(col)
    if category is None:
        # An unknown (or removed) collection in the URL: fall back to Wedding, or to whatever
        # category still exists, so an old product link still opens the product.
        col = "wedding"
        category = _category_by_key(col) or next(iter(all_categories()), None)
    elif category["key"] != col:
        col = category["key"]  # opened by a renamed category's OLD address: the page (and a bag filled from it) uses the new key
    collection_url = category_url(category) if category else reverse("gowns:collection_all")

    # Slugs are auto-generated unique per gown (Gown.save()), so this always resolves
    # to at most one physical unit. Looked up WITHOUT the Out-of-Stock filter: a
    # withdrawn gown's URL (bookmark / back button / stale link) must still resolve,
    # so its product can render an explicit "unavailable" page rather than 404.
    real_gown = Gown.objects.filter(slug=slug).first()
    if real_gown is None:
        # No Gown row behind this slug at all -- including the 8 old fixed placeholder
        # slugs, which stale links and bookmarks may still point at now that catalog
        # is retired. 404 rather than render a bookable page for something the shop
        # does not own.
        raise Http404("No such product.")

    # The slug only picked an ENTRY POINT into this product -- every unit sharing its
    # name (same product, multiple physical dresses) is the real pool. Visiting any
    # sibling's own slug renders this exact same page: same title, price, photo and
    # calendar, so a bookmark to any one of them never goes stale just because a
    # different sibling happens to be the one currently on display elsewhere.
    siblings = list(Gown.objects.filter(category=real_gown.category, name__iexact=real_gown.name))
    bookable_siblings = [g for g in siblings if g.status != Gown.Status.OUT_OF_STOCK]
    is_out_of_stock = not bookable_siblings
    # Withdrawn products have nothing bookable to represent them with -- fall back to
    # the specific unit this URL named, so an "unavailable" page still shows a real
    # photo and price instead of blowing up on an empty list.
    display_unit = pick_representative_gown(bookable_siblings) if bookable_siblings else real_gown

    now = availability.now_local()
    calendar_data = {}
    badge = None
    if is_out_of_stock:
        blocked_dates, size_options = [], []
    else:
        units, bookings, blocks = _bookable_units_and_busy_ranges(real_gown.category, real_gown.name)
        busy = {unit.id: list(bookings.get(unit.id, ())) + list(blocks.get(unit.id, ())) for unit in units}
        blocked_dates = _days_every_unit_is_busy(units, busy)
        badge = availability.booking_badge(units, bookings, blocks, now)    # the same label its collection card shows
        size_options = _size_options(units)
        code_of = lambda unit: SIZE_CODES.get(unit.size, "")
        horizon = availability.planned_days(bookings, blocks, now.date(), _AVAILABILITY_HORIZON_DAYS)
        plans = availability.plan_calendar(units, bookings, blocks, now, horizon, code_of)
        # What the next three event days (today, tomorrow and the day after, the only ones whose plan changes) turn into at
        # 5:00 PM, so a page left open past closing time updates itself without asking the server again (once it is already
        # past 5 PM the plans above are the late ones and nothing is needed).
        late = {}
        if now.time() < availability.PICKUP_CLOSES:
            closing = now.replace(hour=availability.PICKUP_CLOSES.hour, minute=0, second=0, microsecond=0)
            after_closing = availability.plan_calendar(units, bookings, blocks, closing, availability.EARLY_PICKUP_DAYS, code_of)
            late = {key: dict(days) for key, days in after_closing.items()}
        calendar_data = {
            "plans": plans,
            "late": late,
            "today": now.date().isoformat(),
            "seconds": now.hour * 3600 + now.minute * 60 + now.second,
            "closes": availability.PICKUP_CLOSES.hour * 3600,
            "hours": availability.PICKUP_HOURS_TEXT,
            "closing": availability.PICKUP_CLOSES.strftime("%I:%M %p").lstrip("0"),
            "restDays": COOLDOWN_DAYS,
            # The free days around the event and the fee for each day outside them (per gown, out of the security deposit).
            "freeBefore": availability.EARLY_PICKUP_DAYS,
            "freeAfter": availability.RETURN_DAYS,
            "feePerDay": late_fee.per_day(),
            # For event days further ahead than the plans: from which day each size is free for good, and the latest return offered.
            "openFrom": availability.open_from(units, bookings, blocks, availability.earliest_pickup_day(now), code_of),
            "lastReturn": (now.date() + timedelta(days=availability.LONGEST_RETURN_DAYS)).isoformat(),
        }
    size_choices = _size_choices(size_options, real_gown.category)
    fabric, description = design_details.text_of(siblings)             # what staff wrote in Gown Catalog, shared by every size
    photos = design_details.photos_of(siblings)                        # the design's front, side and back
    front = display_unit.photo_url or photos["photo_url"]
    product = {
        "title": display_unit.name,
        "fabric": fabric,
        "description": description,
        "price": f"₱{display_unit.rental_price:,.0f}",
        "image": sized(front, PAGE_WIDTH) or _FALLBACK_IMG,
        # Front, Side, Back (the thumbnails under the big photo) -- only when there is a side or back photo besides the front.
        "views": _product_views(front, photos["side_photo_url"], photos["back_photo_url"]),
        "zoom_views": real_gown.category == Gown.Category.SUIT,          # a whole dress fills its photo and must never be cropped
        # No label while the gown can be booked now; otherwise the real date (or "Fully booked for now") -- see booking_badge.
        "availability": "Currently Unavailable" if is_out_of_stock else badge["text"],
        "collection": real_gown.category,
        "unavailable": is_out_of_stock,
        # How many physical units back this product right now -- shown to the
        # customer as "X available" so one card/page never hides that more than one
        # can be rented for the same dates.
        "available_count": len(bookable_siblings),
    }

    return render(
        request,
        'products.html',
        {
            "product": product,
            "slug": slug,
            "collection": col,
            "collection_url": collection_url,
            "blocked_dates_json": json.dumps(blocked_dates),
            # Only the sizes staff gave this product's units (Gown Catalog), and the whole calendar worked out by
            # gowns.availability (which event dates can be booked, the pick-up day each one gets, and why not).
            "size_options": size_options,
            "size_choices": size_choices,
            # The measurements table behind the "Size Guide" link (gowns/size_guides.py): only categories that have one get the link.
            "size_guide": size_guide_for(real_gown.category, size_choices),
            "calendar_data": calendar_data,
            "related_products": _related_gowns(product["collection"], slug),
        },
    )


def reservation(request):
    profile_display_name = ""
    profile_first_name = ""
    profile_last_name = ""
    lockout_seconds, lockout_message = 0, ""

    if request.user.is_authenticated:
        profile, _ = UserProfile.objects.get_or_create(user=request.user)
        profile_display_name = profile.display_name or ""
        name_parts = profile_display_name.split(maxsplit=1) if profile_display_name else []
        profile_first_name = name_parts[0] if len(name_parts) > 0 else ""
        profile_last_name = name_parts[1] if len(name_parts) > 1 else ""
        # A locked account sees why, and until when, before filling in anything (Confirm is switched off).
        lockout_seconds, lockout_message = cancel_lockout_notice(request.user)

    # NOTE: the hold is deliberately NOT started here. Opening this page proves
    # nothing about whether the customer actually has a selection (the bag lives
    # in the browser), so auto-starting meant someone who merely landed here --
    # or came back after already booking -- saw a countdown claiming to hold a
    # selection that didn't exist, and could be charged an abandoned-hold strike
    # for it. It now starts from gowns:reservation_hold_start, which the
    # "Proceed to Reservation" buttons call once they've confirmed real items.

    return render(
        request,
        'reservation.html',
        {
            "profile_display_name": profile_display_name,
            "profile_first_name": profile_first_name,
            "profile_last_name": profile_last_name,
            # The default (else first) one fills the checkout's boxes -- saved on the account, so it works on any phone or laptop.
            "saved_addresses": _saved_addresses_for(request.user) if request.user.is_authenticated else [],
            "checkout_lockout_seconds": lockout_seconds,
            "checkout_lockout_message": lockout_message,
            # Pay through PayMongo while a key is set (gowns/online_checkout.py); with none the older GCash-screenshot section is shown.
            "paymongo_enabled": gateway.enabled(),
            "paymongo_test": gateway.is_test(),
            "paymongo_demo": gateway.is_demo(),
            "payment_provider_label": gateway.label(),
            "payment_cancelled": request.GET.get("payment") == "cancelled",
            # The "Valid ID" box (templates/partials/identity_box.html): shown while the owner requires it and Didit is set up.
            "identity": identity.customer_state(request.user) if request.user.is_authenticated else None,
        },
    )


def _terms_refusal(request):
    """None when the signed-in customer has agreed to the current Terms and Conditions, else the JSON refusal that makes the page open
    the Terms pop-up. The pop-up is the friendly way in; this is what stops anything that skips it (accounts/terms.py). Also refuses a customer
    whose bookings are paused because a rented gown was not returned (reservations/not_returned.py): every way of booking online asks here."""
    if terms.needs_to_accept(request.user):
        return JsonResponse({
            "success": False, "terms_required": True,
            "error": "Please read and accept the Terms and Conditions before you rent a gown.",
        }, status=403)
    if request.user.is_authenticated and not request.user.is_staff and not_returned.blocking_report(request.user.pk) is not None:
        return JsonResponse({"success": False, "account_blocked": True, "error": not_returned.BLOCKED_CUSTOMER}, status=403)
    return None


# Proof-of-payment upload rules, shared by the reservation form and the
# upload-later endpoint so both accept exactly the same files.
PROOF_ALLOWED_EXTENSIONS = ('.jpg', '.jpeg', '.png', '.webp')
PROOF_ALLOWED_CONTENT_TYPES = ('image/jpeg', 'image/png', 'image/webp')
PROOF_MAX_BYTES = proof_image.MAX_BYTES  # 5 MB


def _validate_proof_file(proof_file) -> str:
    """The quick first look: return an empty string when the upload may go on to the real check, else the message to show the
    customer. Looks at the file's name, the type the browser claims and its size -- all of which the sender controls, so this only
    turns away the obvious (a PDF, a video, a Word file, something too big). What the file REALLY is gets decided by
    _prepare_proof_upload below."""
    if not proof_file:
        return "Please upload your proof of payment."
    name = (getattr(proof_file, "name", "") or "").lower()
    if not name.endswith(PROOF_ALLOWED_EXTENSIONS):
        return proof_image.NOT_AN_IMAGE
    content_type = (getattr(proof_file, "content_type", "") or "").lower()
    if content_type and content_type not in PROOF_ALLOWED_CONTENT_TYPES:
        return proof_image.NOT_AN_IMAGE
    if proof_file.size > PROOF_MAX_BYTES:
        return proof_image.TOO_BIG
    return ""


def _prepare_proof_upload(proof_file):
    """(clean_file, "") when the upload is a real JPEG / PNG / WEBP picture, else (None, message for the customer).

    The clean file is a rebuilt copy of the picture under a random name (gowns/proof_image.py): what is stored is never the uploaded
    bytes themselves, so a PDF, a web page or a program renamed to .jpg can't be kept."""
    error = _validate_proof_file(proof_file)
    if error:
        return None, error
    return proof_image.clean_proof_image(proof_file)


def _save_proof_file(proof_file) -> str:
    """Store the CLEAN copy of the proof (its name is already a random one) and return its public URL.
    Uses the storage backend's own .url() rather than MEDIA_URL + path so this
    keeps working whether files land on local disk or on Cloudinary."""
    saved_path = default_storage.save(f"payment_proofs/{proof_file.name}", proof_file)
    return default_storage.url(saved_path)


def _parse_date(value):
    """Accept ISO (YYYY-MM-DD) or common M/D/Y display formats; return a date or None."""
    if not value:
        return None
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%b %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


_LAST_SUBMISSION_SESSION_KEY = "reservation_last_submission"
_REPEAT_SUBMISSION_WINDOW = timedelta(minutes=15)


def _submission_fingerprint(parsed_items, proof_file) -> str:
    """Identifies one checkout attempt: which gowns, which dates, and which receipt photo. A genuinely new
    booking comes with its own deposit receipt, so it never matches an earlier attempt."""
    lines = sorted(
        "|".join([item["gown_name"].casefold(), item["gown_slug"], item["size"],
                  item["rental_date"].isoformat(), item["return_date"].isoformat(),
                  item["event_date"].isoformat() if item.get("event_date") else ""])
        for item in parsed_items
    )
    lines.append(f"{getattr(proof_file, 'name', '')}|{getattr(proof_file, 'size', 0)}")
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def _recently_submitted(request, fingerprint):
    """The reservation this same login saved for this exact attempt in the last few minutes, or None."""
    last = request.session.get(_LAST_SUBMISSION_SESSION_KEY)
    if not isinstance(last, dict) or last.get("fingerprint") != fingerprint:
        return None
    saved_at = parse_datetime(last.get("at") or "")
    if saved_at is None or timezone.now() - saved_at > _REPEAT_SUBMISSION_WINDOW:
        return None
    return (
        Reservation.objects.filter(customer=request.user, reference_code=last.get("reference_code"))
        .exclude(status__in=[Reservation.Status.CANCELLED, Reservation.Status.REJECTED])
        .first()
    )


def _hold_started_at(request):
    """When this checkout's 20-minute hold began (the booking "started"), or None when no hold is running -- the receipt's payment time is
    compared with it."""
    deadline = get_reservation_hold_deadline(request)
    if deadline is None:
        return None
    return deadline - timedelta(minutes=RESERVATION_HOLD_MINUTES)


def _verdict_fields(verdict):
    """The Reservation columns that remember what the receipt check found (only the picture's fingerprint and the facts read from it)."""
    reading_json = verdict.reading.to_json() if verdict.reading is not None else ""
    return {
        "proof_hash": verdict.image_hash,
        "proof_fingerprint": (verdict.fingerprint or "")[:120],
        "proof_check": verdict.status,
        "proof_notes": "\n".join(verdict.notes),
        "proof_reading": reading_json,
        "proof_amount": verdict.amount,
        "proof_paid_at": verdict.paid_at,
        "proof_recipient": (verdict.recipient or "")[:40],
        "proof_old_number": verdict.old_number,
        "gcash_reference": (verdict.reference or "")[:20],
        # Online GCash proofs wait for the owner to look in her own GCash (the account is hers alone) -- or, when the customer paid the
        # MANAGER's GCash, for the manager who holds it. `proof_account` remembers which one was paid, so the rule follows the money even
        # if the owner switches the active account later (reservations/owner_check.py).
        "owner_check": Reservation.OwnerCheck.PENDING,
        "proof_account": verdict.account or "",
    }


def _scan_quota_refusal(request):
    """None while this account and this internet address are within their allowance of receipt readings, else the answer that stops the picture
    BEFORE it is read (nothing is booked, and not a request is spent). Skipped when the reader is switched off or has no key: nothing is spent then."""
    if not (getattr(settings, "RECEIPT_READER_ENABLED", False) and getattr(settings, "GEMINI_API_KEY", "")):
        return None
    address = rate_limit.client_ip(request)
    within = True
    for kind, who, limits in (("u", request.user.pk, _SCAN_LIMITS_ACCOUNT), ("ip", address, _SCAN_LIMITS_ADDRESS)):
        for (limit, window), tag in zip(limits, ("h", "d")):
            if not rate_limit.allowed(f"scan:{kind}:{who}:{tag}", limit, window):
                within = False
    if within:
        return None
    return JsonResponse({"success": False, "too_many_tries": True, "error": TOO_MANY_SCANS_MESSAGE}, status=429)


def _check_proof_or_refuse(request, clean_proof, *, expected_amount, started_at, reservation=None):
    """Runs the receipt check on the cleaned picture. Returns (verdict, None) when the picture may go on, or (None, the refusal response)
    when it was refused: nothing is booked, no dates are held, the refusal is counted against the account, and the customer is told why.

    Besides the plain check this keeps what the site remembers between two tries of the SAME picture (gowns/receipt_tries.py): a receipt refused as
    clearly too old on one reading takes the slower two-reading path the next time, and a receipt the reader would refuse but could not be confirmed
    in time is answered with "please try again" once (nothing booked, nothing counted) and goes to the staff on the second try."""
    image_bytes = clean_proof.read()
    clean_proof.seek(0)
    quota_refusal = _scan_quota_refusal(request)
    if quota_refusal is not None:
        return None, quota_refusal
    image_hash = hashlib.sha256(image_bytes).hexdigest()
    earlier = receipt_tries.state(request.session, image_hash)
    verdict = receipt_check.check_receipt(
        image_bytes, getattr(clean_proof, "name", ""), expected_amount=expected_amount, started_at=started_at,
        exclude_reservation_id=getattr(reservation, "pk", None),
        single_old_ok=not earlier["old_refused"], ask_again_when_unsure=True, final_try=earlier["count"] >= 1 or earlier["old_refused"],
        prior_first_reading=receipt_tries.first_reading(request.session, image_hash, receipt_check.reading_from_stored),
    )
    if verdict.try_again:
        receipt_tries.remember_try_again(request.session, image_hash, verdict.reading.to_json() if verdict.reading is not None else "")
        return None, JsonResponse({
            "success": False, "proof_rejected": True, "proof_retake": True, "proof_try_again": True, "account_blocked": False,
            "error": verdict.message,
        }, status=400)
    if verdict.single_reading:
        receipt_tries.remember_old_refusal(request.session, image_hash)
    elif earlier["count"] or earlier["old_refused"]:
        receipt_tries.forget(request.session, image_hash)           # this picture is settled: nothing more to remember about it
    if verdict.retake:
        # The picture could not be read (blurry, cut off, no reference number): nothing is booked, but this is NOT a refusal -- it is never counted
        # against the account. The page shows the message under the upload box and lets the customer choose a better picture.
        return None, JsonResponse({"success": False, "proof_rejected": True, "proof_retake": True, "account_blocked": False, "error": verdict.message}, status=400)
    if not verdict.rejected:
        return verdict, None
    code = verdict.codes[0] if verdict.codes else "rejected"
    return None, _refused_proof_response(request, code, verdict.message, reservation)


def _refused_proof_response(request, code, message, reservation=None):
    """The answer for a receipt that is refused: it is counted against the account (a paused account is told so) and the customer is told why."""
    paused = record_rejected_proof(
        request.user, source=ProofRejection.Source.UPLOAD, reason=receipt_check.reject_reason_text(code), reservation=reservation,
    )
    if paused:
        message += (
            " Your account is now paused because several of your payment proofs were rejected. "
            "Please message the shop on Facebook so the owner can review it."
        )
    return JsonResponse({"success": False, "proof_rejected": True, "account_blocked": bool(paused), "error": message}, status=400)


# ---- what the customer types about the payment (gowns/typed_payment.py) -----------------------------------------------------------------
def _signed_in_or_json(view):
    """login_required for the buttons that talk to the server in the background (Confirm Rental, uploading a receipt). A signed-out visitor is
    answered with a short JSON message the page can show; the sign-in page's HTML, which login_required sends, cannot be read by the page and
    used to look like "Server busy" (2026-11-18)."""
    @functools.wraps(view)
    def wrapper(request, *args, **kwargs):
        if request.user.is_authenticated:
            return view(request, *args, **kwargs)
        return JsonResponse({
            "success": False, "signed_out": True, "login_url": reverse("accounts:login"),
            "error": "You were signed out, so nothing was booked. Please sign in again and try once more.",
        }, status=401)
    return wrapper


def _typed_details_or_refuse(request, *, due):
    """The reference number and amount the customer typed, checked for FORMAT only (no database): (reference digits, amount, None) when both
    are fine, else (None, None, the answer that tells the customer which box to fix). Fixing a box is never counted against the account."""
    if "gcash_reference" not in request.POST and "gcash_amount" not in request.POST:
        # A checkout page that was opened before the boxes existed (the site was updated while it was open): it cannot send them.
        return None, None, JsonResponse({
            "success": False, "typed_required": True,
            "error": "This page was updated while it was open. Please reload it, then type the reference number and the amount "
                     "from your GCash receipt.",
        }, status=400)
    raw_reference = request.POST.get("gcash_reference") or ""
    raw_amount = request.POST.get("gcash_amount") or ""
    problem = typed_payment.reference_problem(raw_reference)
    if problem:
        return None, None, JsonResponse({"success": False, "typed_invalid": True, "field": "reference", "error": problem}, status=400)
    problem = typed_payment.amount_problem(raw_amount, due)
    if problem:
        return None, None, JsonResponse({"success": False, "typed_invalid": True, "field": "amount", "error": problem}, status=400)
    return typed_payment.clean_reference(raw_reference), typed_payment.parse_amount(raw_amount), None


def _typed_reference_used_or_refuse(request, reference, reservation=None):
    """A reference number that is already on another booking (as the number typed there or the one read from its receipt) is refused BEFORE the
    picture is read: nothing is booked, and no time or reader quota is spent. None when it is free."""
    others = Reservation.objects.filter(Q(gcash_reference=reference) | Q(proof_typed_reference=reference))
    if reservation is not None:
        others = others.exclude(pk=reservation.pk)
    if not others.exists():
        return None
    return _refused_proof_response(request, "reference_used", receipt_check.MESSAGES["reference_used"], reservation)


def _typed_attempt_key(request, reservation=None):
    """Which checkout (or which later upload) a 'the typed numbers differ' try belongs to: a new checkout hold starts again from zero."""
    if reservation is not None:
        return f"upload:{reservation.pk}"
    deadline = get_reservation_hold_deadline(request)
    return f"checkout:{deadline.isoformat() if deadline else 'none'}"


def _compare_typed_or_ask_again(request, verdict, reference, amount, *, reservation=None):
    """Compares the typed numbers with what the reader found. Returns (columns to save, None) to go on, or (None, the answer that asks the
    customer to look again). The FIRST difference is only a question (nothing is booked, nothing is counted against the account); if the
    numbers still differ on the next try the booking goes through as "Needs check", with the difference written for the staff and the owner."""
    key = _typed_attempt_key(request, reservation)
    kind = typed_payment.compare(reference, amount, verdict)
    columns = {"proof_typed_reference": reference, "proof_typed_amount": amount, "proof_match": kind}
    if kind == typed_payment.MATCH:
        typed_payment.forget(request.session, key)
        return columns, None
    if typed_payment.tries(request.session, key) == 0:
        typed_payment.remember_difference(request.session, key)
        return None, JsonResponse({
            "success": False, "typed_mismatch": True, "field": typed_payment.mismatch_field(kind),
            "error": typed_payment.mismatch_message(kind),
        }, status=400)
    typed_payment.forget(request.session, key)
    verdict.notes.insert(0, typed_payment.mismatch_note(kind, reference, amount, verdict))
    verdict.codes.append("typed_differs")
    verdict.status = receipt_check.STATUS_NEEDS_CHECK
    return columns, None


@login_required(login_url='accounts:login')
def gcash_qr(request):
    """The shop's GCash QR on a page of its own: the checkout's "View QR" window opens it in a new tab so the whole picture can be
    seen as large as the screen allows and scanned from another phone. Read-only; the QR, account name and number all come from the
    shop settings (the context processor), the same as in that window. Same access as the checkout: signed-in customers."""
    return render(request, 'gcash_qr.html')


@_signed_in_or_json
@require_http_methods(["POST"])
def reservation_submit(request):
    """Persist a customer's reservation request (status=Pending) so it flows into
    the admin's Pending Approval + Payment Verification modules. Sent as multipart
    form data from reservation.html so the uploaded proof-of-payment rides along."""
    if gateway.enabled():
        # Customers pay on the online payment page now (gowns/online_checkout.py). A checkout page that was opened before that was switched on still posts here:
        # it books nothing, and tells the customer to reload so they pay the new way.
        return JsonResponse({
            "success": False, "reload_required": True,
            "error": "Paying has been updated. Please reload this page, then pay with GCash, Maya or QR Ph on the secure payment page. Nothing was booked or charged.",
        }, status=409)
    refusal = _terms_refusal(request)
    if refusal:
        return refusal
    id_refusal = identity.online_gate(request.user)
    if id_refusal is not None:
        return JsonResponse({"success": False, "error": id_refusal.message, **id_refusal.extra}, status=id_refusal.status)
    try:
        raw_items = json.loads(request.POST.get("items") or "[]")
    except json.JSONDecodeError:
        return JsonResponse({"success": False, "error": "Invalid request data."}, status=400)

    # Counted only now that the body (and any receipt photo) has been read, for the same reason as the lockout below.
    if not rate_limit.allowed(f"submit:{request.user.pk}", *_SUBMIT_LIMIT):
        return _too_fast()

    # The checkout page says which account it was opened for. When the sign-in in this browser has changed since (another
    # tab signed in as someone else), booking now would save the reservation -- and every email about it -- under the WRONG
    # account, so nothing is booked and the customer is told to refresh. (An old page that sends nothing is let through.)
    expected_user = (request.POST.get("expected_user") or "").strip()
    if expected_user and expected_user != str(request.user.pk):
        return JsonResponse(
            {
                "success": False,
                "account_changed": True,
                "error": (
                    "The account signed in on this browser changed since this page was opened (for example, in another "
                    "tab), so nothing was booked. Please reload the page, check that you are in the right account, and "
                    "try again."
                ),
            },
            status=409,
        )

    # The temporary cancellation lockout used to be checked only when a hold STARTED, so a checkout page
    # that was already open still let a locked account book. Checked here too (after the body has been
    # read, so the phone gets this answer rather than a dropped connection). A hold can only still be
    # alive if the lock began after it did -- it is released WITHOUT another strike, since the customer
    # did not walk away from it.
    lockout_seconds, lockout_message = cancel_lockout_notice(request.user)
    if lockout_seconds:
        clear_reservation_hold(request)
        return JsonResponse({"success": False, "locked": True, "error": lockout_message}, status=403)

    # An account paused for refused payment proofs cannot start a booking; the owner lifts it from the Client List.
    paused_message = proof_block_notice(request.user)
    if paused_message:
        return JsonResponse({"success": False, "account_blocked": True, "error": paused_message}, status=403)

    if not isinstance(raw_items, list) or not raw_items:
        return JsonResponse({"success": False, "error": "Your bag is empty."}, status=400)

    parsed_items = []
    for raw in raw_items:
        gown_name = (raw.get("gown_name") or raw.get("name") or "").strip()
        rental_date = _parse_date(raw.get("rental_date"))
        return_date = _parse_date(raw.get("return_date"))
        if not gown_name or not rental_date or not return_date:
            return JsonResponse(
                {"success": False, "error": "Each item needs a gown and valid rental dates."},
                status=400,
            )
        parsed_items.append({
            "gown_name": gown_name,
            "gown_slug": (raw.get("gown_slug") or raw.get("slug") or "").strip()[:150],
            "size": (raw.get("size") or "").strip()[:20],
            # No "rental_price" here on purpose -- the client's number is never read,
            # not even as a starting point. See _authoritative_price below, which is
            # the only thing that ever sets this key.
            "rental_date": rental_date,
            "return_date": return_date,
            # The event the customer chose (None for a line from a bag saved before the event was sent): see resolve_item_dates.
            "event_date": _parse_date(raw.get("event_date")),
        })

    # One booking may hold only a few gowns, and one account only a few bookings waiting for the shop (gowns/reservation_limits.py).
    # Said BEFORE the receipt is read, so a customer over the limit is not kept waiting for nothing.
    limit_message = reservation_limits.gown_count_message(len(parsed_items)) or reservation_limits.open_bookings_message(request.user)
    if limit_message:
        return JsonResponse({"success": False, "limit_reached": True, "error": limit_message}, status=400)

    # The deposit the checkout page showed. When the owner changed the amount meanwhile, say so instead of charging another one.
    current_deposit = deposit.for_gowns(len(parsed_items))
    expected_raw = (request.POST.get("expected_deposit") or "").strip()
    if expected_raw:
        try:
            expected_deposit = Decimal(expected_raw)
        except InvalidOperation:
            expected_deposit = None
        if expected_deposit is not None and expected_deposit != current_deposit:
            per_gown = deposit.per_gown()
            return JsonResponse({
                "success": False, "deposit_changed": True, "deposit_per_gown": per_gown,
                "error": (
                    f"The security deposit changed to ₱{per_gown:,} per gown, so your deposit is now ₱{int(current_deposit):,}. "
                    "Please check the amount and try again."
                ),
            }, status=409)

    # The same for the extra days: the page showed what comes out of the deposit at the fee per day it knew. When the owner changed the fee
    # meanwhile, say so instead of booking at another amount than the customer saw.
    fee_refusal = _extra_fee_changed(request, parsed_items)
    if fee_refusal is not None:
        return fee_refusal
    # Booked days outside the free days that cost more than the deposit are paid now, with it.
    rate = late_fee.per_day()
    over = ledger.over_deposit(extra_days_fee(parsed_items, rate), current_deposit)
    over_refusal = _over_changed(request, over)
    if over_refusal is not None:
        return over_refusal
    pay_now = current_deposit + over

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    typed_first_name = (request.POST.get("first_name") or "").strip()
    typed_last_name = (request.POST.get("last_name") or "").strip()
    typed_name = f"{typed_first_name} {typed_last_name}".strip()
    customer_name = (
        typed_name
        or profile.display_name
        or (f"{request.user.first_name} {request.user.last_name}".strip())
        or request.user.get_username()
    )
    phone = (request.POST.get("phone") or "").strip()[:20]
    address = (request.POST.get("address") or "").strip()[:255]
    city = (request.POST.get("city") or "").strip()[:100]
    postal_code = (request.POST.get("postal_code") or "").strip()[:10]

    payment_method = (request.POST.get("payment_method") or "").strip()
    if payment_method not in Reservation.PaymentMethod.values:
        payment_method = ""

    # rental_subtotal / security_deposit / total_amount are NOT read from the client at
    # all -- every peso amount is computed server-side after the availability/pricing
    # loop below resolves each item's real price. See _authoritative_price.

    # Proof of payment is required. The form already blocks submitting without
    # it, but enforcing it here too stops a reservation being created unpaid by
    # anything that bypasses the page's JS -- those rows are indistinguishable
    # from paid ones in the admin's Payment Verification table.
    proof_file = request.FILES.get("proof_of_payment")
    clean_proof, error = _prepare_proof_upload(proof_file)
    if error:
        return JsonResponse({"success": False, "error": error}, status=400)

    # What the customer typed from their GCash app: the 13-digit reference number and the amount they paid. Only the FORMAT is checked here (no
    # database); the amount must be at least the deposit that is due, which the server works out itself above. A box that needs fixing is
    # answered at once and is never counted against the account (gowns/typed_payment.py).
    typed_reference, typed_amount, typed_refusal = _typed_details_or_refuse(request, due=pay_now)
    if typed_refusal is not None:
        return typed_refusal

    # Pressing Confirm Rental again after a dropped connection must not book twice: when the first try
    # was saved but its answer never reached the phone, the retry is the exact same request. Recognised
    # by the same gowns, dates and receipt photo from this same login within a few minutes, and answered
    # with the reservation already saved -- instead of a second booking, or a confusing "no longer
    # available" because the customer's own first booking now holds the gown.
    fingerprint = _submission_fingerprint(parsed_items, proof_file)
    already_saved = _recently_submitted(request, fingerprint)
    if already_saved is not None:
        clear_reservation_hold(request)
        return JsonResponse({"success": True, "reference_code": already_saved.reference_code, "already_submitted": True})

    # A reference number that is already on another booking is refused now, BEFORE the picture is read (it costs nothing and saves the wait).
    used_refusal = _typed_reference_used_or_refuse(request, typed_reference)
    if used_refusal is not None:
        return used_refusal

    # The receipt check: BEFORE anything is booked (and before any database lock is taken, because reading the picture takes a few seconds).
    # A refused receipt books nothing and holds no dates.
    verdict, refusal_response = _check_proof_or_refuse(
        request, clean_proof, expected_amount=pay_now, started_at=_hold_started_at(request),
    )
    if refusal_response is not None:
        return refusal_response

    # What the customer typed against what the reader found: the first difference only asks them to look again; a second one goes to the staff.
    typed_columns, typed_question = _compare_typed_or_ask_again(request, verdict, typed_reference, typed_amount)
    if typed_question is not None:
        return typed_question

    with transaction.atomic():
        # One account's submissions are serialised here, so two quick taps cannot both slip under the open-bookings limit.
        get_user_model().objects.select_for_update().filter(pk=request.user.pk).first()
        limit_message = reservation_limits.open_bookings_message(request.user)
        if limit_message:
            return JsonResponse({"success": False, "limit_reached": True, "error": limit_message}, status=400)
        # Availability pass FIRST -- every item is resolved to a specific free unit
        # (see _find_available_unit) before anything is written and before the
        # proof-of-payment file is uploaded, so a rejection leaves no half-made
        # reservation and no orphaned file on storage. _find_available_unit's row
        # locks are held by this transaction until commit, which is what makes
        # check-then-assign safe against two customers submitting for the same
        # last unit at the same moment.
        #
        # Resolved in a stable name order (not cart order) so two multi-item carts
        # sharing gowns can never grab them in opposite orders and deadlock. The
        # dicts are mutated in place, so the creation loop below still runs in the
        # customer's original cart order.
        assigned_unit_ids = set()
        now = availability.now_local()
        for item in sorted(parsed_items, key=lambda i: i["gown_name"].casefold()):
            # The customer books an EVENT date with the pick-up and return days they chose on the gown page; resolve_item_dates keeps those
            # days exactly (or refuses them when one was taken meanwhile) and finds the free physical gown. Nothing has been written yet,
            # so a refusal just commits an empty transaction and releases the row locks; the checkout hold is deliberately NOT cleared --
            # the customer still has a bag and can fix the dates or the size and try again.
            problem = resolve_item_dates(item, parsed_items, already_taken=assigned_unit_ids, now=now)
            if problem is not None:
                return JsonResponse({"success": False, "error": problem[0]}, status=problem[1])
            unit = item["matched_gown"]
            if unit is not None:
                assigned_unit_ids.add(unit.id)

            # The ONLY place rental_price is ever set -- from the database (real
            # inventory) or the fixed placeholder price table, never from the client.
            # Nothing has been written yet, so rejecting here is exactly as safe as the
            # _UNIT_UNAVAILABLE/_UNIT_OUT_OF_STOCK returns just above.
            price = _authoritative_price(item["gown_name"], item["gown_slug"], unit)
            if price is None:
                return JsonResponse(
                    {
                        "success": False,
                        "error": f"{item['gown_name']} could not be verified. Please refresh the page and try again.",
                    },
                    status=400,
                )
            item["rental_price"] = price

        rental_subtotal = sum((item["rental_price"] for item in parsed_items), Decimal("0"))
        security_deposit = current_deposit
        total_amount = rental_subtotal + security_deposit

        try:
            payment_proof_url = _save_proof_file(clean_proof)
        except Exception:
            return JsonResponse(
                {"success": False, "error": "The payment proof couldn't be uploaded just now. Please try again."},
                status=502,
            )

        reservation_obj = Reservation.objects.create(
            customer=request.user,
            customer_name=customer_name[:120],
            phone=phone,
            address=address,
            city=city,
            postal_code=postal_code,
            payment_method=payment_method,
            payment_proof_url=payment_proof_url,
            rental_subtotal=rental_subtotal,
            security_deposit=security_deposit,
            late_fee_per_day=rate,                          # the booking keeps the late fee it was made with, like the deposit
            total_amount=total_amount,
            pays_over_deposit=True, upfront_extra=over,
            identity_check=identity.current_check_for(request.user),
            **{**_verdict_fields(verdict), "gcash_reference": (verdict.reference or typed_reference)[:20], **typed_columns},
        )
        for item in parsed_items:
            created_item = ReservationItem.objects.create(
                reservation=reservation_obj,
                gown=item["matched_gown"],
                # The booked unit's own current name, not the one the browser sent: a bag filled before a gown was
                # renamed (or typed in other capitals) must not put an old name on the booking. Only an item with no
                # real unit behind it keeps what was sent.
                gown_name=(item["matched_gown"].name if item["matched_gown"] is not None else item["gown_name"])[:150],
                gown_slug=item["gown_slug"],
                # The booked unit's picture, kept on the booking: the link to the gown is cleared if the gown is ever deleted from the catalog.
                gown_photo_url=((item["matched_gown"].photo_url if item["matched_gown"] is not None else "") or "")[:500],
                # The booked unit's real size (what the shop will hand over); only an item with no real unit keeps what was sent.
                size=(item["matched_gown"].size if item["matched_gown"] is not None else item["size"])[:20],
                rental_price=item["rental_price"],
                rental_date=item["rental_date"],
                event_date=item["event_date"],
                return_date=item["return_date"],
                original_rental_date=item["rental_date"],
                original_return_date=item["return_date"],
                free_pickup_date=item["free_pickup_date"],
                free_return_date=item["free_return_date"],
                planned_return_date=item["planned_return_date"],
            )
            # Automatic cooldown (COOLDOWN_DAYS = 5) right after the return date -- 2 days after the event, or the later
            # day the customer booked -- so the gown can be checked, washed and repaired before it goes out again (7 days
            # after the event when it is returned on a free day). Staff/owner
            # can shorten or delete it early from Gown Catalog's Blocked Dates, the
            # exact same tool they already use for a cleaning/repair gap -- see
            # GownUnavailability.Reason.COOLDOWN and arabela_admin/views.py's
            # _resync_cooldown_block, which keeps this in sync on reschedule/return.
            if item["matched_gown"] is not None:
                GownUnavailability.objects.create(
                    gown=item["matched_gown"],
                    start_date=item["return_date"] + timedelta(days=1),
                    end_date=item["return_date"] + timedelta(days=COOLDOWN_DAYS),
                    reason=GownUnavailability.Reason.COOLDOWN,
                    note="Auto-added post-rental cooldown. Shorten or release it once "
                         "the gown's checked and ready to go out again.",
                    auto_for_item=created_item,
                )

        # Recorded inside the same atomic block as the rows it describes: if the
        # reservation rolls back, its history must not survive it.
        ReservationStatusEvent.record(
            reservation_obj, "Reservation submitted",
            detail="Waiting for the shop to verify your payment.",
            actor=ReservationStatusEvent.Actor.CUSTOMER,
        )
        ReservationStatusEvent.record(
            reservation_obj, "Payment receipt checked",
            detail=(
                "Pre-checked: nothing odd was found." if verdict.status == receipt_check.STATUS_PASS
                else "Needs check: " + " ".join(verdict.notes)
            ),
            actor=ReservationStatusEvent.Actor.SYSTEM, staff_only=True,
        )
        ReservationStatusEvent.record(
            reservation_obj, "Terms and Conditions accepted",
            detail=f"The customer had agreed to the Terms and Conditions of {terms.label()} before booking.",
            actor=ReservationStatusEvent.Actor.CUSTOMER, staff_only=True,
        )

    # The reservation exists now, so the checkout hold is over -- drop the
    # countdown banner instead of leaving it ticking on the confirmation page.
    clear_reservation_hold(request)
    request.session[_LAST_SUBMISSION_SESSION_KEY] = {
        "fingerprint": fingerprint,
        "reference_code": reservation_obj.reference_code,
        "at": timezone.now().isoformat(),
    }

    return JsonResponse({"success": True, "reference_code": reservation_obj.reference_code})


def selection(request):
    # continue_shopping_links: where "Continue Shopping" goes for each category (the page picks the one of the gown added last).
    return render(request, 'selection.html', {"continue_shopping_links": continue_shopping_links()})


def confirmation(request):
    return render(request, 'confirmation.html', {})


@login_required(login_url='accounts:login')
def orders(request):
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    reservations = list(
        request.user.reservations
        .select_related('cancel_record')
        .prefetch_related('items', 'payments', 'deductions', 'receipt_records')
        .order_by('-created_at')
    )
    for reservation in reservations:
        if any(item.can_customer_cancel for item in reservation.items.all()):
            reservation.cancel_window = cancellation.cancel_window(reservation)
    changeable = gown_changes.open_to_customer(reservations)             # the cancel window offers "Change gown instead" for these
    for reservation in reservations:
        for item in reservation.items.all():
            item.can_change_gown = item.pk in changeable
    profile.reservations_last_seen_at = timezone.now()
    profile.save(update_fields=["reservations_last_seen_at"])
    return render(
        request,
        'reservations.html',
        {"display_name": profile.display_name, "reservations": reservations, "cancel_reasons": cancellation.CUSTOMER_REASONS,
         "ask_days": cancellation.ASK_DAYS, "cancels_left": cancellation.cancels_left(request.user), "cancel_limit": cancellation.DAILY_LIMIT},
    )


def _deposit_request(reservation, money):
    """What a cancelled booking's page says about asking for the deposit back: None, or {"state": "can_ask" | "waiting" | "answered", ...}."""
    if reservation.status != Reservation.Status.CANCELLED:
        return None
    record = cancellation.record_of(reservation)
    if record is None:
        return None
    if cancellation.can_ask(reservation, money):
        return {"state": "can_ask", "until": cancellation.ask_until(record), "deposit": money.deposit_paid}
    if record.waiting:
        return {"state": "waiting", "asked": record.asked_at, "note": record.ask_note}
    if record.decision and record.asked_at:
        return {"state": "answered", "back": money.deposit_return, "kept": money.deposit_paid - money.deposit_return, "message": record.decision_note,
                "answered": record.decided_at}
    return None


def _variation_for(reservation, item):
    """Which status layout the item detail page renders. Computed once here rather
    than repeated as {% if %} chains across the template, since several independent
    blocks (hero treatment, copy, CTAs, color family) all key off the same branch."""
    if reservation.status == Reservation.Status.PENDING:
        return "pending"
    if reservation.status == Reservation.Status.REJECTED:
        return "rejected"
    if reservation.status == Reservation.Status.CANCELLED or item.stage == ReservationItem.Stage.CANCELLED:
        return "cancelled"
    if item.stage == ReservationItem.Stage.RETURNED:
        return "returned"
    return "accepted"


@login_required(login_url='accounts:login')
def reservation_item_detail(request, item_id):
    from gowns import balance_payment                # imported here: the online payment modules import this one

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    item = get_object_or_404(
        ReservationItem.objects.select_related('reservation', 'gown'),
        id=item_id, reservation__customer=request.user,
    )
    date_requests.expire_due()                  # a request whose time ran out closes (and a payment made in time is saved) before the page is drawn
    item.refresh_from_db()
    reservation = item.reservation
    reservation.refresh_from_db()
    date_request = date_requests.waiting(reservation.pk)
    # The picture of the gown that was RESERVED: the gown's own photo while it is in the catalog, else the picture saved on this booking when it was
    # made. A gown that was deleted and has no saved picture shows no picture at all (the page says so) -- never another gown's.
    live_photo = item.gown.photo_url if item.gown_id else ""
    saved_photo = live_photo or item.gown_photo_url
    gown_photo = sized(saved_photo, PAGE_WIDTH) if saved_photo else ""
    # What the booking owes and has paid, its fees so far and its Payment Receipts (the system works them out: reservations/ledger.py).
    money = ledger.statement(reservation)
    # This gown's free days and the booked days outside them (shown even before the booking is approved, when there is no statement yet).
    early, later, change = ledger.booked_extra_days(item)
    rate = int(reservation.late_fee_per_day or 0)
    extra_days = early + later + change
    item_fee = {"early": early, "later": later, "change": change, "days": extra_days, "rate": rate, "amount": Decimal(extra_days * rate)}
    # A booking that pays what is over its security deposit right away: what it paid over it (before the shop checks a screenshot booking, what it
    # said it paid), and what it still owes over it.
    paid_over = Decimal("0")
    if reservation.pays_over_deposit:
        paid_over = money.extra_received if money.tracked else (reservation.upfront_extra if reservation.payment_proof_url else Decimal("0"))
    owed_over = money.extra_owed if reservation.pays_over_deposit else Decimal("0")
    return render(
        request,
        'reservation_item_detail.html',
        {
            "display_name": profile.display_name,
            "reservation": reservation,
            "item": item,
            "variation": _variation_for(reservation, item),
            # Only THIS gown was cancelled (by the shop) and the rest of the booking carries on -- the page says so
            # instead of claiming the whole reservation was cancelled.
            "gown_cancelled": (
                item.stage == ReservationItem.Stage.CANCELLED and reservation.status != Reservation.Status.CANCELLED
            ),
            "gown_photo": gown_photo,
            "rejection_reason": (
                (reservation.notes or "").strip()
                if reservation.status == Reservation.Status.REJECTED else ""
            ),
            "reservation_items": reservation.items.select_related("gown").all(),
            "timeline": timeline.for_item(item),
            "money": money,
            "item_fee": item_fee,
            # What comes back of the deposit once the booked days outside the free days (and any other fees) are taken from it.
            "deposit_back": max(money.deposit + money.extra_received + money.change_held - money.total_deduction, Decimal("0")),
            "deposit_over": max(money.total_deduction - money.deposit - money.change_held - max(money.extra_received, paid_over), Decimal("0")),
            "paid_over": paid_over,
            "total_with_over": reservation.total_amount + paid_over,
            "payments_total": money.total + paid_over + owed_over,
            "over_in_payments": paid_over + owed_over,
            "pay_due": reservation.security_deposit + reservation.upfront_extra,          # what a receipt uploaded later has to show
            # The day the security deposit was settled -- only once nothing is left to hand back or to pay.
            "deposit_settled_on": ledger.deposit_returned_day(reservation, money) if ledger.is_settled(reservation, money) else None,
            "receipts": _customer_receipts(reservation),
            # New dates the shop asked the customer to pay for first (reservations/date_requests.py), when one is waiting.
            "date_request": date_request,
            "date_request_dates": date_requests.new_dates_text(date_request) if date_request else "",
            "online_pay": gateway.enabled(),
            "payment_cancelled": request.GET.get("payment") == "cancelled",
            "cancel_window": cancellation.cancel_window(reservation) if item.can_customer_cancel else None,
            "cancel_reasons": cancellation.CUSTOMER_REASONS,
            "ask_days": cancellation.ASK_DAYS,
            # a booking this customer cancelled: whether the deposit can still be asked for, or what became of the request
            "deposit_request": _deposit_request(reservation, money),
            # a cancelled booking: what happened to each kind of money, in the customer's words
            "money_rows": cancellation.money_story(reservation, money, customer=True),
            "cancels_left": cancellation.cancels_left(request.user), "cancel_limit": cancellation.DAILY_LIMIT,
            # "Change gown": None for a line that is not waiting for pick-up; else whether the customer may change it now
            "gown_change": gown_changes.customer_offer(reservation, item) if _variation_for(reservation, item) == "accepted" else None,
            "gown_slips": list(reservation.gown_changes.all())[::-1] if reservation.gown_changed else [],
            # "Pay online" for what the booking owes (gowns/balance_payment.py)
            "pay_offer": balance_payment.offer(reservation, money),
        },
    )


def _customer_receipts(reservation):
    """This booking's Payment Receipts for the customer, newest first (a voided one stays, shown as voided). Payments from before the Payments
    page have no receipt, so they are not listed."""
    rows = [p for p in reservation.payments.all() if p.receipt_number and not p.is_legacy]
    rows.sort(key=lambda p: (p.paid_at, p.pk), reverse=True)
    return rows


def _own_receipt(request, payment_id):
    """The receipt of the signed-in customer's own booking; anyone else gets a plain 404, whatever number they type."""
    return get_object_or_404(
        Payment.objects.select_related("reservation"),
        pk=payment_id, reservation__customer=request.user, is_legacy=False, receipt_number__isnull=False,
    )


@login_required(login_url='accounts:login')
@never_cache
def receipt_view(request, payment_id):
    """One Payment Receipt, in the same paper look the shop prints. Only the customer the booking belongs to can open it; it is drawn
    from the snapshot saved when the receipt was issued."""
    payment = _own_receipt(request, payment_id)
    first_item = payment.reservation.items.order_by("id").first()
    back = reverse("gowns:reservation_item_detail", args=[first_item.pk]) + "#payments" if first_item else reverse("gowns:orders")
    return render(request, "receipt_view.html", {"payment": payment, "r": payment.snapshot, "reprint": 0, "copy_label": "CUSTOMER COPY", "back_url": back})


@login_required(login_url='accounts:login')
@never_cache
@require_http_methods(["GET"])
def receipt_download(request, payment_id):
    """The same receipt as a PDF file saved straight to the customer's phone or computer (reservations/receipt_pdf.py)."""
    payment = _own_receipt(request, payment_id)
    response = HttpResponse(receipt_pdf.build(payment), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{receipt_pdf.file_name(payment)}"'
    response["X-Content-Type-Options"] = "nosniff"
    return response


def _posted(request):
    """The JSON body of a small form post, as a dict ({} when there is none or it is not one)."""
    try:
        data = json.loads(request.body or b"{}")
    except (ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


@login_required(login_url='accounts:login')
@require_http_methods(["POST"])
def reservation_item_cancel(request, item_id):
    """The "Cancel reservation?" window: {"reason", "note", "ask_deposit"}. All the rules are in reservations/cancellation.py."""
    data = _posted(request)
    try:
        reservation = cancellation.cancel_by_customer(
            item_id, request.user, reason_key=str(data.get("reason") or ""), note=str(data.get("note") or ""),
            ask_deposit=data.get("ask_deposit") is True)
    except cancellation.CannotCancel as exc:
        if exc.status == 404:
            raise Http404
        return JsonResponse({"success": False, "error": exc.message}, status=exc.status)
    return JsonResponse({"success": True, "status": reservation.status})


@login_required(login_url='accounts:login')
@require_http_methods(["POST"])
def reservation_item_ask_deposit(request, item_id):
    """"Ask for my deposit back" on a booking the customer cancelled: {"note"}. Once, within the days after cancelling."""
    try:
        cancellation.ask_deposit(item_id, request.user, note=str(_posted(request).get("note") or ""))
    except cancellation.CannotCancel as exc:
        if exc.status == 404:
            raise Http404
        return JsonResponse({"success": False, "error": exc.message}, status=exc.status)
    return JsonResponse({"success": True})


@_signed_in_or_json
@require_http_methods(["POST"])
def reservation_upload_proof(request, item_id):
    """Attach proof of payment to a reservation that was submitted without one.

    Scoped to the signed-in customer's own reservations, and only while the
    reservation is still awaiting review with nothing uploaded yet -- staff
    verify against the original file, so it must never be replaceable."""
    item = get_object_or_404(
        ReservationItem.objects.select_related('reservation'),
        id=item_id, reservation__customer=request.user,
    )
    reservation = item.reservation
    if not reservation.can_upload_proof:
        return JsonResponse(
            {"success": False, "error": "This reservation no longer accepts a payment upload."},
            status=400,
        )

    proof_file = request.FILES.get("proof_of_payment")
    clean_proof, error = _prepare_proof_upload(proof_file)
    if error:
        return JsonResponse({"success": False, "error": error}, status=400)

    # The same typed reference number and amount as at checkout (format first, then a reference already on another booking, then the picture).
    pay_now = reservation.security_deposit + reservation.upfront_extra      # the deposit and any booked days over it
    typed_reference, typed_amount, typed_refusal = _typed_details_or_refuse(request, due=pay_now)
    if typed_refusal is not None:
        return typed_refusal
    used_refusal = _typed_reference_used_or_refuse(request, typed_reference, reservation)
    if used_refusal is not None:
        return used_refusal

    # The same receipt check as at checkout; here the booking already exists, so "when the booking started" is when it was made.
    verdict, refusal_response = _check_proof_or_refuse(
        request, clean_proof, expected_amount=pay_now, started_at=reservation.created_at, reservation=reservation,
    )
    if refusal_response is not None:
        return refusal_response
    typed_columns, typed_question = _compare_typed_or_ask_again(request, verdict, typed_reference, typed_amount, reservation=reservation)
    if typed_question is not None:
        return typed_question

    try:
        reservation.payment_proof_url = _save_proof_file(clean_proof)
    except Exception:
        return JsonResponse(
            {"success": False, "error": "The payment proof couldn't be uploaded just now. Please try again."},
            status=502,
        )
    checked = {**_verdict_fields(verdict), **typed_columns}
    checked["gcash_reference"] = checked["gcash_reference"] or reservation.gcash_reference or typed_reference
    for name, value in checked.items():
        setattr(reservation, name, value)
    reservation.save(update_fields=["payment_proof_url", "updated_at", *checked])
    ReservationStatusEvent.record(
        reservation, "Proof of payment uploaded",
        detail="Waiting for the shop to verify your payment.",
        actor=ReservationStatusEvent.Actor.CUSTOMER,
    )
    ReservationStatusEvent.record(
        reservation, "Payment receipt checked",
        detail=(
            "Pre-checked: nothing odd was found." if verdict.status == receipt_check.STATUS_PASS
            else "Needs check: " + " ".join(verdict.notes)
        ),
        actor=ReservationStatusEvent.Actor.SYSTEM, staff_only=True,
    )

    return JsonResponse({"success": True, "payment_state": reservation.payment_state})


@login_required(login_url='accounts:login')
@require_http_methods(["POST"])
def reservation_hold_start(request):
    """Begin the 20-minute checkout hold.

    Called by the "Proceed to Reservation" buttons, which only fire once they've
    confirmed the customer actually has items -- the bag lives in the browser, so
    this is the earliest point the server can know a real selection exists. An
    already-running hold is left alone so refreshing never extends the clock.

    Two things the caller needs beyond the deadline: `locked` -- a temporary
    cancellation-lockout (see accounts.services.sync_cancellation_flag) refuses
    the hold outright -- and `already_active`, which tells the caller whether a
    hold was already running BEFORE this call. The client uses that to detect
    "you're about to silently replace an existing held selection" and confirm
    with the customer before swapping it, rather than the countdown quietly
    outliving whatever it was originally holding."""
    if not rate_limit.allowed(f"hold:{request.user.pk}", *_HOLD_LIMIT):
        return _too_fast()
    refusal = _terms_refusal(request)
    if refusal:
        return refusal
    lockout_seconds, lockout_message = cancel_lockout_notice(request.user)
    if lockout_seconds:
        return JsonResponse({"success": False, "locked": True, "error": lockout_message}, status=403)

    # A paused account, or one that already has the most bookings waiting for the shop, is told now -- not after filling in the form.
    paused_message = proof_block_notice(request.user)
    if paused_message:
        return JsonResponse({"success": False, "account_blocked": True, "error": paused_message}, status=403)
    waiting_message = reservation_limits.open_bookings_message(request.user)
    if waiting_message:
        return JsonResponse({"success": False, "limit_reached": True, "error": waiting_message}, status=403)

    was_already_active = get_reservation_hold_deadline(request) is not None
    deadline = start_reservation_hold(request)
    return JsonResponse({
        "success": True,
        "already_active": was_already_active,
        "seconds_remaining": max(int((deadline - timezone.now()).total_seconds()), 0) if deadline else 0,
    })


@login_required(login_url='accounts:login')
@require_http_methods(["POST"])
def reservation_hold_release(request):
    """Give up the 20-minute checkout hold on purpose (the timer's Cancel button).

    Counts as an abandoned hold: holding gowns and walking away is the cheap,
    repeatable behaviour the flag threshold exists to limit. The deadline lives
    in the session, so it has to be cleared server-side or the countdown
    reappears on the next page load."""
    if get_reservation_hold_deadline(request):
        # Only record it when a hold was actually live -- a double-click or a
        # stale tab re-POSTing must not inflate the customer's count.
        record_abandoned_hold(request.user)
    clear_reservation_hold(request)
    return JsonResponse({"success": True})


# Generous headroom for a real cart (a handful of gowns) while still bounding the
# worst case someone could push here. This is purely a best-effort mirror of the
# browser's own cart for cross-device convenience -- reservation_submit above
# never trusts anything from it (or from the browser) for price/availability, so
# there is nothing to gain by tampering with it beyond wasting your own storage.
_CART_SNAPSHOT_MAX_ITEMS = 50
_CART_SNAPSHOT_MAX_BYTES = 20_000


@login_required(login_url='accounts:login')
@require_http_methods(["GET"])
def cart_fetch_view(request):
    """Return this customer's last-synced cart, for a device/browser that doesn't
    have it in localStorage yet (a new device, or one that had it cleared)."""
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    return JsonResponse({"success": True, "cart": profile.cart_snapshot})


@login_required(login_url='accounts:login')
@require_http_methods(["POST"])
def cart_save_view(request):
    """Mirror the customer's current browser cart onto their account, so it can be
    picked back up from cart_fetch_view on another device. Fire-and-forget from the
    browser's side -- called after every cart change, never blocking the customer's
    actual shopping."""
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)
    if not rate_limit.allowed(f"cart:{request.user.pk}", *_CART_SAVE_LIMIT):
        return _too_fast()

    cart = data.get("cart")
    if not isinstance(cart, list):
        return JsonResponse({"error": "cart must be a list"}, status=400)
    if len(cart) > _CART_SNAPSHOT_MAX_ITEMS:
        return JsonResponse({"error": "Cart has too many items to sync."}, status=400)
    if len(request.body) > _CART_SNAPSHOT_MAX_BYTES:
        return JsonResponse({"error": "Cart is too large to sync."}, status=400)

    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    profile.cart_snapshot = cart
    profile.save(update_fields=["cart_snapshot"])
    return JsonResponse({"success": True})


@require_http_methods(["GET"])
def notification_badges(request):
    """The two numbers on the customer navigation -- the bell (unread messages) and the person icon
    (reservations with news) -- for static/js/customer-badges-live.js to poll, so a page that stays open
    (the homepage, say) shows a new notification without the customer having to click to another page.
    Counted by the same functions as the badges drawn into each page. A signed-out visitor gets a JSON
    401, which tells the script to stop asking. Never marks anything as read."""
    if not request.user.is_authenticated:
        return JsonResponse({"error": "login"}, status=401)
    response = JsonResponse({
        "messages": unread_messages_total(request.user),
        "reservations": reservations_with_news_count(request.user),
        # Who is signed in right now, so a page opened for someone else (the sign-in changed in another tab) can say so.
        "user": request.user.pk,
    })
    response["Cache-Control"] = "no-store"
    return response


MESSAGES_PER_PAGE = 10


@login_required(login_url='accounts:login')
def messages_view(request):
    """The customer's Messages, newest first, 10 a page (?page=2). Only the messages SHOWN are marked read: one on a page the customer has not
    opened yet stays unread, so the bell's count stays true and its "New" tag is still there when they get to it. A page number that is not a
    number is page 1, and one past the end is the last page (which is where a customer lands after clearing the last page)."""
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    paginator = Paginator(request.user.customer_messages.order_by('-created_at', '-id'), MESSAGES_PER_PAGE)
    try:
        number = int(request.GET.get('page') or 1)
    except (TypeError, ValueError):
        number = 1
    page = paginator.get_page(max(number, 1))          # too big = the last page; zero, negative or not a number = the first
    message_list = list(page.object_list)
    unread_ids = [m.id for m in message_list if not m.is_read]
    if unread_ids:
        CustomerMessage.objects.filter(id__in=unread_ids).update(is_read=True)
    # A request to pay for new dates that is still open: its newest message carries the Pay button.
    date_requests.add_pay_buttons(request.user, message_list)
    # An overdue notice whose gowns have all come back is shown as "Returned" instead of a red warning.
    closed = reminders.closed_overdue_notices(request.user, message_list)
    for m in message_list:
        m.was_unread = m.id in unread_ids
        if m.id in closed:
            count, code = closed[m.id]
            m.returned_body = (
                f"Thank you -- {'your gown has' if count == 1 else 'your gowns have'} been returned, "
                f"so this overdue notice is closed. Reference: {code}."
            )

    return render(
        request,
        'messages.html',
        {
            "display_name": profile.display_name,
            "customer_messages": message_list,
            "messages_page": page,
            "total_messages": paginator.count,
            "has_pages": paginator.num_pages > 1,
        },
    )


# A customer clears at most what one Messages page shows; anything larger is not a person clicking.
_MESSAGES_DELETE_MAX = 500


@require_http_methods(["POST"])
def messages_delete(request):
    """Deletes messages from the customer's own Messages page (the trash button, and "Clear all").

    Only the signed-in customer's own messages, and only ones already read -- opening the Messages page marks what
    it shows as read, so everything on the page qualifies while a message that arrived after the page was opened is
    never removed unseen. Nothing else is affected: the shop's record that a reminder was sent lives in the
    reservation's timeline, which staff see and the customer cannot delete. The page waits a few seconds (Undo)
    before calling this."""
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Please sign in again."}, status=401)
    try:
        ids = json.loads(request.body or b"{}").get("ids")
    except (ValueError, AttributeError):
        return JsonResponse({"error": "Invalid request."}, status=400)
    if not isinstance(ids, list) or not ids or len(ids) > _MESSAGES_DELETE_MAX:
        return JsonResponse({"error": "Invalid request."}, status=400)
    try:
        ids = [int(message_id) for message_id in ids]
    except (TypeError, ValueError):
        return JsonResponse({"error": "Invalid request."}, status=400)
    deleted, _ = CustomerMessage.objects.filter(recipient=request.user, is_read=True, id__in=ids).delete()
    return JsonResponse({"success": True, "deleted": deleted})


@login_required(login_url='accounts:login')
def profile(request):
    profile, _ = UserProfile.objects.get_or_create(user=request.user)

    if request.method == "POST":
        first_name = (request.POST.get("first_name") or "").strip()
        last_name = (request.POST.get("last_name") or "").strip()
        full_name = " ".join(part for part in [first_name, last_name] if part).strip()
        profile.display_name = full_name
        profile.save(update_fields=["display_name"])
        return redirect("gowns:profile")

    name_parts = profile.display_name.split(maxsplit=1) if profile.display_name else []
    first_name = name_parts[0] if len(name_parts) > 0 else ""
    last_name = name_parts[1] if len(name_parts) > 1 else ""
    return render(
        request,
        'profile.htmls',
        {
            "display_name": profile.display_name,
            "profile_first_name": first_name,
            "profile_last_name": last_name,
            "saved_addresses": _saved_addresses_for(request.user),
            "identity": identity.customer_state(request.user),
        },
    )


# ---- saved addresses (Profile -> Addresses) -------------------------------------------------------------------------------
# Kept on the account (accounts.models.SavedAddress), so a default address follows a customer to another phone. The page talks to
# these three endpoints; every one answers with the customer's whole, up-to-date list so the page never has to guess.
# [0-9], not \d: \d also matches digits of other scripts.
def _address_dict(address):
    return {
        "id": address.id, "addressLine": address.address_line, "city": address.city,
        "postalCode": address.postal_code, "phone": address.phone, "isDefault": address.is_default,
    }


def _saved_addresses_for(user):
    """The customer's saved addresses as plain dicts, default first -- what the profile page and the checkout both read."""
    return [_address_dict(address) for address in SavedAddress.objects.filter(user=user)]


def _clean_saved_address(data, *, lenient=False):
    """(cleaned fields, {field: message}) for one address as the page sends it.

    The same checks the profile page has always made in the browser (all four boxes required, a 4-digit postal code, an 11-digit
    phone), now made on the server too, because the browser's checks can be skipped. `lenient` is for the one-time copy of addresses
    saved in the browser before this existed: those must not be lost for failing a rule they were never held to, so only the
    address itself is required and long text is cut to fit."""
    if not isinstance(data, dict):
        return None, {"form": "That address could not be read."}

    def text(key):
        value = data.get(key)
        return value.strip() if isinstance(value, str) else ""

    address_line, city, postal_code, phone = text("addressLine"), text("city"), text("postalCode"), text("phone")
    cleaned = {
        "address_line": address_line, "city": city, "postal_code": postal_code, "phone": phone,
        "is_default": data.get("isDefault") is True,
    }
    errors = {}
    if lenient:
        if not address_line:
            errors["addressLine"] = "This field is required."
        cleaned["address_line"] = address_line[:255]
        cleaned["city"] = city[:100]
        cleaned["postal_code"] = postal_code[:10]
        cleaned["phone"] = phone[:20]
        return cleaned, errors
    if not address_line:
        errors["addressLine"] = "This field is required."
    elif len(address_line) > 255:
        errors["addressLine"] = "Address is too long."
    if not postal_code:
        errors["postalCode"] = "This field is required."
    elif not re.fullmatch(r"[0-9]{4}", postal_code):
        errors["postalCode"] = "Zip code is not valid"
    if not city:
        errors["city"] = "This field is required."
    elif len(city) > 100:
        errors["city"] = "City is too long."
    if not phone:
        errors["phone"] = "This field is required."
    elif not re.fullmatch(r"[0-9]{11}", phone):
        errors["phone"] = "Number invalid"
    return cleaned, errors


def _address_request(request):
    """(user, data, None) for a signed-in customer's JSON request, else (None, None, the JsonResponse to send back)."""
    if not request.user.is_authenticated:
        return None, None, JsonResponse({"success": False, "error": "Please sign in again."}, status=401)
    try:
        data = json.loads(request.body or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        data = None
    if not isinstance(data, dict):
        return None, None, JsonResponse({"success": False, "error": "Invalid request."}, status=400)
    return request.user, data, None


def _lock_customer(user):
    """Serialises one customer's address changes (two taps, two devices), so the limit and the one-default rule hold even then.
    Must run inside transaction.atomic()."""
    UserProfile.objects.get_or_create(user=user)
    UserProfile.objects.select_for_update().get(user=user)


@require_http_methods(["POST"])
def profile_address_save(request):
    """Add an address ({addressLine, city, postalCode, phone, isDefault}) or, with an "id", change one of the customer's own."""
    user, data, refusal = _address_request(request)
    if refusal:
        return refusal
    address_id = data.get("id")
    if address_id is not None and (isinstance(address_id, bool) or not isinstance(address_id, int)):
        return JsonResponse({"success": False, "error": "Invalid request."}, status=400)
    cleaned, errors = _clean_saved_address(data)
    if errors:
        return JsonResponse({"success": False, "errors": errors}, status=400)

    with transaction.atomic():
        _lock_customer(user)
        if address_id is None:
            if SavedAddress.objects.filter(user=user).count() >= SavedAddress.MAX_PER_CUSTOMER:
                return JsonResponse({
                    "success": False,
                    "error": f"You can save up to {SavedAddress.MAX_PER_CUSTOMER} addresses. Delete one to add another.",
                }, status=400)
            address = SavedAddress(user=user)
        else:
            address = SavedAddress.objects.filter(user=user, pk=address_id).first()
            if address is None:
                return JsonResponse({
                    "success": False, "error": "That address no longer exists. Please refresh the page.",
                }, status=404)
        if cleaned["is_default"]:
            others = SavedAddress.objects.filter(user=user, is_default=True)
            if address.pk:
                others = others.exclude(pk=address.pk)
            others.update(is_default=False)      # before this one is saved, so the one-default rule is never broken even for an instant
        address.address_line = cleaned["address_line"]
        address.city = cleaned["city"]
        address.postal_code = cleaned["postal_code"]
        address.phone = cleaned["phone"]
        address.is_default = cleaned["is_default"]
        address.save()
    return JsonResponse({"success": True, "addresses": _saved_addresses_for(user)})


@require_http_methods(["POST"])
def profile_address_delete(request, pk):
    """Delete one of the customer's own addresses. Deleting one that is already gone is not an error (a double tap)."""
    user, data, refusal = _address_request(request)
    if refusal:
        return refusal
    with transaction.atomic():
        _lock_customer(user)
        SavedAddress.objects.filter(user=user, pk=pk).delete()
    return JsonResponse({"success": True, "addresses": _saved_addresses_for(user)})


@require_http_methods(["POST"])
def profile_address_import(request):
    """One-time copy of the addresses a customer saved in this browser before they lived on the account.

    Only ever copies into an account that has none (so a second device, or a second call, can never duplicate or overwrite anything), keeps
    at most the limit, drops exact repeats, and keeps at most one default -- the first one marked. Answers with the list as it now is."""
    user, data, refusal = _address_request(request)
    if refusal:
        return refusal
    entries = data.get("addresses")
    if not isinstance(entries, list) or len(entries) > 50:
        return JsonResponse({"success": False, "error": "Invalid request."}, status=400)

    with transaction.atomic():
        _lock_customer(user)
        if SavedAddress.objects.filter(user=user).exists():
            return JsonResponse({"success": True, "imported": 0, "skipped": 0, "addresses": _saved_addresses_for(user)})
        seen, cleaned_entries, skipped = set(), [], 0
        for entry in entries:
            cleaned, errors = _clean_saved_address(entry, lenient=True)
            key = (cleaned["address_line"], cleaned["city"], cleaned["postal_code"], cleaned["phone"]) if cleaned else None
            if errors or key in seen:
                skipped += 1
                continue
            seen.add(key)
            cleaned_entries.append(cleaned)
        skipped += max(0, len(cleaned_entries) - SavedAddress.MAX_PER_CUSTOMER)
        cleaned_entries = cleaned_entries[:SavedAddress.MAX_PER_CUSTOMER]
        default_taken = False
        for cleaned in cleaned_entries:
            is_default = cleaned["is_default"] and not default_taken
            default_taken = default_taken or is_default
            SavedAddress.objects.create(
                user=user, address_line=cleaned["address_line"], city=cleaned["city"], postal_code=cleaned["postal_code"],
                phone=cleaned["phone"], is_default=is_default,
            )
        return JsonResponse({
            "success": True, "imported": len(cleaned_entries), "skipped": skipped, "addresses": _saved_addresses_for(user),
        })
