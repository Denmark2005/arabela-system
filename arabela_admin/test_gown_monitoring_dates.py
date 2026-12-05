"""Gown Monitoring's days: "All", "Custom dates" (any two days, past ones too) on all three lists, and the Released list (what staff released).

What must stay true: the old days (Today, Tomorrow, Next 3 days, one ?date=) pick exactly what they picked before; a missing or wrong custom date can never break
the page; a gown can't be marked ready from a past pick-up whose return date has passed; finished blocks are listed quietly and capped; releasing keeps a
record of what was released and by whom; and a database without the new table (before `migrate`) changes nothing for the page or for releasing."""
import re
from datetime import date, timedelta
from unittest.mock import patch

from django.db import DatabaseError, connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.models import AuditLog
from arabela_admin import monitoring, test_gown_monitoring as base
from arabela_admin.monitoring import ALL_FIRST, ALL_LAST, blocked_rows, released_rows, selection_for
from gowns.models import Gown, GownUnavailability, ReleasedBlock

URL = base.URL
S = base.S


def custom(first, last):
    return {"when": "custom", "from": first.isoformat(), "to": last.isoformat()}


# ------------------------------------------------------------------------------------------------------------------ the days
class SelectionTests(SimpleTestCase):
    TODAY = date(2026, 11, 26)

    def pick(self, **params):
        s = selection_for(params, self.TODAY)
        return s["mode"], s["start"], s["end"]

    def test_all_dates_is_one_very_wide_range(self):
        s = selection_for({"when": "all"}, self.TODAY)
        self.assertEqual((s["mode"], s["start"], s["end"], s["label"], s["words"], s["query"], s["back"], s["error"]),
                         ("all", ALL_FIRST, ALL_LAST, "All dates", "on any date", {"when": "all"}, True, ""))
        self.assertEqual((ALL_FIRST, ALL_LAST), (date(2000, 1, 1), date(2100, 12, 31)))

    def test_custom_dates_may_be_in_the_past_the_future_or_both(self):
        self.assertEqual(self.pick(**{"when": "custom", "from": "2026-10-01", "to": "2026-10-31"}), ("custom", date(2026, 10, 1), date(2026, 10, 31)))
        self.assertEqual(self.pick(**{"when": "custom", "from": "2026-11-20", "to": "2026-12-20"}), ("custom", date(2026, 11, 20), date(2026, 12, 20)))
        self.assertEqual(self.pick(**{"when": "custom", "from": "2030-01-01", "to": "2030-01-05"})[0], "custom")
        self.assertEqual(self.pick(**{"when": "custom", "from": "2000-01-01", "to": "2100-12-31"})[0], "custom")

    def test_the_words_the_page_says_for_custom_dates(self):
        s = selection_for(custom(date(2026, 10, 1), date(2026, 10, 31)), self.TODAY)
        self.assertEqual((s["label"], s["words"], s["back"]), ("Custom dates · Oct 1 – Oct 31", "from Oct 1 to Oct 31", True))
        self.assertEqual(s["query"], {"when": "custom", "from": "2026-10-01", "to": "2026-10-31"})
        self.assertEqual((s["typed_from"], s["typed_to"]), ("2026-10-01", "2026-10-31"))
        one = selection_for(custom(date(2026, 10, 5), date(2026, 10, 5)), self.TODAY)            # the same day twice is one exact day
        self.assertEqual((one["label"], one["words"]), ("Monday, October 5, 2026", "on Oct 5"))
        other_year = selection_for(custom(date(2025, 12, 20), date(2027, 1, 5)), self.TODAY)
        self.assertEqual(other_year["label"], "Custom dates · Dec 20, 2025 – Jan 5, 2027")
        ahead = selection_for(custom(date(2026, 11, 26), date(2026, 12, 5)), self.TODAY)
        self.assertFalse(ahead["back"])                                                           # starts today: nothing of it is in the past

    def test_custom_dates_that_are_missing_or_in_the_wrong_order_show_today_and_say_why(self):
        today = ("today", self.TODAY, self.TODAY)
        for params, error, typed in (
            ({"when": "custom"}, "Pick a From date and a To date.", ("", "")),
            ({"when": "custom", "from": "2026-10-01"}, "Pick a From date and a To date.", ("2026-10-01", "")),
            ({"when": "custom", "to": "2026-10-01"}, "Pick a From date and a To date.", ("", "2026-10-01")),
            ({"when": "custom", "from": "nonsense", "to": "2026-13-40"}, "Pick a From date and a To date.", ("", "")),
            ({"when": "custom", "from": "<script>", "to": "11/26/2026"}, "Pick a From date and a To date.", ("", "")),
            ({"when": "custom", "from": "0002-01-01", "to": "2026-10-01"}, "Pick a From date and a To date.", ("", "2026-10-01")),
            ({"when": "custom", "from": "2026-10-01", "to": "2101-01-01"}, "Pick a From date and a To date.", ("2026-10-01", "")),
            ({"when": "custom", "from": "2026-10-31", "to": "2026-10-01"}, "The To date can't be before the From date.", ("2026-10-31", "2026-10-01")),
        ):
            with self.subTest(params=params):
                s = selection_for(params, self.TODAY)
                self.assertEqual((s["mode"], s["start"], s["end"]), today)
                self.assertEqual((s["error"], (s["typed_from"], s["typed_to"])), (error, typed))
                self.assertEqual(s["label"], "Today · Thursday, November 26, 2026")

    def test_the_days_that_were_there_before_pick_exactly_what_they_did(self):
        t = self.TODAY
        self.assertEqual(self.pick(), ("today", t, t))
        self.assertEqual(self.pick(when="tomorrow"), ("tomorrow", t + timedelta(1), t + timedelta(1)))
        self.assertEqual(self.pick(when="next3"), ("next3", t, t + timedelta(2)))
        self.assertEqual(self.pick(date="2026-12-05"), ("date", date(2026, 12, 5), date(2026, 12, 5)))
        self.assertEqual(self.pick(date="2026-11-25"), ("today", t, t))                          # one ?date= in the past still shows today
        self.assertEqual(self.pick(date="2026-12-05", when="all")[0], "date")                      # the exact day still wins
        for mode in ("today", "tomorrow", "next3", "date"):
            query = {"today": {}, "tomorrow": {"when": "tomorrow"}, "next3": {"when": "next3"}, "date": {"date": "2027-01-02"}}[mode]
            s = selection_for(query, t)
            self.assertEqual((s["back"], s["error"]), (False, ""))
        one = selection_for({"date": "2027-01-02"}, t)
        self.assertEqual((one["typed_from"], one["typed_to"]), ("2027-01-02", "2027-01-02"))      # the Custom boxes show the day

    def test_nothing_in_the_address_can_make_it_fail(self):
        for params in ({"when": "ALL"}, {"when": "custom", "from": ["a"], "to": None}, {"when": "all", "from": "x"}, {"when": " custom ", "from": "2026-01-01"}):
            with self.subTest(params=params):
                selection_for({k: (v if not isinstance(v, list) else v[0]) for k, v in params.items()}, self.TODAY)


