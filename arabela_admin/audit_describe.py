"""How each admin action reads in the Audit Log (see accounts/audit.py: the @audited decorator calls these after the view answers).

Every `describe_*` function takes the decorator's ctx (request, user, kwargs = the URL arguments, body = what the request sent, data = the
JSON the view answered, before = the state captured before the view ran) and returns {"summary", "target", "details"}:
  * summary -- a past-tense phrase WITHOUT the staff member's name ("approved booking RSV-2026-0007"); the decorator puts the name in front.
  * target  -- (type, id, label) of the booking / gown / customer / staff account the action was about.
  * details -- what the owner sees in the dropdown: before -> after, the reason, counts. Never a password, token or picture.
A describe function may raise or find nothing: the decorator then still writes a plain line, so a line is never skipped.
The `before_*` functions run BEFORE the view and capture what is about to change.
"""
from datetime import date

from reservations.models import ReceiptRecord, Reservation, ReservationItem


# ---------------------------------------------------------------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------------------------------------------------------------
def _reservation(pk):
    return Reservation.objects.select_related("customer__profile").filter(pk=pk).first()


def _booking_target(reservation):
    return ("booking", reservation.pk, reservation.reference_code) if reservation else ("booking", "", "")


def _booking_text(reservation):
    if not reservation:
        return "a booking"
    return f"booking {reservation.reference_code} ({reservation.display_customer_name})"


def _item(item_id):
    return ReservationItem.objects.select_related("reservation__customer__profile", "gown").filter(pk=item_id).first()


def _item_text(item):
    if not item:
        return "a gown"
    return f"{item.gown_name} on booking {item.reservation.reference_code}"


def _gown(gown_id):
    from gowns.models import Gown
    return Gown.objects.filter(pk=gown_id).first()


def _gown_text(gown):
    return f"gown {gown.gown_id} ({gown.name})" if gown else "a gown"


def _keep(body, *keys):
    return {k: body[k] for k in keys if k in body and body[k] not in (None, "")}


def _date_text(value):
    return value.isoformat() if hasattr(value, "isoformat") else (str(value) if value else "")


# ---------------------------------------------------------------------------------------------------------------------------------
# bookings
# ---------------------------------------------------------------------------------------------------------------------------------
def booking_create(ctx):
    reference = ctx.data.get("reference") or ctx.data.get("reference_code") or ""
    reservation = Reservation.objects.filter(reference_code=reference).select_related("customer__profile").first() if reference else None
    text = _booking_text(reservation) if reservation else "a new walk-in booking"
    return {"summary": f"recorded {text}", "target": _booking_target(reservation),
            "details": _keep(ctx.data, "reference", "reference_code")}


def booking_pay_start(ctx):
    amount = ctx.data.get("amount") or ""
    return {"summary": f"opened an online payment page for a walk-in booking{f' (₱{amount})' if amount else ''}",
            "details": _keep(ctx.data, "amount", "purposeLabel")}


def booking_pay_cancel(ctx):
    return {"summary": "closed a walk-in online payment page", "details": _keep(ctx.data, "state")}


def payment_pay_start(ctx):
    reservation = _reservation(ctx.kwargs.get("pk"))
    amount = ctx.data.get("amount") or ""
    return {"summary": f"showed a payment QR code{f' for \u20b1{amount}' if amount else ''} on {_booking_text(reservation)}",
            "target": _booking_target(reservation), "details": _keep(ctx.data, "amount", "purposeLabel")}


def payment_pay_cancel(ctx):
    from reservations.models import PaymentAttempt
    attempt = PaymentAttempt.objects.select_related("reservation__customer__profile").filter(token=ctx.kwargs.get("token")).first()
    reservation = attempt.reservation if attempt else None
    return {"summary": f"closed a payment QR code on {_booking_text(reservation)}", "target": _booking_target(reservation), "details": _keep(ctx.data, "state")}


def booking_approve(ctx):
    reservation = _reservation(ctx.kwargs.get("pk"))
    return {"summary": f"approved {_booking_text(reservation)}", "target": _booking_target(reservation)}


def booking_reject(ctx):
    reservation = _reservation(ctx.kwargs.get("pk"))
    return {"summary": f"rejected {_booking_text(reservation)}", "target": _booking_target(reservation),
            "details": _keep(ctx.body, "reason", "note")}


def booking_cancel(ctx):
    reservation = _reservation(ctx.kwargs.get("pk"))
    return {"summary": f"cancelled {_booking_text(reservation)}", "target": _booking_target(reservation),
            "details": _keep(ctx.body, "reason", "note"), "sensitive": True}


def booking_no_show(ctx):
    reservation = _reservation(ctx.kwargs.get("pk"))
    keep = ctx.data.get("keep") or ""
    return {"summary": f"marked {_booking_text(reservation)} as a no-show" + (f", keeping ₱{keep} of the deposit" if keep else ""),
            "target": _booking_target(reservation), "details": {"gowns": ", ".join(g.get("name", "") for g in ctx.data.get("gowns") or []),
                                                                "kept": keep, "given back": ctx.data.get("totalBack", ""),
                                                                **_keep(ctx.body, "note")}, "sensitive": True}


def item_not_returned(ctx):
    item = _item(ctx.kwargs.get("item_id"))
    value = ctx.data.get("value") or ""
    return {"summary": f"reported {_item_text(item)} as not returned" + (f" (replacement ₱{value})" if value else ""),
            "target": _booking_target(item.reservation if item else None), "sensitive": True,
            "details": {"replacement": value, "still to pay": ctx.data.get("owes", ""),
                        "new bookings": "owner only" if ctx.body.get("block") else "warning only", **_keep(ctx.body, "note")}}


