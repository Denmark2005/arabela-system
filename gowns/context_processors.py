from __future__ import annotations

import re
from datetime import timedelta

from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.functional import SimpleLazyObject

from accounts import terms
from gowns import catalog_memory, deposit, gcash_numbers, late_fee
from accounts.models import CustomerMessage, UserProfile
from gowns.models import (
    CustomCategory, Gown, SiteSettings, custom_categories, group_gowns_by_name, hidden_category_names, pick_representative_gown,
    size_codes_of,
)
from gowns.covers import cover_for, owner_cover_urls
from gowns.photos import GRID_WIDTH, sized
from reservations import gateway
from reservations.models import Reservation, ReservationItem

_PRICE_RE = re.compile(r"[^\d]")

# The retired placeholder catalog's 8 demo slugs. The catalog itself is gone -- these
# survive ONLY so Gown.save() can keep refusing to hand a real gown one of these exact
# slugs (gowns/models.py), which would otherwise change the URL of any gown whose name
# happens to slugify to one of them.
_SLUG_ORDER = (
    "valencia-lace",
    "archive-satin",
    "florence-organza",
    "modernist-crepe",
    "opulence-pearl",
    "heritage-lace",
    "city-reception",
    "lumiere-silk",
)

_FALLBACK_IMG = (
    "https://lh3.googleusercontent.com/aida-public/"
    "AB6AXuDWwrpy8uS-dW3ZxUAzQRBag3p7bHigf95fvt9Qjq3GKrti53LrtFjCIU8hTk7NSu9Rcb56irXvF6VDm6k3QIv3PuwuatCEzUgKwt7OHD3rZc-Zlb7Ulhq3t6_MksIn2empBq_1O7rGoADAHQKDmz6jjTC-tJshsyApRfU_GsEP-b9g1RrBtelVWDnun2znYC7jER7ZFsCROeSDV_720shVeiCzDRohzWaPR-xAqaZJmFH_3ixXmZFbhQF0kUWvPu61-8C9RIKmXiA"
)

# Canonical list of real rental categories, in the same order as
# gowns.models.Gown.Category -- the single source of truth for every
# collection list on the customer side (nav dropdown, mobile drawer, search
# sidebar, explore drawer, collections grid). Adding/renaming a category only
# ever needs to happen here.
_CATEGORIES = (
    {"key": "wedding", "url_name": "collection_wedding", "label": "Wedding Gown"},
    {"key": "evening-gown", "url_name": "collection_evening_gown", "label": "Evening Gown"},
    {"key": "long-gown", "url_name": "collection_long_gown", "label": "Long Gown"},
    {"key": "luxury-gown", "url_name": "collection_luxury_gown", "label": "Luxury Gown"},
    {"key": "mother-gown", "url_name": "collection_mother_gown", "label": "Mother Gown"},
    {"key": "suit", "url_name": "collection_suit", "label": "Suit"},
    {"key": "filipiniana", "url_name": "collection_filipiniana", "label": "Filipiniana"},
    {"key": "guest-gown", "url_name": "collection_guest_gown", "label": "Guest Gown"},
    {"key": "dresses", "url_name": "collection_dresses", "label": "Dresses"},
    {"key": "kids-gown", "url_name": "collection_kids_gown", "label": "Kids Gown"},
    {"key": "barong", "url_name": "collection_barong", "label": "Barong"},
    {"key": "ball-gown-tulle", "url_name": "collection_ball_gown_tulle", "label": "Ball Gown Tulle"},
    {"key": "bridesmaid-dresses", "url_name": "collection_bridesmaid_dresses", "label": "Bridesmaid Dresses"},
)

# A category that was renamed keeps its old address working: old key -> current key. Ball Gown became
# Evening Gown; links, bookmarks and shopping bags saved before the rename still point at /collections/ball-gown/.
# The old key is also never available to a category the owner adds (see gown_category_create_view).
_RENAMED_COLLECTION_KEYS = {"ball-gown": "evening-gown"}

