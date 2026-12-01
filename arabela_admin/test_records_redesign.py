"""All Bookings (Reservation Records), redesigned: the five counts are ONE strip of filter buttons (the Gown Catalog look, only the label and the number), the search and
the filters and the list are ONE card, every booking is one short line (a status circle before the name, the booking number with "N gowns", the rental
dates on one line) and everything else about it -- the status in words, the deposit, the receipts, who recorded it, each gown and the two icon buttons --
is in the line's dropdown. The nine statuses each have their own circle colour, with a key. Nothing else changed: the filters, the counts, the links
other pages send, the View window and the upload keep their own tests.

The rows are drawn by the page's script (Alpine) from the data the view sends, so what a server-side test can check is the page's markup, its script's
hooks, its styles, and that the data it draws from is unchanged. The real clicks are in the browser check."""
import re
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from arabela_admin.test_active_dropdown import ActiveDropdownBase, P, R, RET
from reservations import payments as reservation_payments
from reservations.models import Payment, Reservation, ReservationItem

User = get_user_model()
URL = reverse("arabela_admin:reservation_records")
ADMIN = Path(settings.BASE_DIR) / "templates" / "arabela_admin"
BUTTONS = ["Waiting for pick-up", "Out with customer", "Partly returned", "Overdue", "Not picked up", "Completed", "Returned with repair", "Not returned",
           "No-show", "Cancelled"]
# ... and the two words only a booking left over from the old approval step could still carry: it keeps its colour, and has no button.
PROGRESS = BUTTONS + ["Pending approval", "Rejected"]


def source():
    return (ADMIN / "reservation-records.html").read_text(encoding="utf8").replace("\r\n", "\n")


def row_template(text):
    start = text.index('<template x-for="r in visibleRecords" :key="r.id">')
    return text[start:text.index('<div class="ar-empty" x-show="visibleRecords.length === 0"', start)]


class RecordsBase(ActiveDropdownBase):
    def page(self):
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 200)
        return response, response.content.decode()


class StripTests(RecordsBase):
    def test_the_five_counts_are_one_strip_of_buttons_that_still_filter(self):
        self.book("Strip", "09170000001", [(3, 6, P, {})])
        _, html = self.page()
        strip = html[html.index('<div class="rr-strip">'):html.index('<div class="rr-card">')]
        self.assertEqual(strip.count("<button"), 5)
        for mode, label in (("all", "All Reservations"), ("week", "This Week"), ("month", "This Month"), ("cancelled", "Cancelled"), ("needs", "Balance Due")):
            with self.subTest(mode=mode):
                self.assertIn(f'@click="applyCard(\'{mode}\')"', strip)                       # the same filter as before
                self.assertIn(f":class=\"cardActive('{mode}') && 'is-on'\"", strip)
                self.assertIn(f'<span class="rr-tile-l">{label}</span>', strip)
                self.assertIn(f"x-text=\"countFor('{mode}')\"", strip)
        self.assertNotIn("rounded-2xl", strip)

    def test_the_words_that_only_repeated_the_label_are_gone(self):
        self.book("Words", "09170000002", [(3, 6, P, {})])
        _, html = self.page()
        for gone in ("Every booking on record", "Cancelled bookings and what was paid", "Rentals out any day this week", "Rentals out any day this month",
                     "Confirmed, no manual receipt yet", "rr-stat-hint", "rr-stat ", ".rr-stats"):
            self.assertNotIn(gone, html)

    def test_the_two_rules_that_matter_are_a_hover_tooltip(self):
        self.book("Tips", "09170000003", [(3, 6, P, {})])
        _, html = self.page()
        for tip in ('title="Rentals out on any day this week"', 'title="Rentals out on any day this month"', 'title="Confirmed bookings that still have money to pay"'):
            self.assertIn(tip, html)

    def test_the_strip_has_its_own_styles_and_a_phone_layout(self):
        text = source()
        for rule in (".rr-strip { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr));", ".rr-tile.is-on { background: #f5f7ff;", ".dark .rr-tile.is-on {",
                     ".rr-tile:last-child:nth-child(odd) { grid-column: 1 / -1; }"):
            self.assertIn(rule, text)


