"""The ID Checks page's list (arabela_admin/identity_lists.py, identity_views.py): filtered and paged by the server like the Payments tabs. Every number is checked against
an independent count, the order puts the checks waiting for the owner first, an answer for the list alone has no script, and the window opens facts first (pictures on their
own press). The window's own behaviour in a real browser is checked separately."""
import re
import secrets
from datetime import timedelta
from itertools import product
from pathlib import Path

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import UserProfile
from reservations import identity
from reservations.models import IdentityCheck, Reservation
from reservations.test_identity import SETTINGS as DIDIT_SETTINGS

User = get_user_model()
S = IdentityCheck.Status
URL = reverse("arabela_admin:id_checks")
BASE = Path(__file__).resolve().parent.parent


def make(status, source="online", kind="philid", days_ago=0, name="Rita", phone="", expires_in=300, customer=None, minutes_waiting=None):
    """One check, `days_ago` days old. An approved one counts for `expires_in` more days (negative: already past its 12 months)."""
    now = timezone.now()
    check = IdentityCheck.objects.create(
        token=secrets.token_urlsafe(24), source=source, status=status, customer=customer, subject_name=name, subject_phone=phone, id_type=kind,
        verified_at=now if status == S.APPROVED else None, expires_at=now + timedelta(days=expires_in) if status == S.APPROVED else None,
        decided_at=now - timedelta(days=days_ago) if status in (S.APPROVED, S.DECLINED) else None)
    IdentityCheck.objects.filter(pk=check.pk).update(created_at=now - timedelta(days=days_ago, minutes=minutes_waiting or 0))
    return IdentityCheck.objects.get(pk=check.pk)