def item_came_back(ctx):
    item = _item(ctx.kwargs.get("item_id"))
    return {"summary": f"marked {_item_text(item)} as come back", "target": _booking_target(item.reservation if item else None),
            "sensitive": True, "details": {"condition": ctx.body.get("condition", ""), "still to pay": ctx.data.get("owes", ""),
                                           "to give back": ctx.data.get("back", "")}}


def customer_unblock(ctx):
    from reservations.models import NotReturnedReport

    row = NotReturnedReport.objects.select_related("reservation__customer__profile").filter(pk=ctx.kwargs.get("report_id")).first()
    reservation = row.reservation if row else None
    return {"summary": f"allowed the customer of {_booking_text(reservation)} to book again", "target": _booking_target(reservation),
            "sensitive": True}


def booking_cancel_gowns(ctx):
    reservation = _reservation(ctx.kwargs.get("pk"))
    gowns = ctx.data.get("gowns") or ""
    count = ctx.data.get("count") or len(ctx.body.get("items") or [])
    return {"summary": f"cancelled {count} gown{'s' if count != 1 else ''} ({gowns}) on {_booking_text(reservation)}".replace(" ()", ""),
            "target": _booking_target(reservation), "details": {**_keep(ctx.body, "reason", "note"), "gowns": gowns,
                                                                "booking_cancelled": bool(ctx.data.get("booking_cancelled"))},
            "sensitive": True}


def booking_owner_check(ctx):
    reservation = _reservation(ctx.kwargs.get("pk"))
    result = ctx.data.get("result") or ctx.body.get("result") or ""
    verdict = "confirmed the GCash payment was received for" if result == "received" else "found no GCash payment for"
    return {"summary": f"{verdict} {_booking_text(reservation)}", "target": _booking_target(reservation),
            "details": {"result": result, "outcome": ctx.data.get("outcome", "")}}


def before_item(request, kwargs):
    item = _item(kwargs.get("item_id"))
    if not item:
        return {}
    return {"pickup": _date_text(item.rental_date), "return": _date_text(item.return_date), "stage": item.stage, "event": _date_text(item.effective_event_date)}


def item_pickup(ctx):
    item = _item(ctx.kwargs.get("item_id"))
    return {"summary": f"marked {_item_text(item)} as picked up", "target": _booking_target(item.reservation if item else None)}


def item_return(ctx):
    item = _item(ctx.kwargs.get("item_id"))
    charge = ctx.data.get("charge") or ""
    details = _keep(ctx.body, "condition", "result", "note", "notes", "repairs")
    if charge:
        details.update({"repair charge": f"₱{charge}", "reason": ctx.data.get("reason") or ""})
    return {"summary": f"marked {_item_text(item)} as returned" + (f" with a ₱{charge} repair charge" if charge else ""),
            "target": _booking_target(item.reservation if item else None), "sensitive": bool(charge), "details": details}


def gown_change(ctx):
    item = _item(ctx.kwargs.get("item_id"))
    data = ctx.data
    old, new = data.get("old") or "a gown", data.get("new") or "another gown"
    code = item.reservation.reference_code if item else ""
    lower = False
    try:
        lower = float(str(data.get("newPrice") or 0).replace(",", "")) < float(str(data.get("oldPrice") or 0).replace(",", ""))
    except ValueError:
        pass
    details = {"before": f"{old} (₱{data.get('oldPrice', '')})", "after": f"{new} (₱{data.get('newPrice', '')})", "slip": data.get("slip", ""),
               "money": data.get("words", "")}
    return {"summary": f"changed the gown from {old} to {new}" + (f" on booking {code}" if code else ""),
            "target": _booking_target(item.reservation if item else None), "sensitive": lower, "details": details}


def item_undo_pickup(ctx):
    item = _item(ctx.kwargs.get("item_id"))
    return {"summary": f"undid the pick-up of {_item_text(item)}", "target": _booking_target(item.reservation if item else None)}


def item_reminder(ctx):
    item = _item(ctx.kwargs.get("item_id"))
    return {"summary": f"sent a reminder about {_item_text(item)}", "target": _booking_target(item.reservation if item else None)}


def item_ready(ctx):
    item = _item(ctx.kwargs.get("item_id"))
    return {"summary": f"marked {_item_text(item)} ready for pick-up", "target": _booking_target(item.reservation if item else None),
            "details": {"pick-up date": _date_text(item.rental_date) if item else "", "customer told": "yes" if ctx.data.get("told") else "no"}}


def item_unready(ctx):
    item = _item(ctx.kwargs.get("item_id"))
    return {"summary": f"took back the ready mark on {_item_text(item)}", "target": _booking_target(item.reservation if item else None),
            "details": {"pick-up date": _date_text(item.rental_date) if item else ""}}


def item_change_pickup(ctx):
    item = _item(ctx.kwargs.get("item_id"))
    old = ctx.before.get("pickup", "")
    new = _date_text(item.rental_date) if item else ""
    return {"summary": f"changed the pick-up date of {_item_text(item)} from {old} to {new}",
            "target": _booking_target(item.reservation if item else None),
            "details": {"pick-up date": [old, new], "return date": [ctx.before.get("return", ""), _date_text(item.return_date) if item else ""]}}


RETURN_CHANGES_ALERT = 3      # from this many saved return-date changes of one gown, the line is important: the owner sees it on the bell


def _ordinal(n):
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def _short_iso(text):
    try:
        day = date.fromisoformat(str(text))
    except ValueError:
        return str(text)
    return f"{day:%b} {day.day}"