# ------------------------------------------------------------------------------------------------------------------ the three lists
class ListsForTheseDaysTests(base.BlockedBase):
    def test_all_lists_every_pick_up_wherever_it_is(self):
        later = self.book(40, 43, gown=self.gown(), name="Far Away")
        now = self.book(0, 3, gown=self.gown(), name="Right Now")
        stale = self.book(-20, -15, gown=self.gown(), name="Stale Sam")
        self.assertEqual([r["id"] for r in self.lines("prepare")], [now.pk])
        self.assertEqual([r["id"] for r in self.lines("prepare", when="all")], [stale.pk, now.pk, later.pk])           # the earliest day first

    def test_custom_dates_pick_the_pick_ups_of_those_days_only(self):
        a, b, c = self.book(5, 8, gown=self.gown()), self.book(9, 12, gown=self.gown()), self.book(30, 33, gown=self.gown())
        ids = lambda first, last: [r["id"] for r in self.lines("prepare", **custom(self.day(first), self.day(last)))]
        self.assertEqual(ids(5, 9), [a.pk, b.pk])
        self.assertEqual(ids(6, 20), [b.pk])
        self.assertEqual(ids(9, 9), [b.pk])
        self.assertEqual(ids(31, 40), [])
        self.assertEqual(ids(30, 30), [c.pk])

    def test_a_past_pick_up_nobody_collected_is_listed_but_cannot_be_marked_ready(self):
        stale = self.book(-20, -15, gown=self.gown(), name="Stale Sam")
        self.assertEqual(self.lines("prepare"), [])
        [row] = self.lines("prepare", **custom(self.day(-25), self.day(-10)))
        self.assertEqual((row["id"], row["status"], row["can_ready"], row["closed"], row["date_label"], row["date_note"]),
                         (stale.pk, "prepare", False, True, "Pick-up was", "20 days late"))
        _, html = self.page("?" + "&".join(f"{k}={v}" for k, v in custom(self.day(-25), self.day(-10)).items()))
        cell = self.row_html(html, stale)
        self.assertIn("Return date passed", cell)
        self.assertNotIn("data-mo-ready=", cell)
        self.assertNotIn("Mark ready from", cell)
        self.assertEqual(self.client.post(reverse("arabela_admin:reservation_item_ready", args=[stale.pk]), data="{}", content_type="application/json").status_code, 409)

    def test_a_live_pick_up_is_marked_exactly_as_before(self):
        item = self.book(0, 3, gown=self.gown())
        [row] = self.lines("prepare", when="all")
        self.assertEqual((row["can_ready"], row["closed"]), (True, False))
        self.assertEqual(self.ready(item).status_code, 200)

    def test_for_return_in_past_days_lists_the_gowns_due_by_then_that_are_still_out(self):
        long_gone = self.book(-30, -20, S.RESERVED, name="Long Gone")
        recent = self.book(-8, -4, S.RESERVED, name="Recent")
        future = self.book(-1, 6, S.RESERVED, name="Future")
        ids = lambda **p: [r["id"] for r in self.lines("return", **p)]
        self.assertEqual(ids(**custom(self.day(-25), self.day(-10))), [long_gone.pk])
        self.assertEqual(ids(**custom(self.day(-12), self.day(-1))), [long_gone.pk, recent.pk])
        self.assertEqual(ids(when="all"), [long_gone.pk, recent.pk, future.pk])
        self.assertEqual(ids(), [long_gone.pk, recent.pk])                                    # today: the overdue ones, as before

    def test_blocked_in_past_days_lists_the_finished_blocks_quietly_and_not_todays_news(self):
        gown = self.gown()
        ended = self.manual(gown, -10, -3, note="steam")
        self.manual(self.gown(), 0, 2)
        broken, _ = self.damaged()
        past = selection_for(custom(self.day(-12), self.day(-1)), self.today)
        rows = blocked_rows(past, self.today, {})
        [row] = rows                                                                           # no gown "needing repair" for a day that is over
        self.assertEqual((row["key"], row["ended"], row["release_url"], row["preview_url"], row["date_when"], row["date_sub"]),
                         (f"block-{ended.pk}", True, "", "", f"Ended {self.short(-3)}", "8 days"))
        self.assertEqual(row["detail"], "steam")
        self.assertEqual(Gown.objects.get(pk=broken.pk).condition, Gown.Condition.NEEDS_REPAIR)
        today_keys = [r["key"] for r in self.blocked()]
        self.assertNotIn(f"block-{ended.pk}", today_keys)                                      # today's list never shows a finished block
        self.assertIn(f"gown-{broken.pk}", today_keys)

    def test_all_lists_the_finished_blocks_last_newest_first_and_the_others_as_before(self):
        old = self.manual(self.gown(), -30, -20)
        newer = self.manual(self.gown(), -10, -2)
        live = self.manual(self.gown(), -1, 3)
        coming = self.manual(self.gown(), 6, 8)
        broken, _ = self.damaged()
        keys = [r["key"] for r in self.blocked(when="all")]
        self.assertEqual(keys, [f"gown-{broken.pk}", f"block-{live.pk}", f"block-{coming.pk}", f"block-{newer.pk}", f"block-{old.pk}"])
        self.assertEqual(self.coming(when="all"), [])                                          # everything is "now": nothing starts after "All"
        self.assertEqual([r["key"] for r in self.blocked()], [f"gown-{broken.pk}", f"block-{live.pk}"])

    def test_a_view_that_reaches_back_lists_only_the_newest_finished_blocks(self):
        blocks = [self.manual(self.gown(), -40 + n, -30 + n) for n in range(6)]               # ends -30 .. -25, all finished
        live = self.manual(self.gown(), 0, 4)
        with patch.object(monitoring, "MAX_ENDED", 3):
            keys = [r["key"] for r in self.blocked(when="all")]
            self.assertEqual(keys, [f"block-{live.pk}"] + [f"block-{b.pk}" for b in reversed(blocks[3:])])
            self.assertTrue(self.page("?tab=blocked&when=all")[0].context["ended_capped"])
        with patch.object(monitoring, "MAX_ENDED", 7):
            self.assertEqual(len(self.blocked(when="all")), 7)
            self.assertFalse(self.page("?tab=blocked&when=all")[0].context["ended_capped"])
        self.assertEqual(len(self.blocked()), 1)                                              # today: untouched by the limit

    def test_the_days_that_were_there_before_list_what_they_always_listed(self):
        rest = self.book(-4, 0, S.RETURNED, gown=self.gown(), returned_on=0, name="Rest Rita")
        block = self.rest_block(rest, 1, 5)
        self.manual(self.gown(), -9, -4)                                                       # finished: never on a day from today on
        for params in ({}, {"when": "tomorrow"}, {"when": "next3"}, {"date": self.day(5).isoformat()}):
            with self.subTest(params=params):
                self.assertEqual([r["key"] for r in self.blocked(**params)], [f"block-{block.pk}"])
                self.assertTrue(all(not r["ended"] for r in self.blocked(**params)))