class CardTests(RecordsBase):
    def test_the_search_the_filters_and_the_list_are_one_card(self):
        self.book("Card", "09170000011", [(3, 6, P, {})])
        _, html = self.page()
        card = html[html.index('<div class="rr-card">'):html.index('x-show="openDetail"')]
        self.assertEqual(html.count('class="rr-card"'), 1)
        self.assertLess(card.index('x-model="search"'), card.index('data-arpg='))
        self.assertIn('placeholder="Search customer, email, reference, or gown..."', card)
        self.assertNotIn("Showing <span", card)                                      # the second "Showing X of Y" is gone: the count is said once
        self.assertEqual(card.count('id="rr-count"'), 1)
        self.assertNotIn('<table class="min-w-full">', html)
        self.assertNotRegex(html, r'<h3[^>]*>\s*Reservations\s*</h3>')                # no card title row either

    def test_every_filter_is_still_bound_to_the_same_state(self):
        self.book("Bound", "09170000012", [(3, 6, P, {})])
        _, html = self.page()
        for needle in ('x-model="search"', '@click="statusFilter = option"', 'x-model="receiptFilter"', 'x-model="channelFilter"',
                       'aria-label="From date"', 'aria-label="To date"', "dateKind = 'any'", "dateKind = 'pickup'", "dateKind = 'return'", "dateKind = 'event'",
                       '@click="clearDates()"', "pickDay(arabelaDF.today())", "pickDay(arabelaDF.tomorrow())", "applyCard('week')", "applyCard('month')",
                       'x-for="option in progressOptions"', 'clearCustomerFilter()', '@click="resetFilters()"'):
            with self.subTest(needle=needle):
                self.assertIn(needle, html)
        self.assertNotIn("All statuses", html)                                       # the status buttons took the dropdown's place
        for words in ("All payments", "Nothing to pay", "Balance due", "All channels", ">Online</option>", ">Walk-in</option>",
                      "From:", "To:", ">Any day</button>", ">All dates</button>", "No reservations match these filters."):
            self.assertIn(words, html)

    def test_there_is_one_date_bar_and_nothing_else_picks_dates(self):
        self.book("One Bar", "09170000014", [(3, 6, P, {})])
        _, html = self.page()
        card = html[html.index('<div class="rr-card">'):html.index('class="ar-head rr-grid"')]
        self.assertEqual(card.count('class="df-bar"'), 1)
        self.assertEqual(card.count('type="date"'), 2)                                   # From and To
        self.assertIn('aria-label="Show bookings by date"', card)
        self.assertIn('x-text="dateWords()"', card)
        self.assertLess(card.index('class="df-bar"'), card.index('class="rr-toolbar2'))   # right under the search row
        for gone in ("Rental dates:", "All time", "Pick dates", "Any year", "All months", "On this date", "customFrom", "pickupYearInput"):
            with self.subTest(gone=gone):
                self.assertNotIn(gone, html[html.index("<main>"):])

    def test_active_reservations_keeps_its_own_one_day_bar(self):
        html = self.client.get(reverse("arabela_admin:active_reservations")).content.decode()
        bar = html[html.index('class="df-bar"'):]
        bar = bar[:bar.index('aria-label="Quick dates"')]
        self.assertIn("On this date:", bar)
        for new in ("Any day", 'aria-label="To date"', "From:", "isRange()"):
            self.assertNotIn(new, bar)

    def test_the_date_bar_judges_by_the_dates_chosen_both_counted(self):
        text = source()
        for rule in ("if (this.dateKind === 'any') { return this.inRange(r, span); }",
                     "return this.focusDays(r).some(day => day >= span[0] && day <= span[1]);",
                     "return from <= to ? [from, to] : [to, from];",
                     "if (!this.onDates(r, this.dateSpan())) { return false; }",
                     "const range = this.cardRange(mode);"):
            with self.subTest(rule=rule):
                self.assertIn(rule, text)

    def test_the_fake_spinner_is_gone_and_the_pager_still_reads_the_list(self):
        self.book("Spin", "09170000013", [(3, 6, P, {})])
        _, html = self.page()
        for gone in ("this.filtering", "filterTimeout", "flash(", 'x-show="filtering"', 'style="height: 240px;"'):
            self.assertNotIn(gone, html)
        self.assertIn('data-arpg=".ar-booking" data-arpg-noun="reservations" data-arpg-top="off" data-arpg-count="#rr-count"', html)
        self.assertRegex(html, r'<div class="custom-scrollbar overflow-y-auto" style="max-height: 760px;" data-arpg=')

    def test_the_heading_is_gone_but_the_breadcrumb_stays(self):
        self.book("Head", "09170000014", [(3, 6, P, {})])
        _, html = self.page()
        self.assertNotRegex(html, r'<h2\s[^>]*x-text="pageName"')
        self.assertIn("mb-4 flex flex-wrap items-center justify-end gap-3", html)