def _with_return_alert(info, item, return_changed):
    """A return-date change that is the third (or later) one of this gown: the line is marked important and says every change and who made it,
    so the owner can see who keeps moving it (ReservationItem.return_changes)."""
    changes = list(getattr(item, "return_changes", None) or []) if item else []
    if not return_changed or len(changes) < RETURN_CHANGES_ALERT:
        return info
    steps = [f"{_short_iso(c.get('from'))} to {_short_iso(c.get('to'))} by {c.get('by') or 'someone'}" for c in changes]
    shown = steps[-5:]
    info["summary"] = (f"changed the return date of {_item_text(item)} for the {_ordinal(len(changes))} time: "
                       + ("... " if len(steps) > len(shown) else "") + "; ".join(shown))
    info["sensitive"] = True
    info.setdefault("details", {})["return date changes"] = [f"{c.get('from')} -> {c.get('to')} ({c.get('by') or ''})" for c in changes]
    return info


def item_change_dates(ctx):
    item = _item(ctx.kwargs.get("item_id"))
    before = ctx.before or {}
    new_pickup, new_return = (_date_text(item.rental_date), _date_text(item.return_date)) if item else ("", "")
    parts, details = [], {}
    if before.get("pickup", "") != new_pickup:
        parts.append(f"pick-up from {before.get('pickup', '')} to {new_pickup}")
        details["pick-up date"] = [before.get("pickup", ""), new_pickup]
    if before.get("return", "") != new_return:
        parts.append(f"return from {before.get('return', '')} to {new_return}")
        details["return date"] = [before.get("return", ""), new_return]
    # The event day is only ever changed on purpose (a pick-up moved past it): compare the day staff saved, not one worked out from the other dates.
    new_event = _date_text(item.event_date) if item and item.event_date else before.get("event", "")
    if before.get("event", "") != new_event:
        parts.append(f"event date from {before.get('event', '')} to {new_event}")
        details["event date"] = [before.get("event", ""), new_event]
    info = {"summary": f"changed the dates of {_item_text(item)}: " + (" and ".join(parts) or "no change"),
            "target": _booking_target(item.reservation if item else None), "details": details}
    return _with_return_alert(info, item, "return date" in details)


def item_request_payment(ctx):
    item = _item(ctx.kwargs.get("item_id"))
    row = ctx.data.get("request") or {}
    return {"summary": f"sent a payment request of ₱{row.get('amount', '')} for new dates of {_item_text(item)}",
            "target": _booking_target(item.reservation if item else None),
            "details": {"new dates": row.get("dates", ""), "pay by": row.get("until", "")}}


def _date_request(ctx, doing):
    from reservations.models import DateChangeRequest
    row = DateChangeRequest.objects.select_related("reservation__customer__profile", "item").filter(pk=ctx.kwargs.get("request_id")).first()
    what = f"the ₱{row.amount:,.2f} payment request for {row.item.gown_name} on booking {row.reservation.reference_code}" if row else "a payment request"
    return row, f"{doing} {what}"


def date_request_resend(ctx):
    row, text = _date_request(ctx, "sent again")
    return {"summary": text, "target": _booking_target(row.reservation if row else None)}


def date_request_cancel(ctx):
    row, text = _date_request(ctx, "cancelled")
    return {"summary": text, "target": _booking_target(row.reservation if row else None)}


def date_request_cash(ctx):
    row, text = _date_request(ctx, "took cash for")
    return {"summary": f"{text}: the new dates are saved", "target": _booking_target(row.reservation if row else None),
            "details": _keep(ctx.data, "amount", "receiptNumber")}


def date_request_qr(ctx):
    row, text = _date_request(ctx, "showed the QR code of")
    return {"summary": text, "target": _booking_target(row.reservation if row else None), "details": _keep(ctx.data, "amount")}


def item_change_return(ctx):
    item = _item(ctx.kwargs.get("item_id"))
    old = ctx.before.get("return", "")
    new = _date_text(item.return_date) if item else ""
    info = {"summary": f"changed the return date of {_item_text(item)} from {old} to {new}",
            "target": _booking_target(item.reservation if item else None), "details": {"return date": [old, new]}}
    return _with_return_alert(info, item, old != new)


# ---------------------------------------------------------------------------------------------------------------------------------
# receipts (Payments)
# ---------------------------------------------------------------------------------------------------------------------------------
def receipt_upload(ctx):
    code = (ctx.body.get("reference_code") or "").strip().upper()
    reservation = Reservation.objects.filter(reference_code=code).select_related("customer__profile").first()
    receipt = ctx.data.get("receipt") or {}
    return {"summary": f"attached a receipt photo to {_booking_text(reservation)}", "target": _booking_target(reservation),
            "details": {"covers": receipt.get("covers", ""), "photo": receipt.get("photoUrl", "")}}


def before_receipt(request, kwargs):
    receipt = ReceiptRecord.objects.select_related("reservation__customer__profile").filter(pk=kwargs.get("receipt_id")).first()
    if not receipt:
        return {}
    return {"photo": receipt.photo_url, "reference": receipt.reservation.reference_code, "booking": receipt.reservation_id,
            "name": receipt.reservation.display_customer_name, "covers": receipt.covers,
            "uploaded_by": receipt.uploaded_by_id, "uploaded_at": receipt.uploaded_at.isoformat()}


def _before_booking_target(ctx):
    return ("booking", ctx.before.get("booking", ""), ctx.before.get("reference", ""))


def receipt_replace(ctx):
    receipt = ctx.data.get("receipt") or {}
    return {"summary": f"replaced the receipt photo on booking {ctx.before.get('reference', '')} ({ctx.before.get('name', '')})",
            "target": _before_booking_target(ctx),
            "details": {"photo before": ctx.before.get("photo", ""), "photo after": receipt.get("photoUrl", "")}}


