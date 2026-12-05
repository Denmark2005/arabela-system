"""The admin side of ID verification (the work itself is reservations/identity.py):

OWNER ONLY -- the ID Checks page, the pictures, the decision on a check Didit sent for review, and the on/off switch:
  * GET  id-checks/                          the page: checks needing a decision, and every check
  * GET  api/id-checks/<pk>/open/            opens one check for the owner and hands out five-minute links to its pictures (written to the Audit Log)
  * GET  api/id-checks/photo/<token>/        one picture (owner's session AND the link's own signature must agree; never cached)
  * POST api/id-checks/<pk>/decide/          approve / decline a check waiting for review
  * POST api/id-checks/<pk>/delete-photos/   delete the pictures now
  * POST api/id-checks/<pk>/retry-photos/    copy the pictures again from Didit
  * POST api/id-setting/                     "Require a valid ID before booking" (on / off)
ANY SIGNED-IN STAFF -- the walk-in ID row of New Booking:
  * POST api/bookings/id/start/              a QR code for the customer's own phone
  * POST api/bookings/id/counter/            "I checked the original ID at the counter": the front (and back) picture, the customer's agreement, saved all or nothing
  * GET  api/bookings/id/<token>/status/     what the screen shows for that QR code
  * POST api/bookings/id/<token>/cancel/     close the QR code
  * POST api/bookings/id/<token>/discard/    "Check again" on a counter check no booking uses: it is deleted at once, with its pictures

Staff never see a picture again once it is saved. A picture is opened only through the owner's session and a signed link good for five minutes, and every opening is in the Audit Log."""
import json
import logging

from django.core.paginator import Paginator
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from accounts.audit import audited
from arabela_admin import audit_describe
from arabela_admin.views import _is_admin_staff, _is_owner, _require_owner, _staff_display_name
from gowns import online_checkout, walkin_payment
from gowns.models import SiteSettings
from accounts import rate_limit
from reservations import didit, identity, identity_photos
from reservations.models import IdentityCheck, IdentityPhoto

from . import identity_lists as lists
from . import payments_lists as shared

logger = logging.getLogger(__name__)
S = IdentityCheck.Status
LIST_LIMIT = 300


