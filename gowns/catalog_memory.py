"""The customer pages' search list, kept in the server's memory for a short while.

Every page of the site (the customer pages; the admin pages do not draw it) used to read every bookable gown from the database to build the list
the search box uses: the slowest thing the site does, repeated for every visitor. The list is only READ by the pages, never changed, so one copy
is shared by all of them.

It is built again:
  * at once when a gown is saved or deleted (`forget`, connected in gowns/apps.py) -- also when that happens while a copy is being built, so the
    copy that was being built is not kept;
  * when the categories differ from the ones it was built for (an added or removed category changes the links in it);
  * when it is older than settings.SEARCH_CATALOG_CACHE_SECONDS (a change made without save(), such as a bulk update, is seen within that time).

With SEARCH_CATALOG_CACHE_SECONDS at 0 (the tests) nothing is kept and every call builds it, as before. One server process holds its own copy, so
a second process would see a change at most that many seconds late."""
import threading
import time

from django.conf import settings

_lock = threading.Lock()
_version = 0            # goes up with every forget(): a copy built before it is not kept
_held = None            # (when it was built, what it was built for, the list)


def forget(*args, **kwargs):
    global _version, _held
    with _lock:
        _version += 1
        _held = None


def remembered(shape, build):
    """build() the first time, then the same list again while it is fresh, for the same `shape` (what the list was built for)."""
    global _held
    seconds = getattr(settings, "SEARCH_CATALOG_CACHE_SECONDS", 0)
    if seconds <= 0:
        return build()
    with _lock:
        held, version = _held, _version
    if held is not None and held[1] == shape and time.monotonic() - held[0] < seconds:
        return held[2]
    started = time.monotonic()
    built = build()
    with _lock:
        if _version == version:
            _held = (started, shape, built)
    return built