def receipt_delete(ctx):
    return {"summary": f"deleted a receipt photo from booking {ctx.before.get('reference', '')} ({ctx.before.get('name', '')})",
            "target": _before_booking_target(ctx), "sensitive": True,
            "details": {"photo": ctx.before.get("photo", ""), "covers": ctx.before.get("covers", ""),
                        "deleted within the 15-minute undo": bool(ctx.data.get("undo"))}}


# ---------------------------------------------------------------------------------------------------------------------------------
# gowns
# ---------------------------------------------------------------------------------------------------------------------------------
_GOWN_FIELDS = ("name", "category", "color_name", "size", "design_variant", "rental_price", "condition", "status", "notes", "fabric", "description")
_GOWN_PHOTOS = (("photo_url", "front photo"), ("side_photo_url", "side photo"), ("back_photo_url", "back photo"))


def before_gown(request, kwargs):
    gown = _gown(kwargs.get("gown_id"))
    return {field: str(getattr(gown, field)) for field in _GOWN_FIELDS + tuple(f for f, _ in _GOWN_PHOTOS)} if gown else {}


def gown_create(ctx):
    gown_id = ctx.data.get("gown_id") or (ctx.data.get("gown") or {}).get("gown_id") or ctx.data.get("id") or ""
    return {"summary": f"added a new gown{f' {gown_id}' if gown_id else ''}", "target": ("gown", "", str(gown_id)),
            "details": _keep(ctx.body, "name", "category", "color_name", "size", "rental_price", "status", "fabric", "description")}


def gown_update(ctx):
    gown = _gown(ctx.kwargs.get("gown_id"))
    changes = {}
    if gown and ctx.before:
        for field in _GOWN_FIELDS:
            old, new = ctx.before.get(field, ""), str(getattr(gown, field))
            if old != new:
                changes[field] = [old, new]
    units = ctx.data.get("design_units") or 0
    shared = f" (its fabric and description are shared by all {units} gowns with this name)" if units > 1 and ("fabric" in changes or "description" in changes) else ""
    new_photos = []
    if gown and ctx.before:
        for field, label in _GOWN_PHOTOS:
            old, new = ctx.before.get(field, ""), str(getattr(gown, field))
            if old != new:
                changes[label] = ["a photo" if old else "none", ("a new photo" if old else "added") if new else "removed"]
                new_photos.append(label)
    if units > 1 and new_photos:
        shared += f" (photos are shared by all {units} gowns with this name)"
    return {"summary": f"edited {_gown_text(gown)}{shared}", "target": ("gown", gown.pk if gown else "", gown.gown_id if gown else ""),
            "details": changes}


def gown_status(ctx):
    gown = _gown(ctx.kwargs.get("gown_id"))
    old = ctx.before.get("status", "")
    new = str(gown.status) if gown else ctx.body.get("status", "")
    return {"summary": f"changed {_gown_text(gown)} from {old} to {new}", "target": ("gown", gown.pk if gown else "", gown.gown_id if gown else ""),
            "details": {"status": [old, new]}}


def before_gown_delete(request, kwargs):
    gown = _gown(kwargs.get("gown_id"))
    return {"gown_id": gown.gown_id, "name": gown.name, "category": gown.category} if gown else {}


def gown_delete(ctx):
    label = ctx.before.get("gown_id", "")
    return {"summary": f"deleted gown {label} ({ctx.before.get('name', '')})", "target": ("gown", ctx.kwargs.get("gown_id", ""), label),
            "sensitive": True, "details": {**_keep(ctx.body, "reason", "note"), "category": ctx.before.get("category", "")}}


def before_gown_bulk(request, kwargs):
    """The gown numbers the bulk action was sent for, read before a delete makes them disappear."""
    import json
    from gowns.models import Gown
    try:
        data = json.loads(request.body or b"{}")
        ids = [int(x) for x in data.get("ids", [])][:200]
    except Exception:       # noqa: BLE001
        return {}
    return {"gowns": list(Gown.objects.filter(id__in=ids).order_by("gown_id").values_list("gown_id", flat=True))}


def gown_bulk(ctx):
    """ONE line for the whole batch: how many, and the first ten gown numbers."""
    action = ctx.body.get("action", "")
    numbers = ctx.before.get("gowns", [])
    shown = ", ".join(numbers[:10]) + (f" and {len(numbers) - 10} more" if len(numbers) > 10 else "")
    if action == "delete":
        count = ctx.data.get("deleted", 0)
        skipped = ctx.data.get("skipped") or []
        return {"summary": f"deleted {count} gown{'s' if count != 1 else ''} at once", "sensitive": True,
                "details": {"gowns": shown, **_keep(ctx.body, "reason", "note"), "skipped (still booked)": len(skipped) or ""}}
    count = ctx.data.get("updated", 0)
    if action == "checked":
        return {"summary": f"marked {count} gown{'s' if count != 1 else ''} as checked at once", "details": {"gowns": shown}}
    status = ctx.body.get("status", "")
    return {"summary": f"changed {count} gown{'s' if count != 1 else ''} to {status} at once", "details": {"gowns": shown, "status": status}}


def gown_photo(ctx):
    gown = _gown(ctx.kwargs.get("gown_id"))
    view = str(ctx.body.get("view") or "front")
    what = {"side": "the side photo", "back": "the back photo"}.get(view, "the photo")
    verb = "removed" if str(ctx.body.get("remove") or "") == "1" else "changed"
    units = ctx.data.get("design_units") or 0
    shared = f" (all {units} gowns with this name)" if units > 1 else ""
    return {"summary": f"{verb} {what} of {_gown_text(gown)}{shared}", "target": ("gown", gown.pk if gown else "", gown.gown_id if gown else "")}


def gown_block_create(ctx):
    gown = _gown(ctx.kwargs.get("gown_id"))
    return {"summary": f"blocked dates on {_gown_text(gown)}", "target": ("gown", gown.pk if gown else "", gown.gown_id if gown else ""),
            "details": _keep(ctx.body, "start_date", "end_date", "reason", "note")}


