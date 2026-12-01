"""Emails to CUSTOMERS about their own booking.

Until now every notice reached a customer only inside the website (the Messages page and the reservation
timeline), so they learned of an approval or a reminder only after opening the site. This module also emails
them -- and is deliberately a side channel that can never hurt the real work:

  * It hooks the two places notices already come from, so no existing view is rewritten:
        CustomerMessage        -> reminders, overdue, account flagged / unflagged
        ReservationStatusEvent -> "we received your reservation", approved, rejected, deposit settled
  * Nothing is sent unless settings.CUSTOMER_EMAILS_ENABLED is on (it is off by default and only the live
    Render service turns it on -- local development shares the live database).
  * Every hook swallows its own errors. A failed email must never roll back a reminder, an approval, or the
    timeline row it came from (ReservationStatusEvent.record() writes inside its caller's transaction).
  * Emails go out only AFTER the database transaction commits (a reminder that rolls back sends nothing), and
    from one background worker thread that never touches the database -- the hosting plan allows very few
    database connections, and a slow mail server must not slow an Approve click.
  * The in-site notice is always still there, whatever happens to the email.

The look lives in templates/emails/email.html (tables + inline styles, the only thing every mail app agrees on)
and the wording of each kind is built in _content() below.
"""
import collections
import logging
import queue
import random
import re
import smtplib
import socket
import threading
import time
from datetime import timedelta
from decimal import Decimal
from email import policy as email_policy
from pathlib import Path

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import connection, transaction
from django.template.loader import render_to_string
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from django.utils.safestring import mark_safe

logger = logging.getLogger("accounts.customer_emails")

# ---- the kinds of email -----------------------------------------------------------------------------------
RECEIVED = "received"
APPROVED = "approved"
REJECTED = "rejected"
CANCELLED = "cancelled"
GOWN_CANCELLED = "gown_cancelled"
DEPOSIT_SETTLED = "deposit_settled"
REMINDER = "reminder"
OVERDUE = "overdue"
ACCOUNT_FLAGGED = "account_flagged"
ACCOUNT_UNFLAGGED = "account_unflagged"
PAYMENT_NOTICE = "payment_notice"      # a payment received, a deposit handed back, a deduction, a voided receipt (reservations/payments.py)
GOWN_READY = "gown_ready"              # staff marked a gown ready for pick-up on Gown Monitoring (arabela_admin/monitoring.py)

KIND_LABELS = {
    RECEIVED: "We received your reservation",
    APPROVED: "Reservation approved",
    REJECTED: "Reservation rejected",
    CANCELLED: "Reservation cancelled by Arabela",
    GOWN_CANCELLED: "Gown cancelled by Arabela",
    DEPOSIT_SETTLED: "Security deposit settled",
    REMINDER: "Pick-up / return reminder",
    OVERDUE: "Overdue notice",
    ACCOUNT_FLAGGED: "Account flagged",
    ACCOUNT_UNFLAGGED: "Account unflagged",
    PAYMENT_NOTICE: "Payment received / deposit returned / receipt",
    GOWN_READY: "Gown ready for pick-up",
}

# The label each timeline entry is written with (arabela_admin/views.py, gowns/views.py). If a label is ever
# reworded the email silently stops -- which is why the tests drive the REAL views and count the emails.
EVENT_KINDS = {
    "Reservation submitted": RECEIVED,
    "Reservation approved": APPROVED,
    "Reservation rejected": REJECTED,
    # staff cancelled it (reservations.cancellation.SHOP_CANCEL_LABEL; a test keeps the two in step). The customer's own
    # "Reservation cancelled" is deliberately NOT here: they did it themselves.
    "Reservation cancelled by Arabela": CANCELLED,
    # staff cancelled only some gowns of a booking (reservations.cancellation.GOWN_CANCEL_LABEL / GOWNS_CANCEL_LABEL): the rest of the
    # reservation carries on, so it gets its own wording instead of "your reservation was cancelled".
    "Gown cancelled by Arabela": GOWN_CANCELLED,
    "Gowns cancelled by Arabela": GOWN_CANCELLED,
    "Security deposit settled": DEPOSIT_SETTLED,
}
# A staff double-click on Approve writes the same event twice; the second one is not emailed.
DUPLICATE_WINDOW = timedelta(minutes=10)

# Addresses that can never be a real customer (the demo accounts use example.invalid).
_NEVER_EMAIL_SUFFIXES = (".invalid", ".test", ".example", ".localhost")
_NEVER_EMAIL_DOMAINS = ("example.com", "example.net", "example.org")

_HEADERS = {"Auto-Submitted": "auto-generated", "X-Auto-Response-Suppress": "All"}