class RowTests(RecordsBase):
    def test_a_line_is_the_circle_the_name_the_number_the_gown_count_and_the_dates(self):
        self.book("Row", "09170000021", [(3, 6, P, {})])
        _, html = self.page()
        row = row_template(html)
        closed = row[:row.index('<div class="ar-panel"')]
        for needle in ('class="ar-booking"', ':data-booking-id="r.id"', '@click="toggleRow(r.id)"', 'x-text="r.customer"', 'x-text="r.reference"', 'x-text="datesLine(r)"',
                       "'rr-dot--' + statusKind(r.progress)", ':title="statusTip(r.progress)"', 'role="img"', 'x-show="liveGownCount(r) > 1"', "' gowns'"):
            with self.subTest(needle=needle):
                self.assertIn(needle, closed)
        self.assertLess(closed.index("rr-dot--"), closed.index('x-text="r.customer"'))     # the circle comes first
        self.assertEqual(closed.count('class="ar-chev"'), 1)
        self.assertIn('@click.stop="toggleRow(r.id)"', closed)

    def test_the_closed_line_leaves_the_rest_for_the_dropdown(self):
        self.book("Closed", "09170000022", [(3, 6, P, {})])
        _, html = self.page()
        row = row_template(html)
        closed = row[:row.index('<div class="ar-panel"')]
        for gone in ("r.depositStatus", "r.deposit", "r.receipts", "r.booked", "r.cancel", "r.gownSummary", "startUpload", "openRecord", "rr-badge", "rr-channel"):
            with self.subTest(gone=gone):
                self.assertNotIn(gone, closed)

    def test_the_dropdown_has_the_facts_the_gowns_and_two_icon_buttons(self):
        self.book("Panel", "09170000023", [(3, 6, P, {})])
        _, html = self.page()
        row = row_template(html)
        panel = row[row.index('<div class="ar-panel"'):]
        for needle in ("<dt>Status</dt>", "<dt>Deposit</dt>", "<dt>Payment</dt>", "<dt>Booked</dt>", 'progressClass(r.progress)', 'depositClass(r.depositStatus)', 'x-text="receiptsText(r)"',
                       'x-text="r.channelLabel"', "Not paid yet", "r.paymentIncomplete", 'x-for="(item, n) in r.items"', "shortRange(item.pickup, item.ret)", "stageLabel(item.stage)",
                       "stageTone(item.stage)", "No gowns on this booking."):
            with self.subTest(needle=needle):
                self.assertIn(needle, panel)
        eye = re.search(r'<button[^>]*title="View details"[^>]*>(.*?)</button>', panel, re.S)
        self.assertIn('@click.stop="openRecord(r)"', eye.group(0))
        self.assertNotIn("startUpload", panel)                       # no receipt photo upload any more: payments are recorded in Payments
        self.assertNotIn("Upload receipt", panel)
        for button in (eye,):
            self.assertEqual(re.sub(r"<[^>]+>", "", button.group(1)).strip(), "")             # an icon, no words
            self.assertIn('class="ar-ib"', button.group(0))
            self.assertIn(":aria-label=", button.group(0))

    def test_the_old_wording_buttons_are_gone_from_the_list(self):
        self.book("Words", "09170000024", [(3, 6, P, {})])
        _, html = self.page()
        card = html[html.index('<div class="rr-card">'):html.index('x-show="openDetail"')]
        self.assertNotRegex(card, r">\s*View\s*</button>")
        self.assertNotRegex(card, r">\s*Upload Receipt\s*</button>")

    def test_the_line_opens_from_one_place_and_a_single_match_opens_itself(self):
        text = source()
        self.assertEqual(text.count("toggleRow(id) {"), 1)
        self.assertIn("get autoOpenId() {", text)
        self.assertIn("return rows.length === 1 ? rows[0].id : null;", text)
        self.assertIn("this.$watch('search', () => { this.syncUrl(); this.autoDismissed = []; });", text)
        self.assertIn("isRowOpen(id) {", text)