def before_gown_block_delete(request, kwargs):
    """The blocked days and their gown, read before the release deletes them."""
    from gowns.models import GownUnavailability
    block = GownUnavailability.objects.select_related("gown").filter(pk=kwargs.get("block_id")).first()
    if block is None:
        return {}
    return {"gown_pk": block.gown_id, "gown_id": block.gown.gown_id, "name": block.gown.name, "start": block.start_date,
            "end": block.end_date, "reason": block.get_reason_display(), "note": block.note}


def gown_block_delete(ctx):
    was = ctx.before
    if not was:
        return {"summary": "released a blocked-dates period on a gown", "details": {"block": ctx.kwargs.get("block_id", "")}}
    day = lambda d: f"{d:%b} {d.day}, {d.year}"
    days = day(was["start"]) if was["start"] == was["end"] else f"{day(was['start'])} to {day(was['end'])}"
    return {"summary": f"released the blocked dates {days} ({was['reason']}) on gown {was['gown_id']} ({was['name']})",
            "target": ("gown", was["gown_pk"], was["gown_id"]),
            "details": {"block": ctx.kwargs.get("block_id", ""), "start_date": was["start"].isoformat(), "end_date": was["end"].isoformat(),
                        "reason": was["reason"], "note": was["note"]}}


def before_gown_put_back(request, kwargs):
    gown = _gown(kwargs.get("gown_id"))
    return {"status": gown.status, "condition": gown.condition} if gown else {}


def gown_put_back(ctx):
    gown = _gown(ctx.kwargs.get("gown_id"))
    word = "marked as repaired" if ctx.body.get("action") == "repaired" else "marked as available again"
    details = {}
    if gown and ctx.before:
        details = {"status": f"{ctx.before.get('status')} -> {gown.status}", "condition": f"{ctx.before.get('condition')} -> {gown.condition}"}
    return {"summary": f"{word} {_gown_text(gown)}", "target": ("gown", gown.pk if gown else "", gown.gown_id if gown else ""),
            "details": details}


def tag_colors(ctx):
    return {"summary": "changed the category tag colors", "details": {"colors": ctx.body.get("colors", {})}}


# ---------------------------------------------------------------------------------------------------------------------------------
# customers
# ---------------------------------------------------------------------------------------------------------------------------------
def _customer(user_id):
    from django.contrib.auth import get_user_model
    return get_user_model().objects.filter(pk=user_id).first()


def _customer_name(user):
    from accounts.models import UserProfile
    return UserProfile.customer_display_name(user) if user else "a customer"


def customer_flag(ctx):
    user = _customer(ctx.kwargs.get("user_id"))
    flagged = bool(ctx.body.get("flagged"))
    return {"summary": f"{'flagged' if flagged else 'unflagged'} the account of {_customer_name(user)}",
            "target": ("customer", user.pk if user else "", _customer_name(user)), "sensitive": True,
            "details": {"reason": ctx.body.get("reason", "")}}


def customer_unlock(ctx):
    user = _customer(ctx.kwargs.get("user_id"))
    return {"summary": f"lifted the cancellation lock on {_customer_name(user)}'s account",
            "target": ("customer", user.pk if user else "", _customer_name(user)), "sensitive": True}


# ---------------------------------------------------------------------------------------------------------------------------------
# staff accounts, own account, profile
# ---------------------------------------------------------------------------------------------------------------------------------
def _staff_target(ctx):
    user = _customer(ctx.kwargs.get("user_id"))
    if user is None:
        return None, ("staff", ctx.kwargs.get("user_id", ""), "")
    from accounts.roles import staff_display_name
    return user, ("staff", user.pk, staff_display_name(user))


def before_staff(request, kwargs):
    from accounts.models import UserProfile
    from accounts.roles import PERMISSION_KEYS, granted_permissions, staff_display_name
    user = _customer(kwargs.get("user_id"))
    if user is None:
        return {}
    return {"name": staff_display_name(user), "active": user.is_active, "permissions": sorted(granted_permissions(user)), "gmail": user.email or ""}


def staff_create(ctx):
    account = ctx.data.get("account") or {}
    return {"summary": f"created the staff account {account.get('name', '')} ({account.get('email', '')})".replace(" ()", ""),
            "target": ("staff", account.get("id", ""), account.get("name", "")), "sensitive": True,
            "details": {"allowed to": account.get("permissions", [])}}


def staff_update(ctx):
    account = ctx.data.get("account") or {}
    before = ctx.before or {}
    now = sorted(account.get("permissions", []))
    changes = {}
    if before.get("permissions") != now:
        changes["allowed to"] = [before.get("permissions", []), now]
    if before.get("name") and before.get("name") != account.get("name"):
        changes["name"] = [before.get("name"), account.get("name")]
    if before.get("gmail") is not None and before.get("gmail") != account.get("email"):
        changes["sign-in Gmail"] = [before.get("gmail") or "none", account.get("email") or "none"]
    return {"summary": f"changed the staff account of {account.get('name') or before.get('name', '')}",
            "target": ("staff", account.get("id", ctx.kwargs.get("user_id", "")), account.get("name", "")), "sensitive": True,
            "details": changes}


def staff_status(ctx):
    account = ctx.data.get("account") or {}
    active = account.get("is_active")
    return {"summary": f"{'activated' if active else 'deactivated'} the staff account of {account.get('name', '')}",
            "target": ("staff", account.get("id", ctx.kwargs.get("user_id", "")), account.get("name", "")), "sensitive": True}


def staff_delete(ctx):
    return {"summary": f"deleted the staff account of {ctx.before.get('name', '')}",
            "target": ("staff", ctx.kwargs.get("user_id", ""), ctx.before.get("name", "")), "sensitive": True}