class BuiltEmail:
    def __init__(self, subject, text, html, inline_logo=False):
        self.subject = subject
        self.text = text
        self.html = html
        # True when the HTML points at the logo attached INSIDE the email (cid:) rather than at the website.
        self.inline_logo = inline_logo


# The logo travels inside the email itself. On Render's free plan the website falls asleep when idle, and a
# logo linked from it would not load when a customer opens the email hours later.
_LOGO_CID = "arabela-logo"
_LOGO_PATH = ("static", "images", "email", "arabela-logo-white.png")
_logo_cache = {}


def _logo_bytes():
    """The white logo PNG, or None when the file is missing (the email then links to the hosted copy instead)."""
    if "bytes" not in _logo_cache:
        try:
            _logo_cache["bytes"] = Path(settings.BASE_DIR).joinpath(*_LOGO_PATH).read_bytes()
        except OSError:
            _logo_cache["bytes"] = None
    return _logo_cache["bytes"]


# ---- small formatting helpers -------------------------------------------------------------------------------
def _first_name(full_name, fallback="there"):
    parts = (full_name or "").split()
    return parts[0] if parts else fallback


def _peso(amount):
    amount = Decimal(amount)
    return f"₱{amount:,.0f}" if amount == amount.to_integral_value() else f"₱{amount:,.2f}"


def _date_range(start, end):
    if start.year == end.year:
        return f"{start:%b} {start.day} – {end:%b} {end.day}, {end.year}"
    return f"{start:%b} {start.day}, {start.year} – {end:%b} {end.day}, {end.year}"


_BOOKING_CODE = re.compile(r"(RSV-\d{4}-\d+)")


def _html_text(text):
    """A notice as safe HTML: everything escaped, line breaks kept, and a booking code never splits across two
    lines (it would otherwise wrap at its hyphens)."""
    escaped = escape(text or "").replace("\r\n", "\n")
    escaped = _BOOKING_CODE.sub(r'<span style="white-space:nowrap;">\1</span>', escaped)
    return mark_safe(escaped.replace("\n", "<br>"))


def _paragraphs(body):
    """A notice body as separate paragraphs (blank line = new paragraph)."""
    chunks = [part.strip() for part in (body or "").replace("\r\n", "\n").split("\n\n")]
    return [part for part in chunks if part]


def site_base_url():
    """https://the-live-site (no trailing slash) -- where every link and the logo in an email point.

    SITE_BASE_URL wins when set; otherwise it comes from the Site row this deployment uses (Render's SITE_ID).
    """
    explicit = getattr(settings, "SITE_BASE_URL", "")
    if explicit:
        return explicit
    try:
        from django.contrib.sites.models import Site
        domain = Site.objects.get_current().domain.strip().strip("/")
    except Exception:
        domain = ""
    if not domain:
        return "http://127.0.0.1:8000"
    local = domain.startswith(("127.", "localhost", "0.0.0.0", "[::1]"))
    return f"{'http' if local else 'https'}://{domain}"


def shop_info():
    """The shop's contact details, as the admin's Edit Profile page has them."""
    from gowns.models import SiteSettings
    shop = SiteSettings.load()
    country = " ".join(part for part in (shop.shop_country, shop.shop_postal_code) if part)
    address = ", ".join(part for part in (shop.shop_street, shop.shop_city, country) if part)
    facebook = shop.facebook_url if (shop.facebook_url or "").startswith(("http://", "https://")) else ""
    return {"phone": shop.phone or "", "facebook_url": facebook, "address": address}