# ------------------------------------------------------------------------------------------------------------------ the page
class PageDaysTests(base.BlockedBase):
    def test_the_bar_has_all_and_custom_dates_and_the_boxes_start_closed(self):
        _, html = self.page()
        bar = html[html.index('class="mo-bar" role="search"'):html.index("data-mo-showbar")]
        for piece in (">All</a>", ">Today</a>", ">Tomorrow</a>", ">Next 3 days</a>", 'data-mo-custom', 'id="mo-from"', 'id="mo-to"', ">Show</button>",
                      f'data-today="{self.today.isoformat()}"', 'data-all-last="2100-12-31"', 'min="2000-01-01" max="2100-12-31"', 'data-mo-dates hidden'):
            with self.subTest(piece=piece):
                self.assertIn(piece, bar)
        self.assertNotIn(f'min="{self.today.isoformat()}"', bar)                                # past days may be picked
        self.assertEqual(bar.count("is-on"), 1)                                                  # only Today is lit

    def test_each_choice_lights_its_own_button_and_custom_opens_the_boxes(self):
        lit = lambda query: re.findall(r'class="is-on"[^>]*>([^<]+)</(?:a|button)>', self.page(query)[1])
        self.assertEqual(lit(""), ["Today"])
        self.assertEqual(lit("?when=all"), ["All"])
        self.assertEqual(lit("?when=tomorrow"), ["Tomorrow"])
        self.assertEqual(lit("?when=next3"), ["Next 3 days"])
        first, last = self.day(-9), self.day(-2)
        response, html = self.page("?" + "&".join(f"{k}={v}" for k, v in custom(first, last).items()))
        self.assertEqual(lit("?" + "&".join(f"{k}={v}" for k, v in custom(first, last).items())), ["Custom dates"])
        self.assertTrue(response.context["custom_open"])
        self.assertNotIn("data-mo-dates hidden", html)
        self.assertIn(f'name="from" class="mo-date" value="{first.isoformat()}"', html)
        self.assertIn(f'name="to" class="mo-date" value="{last.isoformat()}"', html)
        self.assertIn("Custom dates · ", html)
        old = self.page(f"?date={self.day(8).isoformat()}")
        self.assertEqual(lit(f"?date={self.day(8).isoformat()}"), ["Custom dates"])              # an older ?date= link fills both boxes with that day
        self.assertIn(f'name="from" class="mo-date" value="{self.day(8).isoformat()}"', old[1])

    def test_a_wrong_custom_address_shows_today_with_the_reason_and_the_boxes_open(self):
        for query, error in (("?when=custom", "Pick a From date and a To date."), (f"?when=custom&from={self.day(3).isoformat()}", "Pick a From date and a To date."),
                             (f"?when=custom&from={self.day(3).isoformat()}&to={self.day(1).isoformat()}", "The To date can't be before the From date."),
                             ("?when=custom&from=%3Cscript%3E&to=zzz", "Pick a From date and a To date.")):
            with self.subTest(query=query):
                response, html = self.page(query)
                self.assertEqual(response.context["selection"]["mode"], "today")
                self.assertTrue(response.context["custom_open"])
                self.assertIn(f'<p class="mo-err" id="mo-err" role="alert">{error}</p>'.replace("'", "&#x27;"), html)
                self.assertNotIn("<script>alert", html)
        _, fine = self.page()
        self.assertIn('<p class="mo-err" id="mo-err" role="alert" hidden></p>', fine)

    def test_every_list_follows_the_days_in_the_address(self):
        self.book(30, 33, gown=self.gown(), name="Far Away")
        _, prepare = self.page("?when=all")
        self.assertIn("Far Away", prepare)
        self.assertIn("All dates", prepare)
        self.assertNotIn("Far Away", self.page()[1])
        _, empty = self.page("?" + "&".join(f"{k}={v}" for k, v in custom(self.day(-40), self.day(-30)).items()))
        self.assertIn("Nothing to prepare from ", empty)
        self.assertIn("No pick-up from ", empty)
        self.assertIn("Nothing blocked from ", empty)
        self.assertIn("Nothing to come back from ", empty)
        for tab in ("prepare", "return", "blocked"):
            for show in ("now", "soon", "released"):
                if tab != "blocked" and show != "now":
                    continue
                with self.subTest(tab=tab, show=show):
                    response, html = self.page(f"?tab={tab}&show={show}&when=all")
                    self.assertEqual(response.context["view"], tab if show == "now" else show)
                    for key in ("prepare", "return", "blocked", "soon", "released"):
                        self.assertEqual(f'data-mo-panel="{key}">' in html, key == response.context["view"])

    def test_the_other_links_on_the_page_keep_the_days_that_were_chosen(self):
        query = custom(self.day(-9), self.day(-2))
        response, _ = self.page("?tab=blocked&show=released&" + "&".join(f"{k}={v}" for k, v in query.items()))
        for name in ("prepare_url", "return_url", "blocked_url", "soon_url", "released_url"):
            with self.subTest(name=name):
                self.assertIn("when=custom", response.context[name])
                self.assertIn(f"from={self.day(-9).isoformat()}", response.context[name])
        self.assertIn("show=released", response.context["released_url"])
        self.assertEqual(response.context["all_url"], URL + "?tab=blocked&show=released&when=all")
        self.assertEqual(response.context["today_url"], URL + "?tab=blocked&show=released")

    def test_the_block_dates_window_knows_where_the_shown_days_end(self):
        shown = lambda query: re.search(r'id="bw-win"[^>]*data-shown-until="([^"]*)"', self.page(query)[1]).group(1)
        self.assertEqual(shown(""), self.today.isoformat())
        self.assertEqual(shown("?when=next3"), self.day(2).isoformat())
        self.assertEqual(shown("?when=all"), "2100-12-31")
        self.assertEqual(shown("?" + "&".join(f"{k}={v}" for k, v in custom(self.day(-9), self.day(12)).items())), self.day(12).isoformat())

    def test_the_page_script_handles_the_boxes_and_keeps_its_old_ways(self):
        _, html = self.page()
        for words in ("Pick a From date and a To date.", "The To date can't be before the From date.", "searchParams.set('when', 'custom')", "data-mo-custom",
                      "window.history.pushState", "live.refreshNow()", "'.mo-tabs a[href], .mo-card a[href]'", "shown === 'soon' || shown === 'released'"):
            with self.subTest(words=words):
                self.assertIn(words, html)
        for gone in ("pickDay", "dayTimer", "this.form.submit()"):
            self.assertNotIn(gone, html)
        for name in ("monitoring-days", "monitoring-label", "monitoring-tabs", "monitoring-show", "monitoring-list-released"):
            self.assertEqual(html.count(f'data-live-region="{name}"'), 1)
        for leak in ("{%", "{{", "{#"):
            self.assertNotIn(leak, html)


