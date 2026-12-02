"""The redesigned Active Reservations page: ONE box for the search, the colour key and the list; status circles with a "?" key; icon buttons
for the booking's actions; one short line per gown with its dots (everything you can do to a gown appears when they are pressed); and the
grey customer icon removed from every admin page.

The rules behind the buttons (who may cancel, when a gown can be picked up or returned, the day counts) are untouched and keep their own tests
(test_active_dropdown, test_active_overdue_filter, test_cancel_booking, test_cancel_gowns, test_role_permissions). What is checked here: the
number/colour each gown gets, and that the markup keeps the promises the redesign made."""
import re
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase
from django.urls import reverse

from accounts.models import UserProfile
from arabela_admin.test_active_dropdown import ActiveDropdownBase, CAN, P, R, RET
from arabela_admin.views import _gown_circle
from reservations.models import Reservation, ReservationItem

User = get_user_model()
ADMIN = Path(settings.BASE_DIR) / "templates" / "arabela_admin"
PERSON = "M15.75 6a3.75 3.75 0 11-7.5 0 3.75 3.75 0 017.5 0z"


from arabela_admin.morning import in_the_morning
from django.utils import timezone

class GownCircleTests(ActiveDropdownBase):
    """_gown_circle: the colour and the number a gown's circle carries (the same three colours as the booking's own status)."""

    def setUp(self):
        super().setUp()
        in_the_morning(self)

    def circle(self, pickup, ret, stage, **extra):
        _, [item] = self.book("Circle Check", "09170001111", [(pickup, ret, stage, extra)])
        return _gown_circle(item, self.today)

    def test_waiting_for_pickup_is_green_with_the_days_until_pickup(self):
        self.assertEqual(self.circle(3, 7, P)["kind"], "confirmed")
        self.assertEqual(self.circle(3, 7, P)["number"], 3)
        self.assertEqual(self.circle(0, 4, P)["number"], 0)                       # today
        self.assertIn("Pick-up in 3 days", self.circle(3, 7, P)["title"])

    def test_a_pickup_nobody_collected_is_orange_with_the_days_missed(self):
        circle = self.circle(-2, 2, P)
        self.assertEqual((circle["kind"], circle["number"]), ("missed", 2))
        self.assertIn("2 days late for pick-up", circle["title"])

    def test_out_with_the_customer_is_blue_with_the_days_until_it_is_due_back(self):
        circle = self.circle(-1, 3, R, picked_up_on=self.today - timedelta(days=1))
        self.assertEqual((circle["kind"], circle["number"]), ("active", 3))
        self.assertEqual(self.circle(-4, 0, R, picked_up_on=self.today - timedelta(days=4))["number"], 0)      # due today

    def test_an_overdue_gown_is_red_with_the_days_overdue_counted_from_the_agreed_return_date(self):
        circle = self.circle(-9, -5, R, picked_up_on=self.today - timedelta(days=9))
        self.assertEqual((circle["kind"], circle["number"]), ("overdue", 5))
        self.assertIn("Overdue · 5 days", circle["title"])
        _, [moved] = self.book("Moved Return", "09170002222", [(-9, -3, R, {"picked_up_on": self.today - timedelta(days=9), "original_return_date": self.today - timedelta(days=5)})])
        self.assertEqual(_gown_circle(moved, self.today)["number"], 3)            # the 2 days the return was moved are the date change fee, not overdue

    def test_returned_and_cancelled_gowns_are_grey_with_no_number(self):
        back = self.circle(-9, -5, RET, picked_up_on=self.today - timedelta(days=9), returned_on=self.today - timedelta(days=5))
        self.assertEqual((back["kind"], back["number"]), ("returned", ""))
        gone = self.circle(8, 14, CAN)
        self.assertEqual((gone["kind"], gone["number"]), ("cancelled", ""))

    def test_the_hover_sentence_is_what_the_old_chips_said(self):
        circle = self.circle(-9, -5, R, picked_up_on=self.today - timedelta(days=9))
        self.assertIn("Out with customer", circle["title"])
        self.assertIn("Overdue", circle["title"])