def _json_body(request):
    try:
        data = json.loads(request.body or b"{}")
    except (ValueError, UnicodeDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _error(exc):
    return JsonResponse({"error": exc.message, **exc.extra}, status=exc.status)


def _unauthorized():
    return JsonResponse({"error": "Unauthorized"}, status=401)


def _owner_only_json(request):
    """None for the signed-in owner; else the refusal (401 for nobody signed in, 403 for staff who are not the owner)."""
    if not _is_admin_staff(request):
        return _unauthorized()
    if not _is_owner(request):
        return JsonResponse({"error": "Only the owner can do that."}, status=403)
    return None


def _who(check):
    """The name to show for a check (reservations/identity.py: the customer's profile name, else the name typed at the shop)."""
    return identity.who(check)


def _clock(moment):
    if not moment:
        return ""
    local = timezone.localtime(moment)
    return f"{local:%I:%M %p}".lstrip("0")


def _day(moment):
    if not moment:
        return ""
    local = timezone.localtime(moment)
    return f"{local:%b} {local.day}, {local.year}"


# Didit's TEST mode (a sandbox key) sends SAMPLE data for the name and the kind of ID whatever is scanned (a Philippine National ID comes back as a Brazilian passport), so
# comparing them with what the customer gave only shows false warnings. They are compared (and shown) once a real key is used.
TEST_MODE_COMPARE_NOTE = "Not compared (Didit's test mode sends sample names and kinds of ID)"


def _row(check):
    kind, words = check.badge
    bookings = [r.reference_code for r in check.reservations.all()][:3]
    flags = []
    if not didit.is_test():
        if check.name_check == "differs":
            flags.append("The name on the ID differs from the name given")
        if check.type_check == "differs":
            flags.append("The ID scanned is not the kind the customer chose")
    return {
        "id": check.pk, "who": _who(check), "phone": check.subject_phone or "", "email": check.customer.email if check.customer_id else "",
        "source": check.get_source_display(), "idType": check.get_id_type_display(), "status": check.status, "kind": kind, "words": words,
        "when": _day(check.decided_at or check.created_at), "bookings": bookings, "flags": flags, "reasons": list(check.reasons or []),
        "photos": check.photos_state, "hasPhotos": check.photos_state == "stored",
        "needsReview": check.status == S.REVIEW,
        "decidedBy": _staff_display_name(check.decided_by) if check.decided_by_id and check.decision_source in ("owner", "counter") else "",
        "note": check.note,
    }


# ---------------------------------------------------------------- the owner's page
def _valid_words(check, now):
    """(the line under a check's date, its tone): how long it counts, how long it has waited, or what the customer can do."""
    if check.status == S.APPROVED:
        if check.expires_at and check.expires_at > now:
            days = (check.expires_at - now).days
            if days <= lists.SOON_DAYS:
                return f"Valid until {_day(check.expires_at)} ({shared.plural(days, 'day')} left)", "soon"
            return f"Valid until {_day(check.expires_at)}", ""
        return (f"Ended {_day(check.expires_at)}" if check.expires_at else "Ended"), "ended"
    if check.status == S.REVIEW:
        return f"Waiting for you for {lists.ago(check.created_at, now)}", "hot"
    if check.status == S.PENDING:
        return "The customer has not finished yet", ""
    if check.status == S.DECLINED:
        return "The customer can try again", ""
    return "Not finished", ""


def _list_row(check, now):
    """One line of the list: the facts of `_row` plus what the list adds (how long it counts, what happens to the pictures)."""
    row = _row(check)
    row["validWords"], row["validTone"] = _valid_words(check, now)
    row["keepWords"] = identity.photos_keep_words(check, now)
    row["bookingCount"] = len(row["bookings"])
    return row


def _hidden(vals, defaults, leave_out):
    """The filters a form carries along as hidden fields (every one but the field(s) the form itself is for)."""
    return [(name, value) for name, value in vals.items() if name not in leave_out and value not in ("", None) and value != defaults.get(name)]


def _dates_buttons(vals, defaults, start, end):
    """(which Dates button is on, the ready-made addresses of All / Today / This month)."""
    days = shared.quick_dates()
    return shared.date_pick(start, end), [
        {"key": "all", "label": "All", "url": shared.link(vals, defaults, **{"from": "", "to": ""})},
        {"key": "today", "label": "Today", "url": shared.link(vals, defaults, **{"from": days["today"], "to": days["today"]})},
        {"key": "month", "label": "This month", "url": shared.link(vals, defaults, **{"from": days["month_start"], "to": days["month_end"]})},
    ]


def _context(params):
    """Everything the list part of the page draws (cards, buttons, list, pages), worked out from ONE set of filters."""
    f = lists.read_filters(params)
    now = timezone.now()
    vals, defaults = lists.values(f), lists.DEFAULTS
    number = lists.counts(f, now)
    found = lists.ordered(lists.rows(f, now)).select_related("customer__profile", "decided_by").prefetch_related("reservations__items")
    page = Paginator(found, lists.PER_PAGE).get_page(params.get("page"))
    checks = [_list_row(check, now) for check in page]
    link = lambda **changes: shared.link(vals, defaults, **changes)           # noqa: E731 -- a button's address: these filters with a change
    status, how = number["status"], number["how"]
    pick, dates = _dates_buttons(vals, defaults, f.start, f.end)
    oldest = number["oldest_review"]
    cards = [
        {"key": "review", "label": "Needs your review", "n": status["review"], "on": f.status == "review", "hot": bool(status["review"]),
         "note": f"The longest has waited {lists.ago(oldest, now)}" if oldest else "Nothing is waiting for you",
         "url": link(status="all" if f.status == "review" else "review"), "title": "Show the checks the verification service could not decide by itself"},
        {"key": "verified", "label": "Verified", "n": status["verified"], "on": f.status == "verified",
         "note": (f"{number['ending_soon']} end within {lists.SOON_DAYS} days" if number["ending_soon"] else "Each counts for 12 months"),
         "url": link(status="all" if f.status == "verified" else "verified"), "title": "Show the IDs that are verified and still count"},
        {"key": "checking", "label": "Being checked", "n": status["checking"], "on": f.status == "checking",
         "note": "A scan is open or has not finished" if status["checking"] else "No scan is open",
         "url": link(status="all" if f.status == "checking" else "checking"), "title": "Show the scans that are still open"},
    ]
    chips = [{"key": "all", "label": "All", "n": status["all"], "on": f.status == "all", "url": link(status="all")},
             {"key": "review", "label": "Needs review", "n": status["review"], "on": f.status == "review", "url": link(status="review"), "hot": bool(status["review"])},
             {"key": "verified", "label": "Verified", "n": status["verified"], "on": f.status == "verified", "url": link(status="verified"), "dot": "ar-dot--confirmed"},
             {"key": "checking", "label": "Being checked", "n": status["checking"], "on": f.status == "checking", "url": link(status="checking"), "dot": "ar-dot--active"}]
    for key, label, dot in (("declined", "Declined", "ar-dot--missed"), ("unfinished", "Not finished", "ar-dot--done"), ("expired", "Expired", "ar-dot--overdue")):
        if status[key] or f.status == key:
            chips.append({"key": key, "label": label, "n": status[key], "on": f.status == key, "url": link(status=key), "dot": dot})
    hows = [{"key": "all", "label": "All", "n": how["all"], "on": f.how == "all", "url": link(how="all")}]
    for key, label in (("online", "Online"), ("walkin", "Walk-in QR"), ("counter", "At the counter")):
        hows.append({"key": key, "label": label, "n": how[key], "on": f.how == key, "url": link(how=key)})
    labels = dict(IdentityCheck.IdType.choices)
    in_use = set(IdentityCheck.objects.values_list("id_type", flat=True).distinct())
    kinds = [(value, labels[value]) for value in identity.COUNTER_KINDS] + [(value, label) for value, label in IdentityCheck.IdType.choices if value in in_use and value not in identity.COUNTER_KINDS]
    total = page.paginator.count
    return {
        "f": f, "checks": checks, "cards": cards, "status_chips": chips, "how_chips": hows, "kind_options": kinds,
        "date_buttons": dates, "date_pick": pick, "date_error": f.problem,
        "hidden_search": _hidden(vals, defaults, ("q",)), "hidden_kind": _hidden(vals, defaults, ("kind",)), "hidden_range": _hidden(vals, defaults, ("from", "to")),
        "summary": lists.summary(f, total), "total": total, "pager": page,
        "filtered": any(value not in ("", None) and value != defaults.get(name) for name, value in vals.items()),
        "nothing_at_all": not IdentityCheck.objects.exists(),
        "review_clear": f.status == "review" and not (f.q or f.start or f.end or f.how != "all" or f.kind != "all"),         # "Needs review" with nothing in it: good news
        "page_links": {"previous": link(page=page.previous_page_number()) if page.has_previous() else "",
                       "next": link(page=page.next_page_number()) if page.has_next() else ""},
    }


@_require_owner
def id_checks_view(request):
    identity.run_cleanup_if_due()                     # the shop has no scheduler: the daily cleanup rides on the owner's visits
    context = _context(request.GET)
    if request.GET.get("part") == "list":             # a button asked for the list alone: it is put back in the same place, in the page
        return JsonResponse({"html": render_to_string("arabela_admin/partials/idc_region.html", context, request=request)})
    context.update({
        "page": "id-checks", "setting_on": identity.switch_on(), "didit_on": didit.enabled(), "didit_test": didit.is_test(), "valid_days": 365, "keep_days": 30,
        "open_id": request.GET.get("open", ""),
    })
    return render(request, "arabela_admin/id-checks.html", context)


def _photos_words(check, sides):
    """What the window says about the pictures: which sides are kept (a counter check keeps the front, and the back only when staff took it). `sides`: the names kept."""
    if check.photos_state == "stored":
        sides = set(sides)
        return "Front and back kept" if sides == {"Front", "Back"} else ("Front kept" if sides == {"Front"} else "Back kept" if sides == {"Back"} else "None kept")
    return {"failed": "The pictures could not be copied", "pending": "The pictures are being copied", "copying": "The pictures are being copied",
            "deleted": "Deleted"}.get(check.photos_state, "None kept")


@require_http_methods(["GET"])
@never_cache
@audited("id.open", "Customers", audit_describe.id_open)
def id_check_open_view(request, pk):
    """Opens one check for the owner: its facts, and nothing from the ID itself. The pictures are NOT handed out here: they come only when the owner presses "Show the ID
    pictures" (id_check_pictures_view), which is the moment they are seen and the one the Audit Log marks as sensitive."""
    refused = _owner_only_json(request)
    if refused:
        return refused
    check = (IdentityCheck.objects.select_related("customer__profile", "decided_by", "staff").prefetch_related("reservations__items", "photos").filter(pk=pk).first())
    if check is None:
        return JsonResponse({"error": "That ID check was not found. Please refresh the page."}, status=404)
    now = timezone.now()
    sides = [photo.get_side_display() for photo in sorted(check.photos.all(), key=lambda p: 0 if p.side == IdentityPhoto.Side.FRONT else 1)]
    data = _row(check)
    waiting = IdentityCheck.objects.filter(status=S.REVIEW).exclude(pk=check.pk)
    data.update({
        "success": True, "verifiedAt": _day(check.verified_at), "until": _day(check.expires_at),
        "decisionSource": check.get_decision_source_display() if check.decision_source else "", "staff": _staff_display_name(check.staff) if check.staff_id else "",
        "canDecide": check.status == S.REVIEW, "canDelete": bool(sides),
        "canRetry": check.photos_state in ("failed", "pending") and check.status in (S.APPROVED, S.DECLINED, S.REVIEW) and bool(check.session_id),
        "photosWords": _photos_words(check, sides), "keepWords": identity.photos_keep_words(check, now),
        "picturesCount": len(sides), "picturesUrl": reverse("arabela_admin:id_check_pictures", args=[check.pk]),
        "validWords": _valid_words(check, now)[0],
        "nextReview": waiting.order_by("created_at", "id").values_list("pk", flat=True).first() or 0, "othersWaiting": waiting.count(),
        "name": check.subject_name,
        "nameWords": "" if didit.is_test() else {"match": "Matches the name given", "differs": "Differs from the name given"}.get(check.name_check, ""),
        "typeWords": "" if didit.is_test() else {"match": "The kind the customer chose", "differs": "Not the kind the customer chose"}.get(check.type_check, ""),
        "compareNote": TEST_MODE_COMPARE_NOTE if didit.is_test() and (check.name_check or check.type_check) else "",
    })
    return JsonResponse(data)


@require_http_methods(["GET"])
@never_cache
@audited("id.view", "Customers", audit_describe.id_view, sensitive=True)
def id_check_pictures_view(request, pk):
    """The pictures of one check, as five-minute links: the owner pressed "Show the ID pictures". This is the moment a picture is SEEN, so this is what the Audit Log
    records as sensitive. Only the owner; each link is signed for the owner and the picture."""
    refused = _owner_only_json(request)
    if refused:
        return refused
    check = IdentityCheck.objects.prefetch_related("photos").filter(pk=pk).first()
    if check is None:
        return JsonResponse({"error": "That ID check was not found. Please refresh the page."}, status=404)
    photos = [{"side": photo.get_side_display(), "url": reverse("arabela_admin:id_photo", args=[identity_photos.view_token(request.user.pk, photo.pk)])}
              for photo in sorted(check.photos.all(), key=lambda p: 0 if p.side == IdentityPhoto.Side.FRONT else 1)]           # the front first, then the back
    return JsonResponse({"success": True, "photosList": photos})


@require_http_methods(["GET"])
def id_photo_view(request, token):
    """One picture. Needs the owner's own session AND a link signed for that owner and that picture a few minutes ago. Never cached, never indexed."""
    if not _is_admin_staff(request) or not _is_owner(request):
        return HttpResponse(status=403)
    parsed = identity_photos.read_view_token(token)
    if parsed is None or parsed[1] != request.user.pk:
        return HttpResponse(status=403)
    photo = IdentityPhoto.objects.filter(pk=parsed[0]).first()
    if photo is None:
        return HttpResponse(status=404)
    try:
        data = identity_photos.read_photo(photo)
    except Exception:       # noqa: BLE001 -- a missing file is a 404, never a crash page
        logger.warning("An ID picture could not be read (check %s)", photo.id_check_id)
        return HttpResponse(status=404)
    response = HttpResponse(data, content_type="image/jpeg")
    response["Cache-Control"] = "private, no-store, max-age=0"
    response["Pragma"] = "no-cache"
    response["X-Content-Type-Options"] = "nosniff"
    response["X-Robots-Tag"] = "noindex, nofollow"
    response["Content-Disposition"] = 'inline; filename="id.jpg"'
    return response


@require_http_methods(["POST"])
@audited("id.decide", "Customers", audit_describe.id_decide, sensitive=True)
def id_check_decide_view(request, pk):
    refused = _owner_only_json(request)
    if refused:
        return refused
    data = _json_body(request)
    if data is None or not isinstance(data.get("approve"), bool):
        return JsonResponse({"error": "Choose Approve or Decline."}, status=400)
    try:
        check = identity.owner_decide(pk, approve=data["approve"], user=request.user, note=data.get("note") or "")
    except identity.IdentityError as exc:
        return _error(exc)
    return JsonResponse({"success": True, "approved": check.status == S.APPROVED, "status": check.status})


@require_http_methods(["POST"])
@audited("id.delete_photos", "Customers", audit_describe.id_delete_photos, sensitive=True)
def id_check_delete_photos_view(request, pk):
    refused = _owner_only_json(request)
    if refused:
        return refused
    check = IdentityCheck.objects.filter(pk=pk).first()
    if check is None:
        return JsonResponse({"error": "That ID check was not found. Please refresh the page."}, status=404)
    deleted = identity_photos.delete_photos(check)
    return JsonResponse({"success": True, "deleted": deleted})


@require_http_methods(["POST"])
@audited("id.retry_photos", "Customers", audit_describe.id_retry_photos)
def id_check_retry_photos_view(request, pk):
    refused = _owner_only_json(request)
    if refused:
        return refused
    check = IdentityCheck.objects.filter(pk=pk).first()
    if check is None:
        return JsonResponse({"error": "That ID check was not found. Please refresh the page."}, status=404)
    if check.photos_state not in ("failed", "pending", "") or check.status not in (S.APPROVED, S.DECLINED, S.REVIEW) or not check.session_id:
        return JsonResponse({"error": "The pictures of this check cannot be copied again."}, status=409)
    kept = identity_photos.copy_photos(check.pk)
    return JsonResponse({"success": True, "kept": bool(kept), "photos": IdentityCheck.objects.get(pk=check.pk).photos_state})


@require_http_methods(["POST"])
@audited("settings.require_id", "Settings", audit_describe.id_setting, sensitive=True, before=audit_describe.before_id_setting)
def id_setting_update_view(request):
    """The owner's switch: a valid ID must be verified before a customer pays online and before a walk-in booking is saved."""
    refused = _owner_only_json(request)
    if refused:
        return refused
    data = _json_body(request)
    if data is None or not isinstance(data.get("require"), bool):
        return JsonResponse({"error": "Invalid request."}, status=400)
    shop = SiteSettings.load()
    shop.require_id_before_payment = data["require"]
    shop.save(update_fields=["require_id_before_payment", "updated_at"])
    return JsonResponse({"success": True, "require": shop.require_id_before_payment})


# ---------------------------------------------------------------- the walk-in ID row (any signed-in staff)
def _callback_for(request):
    def build(token):
        return online_checkout.absolute(request, reverse("gowns:identity_walkin_done", args=[token]))
    return build


@require_http_methods(["POST"])
@audited("id.walkin_start", "Customers", audit_describe.id_walkin_start)
def booking_id_start_view(request):
    """Staff pressed "Scan to verify": a QR code for the customer's own phone (the customer's name and mobile number are asked first: the check is for that customer)."""
    if not _is_admin_staff(request):
        return _unauthorized()
    post = request.POST
    try:
        result = identity.start_walkin(staff=request.user, name=post.get("name"), phone=post.get("phone"), id_type=(post.get("id_type") or "").strip(),
                                       callback_for=_callback_for(request))
    except identity.IdentityError as exc:
        return _error(exc)
    check = IdentityCheck.objects.get(token=result["token"])
    answer = {
        "success": True, **identity.staff_state(check),
        "statusUrl": reverse("arabela_admin:booking_id_status", args=[check.token]), "cancelUrl": reverse("arabela_admin:booking_id_cancel", args=[check.token]),
        "phone": check.subject_phone,
    }
    if result.get("url"):                       # a scan already waiting for the owner has no new page to open
        answer.update(url=result["url"], qr=walkin_payment.qr_image(result["url"]))
    return JsonResponse(answer)


RECENT_LIMIT = (60, 60)                         # "is there an ID for this number?" questions per staff member per minute


@never_cache
@require_http_methods(["GET"])
def booking_id_recent_view(request):
    """New Booking asks this when staff have typed a customer's mobile number: is there an ID check for it that a booking could still use (verified, or waiting for the owner)?
    Answers {found: false}, or the check as the screen shows it plus the name it was made for (so staff can see it is the right person). Nothing about the ID itself."""
    if not _is_admin_staff(request):
        return _unauthorized()
    if not rate_limit.allowed(f"idrecent:{request.user.pk}", *RECENT_LIMIT):
        return JsonResponse({"error": "Too many questions. Please wait a moment."}, status=429)
    check = identity.recent_walkin_check(request.GET.get("phone"))
    if check is None:
        return JsonResponse({"success": True, "found": False})
    answer = {"success": True, "found": True, **identity.staff_state(check), "phone": check.subject_phone, "name": check.subject_name, "when": _clock(check.decided_at or check.created_at),
              "staffName": _staff_display_name(check.staff) if check.staff_id else ""}
    if check.source == IdentityCheck.Source.WALKIN:
        answer["statusUrl"] = reverse("arabela_admin:booking_id_status", args=[check.token])
    answer["decidedBy"] = {"owner": "the owner", "didit": "the verification service", "counter": "staff at the counter"}.get(check.decision_source, "")
    return JsonResponse(answer)


COUNTER_UPLOAD_LIMIT = 2 * identity_photos.UPLOAD_MAX_BYTES + 512 * 1024         # the whole request: two pictures and the few words that go with them
_TICKED = ("1", "true", "on")


@require_http_methods(["POST"])
@audited("id.counter_check", "Customers", audit_describe.id_counter)
def booking_id_counter_view(request):
    """Staff say they looked at the customer's ORIGINAL valid ID at the counter. They must tick that they did, add a picture of the FRONT of it (the back is optional) and tick that
    the customer agreed that the shop keeps it. The check and its pictures are saved together or not at all. Their name and the time are kept."""
    if not _is_admin_staff(request):
        return _unauthorized()
    try:
        length = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        length = 0
    if length > COUNTER_UPLOAD_LIMIT:                       # refused before the body is read
        return JsonResponse({"error": "The pictures are too big. Please take them again or choose smaller photos."}, status=413)
    post = request.POST
    if (post.get("confirmed") or "") not in _TICKED:
        return JsonResponse({"error": "Please tick the box to say you checked the customer's original ID."}, status=400)
    try:
        front = identity_photos.read_upload(request.FILES.get("front"), "front")
        back = identity_photos.read_upload(request.FILES.get("back"), "back")
    except identity_photos.PhotoError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    try:
        check = identity.counter_check(staff=request.user, name=post.get("name"), phone=post.get("phone"), id_type=(post.get("id_type") or "").strip(), note=post.get("note") or "",
                                       front=front, back=back, consent=(post.get("consent") or "") in _TICKED)
    except identity.IdentityError as exc:
        return _error(exc)
    return JsonResponse({"success": True, **identity.staff_state(check), "phone": check.subject_phone, "staffName": _staff_display_name(request.user)})


@require_http_methods(["POST"])
@audited("id.counter_discard", "Customers", audit_describe.id_counter_discard)
def booking_id_discard_view(request, token):
    """Staff press "Check again" on a counter check that no booking uses (they typed the wrong number, or took a poor picture): it is deleted at once, with its pictures.
    Only the member of staff who made it (or the owner) can, and a check a booking already rests on is never touched."""
    if not _is_admin_staff(request):
        return _unauthorized()
    try:
        name = identity.discard_counter_check(token=token, staff=request.user, owner=_is_owner(request))
    except identity.IdentityError as exc:
        return _error(exc)
    return JsonResponse({"success": True, "name": name})


@never_cache
@require_http_methods(["GET"])
def booking_id_status_view(request, token):
    """What the staff screen shows for a QR code: Didit is asked (at most every couple of seconds), never the screen."""
    if not _is_admin_staff(request):
        return _unauthorized()
    check = IdentityCheck.objects.filter(token=token, source=IdentityCheck.Source.WALKIN).first()
    if check is None:
        return JsonResponse({"error": "That ID check was not found."}, status=404)
    check = identity.refresh(check.pk, source="poll") or check
    return JsonResponse({"success": True, **identity.staff_state(check), "phone": check.subject_phone})


@require_http_methods(["POST"])
@audited("id.walkin_cancel", "Customers", audit_describe.id_walkin_cancel)
def booking_id_cancel_view(request, token):
    """Staff close a QR code that is still open (the customer changed their mind, or something was typed wrong). A check that already finished is left as it is."""
    if not _is_admin_staff(request):
        return _unauthorized()
    check = IdentityCheck.objects.filter(token=token, source=IdentityCheck.Source.WALKIN).first()
    if check is None:
        return JsonResponse({"error": "That ID check was not found."}, status=404)
    IdentityCheck.objects.filter(pk=check.pk, status=S.PENDING).update(status=S.CANCELLED, finished_at=timezone.now(), note="Closed by staff.")
    return JsonResponse({"success": True, **identity.staff_state(IdentityCheck.objects.get(pk=check.pk))})