def gmail_change_start(ctx):
    return {"summary": f"started changing their sign-in Gmail to {(ctx.body or {}).get('email', '')}", "sensitive": True}


def save_profile(ctx):
    return {"summary": "saved their profile", "details": _keep(ctx.body, "first_name", "last_name", "email")}


def profile_picture(ctx):
    return {"summary": "changed their profile picture"}


def profile_picture_remove(ctx):
    return {"summary": "removed their profile picture"}


def avatar_position(ctx):
    return {"summary": "moved their profile picture"}


# ---------------------------------------------------------------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------------------------------------------------------------
def before_settings(request, kwargs):
    from gowns.models import SiteSettings
    s = SiteSettings.load()
    return {"gcash_account_name": s.gcash_account_name, "gcash_number": s.gcash_number, "deposit": s.security_deposit_per_gown,
            "gcash_qr": bool(s.gcash_qr_url), "manager_gcash_name": s.manager_gcash_name, "manager_gcash_number": s.manager_gcash_number,
            "manager_holder": s.manager_gcash_holder_id or "", "gcash_active": s.gcash_active}


def _person(user_id):
    """The name of a staff account for the Audit Log ('' for none)."""
    if not user_id:
        return ""
    from accounts.roles import staff_display_name
    from django.contrib.auth import get_user_model
    user = get_user_model().objects.filter(pk=user_id).first()
    return staff_display_name(user) if user is not None else "a removed account"


def _account_word(account):
    return "the manager's" if account == "manager" else "the owner's"


def gcash_details(ctx):
    from gowns.models import SiteSettings
    s = SiteSettings.load()
    manager = (ctx.body or {}).get("account") == "manager"
    name_key, number_key = ("manager_gcash_name", "manager_gcash_number") if manager else ("gcash_account_name", "gcash_number")
    changes = {}
    if ctx.before.get(name_key) != getattr(s, name_key):
        changes["GCash account name"] = [ctx.before.get(name_key, ""), getattr(s, name_key)]
    if ctx.before.get(number_key) != getattr(s, number_key):
        changes["GCash number"] = [ctx.before.get(number_key, ""), getattr(s, number_key)]
    if manager and ctx.before.get("manager_holder", "") != (s.manager_gcash_holder_id or ""):
        changes["Held by"] = [_person(ctx.before.get("manager_holder")), _person(s.manager_gcash_holder_id)]
    return {"summary": f"changed {_account_word('manager' if manager else 'owner')} GCash details", "sensitive": True, "details": changes}


def gcash_active(ctx):
    """The owner switched whose GCash customers pay: who it was, who it is now, and how long the old number still counted."""
    from gowns.models import SiteSettings
    s = SiteSettings.load()
    before = ctx.before.get("gcash_active") or "owner"
    grace = (ctx.body or {}).get("old_number_grace_hours")
    grace_text = {0: "not at all", 24: "24 hours", 48: "48 hours"}.get(grace if isinstance(grace, int) else -1, "48 hours")
    details = {"Customers pay to": [_account_word(before), _account_word(s.gcash_active)]}
    if before != s.gcash_active:
        details["The old GCash still counted for"] = grace_text
    return {"summary": f"switched the GCash customers pay to {_account_word(s.gcash_active)} GCash", "sensitive": True, "details": details}


def _id_who(pk):
    """The person an ID check is about, for the Audit Log (a name only: never anything from the ID itself)."""
    from reservations.models import IdentityCheck
    check = IdentityCheck.objects.select_related("customer__profile").filter(pk=pk).first()
    if check is None:
        return "an ID check", ("idcheck", "", "")
    profile = getattr(check.customer, "profile", None) if check.customer_id else None
    name = (profile.display_name if profile and profile.display_name else "") or check.subject_name or "a walk-in customer"
    return f"the ID of {name}", ("idcheck", check.pk, name)


def id_open(ctx):
    """The owner opened a check to read it (its result and facts): no picture was shown."""
    text, target = _id_who(ctx.kwargs.get("pk"))
    return {"summary": f"opened {text}", "target": target}


def id_view(ctx):
    """The owner pressed "Show the ID pictures": the pictures were put on the screen."""
    text, target = _id_who(ctx.kwargs.get("pk"))
    return {"summary": f"looked at the pictures of {text}", "target": target, "sensitive": True}


def id_decide(ctx):
    text, target = _id_who(ctx.kwargs.get("pk"))
    approve = bool((ctx.body or {}).get("approve"))
    return {"summary": f"{'approved' if approve else 'declined'} {text}", "target": target, "details": _keep(ctx.body, "note"), "sensitive": True}


def id_delete_photos(ctx):
    text, target = _id_who(ctx.kwargs.get("pk"))
    return {"summary": f"deleted the pictures of {text}", "target": target, "sensitive": True}


def id_retry_photos(ctx):
    text, target = _id_who(ctx.kwargs.get("pk"))
    return {"summary": f"copied the pictures of {text} again", "target": target}


def before_id_setting(request, kwargs):
    from gowns.models import SiteSettings
    return {"require": SiteSettings.load().require_id_before_payment}


def id_setting(ctx):
    from gowns.models import SiteSettings
    new = SiteSettings.load().require_id_before_payment
    return {"summary": ("turned ON" if new else "turned OFF") + " the rule that a valid ID must be verified before booking", "sensitive": True,
            "details": {"Valid ID required": [ctx.before.get("require"), new]}}


def id_walkin_start(ctx):
    name = (ctx.body or {}).get("name") or "a walk-in customer"
    return {"summary": f"opened an ID scan (QR code) for {name}"}