class StatusCircleTests(RecordsBase):
    def test_each_of_the_nine_statuses_has_its_own_colour_and_its_own_words(self):
        text = source()
        kinds = re.search(r"statusKind\(progress\) \{\s*return \(\{(.*?)\}\)\[progress\]", text, re.S).group(1)
        mapped = dict(re.findall(r"'([^']+)': '([a-z]+)'", kinds))
        self.assertEqual(sorted(mapped), sorted(PROGRESS))
        self.assertEqual(len(set(mapped.values())), 12)                                 # no two statuses share a circle
        tips = re.search(r"statusTip\(progress\) \{\s*return \(\{(.*?)\}\)\[progress\]", text, re.S).group(1)
        for status in PROGRESS:
            self.assertIn(f"'{status}': '{status}:", tips)                              # each hover starts with the status's own name
        self.assertIn("progressOptions: [" + ", ".join(f"'{status}'" for status in BUTTONS) + "],", text)

    def test_the_nine_circles_are_nine_different_looks(self):
        text = source()
        looks = {}
        for kind in ("pending", "pickup", "out", "partly", "overdue", "missed", "done", "repair", "lost", "noshow", "rejected", "cancelled"):
            rule = re.search(r"\.rr-dot--%s \{([^}]*)\}" % kind, text).group(1)
            looks[kind] = re.sub(r"\s+", " ", rule.strip())
        self.assertEqual(len(set(looks.values())), 12, looks)
        self.assertIn("border: 2px solid #98a2b3", looks["cancelled"])                   # Cancelled is the empty ring
        self.assertIn("background: transparent", looks["cancelled"])
        for kind in ("pending", "pickup", "out", "partly", "overdue", "missed", "done", "repair", "lost", "noshow", "rejected"):
            self.assertRegex(looks[kind], r"^background: #[0-9a-f]{6};$")

    def test_every_status_has_a_button_and_the_buttons_are_the_key(self):
        self.book("Key", "09170000031", [(3, 6, P, {})])
        _, html = self.page()
        group = html[html.index('class="ar-filters rr-statuses"'):html.index('class="ar-head rr-grid"')]
        for needle in ("statusFilter = 'All'", 'x-text="countStatus(\'All\')"', 'x-for="option in progressOptions"', '@click="statusFilter = option"',
                       'x-text="countStatus(option)"', ':title="statusTip(option)"', "'rr-dot--' + statusKind(option)",
                       "'ar-filter--hot': option === 'Overdue' &amp;&amp; countStatus(option) > 0"):
            with self.subTest(needle=needle):
                self.assertIn(needle, group)
        for gone in ("Colour key", "rr-key", "What the circles mean", "All statuses", "Show one status"):
            with self.subTest(gone=gone):
                self.assertNotIn(gone, html[html.index("<main>"):])

    def test_pending_approval_and_rejected_have_no_button(self):
        text = source()
        listed = re.search(r"progressOptions: \[(.*?)\],", text, re.S).group(1)
        self.assertNotIn("Pending approval", listed)
        self.assertNotIn("Rejected", listed)

    def test_a_button_counts_exactly_what_it_lists(self):
        """countStatus judges with the very rule the list uses, with only the status swapped."""
        text = source()
        self.assertIn("matches(r, status = this.statusFilter) {", text)
        self.assertIn("return this.records.filter(r => this.matches(r, status)).length;", text)
        rule = text[text.index("matches(r, status = this.statusFilter) {"):text.index("// The reasons of the cancelled bookings in view")]
        self.assertEqual(rule.count("this.statusFilter"), 1)                             # only the default: every check reads `status`
        self.assertIn("const why = status === 'Cancelled' ? this.reasonFilter : 'All';", rule)

    def test_the_same_statuses_still_come_from_the_view(self):
        """The circle only draws what _reservation_progress says: Overdue is a gown OUT past its return date, and a booking nobody collected is "Not picked up"."""
        self.book("Pending", "09170000032", [(3, 6, P, {})])
        self.book("Back", "09170000033", [(-9, -2, RET, {"picked_up_on": self.today - timedelta(days=9), "returned_on": self.today - timedelta(days=2)})])
        self.book("Missed", "09170000034", [(-9, -2, P, {})])
        self.book("Late", "09170000035", [(-9, -2, ReservationItem.Stage.RETURN, {"picked_up_on": self.today - timedelta(days=9)})])
        self.book("Half Missed", "09170000036", [(-9, -2, P, {}), (-9, -2, RET, {"returned_on": self.today - timedelta(days=2)})])
        response, _ = self.page()
        records = {r["customer"]: r for r in response.context["records"]}
        progress = {name: r["progress"] for name, r in records.items()}
        self.assertEqual(progress, {"Back": "Completed", "Pending": "Waiting for pick-up", "Missed": "Not picked up", "Late": "Overdue", "Half Missed": "Not picked up"})
        self.assertEqual([i["stage"] for i in records["Missed"]["items"]], ["Not picked up"])
        self.assertEqual([i["stage"] for i in records["Late"]["items"]], ["Overdue"])            # the old "Return" stage past its date is overdue too
        self.assertEqual([i["stage"] for i in records["Half Missed"]["items"]], ["Not picked up", "Returned"])