class RedesignedPageTests(ActiveDropdownBase):
    def setUp(self):
        super().setUp()
        self.walkin, self.w_items = self.book("Walkin Redesign", "09170003333", [(15, 19, P, {}), (16, 20, P, {})], channel=Reservation.Channel.WALK_IN)
        self.many, self.m_items = self.book("Account Redesign", "09170004444", [
            (6, 10, P, {}), (-1, 3, R, {"picked_up_on": self.today - timedelta(days=1)}),
            (-9, -5, R, {"picked_up_on": self.today - timedelta(days=9)}),
            (-12, -8, RET, {"picked_up_on": self.today - timedelta(days=12), "returned_on": self.today - timedelta(days=8)})], customer=self.customer)
        _, self.html = self.page()
        self.card = self.html[self.html.index('class="ar-card"'):self.html.index('x-show="openCustomerModal"')]

    # ---- one box
    def test_the_search_the_filters_and_the_list_are_one_card_and_the_repeated_title_is_gone(self):
        self.assertEqual(self.html.count('class="ar-card"'), 1)
        toolbar = self.card[self.card.index('class="ar-toolbar"'):self.card.index('id="ar-count"')]
        self.assertIn('class="ar-search-input"', toolbar)
        self.assertIn('x-model="search"', toolbar)
        self.assertIn("Search by customer, reference, cellphone or gown ID...", toolbar)
        self.assertEqual(toolbar.count('<button type="button" class="ar-filter'), 5)                    # All / Confirmed / Missed pick-up / Active / Overdue
        self.assertNotIn("Confirmed &amp; Active Rentals", self.html)

    def test_paging_still_works_and_the_count_moves_into_the_box(self):
        self.assertIn('data-arpg=".ar-booking" data-arpg-noun="bookings" data-arpg-top="off" data-arpg-count="#ar-count"', self.card)
        self.assertIn('id="ar-count"', self.card)

    # ---- the colour key and the circles
    def test_the_filter_pills_are_the_colour_key_and_the_question_mark_explains_every_circle(self):
        for dot in ("ar-dot--confirmed", "ar-dot--active", "ar-dot--overdue"):
            self.assertIn(f'<span class="ar-dot {dot}"></span>', self.card)
        key = self.card[self.card.index('aria-label="What the circles mean"'):]
        key = key[:key.index("</details>")]
        for word in ("Green: days to pick-up", "Orange: pick-up days missed", "Blue: days to return", "Red: days overdue", "Grey: returned or cancelled", "Gowns in the booking",
                     "Still to pay, and when", "Fees from the deposit", "Nothing left to pay"):
            self.assertIn(word, key)
        self.assertEqual(key.count("<li>"), 9)

    def test_every_booking_line_starts_with_its_status_circle_and_no_customer_icon(self):
        line = self.card[self.card.index('<div class="ar-who">'):self.card.index('<div class="ar-ref">')]
        self.assertRegex(line, r'<span class="ar-dot ar-dot--(confirmed|active|overdue)" role="img"')
        self.assertNotIn("<svg", line)
        self.assertNotIn("rounded-full", line)
        self.assertEqual(self.card.count('role="img" aria-label="Overdue"'), 1)       # the account holder's booking has a late gown
        self.assertEqual(self.card.count('role="img" aria-label="Confirmed"'), 1)

    def test_the_gown_circles_carry_the_right_colour_and_number(self):
        expect = {self.m_items[0].id: ("confirmed", "6"), self.m_items[1].id: ("active", "3"), self.m_items[2].id: ("overdue", "5")}
        for item_id, (kind, number) in expect.items():
            more = self.card.index(f'id="ar-more-{item_id}"')
            line = self.card[self.card.rindex('class="ar-gpick"', 0, more):more]                        # several gowns: on the gown's own line
            with self.subTest(kind=kind):
                self.assertRegex(line, r'class="ar-num ar-num--%s" role="img" title="[^"]+" aria-label="[^"]+">%s</span>' % (kind, number))
        back = self.card.index(f'id="ar-more-{self.m_items[3].id}"')
        self.assertIn('ar-num ar-num--returned', self.card[self.card.rindex('class="ar-gpick"', 0, back):back])

    # ---- the opened booking: icons, then one short line per gown
    def test_the_booking_actions_are_icon_buttons_with_their_words_a_tooltip_and_a_label(self):
        start = self.card.index('class="ar-acts"')                                   # (several gowns, all closed: Receipt and More; the rest is in More)
        acts = self.card[start:self.card.index('class="ar-tl"', start)]
        tags = re.findall(r'<(?:a|button)\b[^>]*class="ar-ib[^"]*"[^>]*>.*?</(?:a|button)>', acts, flags=re.S)
        self.assertEqual(len(tags), 4)
        words = []
        for tag in tags:
            with self.subTest(tag=tag[:90]):
                self.assertRegex(tag, r"title=")
                self.assertRegex(tag, r"aria-label=")
                self.assertIn("<svg", tag)
                words.append(re.sub(r"\s+", " ", re.sub(r"<svg.*?</svg>", "", re.sub(r"<[^>]+>", "", tag, count=0), flags=re.S)).strip())
        self.assertEqual(words, ["More", "Payment", "Customer", "Timeline"])     # (the Receipt button only shows when the booking has a receipt)
        self.assertIn('x-show="!openGowns[', self.card[start:start + 120])                            # the line leaves once a gown is open
        self.assertEqual(acts[:acts.index("<template")].count("<button"), 1)

    def test_every_gown_action_is_an_icon_with_its_words_a_tooltip_and_a_label(self):
        icons = re.findall(r'<button\b[^>]*class="(?:resv-[a-z-]+-btn )?ar-ib[^"]*"[^>]*>.*?</button>', self.card, flags=re.S)
        self.assertGreaterEqual(len(icons), 10)
        allowed = {"Mark ready", "Undo ready", "Mark as picked up", "Mark as returned", "Change dates", "Change gown", "Set new event date", "More", "Send reminder", "Undo pick-up", "Customer", "Timeline", "Receipt"}
        for tag in icons:
            with self.subTest(tag=tag[:90]):
                self.assertRegex(tag, r"title=")
                self.assertRegex(tag, r"aria-label=")
                words = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", tag)).strip()
                self.assertIn(words, allowed)                                     # every button says what it does

    def test_the_cancel_buttons_keep_their_words(self):
        self.assertIn(">Cancel booking</button>", self.card)                                       # the walk-in nobody picked up
        self.assertIn(">Cancel gown</button>", self.card)
        _, html = self.page()
        self.book("Partial Redesign", "09170005555", [(12, 16, P, {}), (13, 17, P, {}), (-1, 3, R, {"picked_up_on": self.today - timedelta(days=1)})])
        _, html = self.page()
        self.assertIn(">Cancel all not picked up (2)</button>", html)

    def test_the_gown_and_date_columns_have_no_buttons_and_the_bar_under_them_holds_the_main_ones(self):
        for item in self.m_items:                                                # a returned gown too: Receipt and More are there
            more = self.card.index(f'id="ar-more-{item.id}"')
            block = self.card[self.card.rindex('<div class="ar-gl ar-gl2">', 0, more):more]
            columns, bar = block.split(f'<div class="ar-gbar" data-item-actions="{item.id}">')
            self.assertIn('<div class="ar-dates">', columns)
            self.assertEqual(len(re.findall(r'<button(?![^>]*class="ar-photo")', columns)), 0)       # only the Photo button
            if item != self.m_items[3]:
                self.assertIn("Change dates</button>", bar)
            self.assertIn('class="ar-ib ar-more ar-lb"', bar)
            self.assertIn(f'aria-controls="ar-more-{item.id}"', bar)
        self.assertEqual(self.card.count('<template class="ar-menu" id="ar-more-'), 8)             # 2 walk-in gowns + 4 account gowns + each booking's own
        back = self.card[self.card.index(f'data-item-actions="{self.m_items[3].id}"'):]
        back = back[:back.index("<template")]
        self.assertNotRegex(back, r"resv-(mark|change|undo|remind)")                              # a returned gown has nothing to do but look

    def test_the_status_words_are_written_out_on_the_gown_line_itself(self):
        more = self.card.index(f'id="ar-more-{self.m_items[2].id}"')
        line = self.card[self.card.rindex('<div class="ar-gl ar-gl2">', 0, more):more]
        self.assertIn("Out with customer", line)
        self.assertIn("Overdue · 5 days", line)

    def test_a_moved_date_shows_the_day_it_was_booked_for_as_text_in_the_table_and_the_note_in_the_dots(self):
        self.client.logout()
        self.client.force_login(self.staff)
        _, [moved] = self.book("Moved Redesign", "09170006666", [(4, 8, P, {"original_rental_date": self.today + timedelta(days=6), "original_return_date": self.today + timedelta(days=8)})])
        _, html = self.page()
        booked = self.today + timedelta(days=6)
        self.assertIn(f'<small class="ar-was">was {booked:%b} {booked.day}</small>', html)               # under the Pick-up column of the table
        self.assertIn("Pick-up 2 days early", html)                                          # the early-by-N-days note stays inside the gown's dots
        self.assertNotIn('title="Dates changed', html)                                                    # no hover-only icon any more

    def test_the_timeline_is_a_toggle_icon_over_one_block_per_booking(self):
        self.assertEqual(self.card.count('aria-label="Timeline"'), 8)                              # in every More menu
        self.assertEqual(self.card.count('<div class="ar-tl"'), 2)
        self.assertIn(":aria-pressed=\"openTimeline ===", self.card)
        # the block no longer re-checks the search text (it hid the timeline when a booking was found by its phone number)
        self.assertNotIn("search.toLowerCase()))\" x-cloak", self.card[self.card.index('<div class="ar-tl"'):][:400])

    def menu(self, item):
        start = self.card.index(f'<template class="ar-menu" id="ar-more-{item.id}">')
        block = self.card[start:self.card.index("</template>", start)]
        main, danger = block.split('<div class="ar-menu-danger">')
        words = lambda part: [re.sub(r"\s+", " ", re.sub(r"<!--.*?-->|<svg.*?</svg>|<[^>]+>", "", tag, flags=re.S)).strip()
                              for tag in re.findall(r"<(?:a|button)\b.*?</(?:a|button)>", part, flags=re.S)]
        return words(main), words(danger)

    def test_more_offers_the_same_choices_as_a_menu_with_what_undoes_or_cancels_apart(self):
        waiting, out = self.m_items[0], self.m_items[1]                       # the account holder: one gown waiting, one out
        links = ["Payment", "Customer", "Timeline"]                                    # the same choices with several gowns as with one
        self.assertEqual(self.menu(waiting), (["Send reminder"] + links, ["Cancel gown"]))
        self.assertEqual(self.menu(out), (["Send reminder"] + links, ["Undo pick-up"]))
        self.assertEqual(self.menu(self.m_items[3]), (links, []))
        self.assertEqual(self.menu(self.w_items[0]), (links, ["Cancel gown", "Cancel booking"]))      # a walk-in: no reminder can reach them
        self.assertEqual(self.html.count('<div id="ar-menu" class="ar-float"'), 1)
        _, [single] = self.book("Single Menu", "09170007777", [(3, 7, P, {})], customer=self.customer)
        _, html = self.page()
        self.card = html[html.index('class="ar-card"'):html.index('x-show="openCustomerModal"')]
        self.assertEqual(self.menu(single), (["Send reminder", "Payment", "Customer", "Timeline"], ["Cancel booking"]))

    # ---- the Remind icon can no longer rely on text
    def test_the_remind_script_swaps_the_icon_and_never_touches_the_buttons_text(self):
        script = self.html[self.html.index("function sendReminder(btn)"):]
        script = script[:script.index("\n    }\n")]
        self.assertNotIn("btn.textContent", script)
        for needle in ("btn.innerHTML", 'class="ar-spin"', "btn.title = 'Sending...'", "btn.title = 'Sent'", "btn.title = originalTitle"):
            self.assertIn(needle, script)

    def test_every_hook_the_pages_script_looks_for_is_still_there(self):
        ready, waiting = self.w_items[0], self.m_items[0]                  # one gown due today and ready, one due today and not prepared yet
        ReservationItem.objects.filter(pk__in=[ready.pk, waiting.pk]).update(rental_date=self.today)
        ReservationItem.objects.filter(pk=ready.pk).update(ready_at=timezone.now(), ready_for=self.today)
        _, html = self.page()
        self.card = html[html.index('class="ar-card"'):html.index('x-show="openCustomerModal"')]
        for hook in ("resv-remind-btn", "resv-ready-btn", "resv-unready-btn", "resv-mark-pickedup-btn", "resv-mark-returned-btn", "resv-change-date-btn", "resv-undo-pickup-btn", "cb-open-btn"):
            self.assertIn(hook, self.card)
        for attr in ('data-kind="pickup"', 'data-kind="return"', "data-current=", "data-original=", "data-rental=", "data-return=", "data-suggested=", 'onclick="sendReminder(this)"'):
            self.assertIn(attr, self.card)