# Categories the owner added from the admin (gowns.models.CustomCategory) share ONE routed
# page, /collections/<slug>/, so they have no url_name of their own: category_url() builds the
# link from the key instead.
# The two categories cut for men; everything else built in is women's. The owner picks
# for the categories they add (CustomCategory.audience).
_MEN_KEYS = frozenset({"suit", "barong"})


def all_categories() -> list[dict]:
    """The built-in categories followed by the owner's own, as registry-style rows
    ({"key", "url_name", "label"}, plus "custom": True for the owner's). Everything that
    lists categories for customers reads this, so a category added in the admin shows up
    in the nav, search, explore drawer, All page and the AI helper without code changes."""
    hidden = hidden_category_names()  # built-ins the owner removed
    rows = [
        {**row, "audience": "men" if row["key"] in _MEN_KEYS else "women"}
        for row in _CATEGORIES if row["label"] not in hidden
    ]
    for category in custom_categories():
        rows.append({
            "key": category.slug, "url_name": "collection_custom", "label": category.name,
            "custom": True, "audience": category.audience,
        })
    return rows


def category_url(row: dict) -> str:
    if row.get("custom"):
        return reverse("gowns:collection_custom", kwargs={"key": row["key"]})
    return reverse(f"gowns:{row['url_name']}")


def continue_shopping_links() -> dict[str, str]:
    """Category key -> its page address, for every category that exists right now (the owner's own ones too, none the owner removed).

    The selection page's "Continue Shopping" reads it: it goes back to the category of the gown added last. A shopping bag saved before
    Ball Gown became Evening Gown still carries the old key, so that key leads to the new page. A key that is not here (a removed
    category, a bag row with no category) makes the page use the All page instead."""
    links = {row["key"]: category_url(row) for row in all_categories()}
    for old_key, new_key in _RENAMED_COLLECTION_KEYS.items():
        if new_key in links:
            links[old_key] = links[new_key]
    return links


# "All" is a synthetic first row (not a real category) prepended wherever the
# full collection list is shown (nav dropdown, search sidebar, explore drawer).
_ALL_ROW = {"key": "all", "url_name": "collection_all", "label": "All"}


def _peso_to_number(value: str) -> int:
    if not value:
        return 0
    cleaned = _PRICE_RE.sub("", str(value))
    try:
        return int(cleaned)
    except ValueError:
        return 0


def _build_search_catalog(categories: list[dict] | None = None) -> list[dict]:
    """Every real, bookable PRODUCT -- the only thing search is allowed to offer.
    Grouped by name (gowns.models.group_gowns_by_name), so a product with several
    physical units appears once, not once per unit -- the same rule the collection
    grid and "You may also like" already follow.

    Previously this was 11 categories x 8 fixed placeholder products, so search could
    return items that did not exist and were not orderable. It is now driven entirely
    by Gown rows. Out-of-Stock gowns are left out for the same reason the collection
    grid hides them: they cannot be booked, so offering them wastes a click."""
    label_to_key = {category["label"]: category["key"] for category in (all_categories() if categories is None else categories)}
    by_category: dict[str, list] = {}
    for gown in (
        Gown.objects.exclude(status=Gown.Status.OUT_OF_STOCK)
        .order_by("category", "color_code", "gown_id")
    ):
        by_category.setdefault(gown.category, []).append(gown)

    items: list[dict] = []
    for category_label, units in by_category.items():
        collection_key = label_to_key.get(category_label)
        if collection_key is None:
            # A category no longer in the registry has no collection page to link
            # to -- skip its gowns rather than build a URL that would 404.
            continue
        for group in group_gowns_by_name(units):
            rep = pick_representative_gown(group)
            items.append(
                {
                    "collection_key": collection_key,
                    "collection_label": category_label,
                    "slug": rep.slug,
                    "title": rep.name,
                    "price_label": f"₱{rep.rental_price:,.0f}",
                    "price": int(rep.rental_price),
                    "image": sized(rep.photo_url, GRID_WIDTH) or _FALLBACK_IMG,
                    "url": reverse(
                        "gowns:product_detail",
                        kwargs={"collection": collection_key, "slug": rep.slug},
                    ),
                    # The sizes this product's units come in (S, M, L, XL, XXL, FREE) -- the bag's quick-add uses it to fill in
                    # the only size, and the bag / selection / checkout use it to ask for one when there are several.
                    "sizes": size_codes_of(group),
                }
            )
    return items