def id_counter(ctx):
    name = (ctx.body or {}).get("name") or "a walk-in customer"
    pictures = int((ctx.data or {}).get("pictures") or 0)
    kept = {1: "front only", 2: "front and back"}.get(pictures, "")
    details = {}
    if (ctx.data or {}).get("idTypeLabel"):
        details["Kind of ID"] = ctx.data["idTypeLabel"]
    if kept:
        details["Pictures kept for the owner"] = kept
    summary = f"recorded that the original ID of {name} was checked at the counter"
    if kept:
        summary += " and kept a picture of it for the owner"
    return {"summary": summary, "details": details}


def id_counter_discard(ctx):
    name = (ctx.data or {}).get("name") or "a walk-in customer"
    return {"summary": f"discarded the unused ID check of {name} and deleted its pictures"}


def id_walkin_cancel(ctx):
    return {"summary": "closed an ID scan (QR code)"}


def deposit_setting(ctx):
    from gowns.models import SiteSettings
    new = SiteSettings.load().security_deposit_per_gown
    return {"summary": f"changed the security deposit per gown from ₱{ctx.before.get('deposit', '')} to ₱{new}", "sensitive": True,
            "details": {"deposit per gown": [ctx.before.get("deposit", ""), new]}}


def gcash_qr_upload(ctx):
    return {"summary": "uploaded a new GCash QR code", "sensitive": True}


def gcash_qr_remove(ctx):
    return {"summary": "removed the GCash QR code", "sensitive": True}


def email_test(ctx):
    return {"summary": "sent a test email", "details": _keep(ctx.body, "kind")}


# categories
def category_create(ctx):
    return {"summary": f"added the category {ctx.body.get('name', '')}", "details": _keep(ctx.body, "name", "audience")}


def category_delete(ctx):
    return {"summary": "removed a custom category", "details": {"category": ctx.kwargs.get("category_id", "")}, "sensitive": True}


def category_audience(ctx):
    return {"summary": "changed who a custom category is for", "details": _keep(ctx.body, "audience")}


def category_remove_builtin(ctx):
    return {"summary": f"hid the built-in category {ctx.body.get('name', '')}", "details": _keep(ctx.body, "name"), "sensitive": True}


def category_cover_upload(ctx):
    return {"summary": f"changed the picture of the category {ctx.body.get('key', ctx.body.get('category', ''))}".replace(" the category ", " a category picture ").strip()}


def category_cover_reset(ctx):
    return {"summary": "reset a category picture to the original"}


# cancellation requests
def _cr_phrase(whole, what, reference):
    """'booking RSV-2026-0008' for a whole booking, 'Gown A, Gown B on booking RSV-2026-0008' for some gowns."""
    return f"booking {reference}" if whole else f"{what or 'some gowns'} on booking {reference}"


def _cr_facts(ctx):
    """(requested_by, whole, what, reference, reservation id, reason) of the request the URL names -- read from the database, so a refused
    or failed answer (which carries no data) still reads in words."""
    from reservations import cancel_requests
    from reservations.models import CancelRequest
    waiting = CancelRequest.objects.select_related("reservation").filter(pk=ctx.kwargs.get("request_id")).first()
    if waiting is None:
        return "", True, "", "", "", ""
    return (waiting.requested_by_name, waiting.is_whole_booking, cancel_requests.what_text(waiting), waiting.reservation.reference_code,
            waiting.reservation_id, cancel_requests.reason_text(waiting))


def cancel_request_create(ctx):
    reservation = _reservation(ctx.kwargs.get("pk"))
    request_data = ctx.data.get("request") or {}
    ref = reservation.reference_code if reservation else ""
    phrase = _cr_phrase(request_data.get("whole", True), request_data.get("what", ""), ref)
    name = f" ({reservation.display_customer_name})" if reservation else ""
    return {"summary": f"asked the owner to cancel {phrase}{name}", "target": _booking_target(reservation),
            "details": {**_keep(ctx.body, "reason", "note")}, "sensitive": True}


def cancel_request_approve(ctx):
    who, whole, what, ref, res_id, reason = _cr_facts(ctx)
    target = ("booking", res_id, ref)
    if ctx.data.get("outcome") == "closed":
        return {"summary": f"tried to approve the request of {who} for booking {ref}, but it was no longer possible", "target": target,
                "details": {"why": ctx.data.get("message", "")}, "sensitive": True}
    details = {"reason": reason, "cancelled": ctx.data.get("gowns", "") or "the whole booking"} if ctx.outcome == "ok" else {}
    return {"summary": f"approved the request of {who} to cancel {_cr_phrase(whole, what, ref)}", "target": target,
            "details": details, "sensitive": True}


def cancel_request_decline(ctx):
    who, whole, what, ref, res_id, _reason = _cr_facts(ctx)
    return {"summary": f"declined the request of {who} to cancel {_cr_phrase(whole, what, ref)}", "target": ("booking", res_id, ref),
            "details": {"note": ctx.data.get("note", "") or ctx.body.get("note", "")}, "sensitive": True}


def cancel_request_withdraw(ctx):
    who, whole, what, ref, res_id, _reason = _cr_facts(ctx)
    return {"summary": f"withdrew their request to cancel {_cr_phrase(whole, what, ref)}", "target": ("booking", res_id, ref)}


# ---------------------------------------------------------------------------------------------------------------------------------
# payments and receipts (the Payments page)
# ---------------------------------------------------------------------------------------------------------------------------------
def _payment_summary(payment):
    return (f"₱{payment.get('amount', '')} ({payment.get('purposeLabel', '')}, {payment.get('method', '')}), "
            f"receipt {payment.get('receiptNumber', '')}")