# ---- building one email -----------------------------------------------------------------------------------------
def _content(kind, data, shop):
    """What an email of this kind says. `data` keys: first_name, reference_code, items [(gown, dates)],
    deposit / total (formatted), text (a notice body), reason (a rejection reason)."""
    code = data.get("reference_code", "")
    contact = []
    if shop.get("phone"):
        contact.append(f"call {shop['phone']}")
    if shop.get("facebook_url"):
        contact.insert(0, "message us on Facebook")
    reach_us = (" or ".join(contact) + ".") if contact else "contact the shop."

    content = {
        "subject": "",
        "heading": "",
        "preheader": "",
        "paragraphs": [],
        "note": None,
        "summary": False,
        "money": False,
        "button_label": "View my reservation",
        "button_url_name": "gowns:orders",
    }
    if kind == RECEIVED:
        content.update(
            subject=f"We received your reservation {code}",
            heading="We received your reservation",
            preheader="We're checking your GCash payment. You'll get another email once it's approved.",
            paragraphs=["Thanks for booking with Arabela. We're now checking your GCash payment, and you'll get "
                        "another email as soon as your reservation is approved.",
                        "Pick-up is at the shop, 1:00 PM to 7:00 PM only."],
            summary=True, money=True,
        )
    elif kind == APPROVED:
        content.update(
            subject=f"Your reservation {code} is approved",
            heading="Your reservation is approved",
            preheader="Your payment was verified and your booking is confirmed.",
            paragraphs=["Good news — your payment was verified and your booking is confirmed.",
                        "We'll send you a reminder before your pick-up date. Pick-up is at the shop, 1:00 PM to 7:00 PM only."],
            summary=True, money=True,
        )
    elif kind == REJECTED:
        content.update(
            subject=f"Update on your reservation {code}",
            heading="We couldn't approve your reservation",
            preheader="Please read the reason from the shop.",
            paragraphs=["We're sorry — we weren't able to approve this reservation.",
                        f"If you have any questions, {reach_us}"],
            note={"tone": "quiet", "title": "Reason from the shop",
                  "text": data.get("reason") or "Please contact the shop for details."},
            summary=True,
        )
    elif kind == CANCELLED:
        content.update(
            subject=f"Your reservation {code} was cancelled",
            heading="Your reservation was cancelled",
            preheader="Your reservation was cancelled by Arabela.",
            paragraphs=["Your reservation was cancelled by Arabela. Your security deposit is not refunded."
                        + (f" The {data['over_back']} you paid besides it will be returned to you." if data.get("over_back") else ""),
                        f"If you would like to book again, {reach_us}"],
            note={"tone": "quiet", "title": "Why it was cancelled",
                  "text": data.get("reason") or "Please contact the shop for details."},
            summary=True,
        )
    elif kind == GOWN_CANCELLED:
        content.update(
            subject=f"A gown in your reservation {code} was cancelled",
            heading="A gown in your reservation was cancelled",
            preheader="Arabela cancelled part of your reservation. The rest is unchanged.",
            paragraphs=[f"Arabela cancelled part of your reservation {code}. The rest of your reservation is unchanged."
                        + (f" The {data['rental_back']} rental you paid for the cancelled gown will be returned to you." if data.get("rental_back") else ""),
                        f"If you have any questions, including about your payment, {reach_us}"],
            note={"tone": "quiet", "title": "What was cancelled",
                  "text": data.get("reason") or "Please contact the shop for details."},
        )
    elif kind == DEPOSIT_SETTLED:
        content.update(
            subject=f"Your security deposit is settled - {code}",
            heading="Your security deposit is settled",
            preheader="Your reservation is complete. Thank you for renting with Arabela.",
            paragraphs=[data.get("text") or "Your security deposit has been settled. This reservation is complete.",
                        "Thank you for renting with Arabela — we hope to see you again."],
            summary=True,
        )
    elif kind == REMINDER:
        content.update(
            subject="A reminder from Arabela",
            heading="A reminder about your rental",
            preheader=(data.get("text") or "")[:110],
            paragraphs=_paragraphs(data.get("text")),
        )
    elif kind == OVERDUE:
        content.update(
            subject="Your Arabela gown is overdue",
            heading="Your gown is overdue",
            preheader="Please return your gown to Arabela as soon as possible.",
            note={"tone": "warning", "title": "Please return your gown", "text": data.get("text") or ""},
        )
    elif kind == ACCOUNT_FLAGGED:
        content.update(
            subject="Important notice about your Arabela account",
            heading="A notice about your account",
            preheader="Please read this message from Arabela.",
            paragraphs=_paragraphs(data.get("text")),
            button_label="Open my messages", button_url_name="gowns:messages",
        )
    elif kind == ACCOUNT_UNFLAGGED:
        content.update(
            subject="Your Arabela account is no longer flagged",
            heading="Your account is no longer flagged",
            preheader="Your account is back in good standing.",
            paragraphs=_paragraphs(data.get("text")),
            button_label="Open my messages", button_url_name="gowns:messages",
        )
    elif kind == PAYMENT_NOTICE:
        content.update(
            subject=data.get("subject") or "A payment update from Arabela",
            heading=data.get("heading") or "A payment update",
            preheader=(data.get("text") or "")[:110],
            paragraphs=_paragraphs(data.get("text")),
            summary=True,
        )
        if data.get("receipt_number"):
            content["highlight"] = {"label": "Receipt no.", "value": data["receipt_number"]}
        if data.get("receipt_path"):
            content.update(button_label="View my receipt", button_path=data["receipt_path"])
        elif data.get("button_path"):
            content.update(button_label=data.get("button_label") or "View my reservation", button_path=data["button_path"])
    elif kind == GOWN_READY:
        content.update(
            subject=f"Your gown is ready for pick-up - {code}" if code else "Your gown is ready for pick-up",
            heading="Your gown is ready",
            preheader=(data.get("text") or "")[:110],
            paragraphs=_paragraphs(data.get("text")),
        )
    else:
        raise ValueError(f"Unknown email kind: {kind!r}")
    return content


