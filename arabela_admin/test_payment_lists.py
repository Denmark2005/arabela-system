"""The All receipts and Online payments tabs, redesigned like the Bookings tab: three cards, status buttons, "Paid by" buttons, a date bar, a line that says what is
on screen, and a list. The SERVER filters them (arabela_admin/payments_lists.py).

What is checked, most important first:
  * no number ever contradicts another: each card, each button's number and the list come from the same filters, checked against a plain re-count made in
    this file, for many combinations of filters;
  * pressing a button shows exactly as many rows as the button said it holds;
  * voided receipts are never counted in the money; the old Net figure is gone;
  * every online attempt is in exactly one status button, and the words of its row agree;
  * peso totals only for who may see earnings; the owner-only and staff rules of the tabs did not change;
  * the in-page answer (?part=list) is the same markup the page draws, and the buttons' script and the old links keep working."""
import re
from datetime import datetime, time, timedelta
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import UserProfile
from accounts.roles import PERMISSION_KEYS
from arabela_admin import payments_lists as lists
from arabela_admin.payments_views import _online_row
from reservations.models import Payment, PaymentAttempt
from reservations.test_ledger import make_booking, pay

User = get_user_model()
D = Decimal
P, IN, OUT, M, S = Payment.Purpose, Payment.Direction.IN, Payment.Direction.OUT, Payment.Method, Payment.Status
A = PaymentAttempt.Status
RECEIPTS = reverse("arabela_admin:payment_receipts")
ONLINE = reverse("arabela_admin:payment_online")
BASE = Path(settings.BASE_DIR)
GROUP = {M.CASH: "cash", M.GCASH: "gcash", M.ONLINE_GCASH: "gcash", M.PM_GCASH: "gcash", M.PM_MAYA: "maya", M.PM_QRPH: "qrph"}      # written out here on purpose


def region(html):
    """The inside of #pl-root."""
    start = html.index('id="pl-root">') + len('id="pl-root">')
    return html[start:html.index("</div><!-- /pl-root -->", start)]


def plain(markup):
    return " ".join(markup.split())


def chips(html, group_label):
    """[(label, number, address)] of one group of buttons, read from the markup (what a person would see and press)."""
    start = html.index(f'aria-label="{group_label}"')
    end = html.index("</div>", start)
    found = re.findall(r'<a class="[^"]*" href="([^"]*)" data-pl[^>]*>(?:<span class="ar-dot [^"]*"></span>)?([^<]*?)\s*<span class="(?:ar-n|pl-n)">(\d+)</span></a>', html[start:end])
    if not found:       # the "Paid by" buttons write the number straight after the name
        found = re.findall(r'<a class="[^"]*" href="([^"]*)" data-pl[^>]*>([^<]*)<span class="pl-n">(\d+)</span></a>', html[start:end])
    return [(label.strip(), int(number), url.replace("&amp;", "&")) for url, label, number in found]


