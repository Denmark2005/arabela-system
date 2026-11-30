"""Test helper only."""
from django.utils import timezone

def in_the_morning(test):
    """The pick-up rules read 10:00 today, so "today" never turns into "missed" when the tests run after 7 PM."""
    from unittest.mock import patch

    clock = patch("reservations.pickup_rules._local", lambda now=None: timezone.localtime(now) if now else timezone.localtime().replace(hour=10, minute=0))
    clock.start()
    test.addCleanup(clock.stop)