class CustomerIconsAreGoneTests(SimpleTestCase):
    """The grey round person bubble beside a customer's name was removed from every admin page. The admin's own icon (header) and the staff
    accounts on Staff Management are not customers and keep theirs."""

    BUBBLE = re.compile(r'<div class="flex h-(?:10|14) w-(?:10|14) items-center justify-center overflow-hidden rounded-full bg-gray-100 text-gray-400[^"]*"[^>]*>\s*<svg[^>]*>\s*<path[^>]*d="' + re.escape(PERSON))

    def text(self, name):
        return (ADMIN / name).read_text(encoding="utf8")

    def test_no_customer_page_draws_the_person_bubble(self):
        for name in ("active-reservations.html", "pending-approval.html", "rental-history.html", "payment-verification.html", "clients.html", "dashboard.html"):
            with self.subTest(page=name):
                self.assertEqual(self.BUBBLE.findall(self.text(name)), [])

    def test_the_client_list_and_its_customer_window_and_quick_verify_have_no_person_drawing_left(self):
        self.assertNotIn(PERSON, self.text("clients.html").replace(self.header_avatar(self.text("clients.html")), ""))
        self.assertNotIn(PERSON, self.text("dashboard.html").replace(self.header_avatar(self.text("dashboard.html")), ""))

    def header_avatar(self, html):
        """The admin's OWN icon in the header (a fallback for an admin with no photo): the one person drawing every page keeps."""
        start = html.index("{% else %}", html.index("admin_avatar_url"))
        return html[start:html.index("{% endif %}", start)]

    def test_the_dashboard_quick_verify_row_keeps_its_view_button(self):
        row = self.text("dashboard.html")
        row = row[row.index("x-data=\"{ status: 'Pending' }\""):][:3500]
        self.assertIn("openReceiptModal = true", row)                       # the View button still opens the receipt

    def test_the_admins_own_icon_and_the_staff_accounts_keep_theirs(self):
        self.assertIn(PERSON, self.text("staff-management.html"))
        self.assertIn(PERSON, self.text("profile.html"))
        self.assertIn("admin_avatar_url", self.text("dashboard.html"))
