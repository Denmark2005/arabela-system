"""Keeping what a released block was (gowns.models.ReleasedBlock), for Gown Monitoring's "Released" list.

Releasing a block deletes it, so the days open for customers at once. record() is called by the Release endpoint (the one Gown Catalog and Gown
Monitoring both use) in the same request, and only keeps what was there. It changes no rule: nothing in availability reads the record, and a failure
to write it can never stop the release."""
from django.db import DatabaseError, transaction

from accounts.roles import staff_display_name
from gowns.models import ReleasedBlock
from reservations.models import ReservationItem


def record(block, user):
    """Save the record for `block` (already deleted, or about to be: only its own fields are read) and who released it. Returns it, or None when it
    could not be saved -- for example before `python manage.py migrate` has made the table -- so releasing works as it always did."""
    try:
        with transaction.atomic():
            reference = ""
            if block.auto_for_item_id:
                reference = ReservationItem.objects.filter(pk=block.auto_for_item_id).values_list("reservation__reference_code", flat=True).first() or ""
            who = user if getattr(user, "pk", None) else None
            return ReleasedBlock.objects.create(
                gown_id=block.gown_id, start_date=block.start_date, end_date=block.end_date, reason=block.reason, note=block.note,
                booking_reference=reference, blocked_at=block.created_at, released_by=who, released_by_name=staff_display_name(user) if who else "")
    except DatabaseError:
        return None