def _page_search_catalog(categories: list[dict]) -> list[dict]:
    """The search list for a customer page: the one kept in memory for a short while (gowns/catalog_memory.py) while it is still right for these
    categories, else built from the database."""
    return catalog_memory.remembered(tuple((row["key"], row["label"]) for row in categories), lambda: _build_search_catalog(categories))


def _collections_meta(categories: list[dict] | None = None) -> list[dict]:
    return [
        {
            "key": row["key"],
            "label": row["label"],
            "url_name": row["url_name"],
            "url": category_url(row),
            # 'women' / 'men' decides which collection page lists it ('' for the "All" row).
            "audience": row.get("audience", ""),
        }
        for row in [_ALL_ROW, *(categories if categories is not None else all_categories())]
    ]


# The four category tiles the home page shows, in this order (each one only while that category exists).
HOME_TILE_KEYS = ("long-gown", "filipiniana", "evening-gown", "suit")


def _category_tile_lists(collections_meta: list[dict]):
    """(all tiles, home tiles) as lazy lists: a tile is a category row plus its `cover` (see gowns.covers).

    Lazy on purpose -- only the pages that draw category tiles (Rentals, Women's, Men's, home) ever read
    them, so every other page costs nothing, and the owner's pictures are read once for all of them. They
    are NOT part of search_overlay_collections_meta because every page serialises that list to JSON."""
    built: list[list[dict]] = []

    def tiles() -> list[dict]:
        if not built:
            owner_urls = owner_cover_urls()
            built.append([
                {**row, "cover": cover_for(row["key"], owner_urls)}
                for row in collections_meta if row["key"] != _ALL_ROW["key"]
            ])
        return built[0]

    def home_tiles() -> list[dict]:
        by_key = {tile["key"]: tile for tile in tiles()}
        return [by_key[key] for key in HOME_TILE_KEYS if key in by_key]

    return SimpleLazyObject(tiles), SimpleLazyObject(home_tiles)


def _admin_page(request) -> bool:
    """True while a page of the ADMIN area is being drawn. A mistyped admin address (nothing was found, so no view ran) still gets the customer
    site's "not found" page, which is drawn with everything, so it is not counted here."""
    from arabela_system.middleware import is_admin_area
    return is_admin_area(request.path) and getattr(request, "resolver_match", None) is not None


def featured_search_items(request):
    """
    Items for the search overlay "Featured" section.

    The admin pages have no search overlay, category menu or category tiles (they have their own search), and building this list reads every gown
    from the database, so they are given nothing.

    Notes:
    - This project renders product detail pages via `gowns.views.product_detail`
      using a (collection, slug) URL, not a database-backed Product model.
    - We keep this list small and stable to avoid altering UI layout.
    """
    if _admin_page(request):
        return {}
    categories = all_categories()  # once per request, shared by the catalog, the menu and the home page
    catalog = _page_search_catalog(categories)
    # "Featured" is simply the first few real gowns -- it used to be four invented
    # "<Category> One" entries that led to products nobody could actually rent.
    featured = catalog[:4]
    collections_meta = _collections_meta(categories)
    category_tiles, home_category_tiles = _category_tile_lists(collections_meta)

    return {
        "featured_search_items": featured,
        "search_overlay_catalog": catalog,
        # Just the sizes each product comes in: the checkout page hides the search overlay (and with it the catalog above), but still has
        # to tell a gown that needs a size from one that doesn't. See static/js/reservation-flow.js arabelaSizesOf.
        "gown_sizes": [{"slug": row["slug"], "collection_key": row["collection_key"], "sizes": row["sizes"]} for row in catalog],
        "search_overlay_collections_meta": collections_meta,
        "category_tiles": category_tiles,
        "home_category_tiles": home_category_tiles,
        # Which categories exist right now -- the home page's Wedding band checks it, so a category
        # the owner removed never leaves a link to a page that is gone. (The home page's four category
        # tiles come from home_category_tiles above, which only lists categories that still exist.)
        "site_category_keys": [category["key"] for category in categories],
    }