def build_email(kind, data, *, base_url=None, shop=None, inline_logo=False):
    """A BuiltEmail (subject, plain text, HTML) for one email. Reads nothing from the database unless `base_url` /
    `shop` are not given. Everything a customer typed is escaped by the template. `inline_logo=True` makes the HTML
    use the logo attached to the email (see _make_message); the admin preview uses the hosted copy instead."""
    base_url = base_url if base_url is not None else site_base_url()
    shop = shop if shop is not None else shop_info()
    return render_email(_content(kind, data, shop), data, base_url=base_url, shop=shop, inline_logo=inline_logo)


def render_email(content, data, *, base_url=None, shop=None, inline_logo=False):
    """The shop's one email layout filled with `content` (what _content() returns, or the owner emails' own). Optional keys
    beyond _content()'s: `highlight` {label, value} -- a big boxed value such as a confirmation code; `button_url` -- a full
    link for the button; `button_path` -- a path on the shop's own site (used when there is no `button_url_name`)."""
    base_url = base_url if base_url is not None else site_base_url()
    shop = shop if shop is not None else shop_info()
    inline_logo = bool(inline_logo and _logo_bytes())

    rows = []
    if content["summary"] and data.get("reference_code"):
        rows.append({"label": "Booking code", "value": data["reference_code"], "sub": ""})
        for gown, dates in data.get("items", []):
            rows.append({"label": "Gown", "value": gown, "sub": dates})
        if content["money"] and data.get("deposit"):
            rows.append({"label": "Security deposit", "value": data["deposit"], "sub": "Refundable when you return the gown"})
        if content["money"] and data.get("deduction"):
            rows.append({"label": "Off your deposit", "value": "- " + data["deduction"],
                         "sub": "Booked days outside the free days (2 before and 2 after your event), taken from the deposit when the gown is returned"})
        if content["money"] and data.get("over"):
            rows.append({"label": "Over your deposit", "value": data["over"], "sub": "Booked days that cost more than the deposit, paid with it"})
        if content["money"] and data.get("total"):
            rows.append({"label": "Total", "value": data["total"], "sub": ""})

    context = {
        "subject": content["subject"],
        "heading": content["heading"],
        "preheader": content["preheader"],
        "greeting": f"Hi {data.get('first_name') or 'there'},",
        "paragraphs": content["paragraphs"],                       # plain text (the .txt version)
        "paragraphs_html": [_html_text(p) for p in content["paragraphs"]],
        "note": dict(content["note"], html=_html_text(content["note"]["text"])) if content["note"] else None,
        "rows": rows,
        "highlight": content.get("highlight"),
        "button_label": content["button_label"],
        "button_url": content.get("button_url") or base_url + (content.get("button_path") or reverse(content["button_url_name"])),
        "logo_url": f"cid:{_LOGO_CID}" if inline_logo else base_url + static("images/email/arabela-logo-white.png"),
        "home_url": base_url + "/",
        "shop": shop,
        "year": timezone.localdate().year,
    }
    return BuiltEmail(
        subject=content["subject"],
        text=render_to_string("emails/email.txt", context).strip() + "\n",
        html=render_to_string("emails/email.html", context),
        inline_logo=inline_logo,
    )


# ---- the data behind each kind ---------------------------------------------------------------------------------
def _reservation_data(reservation, text=""):
    # A gown the shop cancelled before pick-up is no longer part of the reservation, so it isn't listed as if it still were
    # (unless every gown was cancelled, when the cancelled booking lists them all).
    every = list(reservation.items.all())
    kept = [item for item in every if item.stage != item.Stage.CANCELLED] or every
    items = [(item.gown_name, _date_range(item.rental_date, item.return_date) + (f", event {item.effective_event_date:%b} {item.effective_event_date.day}"
                                                                                 if item.uses_free_days else "")) for item in kept]
    # The booked days outside the free days: what will come out of the deposit (reservations/ledger.py), shown from the first email on.
    from reservations import ledger
    rate = int(reservation.late_fee_per_day or 0)
    extra = sum(sum(ledger.booked_extra_days(item)) for item in kept if item.stage != item.Stage.CANCELLED) * rate
    # A booking that pays what is over the deposit when booking: that part is shown on its own, not as coming out of the deposit.
    over = reservation.upfront_extra if reservation.pays_over_deposit else 0
    if over:
        extra = min(extra, int(reservation.security_deposit))
    from reservations import cancellation
    back = cancellation.money_back(reservation) if reservation.status == reservation.Status.CANCELLED else 0
    # Rental paid for a gown the shop cancelled while the booking carries on: still to be returned.
    rental_back = (ledger.statement(reservation).rental_to_return
                   if reservation.status != reservation.Status.CANCELLED and any(i.rental_dropped for i in every) else 0)
    return {
        "first_name": _first_name(reservation.customer_name),
        "reference_code": reservation.reference_code,
        "items": items,
        "deposit": _peso(reservation.security_deposit),
        "deduction": _peso(extra) if extra > 0 else "",
        "over": _peso(over) if over else "",
        "over_back": _peso(back) if back else "",
        "rental_back": _peso(rental_back) if rental_back else "",
        "total": _peso(reservation.total_amount + (over or 0)),
        "text": text,
    }