class MoneyWordsTests(RecordsBase):
    """The deposit says what Security Deposits says, and the payment says what is still owed."""

    def record(self, reservation):
        response, _ = self.page()
        return next(r for r in response.context["records"] if r["reference"] == reservation.reference_code)

    def test_a_gown_out_holds_the_deposit_and_the_balance_is_still_to_pay(self):
        reservation, _ = self.book("Held", "09170000041", [(-1, 3, R, {"picked_up_on": self.today - timedelta(days=1)})])
        row = self.record(reservation)
        self.assertEqual((row["depositStatus"], row["paymentState"], row["depositReturnedOn"]), ("Held", "Balance ₱3,000.00 to pay", ""))
        self.assertEqual(row["depositLinkLabel"], "Open in Security Deposits")
        self.assertIn(reverse("arabela_admin:security_deposits"), row["depositLink"])

    def test_a_walk_in_that_paid_nothing_has_no_deposit_yet(self):
        reservation, _ = self.book("Unpaid", "09170000042", [(3, 6, P, {})], channel=Reservation.Channel.WALK_IN)
        row = self.record(reservation)
        self.assertEqual((row["depositStatus"], row["paymentState"]), ("Not paid yet", "Balance ₱5,000.00 to pay"))
        self.assertEqual(row["depositLinkLabel"], "Open in Security Deposits")

    def test_every_gown_back_the_deposit_is_due_until_it_is_handed_back(self):
        reservation, _ = self.book("Due", "09170000043", [(-9, -2, RET, {"picked_up_on": self.today - timedelta(days=9), "returned_on": self.today - timedelta(days=2)})])
        row = self.record(reservation)
        self.assertEqual((row["depositStatus"], row["depositReturnedOn"]), ("Return due", ""))
        reservation_payments.record_payment(reservation_id=reservation.pk, purpose=Payment.Purpose.BALANCE, amount=Decimal("3000"),
                                            method=Payment.Method.CASH, user=self.staff)
        reservation_payments.return_deposit(reservation_id=reservation.pk, amount=Decimal("2000"), method=Payment.Method.CASH, user=self.staff)
        row = self.record(reservation)
        self.assertEqual(row["depositStatus"], "Returned")
        self.assertEqual(row["depositReturnedOn"], f"{self.today:%b} {self.today.day}, {self.today.year}")
        self.assertEqual(row["paymentState"], Reservation.objects.get(pk=reservation.pk).payment_state)       # nothing owed: where the payment stands

    def test_a_cancelled_booking_keeps_what_was_paid(self):
        paid, _ = self.book("Cancelled Paid", "09170000044", [(3, 6, P, {})])
        unpaid, _ = self.book("Cancelled Unpaid", "09170000045", [(3, 6, P, {})], channel=Reservation.Channel.WALK_IN)
        Reservation.objects.filter(pk__in=[paid.pk, unpaid.pk]).update(status=Reservation.Status.CANCELLED)
        self.assertEqual(self.record(paid)["depositStatus"], "Paid, not refunded")
        self.assertEqual(self.record(unpaid)["depositStatus"], "Not paid yet")
        self.assertNotIn("Balance", self.record(unpaid)["paymentState"])                       # a cancelled booking asks for nothing more

    def test_the_page_draws_the_new_deposit_words_with_their_colours(self):
        text = source()
        self.assertIn("case 'Return due':", text)
        self.assertIn("case 'Not paid yet': return 'bg-error-50", text)
        self.assertIn("r.depositStatus === 'Return due'", text)