def reservations_with_news_count(user):
    """
    How many of this customer's active reservation items are new or changed (created,
    or had their stage/dates edited by staff) since they last opened their Reservations
    page. Dismissible like the Messages badge -- clears the moment they visit
    /reservations/ (`gowns.views.orders` stamps `UserProfile.reservations_last_seen_at`),
    and comes back the next time something about an active booking changes.

    The ONE place this is counted: the badge drawn into each page (the context processor
    below) and the live badge endpoint (`gowns.views.notification_badges`) both call it,
    so the number on a page that stays open can never differ from a fresh load.
    """
    active_items = (
        ReservationItem.objects
        .filter(reservation__customer=user)
        .exclude(stage__in=ReservationItem.FINISHED_STAGES)
        .exclude(reservation__status__in=[Reservation.Status.REJECTED, Reservation.Status.CANCELLED])
    )

    profile = UserProfile.objects.filter(user=user).first()
    last_seen = profile.reservations_last_seen_at if profile else None
    if last_seen:
        active_items = active_items.filter(updated_at__gt=last_seen)

    return active_items.count()


def unread_messages_total(user):
    """How many messages from staff this customer hasn't opened the Messages page to see
    yet -- shared by the page badge and the live badge endpoint, like the count above."""
    return CustomerMessage.objects.filter(recipient=user, is_read=False).count()


def active_reservations_count(request):
    """Badge count for the Reservations nav row -- see reservations_with_news_count. (Not for the admin pages: no admin page shows it.)"""
    if _admin_page(request) or not request.user.is_authenticated:
        return {"active_reservations_count": 0}
    return {"active_reservations_count": reservations_with_news_count(request.user)}


def terms_gate(request):
    """terms_needed: a signed-in CUSTOMER who has not agreed to the current Terms and Conditions yet (base.html then includes the pop-up).
    Nothing for visitors, staff or the admin area, and no database query for them."""
    from arabela_system.middleware import is_admin_area
    user = getattr(request, "user", None)
    if is_admin_area(request.path):
        return {}
    if not terms.applies_to(user):
        return {"terms_label": terms.label()}            # the Terms page says which version it shows, to everyone (no database query)
    return {"terms_needed": not terms.has_accepted(user), "terms_label": terms.label()}


def unread_messages_count(request):
    """Badge count for the Messages nav link -- see unread_messages_total. (Not for the admin pages: no admin page shows it.)"""
    if _admin_page(request) or not request.user.is_authenticated:
        return {"unread_messages_count": 0}
    return {"unread_messages_count": unread_messages_total(request.user)}


def _phone_tel_href(phone: str) -> str:
    p = (phone or "").strip()
    if not p:
        return ""
    if p.startswith("+"):
        return "tel:" + p.replace(" ", "")
    digits = p.replace(" ", "").replace("-", "")
    if digits.startswith("0"):
        return "tel:+63" + digits[1:]
    return "tel:" + digits


def _holder_name(shop):
    """The name of the staff account that holds the manager's GCash ('' for none), looked up only when a page actually prints it."""
    from accounts.roles import staff_display_name
    holder = shop.manager_gcash_holder
    return staff_display_name(holder) if holder is not None else ""