def _account_first_name(user):
    profile = getattr(user, "profile", None)
    return _first_name((profile.display_name if profile else "") or user.first_name)


def _deliverable_address(user):
    """The account's email address, or "" when it must not be emailed (no account, no address, or a placeholder address).
    Whoever booked is emailed -- including the owner or staff testing with their own booking: skipping staff accounts
    silently dropped the owner's own test emails."""
    if user is None:
        return ""
    address = (user.email or "").strip()
    if "@" not in address:
        return ""
    domain = address.rsplit("@", 1)[1].lower()
    if domain in _NEVER_EMAIL_DOMAINS or domain.endswith(_NEVER_EMAIL_SUFFIXES):
        return ""
    return address


def _why_not_deliverable(user):
    """The plain-words reason _deliverable_address() refused this account, for the log (Render > Logs)."""
    if user is None:
        return "there is no account"
    address = (user.email or "").strip()
    if "@" not in address:
        return "the account has no email address"
    return "the address is a placeholder (example.com, .invalid, .test ...)"


def _mask(address):
    name, _, domain = address.partition("@")
    return f"{name[:1]}***@{domain}"


# ---- what happened to each email (the owner's "Email history" on the Customer emails page) ----------------------------------
# Every attempt is saved as a CustomerEmailLog row, so the answer to "did this customer get their email?" survives a restart.
# Saving is a side channel like the emails themselves: a failure to save is logged and never stops an email. The last few
# attempts are ALSO kept in memory (masked addresses): that is what the page shows until the database table exists (the
# migration has not been applied yet) and what a test reads.
_RECENT = collections.deque(maxlen=40)
HISTORY_KEEP_DAYS = 180
_WORKER_NAME = "customer-email-worker"


def _reference_in(text):
    """The booking code mentioned in a notice ('... Reference: RSV-2026-0058.'), or ""."""
    found = re.search(r"RSV-\d{4}-\d+", text or "")
    return found.group(0) if found else ""


def _prune_history():
    from accounts.models import CustomerEmailLog

    CustomerEmailLog.objects.filter(created_at__lt=timezone.now() - timedelta(days=HISTORY_KEEP_DAYS)).delete()


def _save_history(kind, address, outcome, reason, reference):
    """Writes one CustomerEmailLog row. Never raises. The sending thread has its own database connection, closed again
    straight after the write so it never holds one of the host's few connections while it waits for the next email."""
    in_worker = threading.current_thread().name == _WORKER_NAME
    if in_worker and not getattr(settings, "CUSTOMER_EMAIL_HISTORY_IN_WORKER", True):
        return
    try:
        from accounts.models import CustomerEmailLog

        with transaction.atomic():
            CustomerEmailLog.objects.create(
                kind=(kind or "")[:30], reference_code=(reference or "")[:30], to_address=(address or "")[:254],
                outcome=outcome, reason=(reason or "")[:400],
            )
            if random.random() < 0.02:          # now and then, so the table never grows without limit
                _prune_history()
    except Exception as exc:
        logger.warning("Could not save the email history row (the email itself is unaffected): %s", exc)
    finally:
        if in_worker:
            connection.close()


def _note(kind, address, outcome, reason="", reference=""):
    """outcome: 'sent', 'failed' or 'skipped'. Saved to the history table; the in-memory copy keeps the address masked."""
    _RECENT.appendleft({
        "at": timezone.now(), "kind": kind, "label": KIND_LABELS.get(kind, "Test email" if kind == "test" else kind),
        "to": _mask(address) if "@" in (address or "") else "", "outcome": outcome, "reason": reason, "reference": reference,
    })
    _save_history(kind, address, outcome, reason, reference)


def recent_attempts():
    """Newest first, from memory: [{at, kind, label, to, outcome, reason, reference}]."""
    return list(_RECENT)


# ---- sending -------------------------------------------------------------------------------------------------------
_QUEUE = queue.Queue(maxsize=200)
_worker = None
_worker_lock = threading.Lock()
_ATTEMPTS = 2
_RETRY_DELAY_SECONDS = 4