class UnchangedLogicTests(RecordsBase):
    def test_the_script_keeps_every_rule_and_link_it_had(self):
        text = source()
        for needle in ("applyCard(mode) {", "cardActive(mode) {", "countFor(mode) {", "cardRange(mode) {", "dateSpan() {", "onDates(r, span) {",
                       "clearCustomerFilter() {", "resetFilters() {", "needsReceipt(r) {", "matches(r, status = this.statusFilter) {", "get visibleRecords()", "get scopedRecords()",
                       "params.get('search')", "params.get('customer')", "params.get('month')", "params.get('year')", "params.get('to')", "syncUrl() {",
                       "startUpload(record) {", "submitUpload() {", "openRecord(r) {", "isHighlighted(r) {", "progressClass(progress) {", "depositClass(status) {"):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)
        self.assertIn("this.statusFilter = 'Cancelled';", text)
        self.assertIn("this.receiptFilter = mode === 'needs' ? 'needs' : 'All';", text)

    def test_the_view_window_is_still_there_and_the_receipt_upload_window_is_gone(self):
        text = source()
        for needle in ('role="dialog" aria-modal="true" aria-label="Booking details"', "closeTopModal()", "timelineHtml(viewing)"):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)
        for gone in ("Upload Receipt</h4>", 'x-ref="rrFileInput"', 'x-ref="rrCameraInput"', 'x-ref="rrReplaceFileInput"', "Delete Receipt", "Yes, delete"):
            with self.subTest(gone=gone):
                self.assertNotIn(gone, text)

    def test_the_data_the_rows_are_drawn_from_is_unchanged(self):
        self.book("Data", "09170000041", [(3, 6, P, {})])
        response, _ = self.page()
        [record] = [r for r in response.context["records"] if r["customer"] == "Data"]
        for field in ("id", "reference", "customer", "customerId", "email", "phone", "bookedAs", "booked", "progress", "start", "end", "startDisplay", "endDisplay", "pickupMonth",
                      "countsAsRental", "gownSummary", "items", "subtotal", "deposit", "total", "depositStatus", "depositLink", "cancel", "receipts", "channel", "channelLabel",
                      "staffRecorded", "awaitingPayment", "paymentIncomplete", "q"):
            with self.subTest(field=field):
                self.assertIn(field, record)
        self.assertEqual(record["items"][0]["stage"], P)


