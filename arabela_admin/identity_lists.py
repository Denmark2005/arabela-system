"""The ID Checks page's list, filtered and paged by the SERVER (the same way as the Payments tabs: arabela_admin/payments_lists.py).

Every button under the search box is a real link whose address holds the filters (so Back, a refresh, a bookmark and an old link keep working). The three cards, the
number on every button and the list all come from ONE set of filters, so no number can contradict another, and a button's own number counts what the OTHER filters leave.
This file holds only the rules (what a filter means, what is counted, how the links are written); identity_views.py draws the page.

  q (name, mobile, email, booking), status (review verified checking declined unfinished expired), how (online walkin counter), kind (an ID kind), from, to, page
  Older links: ?show=review is status=review, ?show=all is every status.
"""
from datetime import timedelta
from types import SimpleNamespace

from django.db.models import Case, DateTimeField, IntegerField, Min, Q, Value, When
from django.db.models.functions import Coalesce
from django.utils import timezone

from reservations import identity
from reservations.models import IdentityCheck

from . import payments_lists as shared

PER_PAGE = 15
S = IdentityCheck.Status
SRC = IdentityCheck.Source
DEFAULTS = {"status": "all", "how": "all", "kind": "all"}
STATUS_KEYS = ("review", "verified", "checking", "declined", "unfinished", "expired")
HOW_KEYS = {"online": SRC.ONLINE, "walkin": SRC.WALKIN, "counter": SRC.COUNTER}
SOON_DAYS = 30                       # "ends soon": a verified ID with this many days or fewer left


def status_q(key, now):
    """What each result button means."""
    if key == "review":
        return Q(status=S.REVIEW)
    if key == "verified":
        return Q(status=S.APPROVED, expires_at__gt=now)
    if key == "checking":
        return Q(status=S.PENDING)
    if key == "declined":
        return Q(status=S.DECLINED)
    if key == "unfinished":
        return Q(status__in=(S.EXPIRED, S.CANCELLED))
    return Q(status=S.APPROVED) & ~Q(expires_at__gt=now)          # expired: approved, but its 12 months are over


def read_filters(params):
    """The filters in the address, cleaned. Anything unknown falls back to 'no filter' rather than an error."""
    start, end, first, last, problem = shared.read_dates(params)
    status = params.get("status")
    if status not in STATUS_KEYS:
        status = "review" if params.get("show") == "review" else "all"            # an older link: ?show=review
    how = params.get("how")
    kind = params.get("kind")
    return SimpleNamespace(
        q=(params.get("q") or "").strip()[:80],
        status=status,
        how=how if how in HOW_KEYS else "all",
        kind=kind if kind in IdentityCheck.IdType.values else "all",
        start=start, end=end, first=first, last=last, problem=problem)


def values(f):
    """The filters as they sit in the address."""
    return {"q": f.q, "status": f.status, "how": f.how, "kind": f.kind, "from": f.start, "to": f.end}


def rows(f, now=None, skip=()):
    """Every check the filters allow, leaving out the filters named in `skip` (a button's own number counts what the OTHER filters leave)."""
    now = now or timezone.now()
    found = IdentityCheck.objects.annotate(seen_on=Coalesce("decided_at", "created_at"))
    if f.q and "q" not in skip:
        digits = identity.phone_digits(f.q)
        match = (Q(subject_name__icontains=f.q) | Q(customer__email__icontains=f.q) | Q(customer__profile__display_name__icontains=f.q)
                 | Q(reservations__reference_code__icontains=f.q))
        if len(digits) >= 4:
            match |= Q(subject_phone__contains=digits)
        found = found.filter(match).distinct()
    if f.status != "all" and "status" not in skip:
        found = found.filter(status_q(f.status, now))
    if f.how != "all" and "how" not in skip:
        found = found.filter(source=HOW_KEYS[f.how])
    if f.kind != "all" and "kind" not in skip:
        found = found.filter(id_type=f.kind)
    if "dates" not in skip:
        found = shared.in_dates(found, "seen_on", f.first, f.last, f.problem)
    return found


def ordered(found):
    """The ones waiting for the owner first (oldest first, so the one that waited longest is on top), then the newest."""
    return found.annotate(
        wait_rank=Case(When(status=S.REVIEW, then=Value(0)), default=Value(1), output_field=IntegerField()),
        wait_since=Case(When(status=S.REVIEW, then="created_at"), default=None, output_field=DateTimeField()),
    ).order_by("wait_rank", "wait_since", "-seen_on", "-id")


def counts(f, now=None):
    """Every number the page shows: the result buttons (and the three cards, which are the same buttons), and the 'checked how' buttons."""
    now = now or timezone.now()
    by_status = rows(f, now, skip=("status",))
    status = {"all": by_status.count()}
    for key in STATUS_KEYS:
        status[key] = by_status.filter(status_q(key, now)).count()
    by_how = rows(f, now, skip=("how",))
    how = {"all": by_how.count()}
    for key, source in HOW_KEYS.items():
        how[key] = by_how.filter(source=source).count()
    oldest = by_status.filter(status_q("review", now)).aggregate(first=Min("created_at"))["first"]
    ending = by_status.filter(status_q("verified", now), expires_at__lte=now + timedelta(days=SOON_DAYS)).count()
    return {"status": status, "how": how, "oldest_review": oldest, "ending_soon": ending}


def ago(moment, now=None):
    """'20 min', '3 h', '2 days': how long ago a moment was (for 'has waited ...')."""
    seconds = max(0, int(((now or timezone.now()) - moment).total_seconds()))
    if seconds < 3600:
        return f"{max(1, seconds // 60)} min"
    if seconds < 86400:
        return f"{seconds // 3600} h"
    return shared.plural(seconds // 86400, "day")


def summary(f, total):
    """The line under the buttons: what is on screen."""
    parts = [shared.plural(total, "ID check")]
    words = {"review": "waiting for your review", "verified": "verified", "checking": "being checked", "declined": "declined", "unfinished": "not finished", "expired": "past their 12 months"}
    if f.status != "all":
        parts.append(words[f.status])
    if f.how != "all":
        parts.append({"online": "checked online", "walkin": "scanned at the shop", "counter": "checked at the counter"}[f.how])
    if f.kind != "all":
        parts.append(dict(IdentityCheck.IdType.choices)[f.kind])
    dates = shared.date_words(f.first, f.last)
    if dates and not f.problem:
        parts.append(dates)
    if f.q:
        parts.append(f"matching “{f.q}”")
    return " · ".join(parts)