# ------------------------------------------------------------------------------------------------------------------ released blocks
class ReleasedBlockTests(base.BlockedBase):
    def release(self, block):
        return self.client.post(reverse("arabela_admin:gown_block_delete", args=[block.pk]))

    def test_releasing_a_block_keeps_what_it_was_and_who_released_it(self):
        gown = self.gown()
        block = self.manual(gown, 2, 6, GownUnavailability.Reason.REPAIR, note="torn hem")
        created = block.created_at
        self.assertEqual(self.release(block).status_code, 200)
        self.assertFalse(GownUnavailability.objects.filter(pk=block.pk).exists())
        [record] = ReleasedBlock.objects.all()
        self.assertEqual((record.gown_id, record.start_date, record.end_date, record.reason, record.note, record.booking_reference),
                         (gown.pk, self.day(2), self.day(6), "Repair", "torn hem", ""))
        self.assertEqual((record.released_by_id, record.released_by_name, record.blocked_at), (self.staff.pk, "Maria Cruz", created))
        self.assertIsNotNone(record.released_at)
        self.assertEqual(AuditLog.objects.filter(action="gown.unblock").count(), 1)               # the Audit Log still has it

    def test_a_rest_block_remembers_its_booking(self):
        item = self.book(-4, 0, S.RETURNED, gown=self.gown(), returned_on=0, name="Rest Rita")
        block = self.rest_block(item, 1, 5)
        self.assertEqual(self.release(block).status_code, 200)
        [record] = ReleasedBlock.objects.all()
        self.assertEqual((record.reason, record.booking_reference), ("Cooldown", item.reservation.reference_code))
        [row] = released_rows(selection_for({"when": "all"}, self.today), self.today, {})
        self.assertEqual((row["kind"], row["reason"], row["from_title"], row["from_sub"]), ("released", "Rest days", "Rest days after a rental", item.reservation.reference_code))
        self.assertEqual(row["booking_url"], f'{reverse("arabela_admin:reservation_records")}?search={item.reservation.reference_code}')

    def test_the_released_list_shows_the_blocks_that_touch_the_chosen_days_latest_first(self):
        first, second, other = self.manual(self.gown(), -3, 2), self.manual(self.gown(), -1, 9), self.manual(self.gown(), 20, 22)
        for block in (first, second, other):
            self.release(block)
        rows = lambda **p: [r["key"] for r in released_rows(selection_for(p, self.today), self.today, {})]
        records = {r.start_date: r for r in ReleasedBlock.objects.all()}
        key = lambda start: f"released-{records[self.day(start)].pk}"
        self.assertEqual(rows(), [key(-1), key(-3)])                                             # both cover today; the later release first
        self.assertEqual(rows(when="all"), [key(20), key(-1), key(-3)])
        self.assertEqual(rows(**custom(self.day(15), self.day(30))), [key(20)])
        self.assertEqual(rows(**custom(self.day(-30), self.day(-10))), [])

    def test_a_released_line_says_who_what_and_when(self):
        gown = self.gown()
        self.release(self.manual(gown, 0, 3, GownUnavailability.Reason.CLEANING, note="steam it"))
        response, html = self.page("?tab=blocked&show=released")
        self.assertEqual((response.context["view"], response.context["released_count"], response.context["blocked_count"]), ("released", 1, 0))
        panel = self.panel(html, "released")
        for piece in ('class="mo-chip mo-chip--released">Released</span>', "Cleaning · by Maria Cruz · steam it", "Added by staff", gown.name, "Today, ",
                      "<span>Released</span>", "4 days"):
            with self.subTest(piece=piece):
                self.assertIn(piece, panel)
        self.assertNotIn("data-mo-release=", panel)                                              # nothing left to release
        self.assertIn(">Released<span class=\"mo-n\">1</span></a>", html)                         # the choice beside Blocked now / Coming up
        self.assertEqual(self.blocked(), [])                                                      # and it is gone from Blocked now

    def test_the_released_list_says_so_when_empty_and_when_it_reached_its_limit(self):
        _, html = self.page("?tab=blocked&show=released")
        self.assertIn("No released blocks today.", html)
        for n in range(4):
            self.release(self.manual(self.gown(), n, n + 1))
        with patch.object(monitoring, "MAX_RELEASED", 3):
            response, html = self.page("?tab=blocked&show=released&when=all")
            self.assertEqual((response.context["released_count"], response.context["released_capped"]), (3, True))
            self.assertIn("Up to the latest 3 released blocks are listed: pick fewer days to see the others.", html)

    def test_a_missing_history_table_changes_nothing_for_releasing_or_the_page(self):
        block = self.manual(self.gown(), 2, 4)
        with patch.object(ReleasedBlock.objects, "create", side_effect=DatabaseError("relation does not exist")):
            response = self.release(block)
        self.assertEqual((response.status_code, response.json()), (200, {"success": True}))
        self.assertFalse(GownUnavailability.objects.filter(pk=block.pk).exists())              # it was released all the same
        self.assertEqual(ReleasedBlock.objects.count(), 0)
        with patch.object(ReleasedBlock.objects, "select_related", side_effect=DatabaseError("relation does not exist")):
            for query in ("", "?tab=blocked&show=released", "?when=all"):
                with self.subTest(query=query):
                    response, html = self.page(query)
                    self.assertEqual(response.context["released_count"], 0)
                    self.assertIn('data-mo-panel="blocked"' if "released" not in query else 'data-mo-panel="released"', html)

    def test_releasing_a_block_that_is_gone_or_without_login_is_still_refused(self):
        block = self.manual(self.gown(), 2, 4)
        self.assertEqual(self.release(block).status_code, 200)
        self.assertEqual(self.release(block).status_code, 404)
        self.assertEqual(ReleasedBlock.objects.count(), 1)
        self.client.logout()
        other = self.manual(self.gown(), 2, 4)
        self.assertEqual(self.release(other).status_code, 401)
        self.assertTrue(GownUnavailability.objects.filter(pk=other.pk).exists())
        self.assertEqual(ReleasedBlock.objects.count(), 1)

    def test_deleting_a_gown_takes_its_released_records_with_it(self):
        gown = self.gown()
        self.release(self.manual(gown, 2, 4))
        self.assertEqual(ReleasedBlock.objects.count(), 1)
        gown.delete()
        self.assertEqual(ReleasedBlock.objects.count(), 0)