@override_settings(**DIDIT_SETTINGS)
class Base(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_superuser("idp_owner", "idp.owner@gmail.com", "x")
        cls.staff = User.objects.create_user("idp_staff", password="x", is_staff=True, first_name="Maria", last_name="Cruz")
        UserProfile.objects.update_or_create(user=cls.staff, defaults={"role": UserProfile.Role.STAFF})

    def setUp(self):
        self.client.force_login(self.owner)

    def page(self, **params):
        return self.client.get(URL, params)


class TheNumbersAgreeTests(Base):
    """Cards, buttons and the list all come from one set of filters, so no number can contradict another."""

    def setUp(self):
        super().setUp()
        # (status, source, kind, days ago, expires in): a spread of every result, way of checking, kind and date
        self.spec = [
            (S.REVIEW, "online", "philid", 0, 0), (S.REVIEW, "walkin", "passport", 3, 0), (S.APPROVED, "online", "philid", 1, 300), (S.APPROVED, "counter", "drivers_license", 2, 200),
            (S.APPROVED, "walkin", "passport", 5, 10), (S.APPROVED, "online", "sss", 9, -3), (S.PENDING, "online", "philid", 0, 0), (S.PENDING, "walkin", "bir_tin", 1, 0),
            (S.DECLINED, "online", "passport", 4, 0), (S.EXPIRED, "online", "philid", 20, 0), (S.CANCELLED, "walkin", "drivers_license", 2, 0), (S.APPROVED, "counter", "other", 40, 100),
        ]
        self.rows = []
        for i, (status, source, kind, days, expires) in enumerate(self.spec):
            self.rows.append(dict(make(status, source, kind, days_ago=days, name=f"Person {i}", phone=f"0917000{i:04d}", expires_in=expires).__dict__, i=i, days=days, expires=expires))

    def verdict(self, row, key):
        status, expires = row["status"], row["expires"]
        return {"review": status == S.REVIEW, "verified": status == S.APPROVED and expires > 0, "checking": status == S.PENDING, "declined": status == S.DECLINED,
                "unfinished": status in (S.EXPIRED, S.CANCELLED), "expired": status == S.APPROVED and expires <= 0}[key]

    def oracle(self, status="all", how="all", kind="all"):
        out = []
        for row in self.rows:
            if status != "all" and not self.verdict(row, status):
                continue
            if how != "all" and row["source"] != how:
                continue
            if kind != "all" and row["id_type"] != kind:
                continue
            out.append(row)
        return out

    def test_every_filter_combination_lists_and_counts_what_an_independent_count_says(self):
        for status, how, kind in product(("all", "review", "verified", "checking", "declined", "unfinished", "expired"), ("all", "online", "walkin", "counter"), ("all", "philid", "passport", "other")):
            with self.subTest(status=status, how=how, kind=kind):
                response = self.page(status=status, how=how, kind=kind)
                want = self.oracle(status, how, kind)
                self.assertEqual(response.context["pager"].paginator.count, len(want))
                self.assertEqual(sorted(c["id"] for c in response.context["checks"]), sorted(r["id"] for r in want))
                chips = {c["key"]: c["n"] for c in response.context["status_chips"]}
                for key in ("all", "review", "verified", "checking"):                         # a button counts what the OTHER filters leave
                    others = self.oracle("all", how, kind)
                    self.assertEqual(chips[key], len(others) if key == "all" else len([r for r in others if self.verdict(r, key)]), key)
                hows = {c["key"]: c["n"] for c in response.context["how_chips"]}
                base = self.oracle(status, "all", kind)
                self.assertEqual(hows["all"], len(base))
                for key in ("online", "walkin", "counter"):
                    self.assertEqual(hows[key], len([r for r in base if r["source"] == key]), key)

    def test_each_check_is_in_exactly_one_result(self):
        counts = {c["key"]: c["n"] for c in self.page().context["status_chips"]}
        parts = [counts[k] for k in ("review", "verified", "checking", "declined", "unfinished", "expired") if k in counts]
        self.assertEqual(sum(parts), counts["all"], counts)
        self.assertEqual(counts["all"], len(self.spec))
        cards = {c["key"]: c["n"] for c in self.page().context["cards"]}
        self.assertEqual((cards["review"], cards["verified"], cards["checking"]), (counts["review"], counts["verified"], counts["checking"]))     # a card is the same button

    def test_the_dates_filter_on_the_day_a_check_was_made_or_decided(self):
        today = timezone.localdate().isoformat()
        response = self.page(**{"from": today, "to": today})
        want = [r for r in self.rows if r["days"] == 0]
        self.assertEqual(sorted(c["id"] for c in response.context["checks"]), sorted(r["id"] for r in want))
        wide = self.page(**{"from": (timezone.localdate() - timedelta(days=3)).isoformat(), "to": today})
        self.assertEqual(wide.context["pager"].paginator.count, len([r for r in self.rows if r["days"] <= 3]))
        backwards = self.page(**{"from": today, "to": (timezone.localdate() - timedelta(days=5)).isoformat()})
        self.assertEqual((backwards.context["date_error"], backwards.context["pager"].paginator.count), ("The To date can't be before the From date.", 0))

    def test_the_search_finds_a_name_a_mobile_number_and_a_booking(self):
        self.assertEqual([c["who"] for c in self.page(q="Person 3").context["checks"]], ["Person 3"])
        self.assertEqual([c["who"] for c in self.page(q="09170000007").context["checks"]], ["Person 7"])
        res = Reservation.objects.create(customer=None, customer_name="Rita", phone="09170000000", status="Confirmed", identity_check_id=self.rows[2]["id"],
                                         rental_subtotal=0, security_deposit=0, total_amount=0, reviewed_at=timezone.now())
        self.assertEqual([c["id"] for c in self.page(q=res.reference_code).context["checks"]], [self.rows[2]["id"]])
        self.assertEqual(self.page(q="zzzz").context["checks"], [])


class TheOrderAndPagesTests(Base):
    def test_the_ones_waiting_for_the_owner_come_first_and_the_longest_waiting_is_on_top(self):
        make(S.APPROVED, name="Newest verified", days_ago=0)
        newer = make(S.REVIEW, name="Waited a little", days_ago=0, minutes_waiting=30)
        older = make(S.REVIEW, name="Waited longest", days_ago=2)
        make(S.APPROVED, name="Older verified", days_ago=5)
        names = [c["who"] for c in self.page().context["checks"]]
        self.assertEqual(names, ["Waited longest", "Waited a little", "Newest verified", "Older verified"])
        self.assertEqual({c["id"]: c["needsReview"] for c in self.page().context["checks"]}[older.pk], True)
        self.assertIn(f'data-open="{newer.pk}"', self.page().content.decode())

    def test_fifteen_a_page_and_every_page_link_keeps_the_filters(self):
        for i in range(37):
            make(S.APPROVED, "walkin", "passport", name=f"Pat {i:02d}", days_ago=i % 5)
        make(S.APPROVED, "online", "philid", name="Other way")
        response = self.page(how="walkin", kind="passport")
        pager = response.context["pager"]
        self.assertEqual((pager.paginator.count, pager.paginator.num_pages, len(response.context["checks"])), (37, 3, 15))
        nxt = response.context["page_links"]["next"]
        for part in ("how=walkin", "kind=passport", "page=2"):
            self.assertIn(part, nxt)
        last = self.page(how="walkin", kind="passport", page=3)
        self.assertEqual(len(last.context["checks"]), 7)
        self.assertEqual(last.context["page_links"]["next"], "")
        self.assertEqual(self.page(page=999).status_code, 200)                                # a page that is not there is the last one
        self.assertEqual(self.page(page="x").status_code, 200)

    def test_older_addresses_and_made_up_values_never_fail(self):
        make(S.REVIEW, name="Waiting")
        make(S.APPROVED, name="Fine")
        self.assertEqual([c["who"] for c in self.page(show="review").context["checks"]], ["Waiting"])
        self.assertEqual(self.page(show="all").context["pager"].paginator.count, 2)
        for params in ({"status": "<script>"}, {"how": "x"}, {"kind": "library_card"}, {"from": "not-a-date"}, {"to": "2026-13-45"}, {"q": "x" * 500}, {"page": "-1"}):
            with self.subTest(params=params):
                self.assertEqual(self.page(**params).status_code, 200)

    def test_a_card_is_a_button_that_comes_back_to_every_check_when_pressed_again(self):
        make(S.REVIEW)
        cards = {c["key"]: c for c in self.page().context["cards"]}
        self.assertIn("status=review", cards["review"]["url"])
        on = {c["key"]: c for c in self.page(status="review").context["cards"]}
        self.assertTrue(on["review"]["on"])
        self.assertNotIn("status=review", on["review"]["url"])                                # pressed again: every check
        self.assertTrue(self.page().context["cards"][0]["hot"])                               # something is waiting: the number is red


class TheListPartTests(Base):
    def test_a_button_asks_for_the_list_alone_and_gets_html_with_no_script(self):
        make(S.REVIEW, name="Waiting")
        answer = self.client.get(URL, {"part": "list", "status": "review"}).json()["html"]
        self.assertIn("Waiting", answer)
        self.assertNotIn("<script", answer)                                                  # a script put in by innerHTML would never run
        self.assertIn('class="ar-ring"', answer)
        self.assertEqual(answer.count('class="pl-list"'), 1)
        self.assertNotIn("<html", answer)

    def test_only_the_owner_gets_the_page_or_the_list(self):
        client = Client()
        client.force_login(self.staff)
        self.assertEqual((client.get(URL).status_code, client.get(URL, {"part": "list"}).status_code), (302, 302))
        self.assertEqual(Client().get(URL, {"part": "list"}).status_code, 302)

    def test_the_page_has_one_list_a_ring_the_shared_script_and_the_window_without_a_picture(self):
        make(S.APPROVED, name="Ana")
        html = self.page().content.decode()
        self.assertEqual((html.count('id="pl-root"'), html.count('id="pl-wait"'), html.count('<div class="pl-list">')), (1, 1, 1))
        self.assertIn("window.arabelaRing = {", html)
        self.assertLess(html.index("window.arabelaRing = {"), html.index("ring = window.arabelaRing"))          # the ring helper is on the page before the script that uses it
        self.assertIn("window.arabelaListReload", html)
        self.assertIn("root.addEventListener('change'", html)                                  # the "Kind of ID" drop-down loads the list the moment a choice is made
        self.assertNotIn("<img", html.split('id="idc-win"', 1)[1].split("</script>", 1)[0].split("<script", 1)[0])          # the window markup has no picture in it
        for needle in ("Show the ID pictures", "id=\"idc-hide\"", "HIDE_AFTER_MS = 120000", "figs.textContent = '';", "hidePictures('The pictures were hidden because you left this page.')",
                       "data-reason=\"The name does not match.\"", "function decided()", "upNext"):
            with self.subTest(needle=needle):
                self.assertIn(needle, html)
        outside = html.replace(html[html.index('id="pl-root"'):html.index("<!-- /pl-root -->")], "")
        self.assertNotIn(" data-pl>", outside.replace("data-pl-range", ""))                   # no list button sits outside what is drawn again

    def test_no_other_page_gets_the_id_window_or_its_buttons(self):
        for name in ("payments", "audit_log", "clients", "active_reservations"):
            self.assertNotIn("data-open=", self.client.get(reverse(f"arabela_admin:{name}")).content.decode())


class TheKindsAndWordsTests(Base):
    def test_the_kind_list_is_the_seven_then_other_then_only_the_older_kinds_that_exist(self):
        options = [v for v, _l in self.page().context["kind_options"]]
        self.assertEqual(options, list(identity.COUNTER_KINDS))
        make(S.APPROVED, kind="umid")
        again = [v for v, _l in self.page().context["kind_options"]]
        self.assertEqual(again, list(identity.COUNTER_KINDS) + ["umid"])
        html = self.page(kind="umid").content.decode()
        self.assertIn('<option value="umid" selected>', html)

    def test_how_long_a_check_counts_and_how_long_one_has_waited_are_said_in_plain_words(self):
        make(S.APPROVED, name="Long", expires_in=300)
        make(S.APPROVED, name="Soon", expires_in=10)
        make(S.APPROVED, name="Ended", expires_in=-5)
        make(S.REVIEW, name="Waiting", minutes_waiting=180)
        make(S.PENDING, name="Scanning")
        rows = {c["who"]: c for c in self.page().context["checks"]}
        self.assertTrue(rows["Long"]["validWords"].startswith("Valid until "))
        self.assertRegex(rows["Soon"]["validWords"], r"^Valid until .+ \(\d+ days left\)$")
        self.assertEqual((rows["Soon"]["validTone"], rows["Ended"]["words"], rows["Ended"]["kind"]), ("soon", "ID expired", "warn"))        # the chip says it expired; the line says when
        self.assertTrue(rows["Ended"]["validWords"].startswith("Ended "))
        self.assertEqual(rows["Waiting"]["validWords"], "Waiting for you for 3 h")
        self.assertEqual(rows["Scanning"]["validWords"], "The customer has not finished yet")
        cards = {c["key"]: c for c in self.page().context["cards"]}
        self.assertEqual(cards["review"]["note"], "The longest has waited 3 h")
        self.assertEqual(cards["verified"]["note"], "1 end within 30 days")

    def test_what_happens_to_the_pictures_is_said_for_every_case(self):
        from reservations.models import IdentityPhoto
        stored = make(S.APPROVED, "online", name="Stored")
        IdentityCheck.objects.filter(pk=stored.pk).update(photos_state="stored")
        for state, words in (("deleted", "Deleted"), ("failed", "Could not be copied"), ("pending", "Being copied"), ("", "None kept")):
            IdentityCheck.objects.filter(pk=stored.pk).update(photos_state=state)
            with self.subTest(state=state):
                self.assertEqual(identity.photos_keep_words(IdentityCheck.objects.prefetch_related("reservations__items").get(pk=stored.pk)), words)
        IdentityCheck.objects.filter(pk=stored.pk).update(photos_state="stored")
        words = identity.photos_keep_words(IdentityCheck.objects.prefetch_related("reservations__items").get(pk=stored.pk))
        self.assertRegex(words, r"^Kept until [A-Z][a-z]{2} \d{1,2}, \d{4}$")                       # an online check: 30 days after it was verified
        walkin = make(S.APPROVED, "walkin", name="Walk-in")
        IdentityCheck.objects.filter(pk=walkin.pk).update(photos_state="stored", created_at=timezone.now() - timedelta(hours=14))
        self.assertEqual(identity.photos_keep_words(IdentityCheck.objects.prefetch_related("reservations__items").get(pk=walkin.pk)), "Due for deletion")   # never used, past its 12 hours
        res = Reservation.objects.create(customer=None, customer_name="Rita", phone="0917", status="Confirmed", identity_check=walkin, rental_subtotal=0, security_deposit=0,
                                         total_amount=0, reviewed_at=timezone.now())
        self.assertEqual(identity.photos_keep_words(IdentityCheck.objects.prefetch_related("reservations__items").get(pk=walkin.pk)), "Kept while the booking is open")
        self.assertTrue(res.pk)


class TheWindowTests(Base):
    def test_the_window_says_who_waited_longest_so_one_decision_opens_the_next(self):
        a = make(S.REVIEW, name="First", days_ago=3)
        b = make(S.REVIEW, name="Second", days_ago=1)
        c = make(S.REVIEW, name="Third", days_ago=0)
        body = self.client.get(reverse("arabela_admin:id_check_open", args=[a.pk])).json()
        self.assertEqual((body["nextReview"], body["othersWaiting"], body["canDecide"]), (b.pk, 2, True))
        last = self.client.get(reverse("arabela_admin:id_check_open", args=[c.pk])).json()
        self.assertEqual((last["nextReview"], last["othersWaiting"]), (a.pk, 2))               # the next one is always the one that waited longest, whichever is open
        self.client.post(reverse("arabela_admin:id_check_decide", args=[a.pk]), data='{"approve": false, "note": "The picture is not clear."}', content_type="application/json")
        again = self.client.get(reverse("arabela_admin:id_check_open", args=[b.pk])).json()
        self.assertEqual((again["nextReview"], again["othersWaiting"]), (c.pk, 1))
        alone = make(S.APPROVED, name="Done")
        self.assertEqual(self.client.get(reverse("arabela_admin:id_check_open", args=[alone.pk])).json()["nextReview"], b.pk)
        for cid in (b.pk, c.pk):
            IdentityCheck.objects.filter(pk=cid).update(status=S.APPROVED)
        self.assertEqual(self.client.get(reverse("arabela_admin:id_check_open", args=[alone.pk])).json()["nextReview"], 0)
