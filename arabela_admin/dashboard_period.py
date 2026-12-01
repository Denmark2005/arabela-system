"""The Dashboard's "By date" part: Rental Income, the number of reservations and the transactions of the dates chosen with Rental History's five buttons
(All, Today, Last 7 days, This month, Custom dates; This month when the page opens).

  Rental Income   money counts on the day it was PAID (dashboard_money.money_between, the sums of Rental History and Payments)
  Reservations    one per booking, on the day of its first pick-up; a rejected or cancelled booking never counts (All Bookings counts the same way)
  Transactions    the payments the shop recorded in those days; a voided one is listed as Void and added to nothing"""
from datetime import datetime, time, timedelta
from urllib.parse import urlencode

from django.db.models import Count, Min, Q, Sum
from django.urls import reverse
from django.utils import timezone

from arabela_admin import dashboard_money, rental_report
from arabela_admin.views import _NON_RENTAL_STATUSES
from reservations import ledger
from reservations.models import Payment, Reservation, ReservationItem

LIST = 10                     # transactions listed; "View all" opens the rest
ALL, TODAY, WEEK, MONTH, CUSTOM = rental_report.ALL, rental_report.TODAY, rental_report.WEEK, rental_report.MONTH, rental_report.CUSTOM


def read(params, today):
    """The dates asked for in the address (?period=&from=&to=), exactly as Rental History reads them; This month when none (or an unknown one) is asked."""
    asked = {name: params.get(name) or "" for name in ("period", "from", "to")}
    if asked["period"] not in dict(rental_report.PERIODS):
        asked["period"] = MONTH
    return rental_report.read_period(asked, today)


def title(period):
    """What the list of transactions is called for these dates."""
    if period.error:
        return "Transactions"
    if period.key == ALL:
        return "All transactions"
    if period.key == TODAY:
        return "Today's transactions"
    if period.key == WEEK:
        return "Transactions: last 7 days"
    if period.key == MONTH:
        return f"Transactions: {period.start:%B %Y}"
    return f"Transactions: {rental_report.span_text(period.start, period.end)}"


def choices(period, today):
    """The five buttons: [{"key", "label", "url"}]. Custom dates opens on the dates typed before, else this month so far."""
    base = reverse("arabela_admin:dashboard")
    out = []
    for key, label in rental_report.PERIODS:
        params = {"period": key}
        if key == CUSTOM:
            params.update({"from": custom_from(period, today), "to": custom_to(period, today)})
        out.append({"key": key, "label": label, "url": f"{base}?{urlencode(params)}"})
    return out


def custom_from(period, today):
    return period.typed_from if period.key == CUSTOM else today.replace(day=1).isoformat()


def custom_to(period, today):
    return period.typed_to if period.key == CUSTOM else today.isoformat()


def _address(name, params):
    return reverse(f"arabela_admin:{name}") + ("?" + urlencode(params) if params else "")


def _dates(period, first="from", last="to"):
    out = {}
    if period.start:
        out[first] = period.start.isoformat()
    if period.end:
        out[last] = period.end.isoformat()
    return out


def income(period, today):
    """{"amount": the gown rental paid in these dates, "url": Payments sorted by that money}."""
    amount = dashboard_money.income_figures(period.start, period.end, today)["income"]
    dates = _dates(period)
    return {"amount": amount, "url": _address("payments", {"money": "income", **dates, **({"by": "paid"} if dates else {})})}


def reservations(period):
    """{"count", "url"}: the bookings whose first pick-up is in these dates, and All Bookings showing exactly those."""
    found = (Reservation.objects.exclude(status__in=_NON_RENTAL_STATUSES)
             .annotate(first_pickup=Min("items__rental_date", filter=~Q(items__stage=ReservationItem.Stage.CANCELLED)))
             .filter(first_pickup__isnull=False))
    if period.start:
        found = found.filter(first_pickup__gte=period.start)
    if period.end:
        found = found.filter(first_pickup__lte=period.end)
    params = {"month": period.start.strftime("%Y-%m")} if period.key == MONTH else {"rentals": "1", **_dates(period, "first_from", "first_to")}
    return {"count": found.count(), "url": _address("reservation_records", params)}


def _moment(day):
    """The first moment of a day on the shop's own clock."""
    return timezone.make_aware(datetime.combine(day, time.min), timezone.get_current_timezone())


def transactions(period, *, owner, limit=LIST):
    """{"rows": the newest `limit`, "count": recorded ones, "void", "more": not listed, "received", "returned", "url": every one of these dates}."""
    span = Q(is_legacy=False)
    if period.start:
        span &= Q(paid_at__gte=_moment(period.start))
    if period.end:
        span &= Q(paid_at__lt=_moment(period.end + timedelta(days=1)))
    recorded = Q(status=Payment.Status.RECORDED)
    sums = Payment.objects.filter(span).aggregate(
        count=Count("id", filter=recorded), void=Count("id", filter=~recorded),
        received=Sum("amount", filter=recorded & Q(direction=Payment.Direction.IN)),
        returned=Sum("amount", filter=recorded & Q(direction=Payment.Direction.OUT)),
    )
    rows = dashboard_money.latest_transactions(limit, within=span)
    # "View all": the owner has the list of every receipt; staff open the Payments page on the bookings with money in those days.
    dates = _dates(period)
    url = _address("payment_receipts", dates) if owner else _address("payments", {**dates, **({"by": "paid"} if dates else {})})
    return {
        "rows": rows, "count": sums["count"], "void": sums["void"], "more": max(sums["count"] + sums["void"] - len(rows), 0),
        "received": f"{ledger.money(sums['received'] or 0):,.2f}", "returned": f"{ledger.money(sums['returned'] or 0):,.2f}", "url": url,
    }