# ------------------------------------------------------------------------------------------------------------------ few questions
class FewQuestionsForTheNewViewsTests(base.BlockedBase):
    def queries(self, query=""):
        self.client.get(URL + query)                                                          # the first visit also creates the shop-settings row
        with CaptureQueriesContext(connection) as captured:
            self.assertEqual(self.client.get(URL + query).status_code, 200)
        return len(captured.captured_queries)

    def fill(self):
        self.book(0, 3, gown=self.gown(), customer=self.customer)
        self.book(40, 43, gown=self.gown())
        self.book(-20, -15, gown=self.gown())
        self.book(-8, -2, S.RESERVED, gown=self.gown())
        returned = self.book(-4, 0, S.RETURNED, gown=self.gown(), returned_on=0)
        self.rest_block(returned, 1, 5)
        self.manual(self.gown(), -30, -20)
        self.release(self.manual(self.gown(), 0, 2))
        self.damaged()

    def release(self, block):
        return self.client.post(reverse("arabela_admin:gown_block_delete", args=[block.pk]))

    def test_more_gowns_do_not_mean_more_questions_of_the_database(self):
        pages = ("?when=all", "?tab=return&when=all", "?tab=blocked&when=all", "?tab=blocked&show=soon&when=all", "?tab=blocked&show=released&when=all",
                 "?" + "&".join(f"{k}={v}" for k, v in custom(self.day(-40), self.day(10)).items()) + "&tab=blocked")
        self.fill()
        few = [self.queries(query) for query in pages]
        for _ in range(6):
            self.fill()
        self.assertEqual([self.queries(query) for query in pages], few)