def explain_send_error(exc):
    """A sentence the owner can act on, for the 'Send test to me' button and the logs."""
    from accounts.email_backends import EmailRelayError

    if isinstance(exc, EmailRelayError):
        return str(exc)
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return ("Gmail refused the login. EMAIL_HOST_USER / EMAIL_HOST_PASSWORD must be the shop's Gmail address and "
                "a Gmail App Password (16 letters), not the normal Gmail password.")
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return "The mail server did not accept that recipient address."
    if isinstance(exc, (smtplib.SMTPSenderRefused, smtplib.SMTPDataError)):
        return f"The mail server refused the email (it may be at its daily sending limit): {exc}"
    if isinstance(exc, (smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected, TimeoutError, socket.timeout,
                        ConnectionError, OSError)):
        return ("Could not reach the mail server (timed out or blocked). Render's FREE plan blocks outgoing Gmail/SMTP "
                "(ports 25, 465, 587): use the free Google relay (apps_script/mail_relay.gs, see README) or upgrade "
                "the Render service to a paid plan.")
    return f"{type(exc).__name__}: {exc}"


def _send_now(message, kind=""):
    """Send one email, retrying once. Never raises. Returns True when it went out."""
    reason = ""
    for attempt in range(1, _ATTEMPTS + 1):
        try:
            message.send(fail_silently=False)
            logger.info("Customer email sent: kind=%s to=%s", kind, _mask(message.to[0]))
            _note(kind, message.to[0], "sent", reference=getattr(message, "history_reference", ""))
            return True
        except Exception as exc:
            reason = explain_send_error(exc)
            logger.warning("Customer email attempt %d/%d failed: kind=%s to=%s -- %s",
                           attempt, _ATTEMPTS, kind, _mask(message.to[0]), reason)
            if attempt < _ATTEMPTS:
                time.sleep(_RETRY_DELAY_SECONDS)
    logger.error("Customer email NOT sent: kind=%s to=%s (the in-site notice is unaffected)", kind, _mask(message.to[0]))
    _note(kind, message.to[0], "failed", reason, getattr(message, "history_reference", ""))
    return False


def _worker_loop():
    while True:
        message, kind = _QUEUE.get()
        try:
            _send_now(message, kind)
        except Exception:
            logger.exception("Customer email worker error")
        finally:
            _QUEUE.task_done()


def _enqueue(message, kind):
    """Hand an email to the single background worker (or send it right here when background sending is off,
    which is how the tests keep everything in order)."""
    if not getattr(settings, "CUSTOMER_EMAILS_BACKGROUND", True):
        _send_now(message, kind)
        return
    global _worker
    with _worker_lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_worker_loop, name=_WORKER_NAME, daemon=True)
            _worker.start()
    try:
        _QUEUE.put_nowait((message, kind))
    except queue.Full:
        logger.error("Customer email queue is full; dropped kind=%s (the in-site notice is unaffected)", kind)
        _note(kind, message.to[0], "failed", "Too many emails were waiting to be sent, so this one was dropped.",
              getattr(message, "history_reference", ""))


class _EmailWithLogo(EmailMultiAlternatives):
    """A normal email whose HTML part carries the logo as an inline picture: the HTML and the image sit together in
    a multipart/related part, the standard way to embed an image the HTML refers to as cid:... (Django 6 no longer
    lets a message pick its own container types, so the picture is added when the message is assembled)."""

    logo_png = None

    def message(self, *, policy=email_policy.default):
        msg = super().message(policy=policy)
        if self.logo_png:
            html_part = msg.get_body(preferencelist=("html",))
            if html_part is not None:
                html_part.add_related(
                    self.logo_png, "image", "png", cid=f"<{_LOGO_CID}>", disposition="inline", filename="arabela-logo.png",
                )
        return msg


def _make_message(built, to_address, subject=None):
    """The real email (plain text + HTML, logo attached inline). Used for customer emails AND the owner's test
    button, so a test shows exactly what a customer would get."""
    message = _EmailWithLogo(
        subject=subject or built.subject, body=built.text, from_email=settings.DEFAULT_FROM_EMAIL,
        to=[to_address], headers=_HEADERS,
    )
    message.attach_alternative(built.html, "text/html")
    if built.inline_logo:
        message.logo_png = _logo_bytes()
    return message


def _deliver(user, kind, data):
    reference = data.get("reference_code") or _reference_in(data.get("text", ""))
    address = _deliverable_address(user)
    if not address:
        # A warning, not an info line: the owner searching the logs for "why did nobody get an email?" must find this.
        why = _why_not_deliverable(user)
        logger.warning("Customer email NOT sent: kind=%s account=#%s -- %s", kind, getattr(user, "pk", None), why)
        _note(kind, getattr(user, "email", "") or "", "skipped", why[:1].upper() + why[1:] + ".", reference)
        return False
    message = _make_message(build_email(kind, data, inline_logo=True), address)
    message.history_reference = reference          # shown beside the email in the owner's history
    _enqueue(message, kind)
    return True