class FewQuestionsTests(RecordsBase):
    def queries(self):
        self.client.get(URL)
        with CaptureQueriesContext(connection) as captured:
            self.assertEqual(self.client.get(URL).status_code, 200)
        return len(captured.captured_queries)

    def test_a_longer_list_does_not_ask_the_database_more_questions(self):
        for number in range(3):
            self.book(f"Few {number}", f"0917100000{number}", [(3, 6, P, {}), (4, 7, R, {})])
        short = self.queries()
        for number in range(3, 12):
            self.book(f"Many {number}", f"091710000{number:02d}", [(3, 6, P, {}), (4, 7, R, {}), (5, 8, P, {})])
        self.assertEqual(self.queries(), short)


class AccessTests(TestCase):
    """The decorator that closes the page to everyone who is not staff sits on the page's own function."""

    def test_an_anonymous_visitor_is_sent_to_sign_in(self):
        self.assertEqual(self.client.get(URL).status_code, 302)

    def test_a_customer_is_turned_away(self):
        self.client.force_login(User.objects.create_user("rr_customer", password="x"))
        self.assertEqual(self.client.get(URL).status_code, 302)

    def test_staff_get_the_page(self):
        self.client.force_login(User.objects.create_user("rr_staff", password="x", is_staff=True))
        self.assertEqual(self.client.get(URL).status_code, 200)

    def test_an_empty_list_still_renders(self):
        self.client.force_login(User.objects.create_user("rr_staff2", password="x", is_staff=True))
        response = self.client.get(URL)
        self.assertEqual(response.context["records"], [])
        self.assertIn("No reservations match these filters.", response.content.decode())


class SharedStylesTests(SimpleTestCase):
    text = source()

    def test_the_page_uses_the_shared_list_styles_and_its_own_box_rule(self):
        self.assertEqual(self.text.count('{% include "arabela_admin/partials/ar_list_styles.html" %}'), 1)
        self.assertIn(".rr-card { margin-bottom: 1.25rem;", self.text)
        self.assertNotIn(".ar-card {", self.text)                                        # partials/attach_receipt.html owns that name
        self.assertNotRegex(self.text, r"(?m)^\s*\.ar-line \{")                          # the shared line rule is not copied here

    def test_no_column_is_sized_per_row(self):
        rule = re.search(r"\.ar-head\.rr-grid, \.ar-line\.rr-grid \{ grid-template-columns: ([^;]+); \}", self.text).group(1)
        self.assertNotIn("auto", rule)

    def test_the_styles_the_old_table_used_are_gone(self):
        for gone in (".rr-row {", ".rr-scroll-x", ".rr-clip", ".rr-grow", ".rr-fixed", "@media (min-width: 1024px) and (max-width: 1599px)"):
            self.assertNotIn(gone, self.text)

    def test_the_search_and_the_three_boxes_share_one_row_on_a_small_laptop(self):
        block = self.text[self.text.index("@media (max-width: 1180px) {"):]
        block = block[:block.index("\n      }\n")]
        self.assertIn(".ar-search-input.rr-select { flex-basis: 8rem; width: 8rem; }", block)
        self.assertIn(".rr-card .ar-search { flex-basis: 12rem; }", block)

    def test_no_blur_on_the_page(self):
        for blur in ("backdrop-blur", "backdrop-filter", "filter: blur"):
            self.assertNotIn(blur, self.text)

    def test_the_file_keeps_its_windows_line_endings(self):
        raw = (ADMIN / "reservation-records.html").read_bytes()
        self.assertEqual(raw.count(b"\n"), raw.count(b"\r\n"))