def payment_record(ctx):
    reservation = _reservation(ctx.kwargs.get("pk"))
    payment = ctx.data.get("payment") or {}
    return {"summary": f"recorded a payment of {_payment_summary(payment)} on {_booking_text(reservation)}", "target": _booking_target(reservation),
            "details": {"receipt": payment.get("receiptNumber", ""), "method": payment.get("method", ""), "reference": payment.get("reference", "")}}


def deposit_return(ctx):
    reservation = _reservation(ctx.kwargs.get("pk"))
    payment = ctx.data.get("payment") or {}
    of_what = "as a refund" if payment.get("purposeLabel") == "Refund" else "of the security deposit"
    return {"summary": f"handed back ₱{payment.get('amount', '')} {of_what} ({payment.get('method', '')}), receipt "
                       f"{payment.get('receiptNumber', '')}, on {_booking_text(reservation)}",
            "target": _booking_target(reservation), "sensitive": True,
            "details": {"receipt": payment.get("receiptNumber", ""), "method": payment.get("method", ""), "reference": payment.get("reference", "")}}


def deposit_exception(ctx):
    reservation = _reservation(ctx.kwargs.get("pk"))
    body = ctx.body if isinstance(ctx.body, dict) else {}
    choice = str(body.get("choice") or "")
    if choice == "part":
        words = f"will give back \u20b1{str(body.get('amount') or '')[:20]} of the security deposit"
    elif choice == "all" or (not choice and body.get("give")):
        words = "will give back the security deposit too"
    else:
        words = "keeps the security deposit"
    return {"summary": f"{words} on the cancelled {_booking_text(reservation)}", "target": _booking_target(reservation), "sensitive": True,
            "details": _keep(ctx.body, "choice", "amount", "message", "reason")}


def deduction_add(ctx):
    reservation = _reservation(ctx.kwargs.get("pk"))
    return {"summary": f"took ₱{(ctx.data.get('deduction') or {}).get('amount', '')} off the security deposit of {_booking_text(reservation)}",
            "target": _booking_target(reservation), "sensitive": True, "details": _keep(ctx.body, "reason")}


def payment_void(ctx):
    from reservations.models import Payment
    payment = Payment.objects.select_related("reservation__customer__profile").filter(pk=ctx.kwargs.get("payment_id")).first()
    reservation = payment.reservation if payment else None
    return {"summary": f"voided receipt {payment.receipt_number if payment else ''} (₱{payment.amount if payment else ''}) on {_booking_text(reservation)}",
            "target": _booking_target(reservation), "sensitive": True, "details": _keep(ctx.body, "reason")}


def deduction_void(ctx):
    from reservations.models import Deduction
    deduction = Deduction.objects.select_related("reservation__customer__profile").filter(pk=ctx.kwargs.get("deduction_id")).first()
    reservation = deduction.reservation if deduction else None
    return {"summary": f"removed the ₱{deduction.amount if deduction else ''} deduction on {_booking_text(reservation)}",
            "target": _booking_target(reservation), "sensitive": True, "details": _keep(ctx.body, "reason")}


def _online_attempt_text(attempt_id):
    from reservations.models import PaymentAttempt
    attempt = PaymentAttempt.objects.filter(pk=attempt_id).first()
    if attempt is None:
        return "an online payment", ("online payment", attempt_id, "")
    return (f"the online payment of \u20b1{attempt.paid_amount or attempt.amount} from {attempt.customer_name or 'a customer'}",
            ("online payment", attempt.pk, attempt.provider_payment_id or attempt.token[:8]))


def online_refund(ctx):
    text, target = _online_attempt_text(ctx.kwargs.get("attempt_id"))
    from reservations import gateway
    return {"summary": f"sent {text} back through {gateway.label()}", "target": target, "sensitive": True, "details": _keep(ctx.body, "reason")}


def online_handled(ctx):
    text, target = _online_attempt_text(ctx.kwargs.get("attempt_id"))
    return {"summary": f"marked {text} as handled", "target": target, "sensitive": True, "details": _keep(ctx.body, "note")}


def receipt_send(ctx):
    from reservations.models import Payment
    payment = Payment.objects.select_related("reservation__customer__profile").filter(pk=ctx.kwargs.get("payment_id")).first()
    reservation = payment.reservation if payment else None
    return {"summary": f"sent receipt {payment.receipt_number if payment else ''} to the customer again ({_booking_text(reservation)})",
            "target": _booking_target(reservation)}


def report_download(ctx):
    """The Reservation Report downloaded from Rental History: which dates, which kind of file and the list filters that were on."""
    from django.utils import timezone

    from arabela_admin import rental_report

    period = rental_report.read_period(ctx.request.GET, timezone.localdate())
    filters = rental_report.read_filters(ctx.request.GET)
    kind = rental_report.FILE_KINDS.get(ctx.kwargs.get("kind"), "a file")
    details = {"dates": period.label, "dates by": period.kind_label}
    gown_name = ""
    if filters.gown:
        name = filters.gown.split("|", 1)[-1]
        gown_name = ReservationItem.objects.filter(gown_name__iexact=name).values_list("gown_name", flat=True).first() or ""
    words = filters.words(gown_name)
    if words:
        details["list filters"] = "; ".join(words)
    return {"summary": f"downloaded the Reservation Report ({period.label}) as {kind}", "details": details}


def late_fee_setting(ctx):
    from gowns.models import SiteSettings
    new = SiteSettings.load().late_fee_per_day
    return {"summary": f"changed the extra day / overdue fee per gown per day from ₱{ctx.before.get('late_fee', '')} to ₱{new}", "sensitive": True,
            "details": {"fee per day": [ctx.before.get("late_fee", ""), new]}}


def before_settings_late_fee(request, kwargs):
    from gowns.models import SiteSettings
    return {"late_fee": SiteSettings.load().late_fee_per_day}