# ---- the hooks ---------------------------------------------------------------------------------------------------------
def _guarded(function, *args):
    """Runs a hook; whatever goes wrong is logged and swallowed -- an email can never break the real action."""
    try:
        function(*args)
    except Exception:
        logger.exception("Customer email hook failed (the booking/notice itself is unaffected)")


def _email_for_event(event_id, kind):
    from reservations.models import ReservationStatusEvent

    event = ReservationStatusEvent.objects.select_related("reservation__customer").get(pk=event_id)
    # Only an EARLIER identical event suppresses this one. (If both a double-click's events looked at "any other
    # one", each would skip itself and the customer would get nothing.)
    earlier = ReservationStatusEvent.objects.filter(
        reservation_id=event.reservation_id, label=event.label, pk__lt=event.pk,
        occurred_at__gte=event.occurred_at - DUPLICATE_WINDOW,
    )
    if kind == GOWN_CANCELLED:
        # Two DIFFERENT gowns cancelled a minute apart are two real notices; only the very same line twice is a double click.
        earlier = earlier.filter(detail=event.detail)
    if earlier.exists():
        logger.info("Customer email skipped (same event just sent): kind=%s", kind)
        return
    reservation = event.reservation
    data = _reservation_data(reservation, text=event.detail if kind == DEPOSIT_SETTLED else "")
    if kind in (REJECTED, CANCELLED, GOWN_CANCELLED):
        data["reason"] = event.detail
    _deliver(reservation.customer, kind, data)


def _email_for_message(message_id, kind):
    from accounts.models import CustomerMessage

    message = CustomerMessage.objects.select_related("recipient", "recipient__profile").get(pk=message_id)
    user = message.recipient
    data = {"first_name": _account_first_name(user), "text": message.body}
    _deliver(user, kind, data)


def on_status_event_saved(sender, instance, created, **kwargs):
    # raw=True is Django loading a backup/fixture (loaddata): old rows being put back must never email anyone.
    if kwargs.get("raw") or not created or not getattr(settings, "CUSTOMER_EMAILS_ENABLED", False):
        return
    kind = EVENT_KINDS.get(instance.label)
    if kind is None or instance.staff_only or instance.item_id or getattr(instance, "quiet", False):
        return
    # A booking staff recorded for a walk-in with no website account has nobody to email (and no "skipped" line belongs in
    # the owner's email history for it either).
    from reservations.models import Reservation
    if not Reservation.objects.filter(pk=instance.reservation_id, customer__isnull=False).exists():
        return
    pk = instance.pk
    transaction.on_commit(lambda: _guarded(_email_for_event, pk, kind))


def on_customer_message_saved(sender, instance, created, **kwargs):
    # raw=True is Django loading a backup/fixture (loaddata): old rows being put back must never email anyone.
    if kwargs.get("raw") or not created or not getattr(settings, "CUSTOMER_EMAILS_ENABLED", False):
        return
    from accounts.models import CustomerMessage

    kind = {
        CustomerMessage.Category.RESERVATION_REMINDER: REMINDER,
        CustomerMessage.Category.RETURN_OVERDUE: OVERDUE,
        CustomerMessage.Category.ACCOUNT_FLAGGED: ACCOUNT_FLAGGED,
        CustomerMessage.Category.ACCOUNT_UNFLAGGED: ACCOUNT_UNFLAGGED,
    }.get(instance.category)
    if kind is None:
        return
    pk = instance.pk
    transaction.on_commit(lambda: _guarded(_email_for_message, pk, kind))


def email_customer_message(message):
    """The email a NEW message gets, for an overdue notice that was brought up to date in place instead of being added
    again (reservations/reminders.py). Same rules: only when customer emails are on, only after the database commits."""
    on_customer_message_saved(type(message), message, created=True)


def connect_signals():
    """Called once when the accounts app starts (accounts/apps.py)."""
    from django.db.models.signals import post_save
    from accounts.models import CustomerMessage
    from reservations.models import ReservationStatusEvent

    post_save.connect(on_customer_message_saved, sender=CustomerMessage, dispatch_uid="customer_email_message")
    post_save.connect(on_status_event_saved, sender=ReservationStatusEvent, dispatch_uid="customer_email_event")