class TimelineTests(SimpleTestCase):
    """The history's circles: an event that already happened is a faded circle, only the latest is solid (with three soft pulses). The list is shared by
    Active Reservations, Pending Approval, Rental History and the Records window, so they all change together."""
    css = (ADMIN / "partials" / "timeline_styles.html").read_text(encoding="utf8")

    def test_an_event_that_happened_is_a_faded_circle(self):
        rule = re.search(r"\.arb-tl-dot \{(.*?)\n  \}", self.css, re.S).group(1)
        self.assertIn("border: 2px solid rgba(18, 183, 106, 0.3);", rule)
        self.assertIn("background: rgba(18, 183, 106, 0.16);", rule)
        self.assertNotIn("background: #ffffff", rule)                                    # no longer an empty white ring
        self.assertIn(".arb-tl-dot.is-negative { border-color: rgba(240, 68, 56, 0.32); background: rgba(240, 68, 56, 0.14); }", self.css)

    def test_only_the_latest_is_solid_and_it_pulses_three_times_then_rests(self):
        self.assertIn("background: var(--color-success-500, #12b76a); animation: arb-tl-pulse 2.2s ease-out 3; }", self.css)
        self.assertIn("animation-name: arb-tl-pulse-bad;", self.css)
        self.assertIn("@keyframes arb-tl-pulse {", self.css)
        self.assertIn("@keyframes arb-tl-pulse-bad {", self.css)
        self.assertIn("@media (prefers-reduced-motion: reduce) { .arb-tl-dot.is-latest { animation: none; } }", self.css)
        self.assertNotIn("infinite", self.css)                                           # nothing keeps moving

    def test_dark_mode_has_its_own_faded_circles(self):
        self.assertIn(".dark .arb-tl-dot { border-color: rgba(50, 213, 131, 0.32); background: rgba(18, 183, 106, 0.16); }", self.css)
        self.assertIn(".dark .arb-tl-dot.is-negative { border-color: rgba(240, 68, 56, 0.4); background: rgba(240, 68, 56, 0.16); }", self.css)

    def test_the_markup_and_the_scroll_box_are_unchanged(self):
        self.assertIn(".arb-tl-row { display: flex", self.css)
        self.assertIn("max-height: 22rem;", self.css)
        rows = (ADMIN / "partials" / "timeline_rows.html").read_text(encoding="utf8")
        self.assertIn('<span class="arb-tl-dot{% if event.is_latest %} is-latest{% endif %}{% if event.is_negative %} is-negative{% endif %}"></span>', rows)


class PaymentVerificationCleanupTests(RecordsBase):
    """Payment Verification: the "Gown ... + Deposit ..." line is gone from the opened booking (the proof window's Amount breakdown says it)."""

    def test_the_split_line_is_gone_but_booked_as_stays(self):
        reservation, _ = self.book("Typed Name", "09170000051", [(3, 6, P, {})], customer=self.customer)
        Reservation.objects.filter(pk=reservation.pk).update(status=Reservation.Status.PENDING, payment_proof_url="https://files.example/p.jpg", payment_method="GCash",
                                                             total_amount=Decimal("5000"))
        html = self.client.get(reverse("arabela_admin:payment_verification")).content.decode()
        start = html.index('<div class="ar-booking" data-booking-id="%d"' % reservation.id)
        block = html[start:html.index('x-show="matchCount() === 0"', start)]
        panel = block[block.index('<div class="ar-panel"'):]
        self.assertIn('<div class="ar-strip"><span>Booked as: Typed Name</span></div>', panel)
        self.assertNotIn("Gown ₱3,000", panel)
        self.assertNotIn("Total ₱5,000", panel)
        self.assertIn("Amount breakdown", html)                                           # the window still has it
        self.assertIn('<div class="pv-amt">₱2,000</div>', block)                     # and the bold amount is still on the line

    def test_a_booking_with_no_booked_as_has_no_extra_line(self):
        reservation, _ = self.book("Same Name", "09170000052", [(3, 6, P, {})])
        Reservation.objects.filter(pk=reservation.pk).update(status=Reservation.Status.PENDING, payment_proof_url="https://files.example/p.jpg", payment_method="GCash")
        html = self.client.get(reverse("arabela_admin:payment_verification")).content.decode()
        start = html.index('<div class="ar-booking" data-booking-id="%d"' % reservation.id)
        panel = html[start:html.index('x-show="matchCount() === 0"', start)]
        panel = panel[panel.index('<div class="ar-panel"'):]
        self.assertNotIn('class="ar-strip"', panel)
        self.assertEqual(panel.count('class="ar-gl pv-gl"'), 1)