def site_settings(request):
    """Business contact info shown on the public site (footer, Contact page) and
    edited from the admin Edit Profile page -- one row, one source of truth."""
    s = SiteSettings.load()
    active_gcash = gcash_numbers.active_details(s)
    deposit_per_gown = deposit.clean(s.security_deposit_per_gown) or deposit.DEFAULT_PER_GOWN
    late_fee_cleaned = late_fee.clean(s.late_fee_per_day)
    late_fee_per_day = late_fee_cleaned if late_fee_cleaned is not None else late_fee.DEFAULT_PER_DAY
    address_line = " ".join(
        p for p in [s.shop_street, s.shop_city, s.shop_country, s.shop_postal_code] if p
    )
    return {
        "site_facebook_url": s.facebook_url,
        "site_phone": s.phone,
        "site_phone_tel": _phone_tel_href(s.phone),
        "site_shop_street": s.shop_street,
        "site_shop_city": s.shop_city,
        "site_shop_country": s.shop_country,
        "site_shop_postal_code": s.shop_postal_code,
        # Where customers pay the security deposit (see the checkout's GCash window): the ACTIVE one of the shop's two GCash accounts.
        "site_gcash_name": active_gcash["name"],
        "site_gcash_number": active_gcash["number"],
        "site_gcash_qr_url": active_gcash["qr_url"],
        "site_gcash_active": gcash_numbers.active_account(s),
        # Both accounts as saved, for the owner's Edit Profile card and the staff's "Payments go to" note.
        "site_gcash_owner": gcash_numbers.account_details(gcash_numbers.OWNER, s),
        "site_gcash_manager": gcash_numbers.account_details(gcash_numbers.MANAGER, s),
        "site_gcash_manager_holder_id": s.manager_gcash_holder_id or "",
        "site_gcash_manager_holder_name": SimpleLazyObject(lambda: _holder_name(s)),
        "site_shop_address_line": address_line,
        "site_shop_address_text": ", ".join(                          # as people read it (the Terms' "The shop" block)
            p for p in [s.shop_street, s.shop_city, s.shop_country, s.shop_postal_code] if p
        ),
        # The security deposit per gown the owner set (gowns/deposit.py): the pages' scripts and the FAQ / How It Works / Terms wording
        # all read these, so changing the setting changes every place at once.
        "site_deposit_per_gown": deposit_per_gown,
        "site_deposit_min_per_gown": deposit.MIN_PER_GOWN,           # the owner can raise the deposit, never set it below this
        "site_deposit_max_per_gown": deposit.MAX_PER_GOWN,
        "site_late_fee_per_day": late_fee_per_day,
        "site_late_fee_php": f"Php {late_fee_per_day:,}.00",         # the extra-day / late fee per gown per day, as the Terms and FAQ write it
        "site_late_fee_php_short": f"Php {late_fee_per_day:,}",           # the same, short, for the pop-up's summary
        # The worked example the Terms and FAQ give (4 extra days on one gown), in the owner's own amounts.
        "site_extra_example": {"days": 4, "fee": f"Php {late_fee_per_day * 4:,}.00", "deposit": deposit.php_text(deposit_per_gown),
                               "back": deposit.php_text(max(deposit_per_gown - late_fee_per_day * 4, 0))},
        # True while the checkout pays through PayMongo (a key is set): the pages that explain how to pay say so (How it works, FAQs, the product page).
        "paymongo_enabled": gateway.enabled(),
        "payment_provider_label": gateway.label(),                 # "Xendit" or "PayMongo": the pages that explain how to pay name the service
        "site_deposit_php": deposit.php_text(deposit_per_gown),
        "site_deposit_php_short": deposit.php_short(deposit_per_gown),
    }


# --- Reservation hold (the 20-minute checkout window) -------------------------
# A hold starts when the customer opens the reservation page and ends when they
# submit. It lives in the session rather than on a Reservation row because
# nothing has been submitted yet -- and unlike localStorage, the customer can't
# extend it by editing browser storage.

RESERVATION_HOLD_SESSION_KEY = "reservation_hold_until"
RESERVATION_HOLD_MINUTES = 20


def get_reservation_hold_deadline(request):
    """The current hold's deadline, or None if there is no live hold."""
    raw = request.session.get(RESERVATION_HOLD_SESSION_KEY)
    if not raw:
        return None
    parsed = parse_datetime(raw)
    if parsed is None:
        # Corrupt/hand-edited value -- treat as no hold.
        return None
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.get_default_timezone())
    return parsed if parsed > timezone.now() else None