class Shop(TestCase):
    """Receipts of every kind on known days; every figure here is counted by hand."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_superuser("pl_owner", "pl.owner@gmail.com", "x")
        cls.today = timezone.localdate()
        cls.old = cls.today - timedelta(days=45)

        def at(row, day, hour=10):
            Payment.objects.filter(pk=row.pk).update(paid_at=timezone.make_aware(datetime.combine(day, time(hour, 0))))
            return row

        cls.a = make_booking()
        cls.b = make_booking()
        cls.rows = [
            at(pay(cls.a, P.DEPOSIT, "2000", method=M.CASH), cls.today),                                             # cash in, today
            at(pay(cls.a, P.BALANCE, "3500", method=M.GCASH), cls.today, 11),                                        # GCash in, today
            at(pay(cls.b, P.FULL, "5500", method=M.PM_GCASH), cls.today, 12),                                       # online GCash in: counts as GCash
            at(pay(cls.b, P.EXTRA, "400", method=M.PM_MAYA), cls.old),                                               # Maya in, 45 days ago
            at(pay(cls.b, P.EXTRA, "250", method=M.PM_QRPH), cls.old, 11),                                           # QR Ph in, 45 days ago
            at(pay(cls.b, P.EXTRA, "75", method=M.PM_OTHER), cls.old, 12),                                           # a way not named: Other
            at(pay(cls.a, P.DEPOSIT_RETURN, "1300", direction=OUT, method=M.CASH), cls.today, 13),                   # money handed back, cash
            at(pay(cls.b, P.DEPOSIT_RETURN, "500", direction=OUT, method=M.PM_GCASH), cls.old, 13),                  # money handed back, online GCash
            at(pay(cls.a, P.BALANCE, "999", status=S.VOID, method=M.CASH), cls.today, 14),                           # voided: counted nowhere
        ]

    def setUp(self):
        self.client.force_login(self.owner)

    def page(self, url=RECEIPTS, **params):
        response = self.client.get(url, params)
        self.assertEqual(response.status_code, 200, params)
        return response


class ReceiptNumbersAgreeTests(Shop):
    def oracle(self, kind="all", status="all", method="all", first=None, last=None):
        """A plain re-count, written without the code under test. The number of receipts follows every filter; the money of the cards follows every filter
        but the Type one (so picking Received does not empty Returned)."""
        listed, money = [], []
        for p in Payment.objects.filter(receipt_number__isnull=False):
            day = timezone.localtime(p.paid_at).date()
            if status == "void" and p.status != S.VOID or status == "ok" and p.status == S.VOID:
                continue
            if method != "all" and GROUP.get(p.method, "other") != method:
                continue
            if first and day < first or last and day > last:
                continue
            money.append(p)
            if not (kind == "in" and p.direction != IN or kind == "out" and p.direction != OUT):
                listed.append(p)
        counted = [p for p in money if p.status != S.VOID]
        received = sum((p.amount for p in counted if p.direction == IN), D("0"))
        returned = sum((p.amount for p in counted if p.direction == OUT), D("0"))
        return len(listed), len([p for p in listed if p.status == S.VOID]), f"{received:,.2f}", f"{returned:,.2f}"

    def test_the_cards_and_the_list_agree_with_a_plain_recount_for_many_filters(self):
        today, old = self.today, self.old
        cases = [{}, {"kind": "in"}, {"kind": "out"}, {"status": "ok"}, {"status": "void"}, {"method": "cash"}, {"method": "gcash"}, {"method": "maya"},
                 {"method": "qrph"}, {"method": "other"}, {"kind": "in", "method": "gcash"}, {"kind": "out", "method": "gcash"}, {"status": "void", "kind": "in"},
                 {"from": today.isoformat(), "to": today.isoformat()}, {"from": old.isoformat(), "to": old.isoformat()}, {"from": today.isoformat()},
                 {"to": old.isoformat()}, {"kind": "out", "from": today.isoformat(), "to": today.isoformat(), "method": "cash"},
                 {"status": "ok", "method": "cash", "from": today.isoformat(), "to": today.isoformat()}]
        for params in cases:
            with self.subTest(params=params):
                response = self.page(**params)
                totals = response.context["totals"]
                first = datetime.strptime(params["from"], "%Y-%m-%d").date() if "from" in params else None
                last = datetime.strptime(params["to"], "%Y-%m-%d").date() if "to" in params else None
                want = self.oracle(params.get("kind", "all"), params.get("status", "all"), params.get("method", "all"), first, last)
                self.assertEqual((totals["count"], totals["voided"], totals["received"], totals["returned"]), want)
                self.assertEqual(response.context["receipts"].paginator.count, want[0])      # the list holds as many rows as the first card says

    def test_the_cards_ignore_the_type_button_so_picking_one_does_not_empty_the_other(self):
        every = self.page().context["totals"]
        for kind in ("in", "out"):
            shown = self.page(kind=kind).context["totals"]
            self.assertEqual((shown["received"], shown["returned"]), (every["received"], every["returned"]), kind)
        self.assertEqual((every["received"], every["returned"]), ("11,725.00", "1,800.00"))        # 2,000 + 3,500 + 5,500 + 400 + 250 + 75 ; 1,300 + 500
        self.assertEqual((every["count"], every["voided"]), (9, 1))

    def test_a_voided_receipt_is_listed_but_never_counted_in_the_money(self):
        voided = self.page(status="void")
        self.assertEqual((voided.context["totals"]["received"], voided.context["totals"]["returned"], voided.context["totals"]["count"]), ("0.00", "0.00", 1))
        self.assertIn("VOID", voided.content.decode())
        self.assertIn("1 voided, not counted in the money", self.page().content.decode())

    def test_every_button_holds_as_many_rows_as_it_says(self):
        for params in ({}, {"kind": "out"}, {"method": "gcash"}, {"from": self.today.isoformat(), "to": self.today.isoformat()}, {"q": "PR-TEST"}):
            html = self.page(**params).content.decode()
            for group in ("Show receipts by status", "Paid by"):
                for label, number, url in chips(html, group):
                    with self.subTest(params=params, group=group, button=label):
                        pressed = self.client.get(RECEIPTS + url)
                        self.assertEqual(pressed.status_code, 200)
                        self.assertEqual(pressed.context["receipts"].paginator.count, number)

    def test_the_status_buttons_and_the_paid_by_buttons_add_up(self):
        html = self.page().content.decode()
        status = dict((label, number) for label, number, _ in chips(html, "Show receipts by status"))
        self.assertEqual(status, {"All": 9, "Not voided": 8, "Voided": 1})
        paid_by = dict((label, number) for label, number, _ in chips(html, "Paid by"))
        self.assertEqual(paid_by, {"All": 9, "Cash": 3, "GCash": 3, "Maya": 1, "QR Ph": 1, "Other": 1})       # online GCash is in GCash; Other shows because one exists
        self.assertEqual(sum(number for label, number in paid_by.items() if label != "All"), paid_by["All"])

    def test_the_other_button_only_exists_when_something_was_paid_that_way(self):
        Payment.objects.filter(method=M.PM_OTHER).delete()
        self.assertNotIn("Other", dict((label, n) for label, n, _ in chips(self.page().content.decode(), "Paid by")))

    def test_the_buttons_count_what_the_other_filters_leave(self):
        html = self.page(kind="out").content.decode()
        paid_by = dict((label, number) for label, number, _ in chips(html, "Paid by"))
        self.assertEqual((paid_by["All"], paid_by["Cash"], paid_by["GCash"]), (2, 1, 1))
        status = dict((label, number) for label, number, _ in chips(html, "Show receipts by status"))
        self.assertEqual(status["All"], 2)

    def test_online_gcash_is_a_gcash_receipt_and_says_so(self):
        html = self.page(method="gcash").content.decode()
        self.assertEqual(self.page(method="gcash").context["receipts"].paginator.count, 3)
        self.assertIn("online payment", html)
        self.assertEqual(html.count('class="pl-method">GCash<'), 3)

    def test_the_net_figure_and_the_method_strip_are_gone(self):
        html = self.page().content.decode()
        for gone in ("rc-totals", "rc-methods", "rc-sum--net", "data-total=\"net\"", ">Net<"):
            self.assertNotIn(gone, html)
        self.assertEqual(re.findall(r'data-total="([a-z]+)"', html), ["count", "received", "returned"])

    def test_words_not_colours_say_what_a_row_is(self):
        html = self.page().content.decode()
        self.assertEqual(html.count("Payment received</span>"), 6 + 1)         # six payments in (the voided one too) and the Type card's title is not a chip
        self.assertEqual(html.count("Money returned</span>"), 2)
        self.assertIn("returned</span>", html)
        self.assertRegex(html, r"&minus;&#8369;1,300\.00")
        self.assertRegex(html, r"\+&#8369;3,500\.00")


class ReceiptButtonsTests(Shop):
    def test_the_cards_are_the_type_buttons_and_press_again_shows_everything(self):
        links = self.page().context["card_links"]
        self.assertEqual(links["all"], "?")
        self.assertEqual((links["in"], links["out"]), ("?kind=in", "?kind=out"))
        on = self.page(kind="in").context["card_links"]
        self.assertEqual((on["in"], on["out"]), ("?", "?kind=out"))
        html = self.page(kind="out").content.decode()
        self.assertEqual(len(re.findall(r'class="mb-box is-on"', html)), 1)
        self.assertRegex(html, r'class="mb-box is-on" href="\?" data-pl aria-current="true" title="Show only the money handed back"')

    def test_a_button_keeps_the_other_filters_and_goes_back_to_the_first_page(self):
        html = self.page(kind="out", method="cash", q="PR", page=1).content.decode()
        urls = [url for _, _, url in chips(html, "Paid by")]
        self.assertTrue(all("kind=out" in url and "q=PR" in url and "page=" not in url for url in urls), urls)
        self.assertIn("method=gcash", urls[2])
        self.assertNotIn("method=", urls[0])                                                    # "All" drops the filter instead of writing "method=all"

    def test_the_dates_buttons(self):
        days = lists.quick_dates()
        html = self.page().content.decode()
        self.assertEqual(self.page().context["date_pick"], "all")
        buttons = {b["label"]: b["url"] for b in self.page().context["date_buttons"]}
        self.assertEqual(buttons["All"], "?")
        self.assertEqual(buttons["Today"], f"?from={days['today']}&to={days['today']}")
        self.assertEqual(buttons["This month"], f"?from={days['month_start']}&to={days['month_end']}")
        self.assertEqual(self.page(**{"from": days["today"], "to": days["today"]}).context["date_pick"], "today")
        self.assertEqual(self.page(**{"from": days["month_start"], "to": days["month_end"]}).context["date_pick"], "month")
        self.assertEqual(self.page(**{"from": "2026-01-02", "to": "2026-01-09"}).context["date_pick"], "range")
        self.assertIn(" hidden>", re.search(r'<form class="pl-range"[^>]*>', html).group(0) + " ")
        shown = self.page(**{"from": "2026-01-02", "to": "2026-01-09"}).content.decode()
        self.assertNotIn(" hidden>", re.search(r'<form class="pl-range"[^>]*>', shown).group(0) + " ")

    def test_wrong_dates_say_so_and_show_nothing(self):
        response = self.page(**{"from": "2026-02-02", "to": "2026-02-01"})
        self.assertEqual(response.context["totals"]["count"], 0)
        self.assertIn("The To date can&#x27;t be before the From date.", response.content.decode())
        self.assertEqual(self.page(**{"from": "garbage", "to": "20-13-99", "page": "x"}).context["totals"]["count"], 9)

    def test_the_line_above_the_list_says_what_is_on_screen_and_clear_filters_appears_only_with_a_filter(self):
        self.assertIn("9 receipts", self.page().content.decode())
        self.assertNotIn("Clear filters", self.page().content.decode())
        summary = self.page(kind="out", method="cash").context["summary"]
        self.assertEqual(summary, "1 receipt · Money returned · Paid by Cash")
        html = self.page(kind="out").content.decode()
        self.assertIn('<a class="pl-clear" href="?" data-pl>Clear filters</a>', html)
        self.assertIn("Press &ldquo;Clear filters&rdquo;", self.page(q="nobody-has-this").content.decode())

    def test_paging_keeps_the_filters_and_the_old_addresses_still_work(self):
        for _ in range(26):
            pay(self.a, P.BALANCE, "10", method=M.CASH)
        page = self.page(method="cash")
        self.assertEqual(page.context["receipts"].paginator.num_pages, 2)
        self.assertEqual(page.context["page_links"]["next"], "?method=cash&page=2")
        second = self.page(method="cash", page=2)
        self.assertEqual(second.context["page_links"]["previous"], "?method=cash&page=1")
        self.assertIn("Page 2 of 2", second.content.decode())
        for old in ({"status": "void"}, {"kind": "out"}, {"q": "PR-TEST", "status": "ok", "kind": "in", "from": "2020-01-01", "to": "2030-01-01"}):
            self.assertEqual(self.client.get(RECEIPTS, old).status_code, 200, old)


class ReceiptsAnswerAndAccessTests(Shop):
    def test_the_in_page_answer_is_the_markup_the_page_draws_and_nothing_else(self):
        for params in ({}, {"kind": "out"}, {"method": "gcash", "status": "ok"}):
            with self.subTest(params=params):
                full = self.page(**params).content.decode()
                answer = self.client.get(RECEIPTS, {**params, "part": "list"})
                self.assertEqual((answer.status_code, answer["Content-Type"].split(";")[0]), (200, "application/json"))
                html = answer.json()["html"]
                self.assertEqual(plain(html), plain(region(full)))
                for page_part in ("<html", "arabela-notifier", "<nav", "Payments sections"):
                    self.assertNotIn(page_part, html)

    def test_the_answer_asks_far_fewer_questions_than_the_page_and_does_not_grow_with_the_receipts(self):
        with CaptureQueriesContext(connection) as page:
            self.page()
        with CaptureQueriesContext(connection) as few:
            self.client.get(RECEIPTS, {"part": "list"})
        for _ in range(30):
            pay(self.a, P.BALANCE, "10", method=M.CASH)
        with CaptureQueriesContext(connection) as many:
            self.client.get(RECEIPTS, {"part": "list"})
        self.assertEqual(len(many), len(few))
        self.assertLess(len(few), len(page))
        self.assertLessEqual(len(few), 14)

    def test_only_the_owner_sees_the_tab_and_the_answer(self):
        staff = User.objects.create_user("pl_staff", password="x", is_staff=True)
        UserProfile.objects.update_or_create(user=staff, defaults={"role": UserProfile.Role.STAFF, "permissions": ",".join(PERMISSION_KEYS)})
        self.client.force_login(staff)
        for params in ({}, {"part": "list"}):
            self.assertEqual(self.client.get(RECEIPTS, params).status_code, 302, params)
        self.client.logout()
        self.assertEqual(self.client.get(RECEIPTS, {"part": "list"}).status_code, 302)

    def test_what_a_person_types_cannot_become_markup(self):
        html = self.client.get(RECEIPTS, {"q": '"><script>alert(1)</script>'}).content.decode()
        self.assertNotIn("<script>alert(1)</script>", html)
        answer = self.client.get(RECEIPTS, {"q": '"><img src=x onerror=alert(1)>', "part": "list"}).json()["html"]
        self.assertNotIn("<img src=x", answer)

    def test_the_search_still_finds_by_receipt_booking_customer_and_gcash_number(self):
        first = self.rows[0]
        self.assertEqual(self.page(q=first.receipt_number).context["receipts"].paginator.count, 1)
        self.assertGreaterEqual(self.page(q=self.a.reference_code).context["receipts"].paginator.count, 4)
        self.assertEqual(self.page(q="nobody-called-this").context["receipts"].paginator.count, 0)


class OnlineShop(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_superuser("po_owner", "po.owner@gmail.com", "x")
        cls.limited = User.objects.create_user("po_limited", password="x", is_staff=True)
        UserProfile.objects.update_or_create(user=cls.limited, defaults={"role": UserProfile.Role.STAFF,
                                                                         "permissions": ",".join(k for k in PERMISSION_KEYS if k != "see_income")})
        cls.rich = User.objects.create_user("po_rich", password="x", is_staff=True)
        UserProfile.objects.update_or_create(user=cls.rich, defaults={"role": UserProfile.Role.STAFF, "permissions": "see_income"})
        cls.customer = User.objects.create_user("po_customer", password="x", first_name="Ana")
        cls.now = timezone.now()
        cls.number = 0

    def make(self, status, *, name="Ana Cruz", amount="2000", paid="2000", channel="gcash", age_days=0, expires_in=20, paid_minutes_ago=None, refund_status="",
             refund_amount=None, note=""):
        type(self).number += 1
        attempt = PaymentAttempt.objects.create(
            token=f"tok{self.number:030d}", customer=self.customer, customer_name=name, purpose="deposit", amount=D(amount), status=status, channel=channel,
            expires_at=self.now + timedelta(minutes=expires_in), refund_status=refund_status, note=note,
            paid_amount=D(paid) if status not in (A.CREATED, A.EXPIRED, A.CANCELLED) else None, refund_amount=D(refund_amount) if refund_amount else None,
            paid_at=self.now - timedelta(minutes=paid_minutes_ago) if paid_minutes_ago is not None else (self.now if status != A.CREATED else None),
            provider_payment_id=f"pay_{self.number}" if status not in (A.CREATED, A.EXPIRED, A.CANCELLED) else "")
        PaymentAttempt.objects.filter(pk=attempt.pk).update(created_at=self.now - timedelta(days=age_days))
        return PaymentAttempt.objects.get(pk=attempt.pk)

    def page(self, **params):
        response = self.client.get(ONLINE, params)
        self.assertEqual(response.status_code, 200, params)
        return response


class OnlineStatusButtonTests(OnlineShop):
    def test_every_attempt_is_in_exactly_one_button_and_its_row_says_the_same_thing(self):
        cases = [
            (self.make(A.CREATED), "waiting", "Waiting for payment"),
            (self.make(A.CREATED, expires_in=-10), "notpaid", "Not paid"),
            (self.make(A.PAID, paid_minutes_ago=1), "waiting", "Making the booking"),
            (self.make(A.PAID, paid_minutes_ago=30), "attention", "Needs a look"),
            (self.make(A.BOOKED), "booked", "Booked"),
            (self.make(A.REFUNDED, refund_status="succeeded"), "sent", "Sent back"),
            (self.make(A.REFUNDED, refund_status="failed"), "attention", "Refund failed"),
            (self.make(A.FLAGGED), "attention", "Needs a look"),
            (self.make(A.HANDLED), "handled", "Handled"),
            (self.make(A.EXPIRED), "notpaid", "Not paid"),
            (self.make(A.CANCELLED), "notpaid", "Not paid"),
        ]
        now = timezone.now()
        for attempt, bucket, words in cases:
            with self.subTest(status=attempt.status, bucket=bucket):
                holding = [state for state in lists.ONLINE_STATES if PaymentAttempt.objects.filter(pk=attempt.pk).filter(lists.state_filter(state, now)).exists()]
                self.assertEqual(holding, [bucket])
                row = _online_row(PaymentAttempt.objects.get(pk=attempt.pk), now)
                self.assertTrue(row.chip_words.startswith(words), (row.chip_words, words))
                self.assertEqual(row.attention, bucket == "attention")

    def test_the_buttons_add_up_and_each_holds_as_many_rows_as_it_says(self):
        self.client.force_login(self.owner)
        for state, kw in (("waiting", {}), ("booked", {}), ("booked", {}), ("sent", {}), ("flagged", {}), ("notpaid", {})):
            self.make({"waiting": A.CREATED, "booked": A.BOOKED, "sent": A.REFUNDED, "flagged": A.FLAGGED, "notpaid": A.EXPIRED}[state],
                      refund_status="succeeded" if state == "sent" else "", **kw)
        html = self.page().content.decode()
        buttons = chips(html, "Show online payments by status")
        counts = {label: number for label, number, _ in buttons}
        self.assertEqual(counts, {"All": 6, "Needs a look": 1, "Booked": 2, "Waiting": 1, "Sent back": 1, "Not paid": 1})       # Handled hides while nobody has one
        self.assertEqual(sum(number for label, number in counts.items() if label != "All"), counts["All"])
        for label, number, url in buttons:
            with self.subTest(button=label):
                pressed = self.client.get(ONLINE + url)
                self.assertEqual(pressed.context["attempts"].paginator.count, number)

    def test_handled_gets_a_button_only_once_there_is_one(self):
        self.client.force_login(self.owner)
        self.make(A.BOOKED)
        self.assertNotIn("Handled", dict((label, n) for label, n, _ in chips(self.page().content.decode(), "Show online payments by status")))
        self.make(A.HANDLED)
        self.assertEqual(dict((label, n) for label, n, _ in chips(self.page().content.decode(), "Show online payments by status"))["Handled"], 1)

    def test_it_opens_on_all_and_says_when_nothing_needs_a_look(self):
        self.client.force_login(self.owner)
        self.make(A.BOOKED, name="Zed Booked")
        page = self.page()
        self.assertEqual(page.context["show"], "all")
        html = page.content.decode()
        self.assertIn("Zed Booked", html)
        self.assertIn('class="pl-ok">Nothing needs a look.', html)
        self.make(A.FLAGGED, name="Flag Person")
        self.assertNotIn('class="pl-ok"', self.page().content.decode())
        only = self.page(show="attention").content.decode()                         # the bell's old address still opens "Needs a look"
        self.assertIn("Flag Person", only)
        self.assertNotIn("Zed Booked", only)

    def test_the_cards_are_status_buttons_too(self):
        self.client.force_login(self.owner)
        self.make(A.FLAGGED)
        self.make(A.BOOKED, amount="3500", paid="3500")
        self.make(A.REFUNDED, refund_status="succeeded", amount="1200", paid="1200", refund_amount="1200")
        cards = self.page().context["cards"]
        self.assertEqual([(c["key"], c["value"]) for c in cards], [("attention", "1"), ("booked", "₱3,500.00"), ("sent", "₱1,200.00")])
        self.assertEqual([c["url"] for c in cards], ["?show=attention", "?show=booked", "?show=sent"])
        self.assertEqual(self.page(show="booked").context["cards"][1]["url"], "?")                  # pressing the card that is on shows everything again
        html = self.page(show="attention").content.decode()
        self.assertEqual(len(re.findall(r'class="mb-box is-on"', html)), 1)
        self.assertIn("pl-hot", html)


class OnlineFiltersTests(OnlineShop):
    def test_the_dates_use_the_date_printed_on_each_row(self):
        self.client.force_login(self.owner)
        today, old = timezone.localdate(), timezone.localdate() - timedelta(days=40)
        fresh = self.make(A.BOOKED, name="Fresh One")
        stale = self.make(A.BOOKED, name="Old One", age_days=40)
        self.assertEqual(self.page().context["attempts"].paginator.count, 2)
        one = self.page(**{"from": today.isoformat(), "to": today.isoformat()})
        self.assertEqual([a.pk for a in one.context["attempts"]], [fresh.pk])
        two = self.page(**{"from": old.isoformat(), "to": old.isoformat()})
        self.assertEqual([a.pk for a in two.context["attempts"]], [stale.pk])
        self.assertEqual(self.page(**{"from": "2026-02-02", "to": "2026-02-01"}).context["attempts"].paginator.count, 0)
        self.assertEqual(self.page(**{"from": "x", "to": "y"}).context["attempts"].paginator.count, 2)
        self.assertEqual(one.context["date_pick"], "today")

    def test_paid_by_buttons_and_the_search_work_together(self):
        self.client.force_login(self.owner)
        self.make(A.BOOKED, name="Gina Gcash", channel="gcash")
        self.make(A.BOOKED, name="Mara Maya", channel="paymaya")
        self.make(A.BOOKED, name="Quin Qr", channel="qrph")
        self.make(A.BOOKED, name="Otto Other", channel="")
        html = self.page().content.decode()
        by = dict((label, n) for label, n, _ in chips(html, "Paid by"))
        self.assertEqual(by, {"All": 4, "GCash": 1, "Maya": 1, "QR Ph": 1, "Other": 1})
        self.assertEqual([a.who for a in self.page(by="paymaya").context["attempts"]], ["Mara Maya"])
        self.assertEqual([a.who for a in self.page(by="other").context["attempts"]], ["Otto Other"])
        self.assertEqual(self.page(by="gcash", q="Mara").context["attempts"].paginator.count, 0)
        self.assertEqual(self.page(q="Qui").context["attempts"].paginator.count, 1)
        for label, number, url in chips(html, "Paid by"):
            with self.subTest(button=label):
                self.assertEqual(self.client.get(ONLINE + url).context["attempts"].paginator.count, number)

    def test_the_line_above_the_table_says_what_is_on_screen(self):
        self.client.force_login(self.owner)
        self.make(A.BOOKED)
        self.assertIn("1 online payment", self.page().content.decode())
        self.assertEqual(self.page(show="booked", by="gcash").context["summary"], "1 online payment · Booked · GCash")
        self.assertIn('class="pl-clear" href="?"', self.page(show="booked").content.decode())

    def test_old_addresses_and_odd_values_still_work(self):
        self.client.force_login(self.owner)
        self.make(A.BOOKED)
        for params in ({"show": "all"}, {"show": "attention"}, {"show": "nonsense"}, {"q": "Ana"}, {"page": "x"}, {"by": "bogus"}, {"from": "2020-01-01"}):
            self.assertEqual(self.client.get(ONLINE, params).status_code, 200, params)


class OnlineMoneyAndAccessTests(OnlineShop):
    def test_peso_totals_only_for_who_may_see_earnings(self):
        self.make(A.BOOKED, amount="3500", paid="3500")
        self.make(A.BOOKED, amount="1000", paid="1000")
        for user, expected in ((self.owner, "₱4,500.00"), (self.rich, "₱4,500.00"), (self.limited, "2 payments")):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                page = self.page()
                self.assertEqual(page.context["cards"][1]["value"], expected)
                if user is self.limited:
                    self.assertNotIn("4,500", page.content.decode())
                    self.assertNotIn("4,500", self.client.get(ONLINE, {"part": "list"}).json()["html"])

    def test_every_staff_account_can_open_the_tab_and_the_answer_and_a_visitor_cannot(self):
        self.make(A.BOOKED)
        for user in (self.owner, self.limited):
            self.client.force_login(user)
            self.assertEqual(self.client.get(ONLINE, {"part": "list"}).status_code, 200)
        self.client.logout()
        self.assertEqual(self.client.get(ONLINE, {"part": "list"}).status_code, 302)
        self.assertEqual(self.client.get(ONLINE).status_code, 302)

    def test_the_in_page_answer_is_the_markup_the_page_draws_and_the_actions_are_still_there(self):
        self.client.force_login(self.owner)
        flagged = self.make(A.FLAGGED, note="needs a person")
        for params in ({}, {"show": "attention"}, {"by": "gcash"}):
            with self.subTest(params=params):
                full = self.page(**params).content.decode()
                answer = self.client.get(ONLINE, {**params, "part": "list"}).json()["html"]
                self.assertEqual(plain(answer), plain(region(full)))
        self.assertIn('data-online-action="handled"', answer + self.page().content.decode())
        self.assertIn(f'data-attempt-id="{flagged.id}"', self.client.get(ONLINE, {"part": "list"}).json()["html"])

    def test_the_answer_does_not_grow_with_the_payments(self):
        self.client.force_login(self.owner)
        self.make(A.BOOKED)
        with CaptureQueriesContext(connection) as few:
            self.client.get(ONLINE, {"part": "list"})
        for _ in range(12):
            self.make(A.BOOKED)
            self.make(A.FLAGGED)
        with CaptureQueriesContext(connection) as many:
            self.client.get(ONLINE, {"part": "list"})
        self.assertEqual(len(many), len(few))
        self.assertLessEqual(len(few), 12)


class TheScriptAndTheOtherTabsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_superuser("ps_owner", "ps.owner@gmail.com", "x")
        cls.script = (BASE / "templates" / "arabela_admin" / "partials" / "pay_list_script.html").read_text(encoding="utf-8")

    def setUp(self):
        self.client.force_login(self.owner)

    def test_the_script_loads_only_the_list_one_answer_counts_and_every_failure_has_a_way_out(self):
        for needle in ("part.searchParams.set('part', 'list');", "if (sending || !wanted) { return; }", "if (wanted) { send(); return; }", "wanted = target;",
                       "if (res.redirected || res.status === 401 || res.status === 403) { return null; }", "if (data === null) { window.location.assign(target.href); return; }",
                       "if (!window.fetch || !window.URL) { window.location.assign(target.href); return; }", "setTimeout(function () { if (controller) { controller.abort(); } }, 25000)",
                       "ring.begin(root, root.querySelector('.pl-list'));", "ring.end(root, function () {", "This list could not be loaded just now. Press the button again.",
                       "window.history.replaceState(", "event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey",
                       "typing = setTimeout(function () { load(urlOf(field.form)); }, 400);", "again.value = kept.value;"):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.script)

    def test_a_list_that_is_loading_hides_and_a_ring_takes_its_place_while_every_button_stays_pressable(self):
        styles = (BASE / "templates" / "arabela_admin" / "partials" / "pay_list_styles.html").read_text(encoding="utf-8")
        self.assertIn('.pl-root[aria-busy="true"] .pl-list { display: none; }', styles)          # only the LIST hides: the cards, the search and the buttons stay
        self.assertNotIn("opacity: .55", styles)                                                   # the old fade-to-grey is gone
        self.assertNotIn("pointer-events", styles)                                                 # a button can still be pressed: the newest press wins
        self.assertNotIn("say('Loading...')", self.script)                                         # and no "Loading..." line

    def test_what_is_drawn_again_has_no_script_and_every_press_is_inside_the_list(self):
        make_booking()
        for url, html_part in ((RECEIPTS, "receipts"), (ONLINE, "online")):
            answer = self.client.get(url, {"part": "list"}).json()["html"]
            with self.subTest(tab=html_part):
                self.assertNotIn("<script", answer)                              # a script put in by innerHTML would never run
                self.assertNotIn("<form class=\"ar-search\" method=\"post\"", answer)
            full = self.client.get(url).content.decode()
            self.assertEqual(full.count('id="pl-root"'), 1)
            self.assertEqual(full.count('id="pl-wait"'), 1)
            outside = full.replace(region(full), "")
            self.assertNotIn(" data-pl>", outside.replace("data-pl-range", ""))      # no button of the list sits outside what is redrawn

    def test_the_online_action_buttons_are_handled_by_one_listener_on_the_list(self):
        self.assertIn("root.addEventListener('click', function (event) {\n      var button = event.target.closest ? event.target.closest('[data-online-action]')", self.script.replace("\r\n", "\n"))
        receipts_page = self.client.get(RECEIPTS).content.decode()
        self.assertNotIn('id="pm-online-table"', receipts_page)
        self.assertNotIn("window.location.reload", receipts_page.split('id="pl-wait"')[1].split("</script>")[0])      # only the Online tab has the actions

    def test_the_bookings_tab_is_untouched_and_the_three_tabs_still_link_to_each_other(self):
        make_booking()
        bookings = self.client.get(reverse("arabela_admin:payments")).content.decode()
        for words in ("data-money-boxes", 'class="md-bar"', "initFilters();", 'data-live-region="pay-list"'):
            self.assertIn(words, bookings)
        for gone in ('id="pl-root"', "pay_list_script", "pl-wait"):
            self.assertNotIn(gone, bookings)
        for tab in (RECEIPTS, ONLINE):
            html = self.client.get(tab).content.decode()
            for address in (reverse("arabela_admin:payments"), RECEIPTS, ONLINE):
                self.assertIn(f'href="{address}"', html)
            for words in ("data-money-boxes", 'class="md-bar"', "initFilters();"):
                self.assertNotIn(words, html)