# ---- previews and the owner's test button (admin "Customer emails" page) -----------------------------------------------
def sample_data(kind):
    data = {
        "first_name": "Rainer",
        "reference_code": "RSV-2026-0054",
        "items": [("Wedding Gown 17", "Oct 13 – Oct 17, 2026"), ("Evening Gown 4", "Oct 13 – Oct 17, 2026")],
        "deposit": _peso(4000),
        "total": _peso(26500),
        "text": "",
        "reason": "We couldn't match the GCash payment to your receipt. Please message us the reference number.",
    }
    if kind == CANCELLED:
        data["reason"] = "The gown was not picked up."
    if kind == GOWN_CANCELLED:
        data["reason"] = "Wedding Gown 17 and Evening Gown 4: The gowns were not picked up."
    data["text"] = {
        DEPOSIT_SETTLED: "Your security deposit has been settled. This reservation is complete.",
        REMINDER: "Reminder: Wedding Gown 17 is due back tomorrow, October 17, 2026. Returning on time keeps your "
                  "security deposit fully refundable. Reference: RSV-2026-0054.",
        OVERDUE: "Wedding Gown 17 was due back on October 17, 2026 and is now 2 days overdue. Please return it to "
                 "Arabela as soon as possible -- overdue rentals may affect your security deposit refund. "
                 "Reference: RSV-2026-0054.",
        ACCOUNT_FLAGGED: "Your account has been flagged automatically after 15 cancelled or abandoned reservations. "
                         "You can still browse the collection and book. Your account is marked for our staff to review, and we "
                         "may contact you about it. If you think this is a mistake, please contact us.",
        ACCOUNT_UNFLAGGED: "Your account is no longer flagged.",
        PAYMENT_NOTICE: "Payment received ₱2,000.00 for RSV-2026-0054 (Deposit, Cash). Receipt PR-2026-000123. "
                        "Balance still to pay at the shop: ₱3,500.00.",
        GOWN_READY: "Good news! Wedding Gown 17 is ready for pick-up at Arabela on Tuesday, October 13, 2026 (1:00 PM to 7:00 PM only). "
                    "Reference: RSV-2026-0054.",
    }.get(kind, "")
    if kind == PAYMENT_NOTICE:
        data.update(subject="Payment received PHP 2,000.00 - receipt PR-2026-000123", heading="We received your payment",
                    receipt_number="PR-2026-000123", receipt_path="/reservations/")
    return data


def sample_email(kind):
    return build_email(kind, sample_data(kind))


def send_test_email(kind, to_address):
    """Sends a sample of `kind` to `to_address` right now (not in the background) so the owner sees the real
    result. Works whether or not CUSTOMER_EMAILS_ENABLED is on. Returns (ok, message)."""
    if kind not in KIND_LABELS:
        return False, "Unknown email type."
    if "@" not in (to_address or ""):
        return False, "Your admin account has no email address. Add one in Edit Profile, then try again."
    built = build_email(kind, sample_data(kind), inline_logo=True)
    message = _make_message(built, to_address, subject=f"[TEST] {built.subject}")
    try:
        message.send(fail_silently=False)
    except Exception as exc:
        logger.warning("Test email failed: %s", explain_send_error(exc))
        _note("test", to_address, "failed", explain_send_error(exc))
        return False, explain_send_error(exc)
    _note("test", to_address, "sent")
    return True, f"Sent to {to_address}. It usually arrives within a minute -- check Spam too."


def delivery_status():
    """What the admin page shows about how emails would go out right now."""
    backend = getattr(settings, "EMAIL_BACKEND", "")
    base_url = site_base_url()
    warnings = []
    if backend.endswith("smtp.EmailBackend"):
        method = "Gmail over SMTP"
        configured = bool(getattr(settings, "EMAIL_HOST_USER", "") and getattr(settings, "EMAIL_HOST_PASSWORD", ""))
        if configured:
            warnings.append("Render's FREE plan blocks SMTP. If this site runs on the Free plan, use the Google relay.")
    elif backend.endswith("AppsScriptRelayBackend"):
        method = "Google relay (over HTTPS)"
        configured = bool(getattr(settings, "EMAIL_RELAY_URL", "") and getattr(settings, "EMAIL_RELAY_SECRET", ""))
    else:
        method = "Test mode (no real email leaves the server)"
        configured = False
    if base_url.startswith("http://") and not base_url.startswith(("http://127.", "http://localhost")):
        warnings.append("Links in emails use http:// instead of https://.")
    if "example.com" in base_url or "127.0.0.1" in base_url or "localhost" in base_url:
        warnings.append("Links in emails point to a local/test address. On the live site this must be the real address.")
    return {
        "enabled": bool(getattr(settings, "CUSTOMER_EMAILS_ENABLED", False)),
        "method": method,
        "configured": configured,
        "from_address": settings.DEFAULT_FROM_EMAIL,
        "base_url": base_url,
        "warnings": warnings,
    }