def start_reservation_hold(request):
    """Begin a hold, or leave an already-running one alone.

    Re-entering the reservation page must NOT restart the clock, otherwise the
    countdown means nothing -- a customer could sit on it forever by refreshing.
    """
    if not request.user.is_authenticated:
        return None
    existing = get_reservation_hold_deadline(request)
    if existing:
        return existing
    deadline = timezone.now() + timedelta(minutes=RESERVATION_HOLD_MINUTES)
    request.session[RESERVATION_HOLD_SESSION_KEY] = deadline.isoformat()
    return deadline


def clear_reservation_hold(request):
    """End the hold (the reservation was submitted, or it expired)."""
    if request.session.pop(RESERVATION_HOLD_SESSION_KEY, None) is not None:
        request.session.modified = True


def expire_reservation_hold_if_lapsed(request):
    """Retire a hold whose 20 minutes ran out, counting it as abandoned.

    Letting the countdown lapse has to count the same as pressing Cancel --
    otherwise the limit is dodged by simply closing the tab. Popping the session
    key makes this naturally idempotent: it can only fire once per hold, however
    many pages the customer then loads.

    Accepted limitation: a customer who never comes back is never counted (there
    is no background job). That errs on the lenient side, which is the right way
    for this to fail.
    """
    raw = request.session.get(RESERVATION_HOLD_SESSION_KEY)
    if not raw:
        return
    if get_reservation_hold_deadline(request):
        return  # still live
    clear_reservation_hold(request)
    # A customer who PAID on PayMongo's page and never came back to this site has not abandoned anything: their booking exists (or the money went back).
    from reservations.models import PaymentAttempt
    if PaymentAttempt.objects.filter(
            customer=request.user, status__in=(PaymentAttempt.Status.PAID, PaymentAttempt.Status.BOOKED, PaymentAttempt.Status.REFUNDED),
            date_change__isnull=True, paid_at__gte=timezone.now() - timedelta(hours=2)).exists():
        return
    from accounts.services import record_abandoned_hold

    record_abandoned_hold(request.user)


def _paid_during_this_hold(request, deadline):
    """True when this customer's money came in (booked, being booked, sent back, or with the shop to check) after the running hold began."""
    from reservations.models import PaymentAttempt
    began = deadline - timedelta(minutes=RESERVATION_HOLD_MINUTES)
    S = PaymentAttempt.Status
    return PaymentAttempt.objects.filter(
        customer=request.user, status__in=(S.PAID, S.BOOKED, S.REFUNDED, S.FLAGGED, S.HANDLED), date_change__isnull=True, paid_at__gte=began).exists()


def reservation_hold(request):
    """Feeds the site-wide countdown banner in base.html.

    An elapsed deadline reads as 'no hold' and is retired here, so a stale
    session value self-heals on the next page load without a cleanup job.
    """
    if not getattr(request, "user", None) or not request.user.is_authenticated:
        return {"reservation_hold_until": "", "reservation_hold_seconds": 0}
    expire_reservation_hold_if_lapsed(request)
    deadline = get_reservation_hold_deadline(request)
    if not deadline:
        return {"reservation_hold_until": "", "reservation_hold_seconds": 0}
    if _paid_during_this_hold(request, deadline):
        # The customer paid on the payment page during this hold (and may never have come back to the return page, for example after closing the tab):
        # the checkout is over, so the "Your selection is held" bar must not keep offering to pay.
        clear_reservation_hold(request)
        return {"reservation_hold_until": "", "reservation_hold_seconds": 0}
    # Seconds-remaining is what the countdown actually anchors to: a wrong clock
    # on the customer's device would otherwise show a bogus (or already-expired)
    # timer even though the server-side hold is perfectly valid.
    remaining = int((deadline - timezone.now()).total_seconds())
    return {
        "reservation_hold_until": deadline.isoformat(),
        "reservation_hold_seconds": max(remaining, 0),
    }
