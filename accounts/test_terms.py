"""Customers read and agree to the Terms and Conditions before they rent: the agreement record (accounts/terms.py), the accept endpoint,
the server-side checks on the countdown and on submitting a reservation, who sees the pop-up, and that the pop-up and the Terms page share one text.

The server keeps the proof-of-payment save mocked like every other checkout test: this environment's storage can be real Cloudinary."""
import json
import re
from datetime import date, timedelta
from decimal import Decimal
from html import unescape
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts import services, terms
from accounts.models import UserProfile
from accounts.tests import _ensure_google_social_app
from gowns import availability, reservation_limits, terms_document
from gowns.context_processors import RESERVATION_HOLD_MINUTES
from gowns.models import COOLDOWN_DAYS, Gown, SiteSettings
from gowns.sample_images import TINY_JPEG
from reservations import cancellation, date_requests, gown_changes, identity, not_returned, pickup_rules
from reservations.models import Reservation
from gowns.sample_payment import TYPED_AMOUNT, typed_reference

User = get_user_model()
ROOT = Path(settings.BASE_DIR)


def customer(name="terms_cust"):
    return User.objects.create_user(username=name, password="x")


def agree(user, days_ago=0):
    """Mark a customer as having agreed `days_ago` days ago (today by default)."""
    profile, _ = UserProfile.objects.get_or_create(user=user)
    profile.terms_accepted_at = timezone.now() - timedelta(days=days_ago)
    profile.save(update_fields=["terms_accepted_at"])
    return user


class AgreementRecordTests(TestCase):
    def test_only_a_signed_in_customer_has_to_agree(self):
        from django.contrib.auth.models import AnonymousUser
        staff = User.objects.create_user(username="t_staff", password="x", is_staff=True)
        owner = User.objects.create_superuser(username="t_owner", password="x", email="o@example.com")
        inactive = User.objects.create_user(username="t_off", password="x", is_active=False)
        for who in (AnonymousUser(), staff, owner, inactive):
            with self.subTest(who=str(who)):
                self.assertFalse(terms.applies_to(who))
                self.assertFalse(terms.needs_to_accept(who))
        self.assertTrue(terms.applies_to(customer()))

    def test_a_customer_who_never_agreed_has_to(self):
        user = customer()
        self.assertTrue(terms.needs_to_accept(user))                       # no profile row yet
        UserProfile.objects.get_or_create(user=user)
        self.assertTrue(terms.needs_to_accept(user))                       # a profile, but no agreement date

    def test_agreeing_before_the_terms_were_last_updated_does_not_count(self):
        user = customer()
        days_since_update = (timezone.localdate() - terms.TERMS_UPDATED_ON).days
        agree(user, days_ago=days_since_update + 3)
        self.assertTrue(terms.needs_to_accept(user))

    def test_agreeing_on_or_after_the_update_counts(self):
        user = agree(customer())
        self.assertFalse(terms.needs_to_accept(user))

    def test_moving_the_update_date_makes_everyone_agree_again(self):
        user = agree(customer())
        self.assertFalse(terms.needs_to_accept(user))
        with patch.object(terms, "TERMS_UPDATED_ON", timezone.localdate() + timedelta(days=1)):
            self.assertTrue(terms.needs_to_accept(user))

    def test_recording_creates_the_profile_and_keeps_the_first_moment(self):
        user = customer()
        first = terms.record_acceptance(user)
        self.assertEqual(UserProfile.objects.get(user=user).terms_accepted_at, first)
        self.assertEqual(terms.record_acceptance(user), first)             # saying it again changes nothing
        self.assertEqual(UserProfile.objects.get(user=user).terms_accepted_at, first)

    def test_the_version_label_is_a_readable_date(self):
        self.assertEqual(terms.label(), "Dec 2, 2026")


class AcceptEndpointTests(TestCase):
    url = None

    @classmethod
    def setUpTestData(cls):
        cls.url = reverse("accounts:accept_terms")
        cls.customer = customer("accept_cust")
        cls.staff = User.objects.create_user(username="accept_staff", password="x", is_staff=True)

    def test_a_visitor_is_sent_to_sign_in(self):
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("accounts:login"), response["Location"])

    def test_it_only_answers_post(self):
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(self.url).status_code, 405)

    def test_a_customer_agreeing_is_recorded_with_the_time(self):
        self.client.force_login(self.customer)
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertTrue(body["success"])
        self.assertEqual(body["version"], terms.label())
        profile = UserProfile.objects.get(user=self.customer)
        self.assertEqual(profile.terms_accepted_at.isoformat(), body["accepted_at"])
        self.assertFalse(terms.needs_to_accept(self.customer))

    def test_agreeing_twice_keeps_the_first_time(self):
        self.client.force_login(self.customer)
        first = self.client.post(self.url).json()["accepted_at"]
        second = self.client.post(self.url).json()["accepted_at"]
        self.assertEqual(first, second)

    def test_a_staff_sign_in_is_refused_and_nothing_is_recorded(self):
        self.client.force_login(self.staff)
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, 403)
        self.assertFalse(UserProfile.objects.filter(user=self.staff, terms_accepted_at__isnull=False).exists())


class ServerChecksTests(TestCase):
    """The pop-up is the friendly way in; these are the checks that stop anything that skips it."""

    @classmethod
    def setUpTestData(cls):
        cls.gown = Gown.objects.create(gown_id="TERMS-0001", name="Terms Test Gown", category=Gown.Category.GUEST_GOWN, color_name="Red",
                                       color_code="RD", size=Gown.Size.MEDIUM, rental_price=Decimal("4500.00"), status=Gown.Status.AVAILABLE)

    def setUp(self):
        self.user = customer("gate_cust")
        self.client.force_login(self.user)

    def submit(self):
        items = [{"gown_name": self.gown.name, "gown_slug": self.gown.slug, "size": "Medium", "rental_date": "2027-04-10", "return_date": "2027-04-13"}]
        with patch("gowns.views._save_proof_file", return_value="https://example.test/proof.jpg"):
            return self.client.post(reverse("gowns:reservation_submit"), data={
                "items": json.dumps(items), "first_name": "Test", "last_name": "Buyer", "phone": "09171234567", "address": "123 Test St",
                "city": "Test City", "postal_code": "1000", "payment_method": "GCash", "gcash_reference": typed_reference(), "gcash_amount": TYPED_AMOUNT,
                "proof_of_payment": SimpleUploadedFile("proof.jpg", TINY_JPEG, content_type="image/jpeg")})

    def test_the_countdown_does_not_start_before_the_terms_are_agreed(self):
        response = self.client.post(reverse("gowns:reservation_hold_start"))
        self.assertEqual(response.status_code, 403)
        body = response.json()
        self.assertFalse(body["success"])
        self.assertTrue(body["terms_required"])
        self.assertIn("Terms and Conditions", body["error"])

    def test_the_countdown_starts_once_they_have_agreed(self):
        agree(self.user)
        response = self.client.post(reverse("gowns:reservation_hold_start"))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["success"])
        self.assertGreater(response.json()["seconds_remaining"], 0)

    def test_a_reservation_cannot_be_submitted_before_the_terms_are_agreed(self):
        response = self.submit()
        self.assertEqual(response.status_code, 403)
        self.assertTrue(response.json()["terms_required"])
        self.assertFalse(Reservation.objects.filter(customer=self.user).exists())

    def test_a_reservation_goes_through_after_agreeing_and_notes_which_terms(self):
        agree(self.user)
        response = self.submit()
        self.assertEqual(response.status_code, 200, response.content)
        reservation = Reservation.objects.get(customer=self.user)
        note = reservation.status_events.get(label="Terms and Conditions accepted")
        self.assertTrue(note.staff_only)                            # for the shop's own records, not shown to the customer
        self.assertIn(terms.label(), note.detail)

    def test_an_agreement_from_before_the_terms_changed_is_not_enough(self):
        agree(self.user, days_ago=(timezone.localdate() - terms.TERMS_UPDATED_ON).days + 2)
        self.assertEqual(self.submit().status_code, 403)

    def test_staff_are_not_asked(self):
        staff = User.objects.create_user(username="gate_staff", password="x", is_staff=True)
        self.client.force_login(staff)
        self.assertEqual(self.client.post(reverse("gowns:reservation_hold_start")).status_code, 200)


class WhoSeesThePopupTests(TestCase):
    page = None

    @classmethod
    def setUpTestData(cls):
        cls.page = reverse("gowns:homepage")

    def html(self):
        return self.client.get(self.page).content.decode()

    def test_a_customer_who_has_not_agreed_gets_the_popup_and_the_flag(self):
        self.client.force_login(customer("seer"))
        html = self.html()
        self.assertIn('data-terms-needed="true"', html)
        self.assertIn('id="ara-terms"', html)
        self.assertIn("Before you rent", html)
        self.assertIn("The 7 things that matter most", html)
        self.assertIn(reverse("accounts:accept_terms"), html)
        self.assertIn(f"Version of {terms.label()}", html)

    def test_the_popup_has_the_damage_and_lost_gown_wording(self):
        self.client.force_login(customer("seer2"))
        html = re.sub(r"\s+", " ", self.html())
        self.assertIn("The charge depends on how bad the damage is", html)
        self.assertIn("The charge is deducted from your security deposit", html)
        self.assertIn('If the gown is lost, you are charged its <span class="terms-strong">replacement value</span>, set by the shop for that gown', html)

    def test_a_customer_who_agreed_gets_neither(self):
        self.client.force_login(agree(customer("agreed")))
        html = self.html()
        self.assertNotIn("data-terms-needed", html)
        self.assertNotIn('id="ara-terms"', html)

    def test_a_visitor_gets_neither(self):
        html = self.html()
        self.assertNotIn("data-terms-needed", html)
        self.assertNotIn('id="ara-terms"', html)

    def test_staff_looking_at_the_customer_site_get_neither(self):
        self.client.force_login(User.objects.create_user(username="seer_staff", password="x", is_staff=True))
        html = self.html()
        self.assertNotIn("data-terms-needed", html)
        self.assertNotIn('id="ara-terms"', html)

    def test_the_admin_area_never_asks(self):
        owner = User.objects.create_superuser(username="seer_owner", password="x", email="so@example.com")
        self.client.force_login(owner)
        self.assertNotIn('id="ara-terms"', self.client.get(reverse("arabela_admin:dashboard")).content.decode())

    def test_the_sign_in_page_says_what_will_happen(self):
        _ensure_google_social_app()
        html = re.sub(r"\s+", " ", self.client.get(reverse("accounts:login")).content.decode())
        self.assertIn("you will be asked to read and accept Arabela's", html)
        self.assertNotIn("By continuing, you agree to", html)


class OneTextTests(TestCase):
    """The Terms page and the pop-up are the same text, so they can never disagree."""

    def headings(self, html):
        return re.findall(r'<h2 class="terms-h"><span class="terms-n">\d+</span>([^<]+)</h2>', html)

    def test_the_page_and_the_popup_show_the_same_sections_in_the_same_order(self):
        page = self.client.get(reverse("gowns:terms_and_conditions")).content.decode()
        page = page[page.index('id="terms-page"'):page.index("</section>")]
        self.client.force_login(customer("same_text"))
        popup = self.client.get(reverse("gowns:homepage")).content.decode()
        popup = popup[popup.index('id="ara-terms-scroll"'):popup.index('class="ara-terms__end"')]
        self.assertEqual(self.headings(page), self.headings(popup))
        self.assertGreaterEqual(len(self.headings(page)), 9)

    def test_the_page_keeps_its_reveal_animation_and_the_popup_does_not_hide_anything(self):
        page = self.client.get(reverse("gowns:terms_and_conditions")).content.decode()
        self.assertEqual(len(re.findall(r'<article id="terms-[a-z]+" class="terms-sec terms-reveal', page)), 11)         # all 11 sections fade in on the page
        self.assertIn('class="text-center mb-10 terms-reveal"', page)            # and so does the heading
        self.client.force_login(customer("same_text2"))
        popup = self.client.get(reverse("gowns:homepage")).content.decode()
        popup = popup[popup.index('id="ara-terms"'):]
        self.assertNotIn("terms-reveal", popup[:popup.index("</script>")])   # faded-out text would be unreadable in the pop-up

    def test_the_full_retail_price_rule_is_gone_everywhere(self):
        page = self.client.get(reverse("gowns:terms_and_conditions")).content.decode()
        self.assertNotIn("full retail price", page.lower())
        self.assertNotIn("billed to your account", page.lower())
        self.assertNotIn("full retail", (ROOT / "ai_recommendation" / "views.py").read_text(encoding="utf8").lower())


def words(html):
    """What a reader sees: no tags, no style sheets, spaces made single."""
    html = re.sub(r"(?is)<(style|script)[^>]*>.*?</\1>", " ", html)
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", "", html)))


class ThreePlaces(TestCase):
    """The Terms page, the pop-up and the downloadable PDF."""

    def page(self):
        html = self.client.get(reverse("gowns:terms_and_conditions")).content.decode()
        return html[html.index('id="terms-page"'):html.index("</section>", html.index('id="terms-page"'))]

    def popup(self):
        self.client.force_login(customer(f"reader{User.objects.count()}"))
        html = self.client.get(reverse("gowns:homepage")).content.decode()
        self.client.logout()
        return html[html.index('id="ara-terms-scroll"'):html.index('class="ara-terms__end"')]

    def pdf(self):
        response = self.client.get(reverse("gowns:terms_and_conditions_pdf"))
        self.assertEqual((response.status_code, response["Content-Type"]), (200, "application/pdf"))
        return response.content

    def pdf_words(self):
        """The PDF's paragraphs, read back from what the builder was given (its pages are compressed)."""
        written = []
        real = terms_document.Paragraph

        def keep(text, style, **kwargs):
            written.append((style.name, re.sub(r"<[^>]+>", "", unescape(text))))
            return real(text, style, **kwargs)

        with patch.object(terms_document, "Paragraph", side_effect=keep):
            self.pdf()
        return written


class ShopDetailsTests(ThreePlaces):
    def test_the_page_the_popup_and_the_pdf_say_who_and_where_the_shop_is(self):
        pdf = " | ".join(text for _, text in self.pdf_words())
        for where, text in (("page", words(self.page())), ("popup", words(self.popup())), ("pdf", pdf)):
            with self.subTest(where=where):
                for fact in ("Arabela Gown Rental", "3rd Flr Park Place Bldg Centre, Antipolo, Philippines, 1830", "Monday to Sunday, 10:00 AM to 7:00 PM",
                             "1:00 PM to 7:00 PM", "09635215485", "Arabela Gown Rental - Antipolo", "Open in Google Maps"):
                    self.assertIn(fact, text)

    def test_the_details_are_the_ones_the_owner_saved(self):
        shop = SiteSettings.load()
        shop.shop_street, shop.shop_city, shop.shop_postal_code = "12 Sample St, Brgy. Uno", "Antipolo City, Rizal", "1870"
        shop.phone, shop.facebook_url = "09170001111", "https://www.facebook.com/arabela.sample"
        shop.save()
        for html in (self.page(), self.popup()):
            self.assertIn("12 Sample St, Brgy. Uno, Antipolo City, Rizal, Philippines, 1870", words(html))
            self.assertIn('href="tel:+639170001111"', html)
            self.assertIn('href="https://www.facebook.com/arabela.sample"', html)
            self.assertIn("query=12%20Sample%20St%2C%20Brgy.%20Uno%20Antipolo%20City%2C%20Rizal%20Philippines%201870", html)
            self.assertNotIn("Park Place", html[html.index('class="ara-shop"'):html.index("</ul>", html.index('class="ara-shop"'))])
        self.assertIn("09170001111", " | ".join(text for _, text in self.pdf_words()))

    def test_a_detail_the_owner_cleared_is_left_out_not_shown_empty(self):
        shop = SiteSettings.load()
        shop.shop_street = shop.shop_city = shop.shop_country = shop.shop_postal_code = shop.phone = shop.facebook_url = ""
        shop.save()
        block = self.page()
        block = block[block.index('class="ara-shop"'):block.index("</ul>", block.index('class="ara-shop"'))]
        for label in ("Address:", "Phone:", "Facebook:"):
            self.assertNotIn(label, block)
        self.assertIn("Monday to Sunday", block)
        self.assertTrue(self.pdf().startswith(b"%PDF"))

    def test_the_opening_hours_are_the_contact_pages(self):
        contact = words(self.client.get(reverse("gowns:contact")).content.decode()).lower()
        self.assertIn("10:00 am — 7:00 pm", contact)
        self.assertIn("10:00 am to 7:00 pm", words(self.page()).lower())


class NumberSevenTests(ThreePlaces):
    LEAD = ("Cancelling: your security deposit is refundable. Your rental payment always comes back to you. "
            "How much of your deposit comes back depends on when you booked and when you cancel.")
    # number 7 in reading order, as the PDF lays it out: (its block's style, the words)
    CASES = (
        ("li2", "Cancel within 24 hours after booking (before your pick-up time ends): you get your whole deposit back."),
        ("li_more", "After those 24 hours:"),
        ("li2", "If you booked less than 10 days before pick-up:"),
        ("li3", "Cancel before your pick-up day: you get your whole deposit back."),
        ("li3", "Cancel on your pick-up day or later: the shop keeps Php 200 per gown for each pick-up day. You get the rest."),
        ("li2", "If you booked 10 days or more before pick-up: your deposit is not returned. "
                "You can ask the shop for it within 3 days after cancelling, but the shop may say no."),
        ("li_more", "If the shop cannot give you your gown, you get all your money back."),
        ("li_more", 'If you do not come for your gown, it can be marked as a "no-show", and you may lose some or all of your deposit (section 07).'),
    )

    def test_every_case_is_a_line_of_its_own_in_the_popup(self):
        popup = self.popup()
        seven = popup[popup.index('class="ara-terms__item"'):popup.index('class="ara-terms__keys-note"')]
        read = words(seven)
        self.assertIn(self.LEAD, read)
        places = [read.index(text) for _, text in self.CASES]
        self.assertEqual(places, sorted(places))                                                        # all there, in this order
        for style, text in self.CASES:
            if style != "li_more":
                with self.subTest(case=text):
                    self.assertIn(text, [words(line).strip() for line in re.findall(r"<li>((?:(?!<li>|<ul).)*?)(?:</li>|<ul)", seven, re.S)])

    def test_every_case_is_a_line_of_its_own_in_the_pdf(self):
        written = self.pdf_words()
        seven = next(n for n, (style, text) in enumerate(written) if text.startswith("Cancelling: your security deposit is refundable."))
        self.assertEqual(written[seven], ("li", self.LEAD))
        self.assertEqual(written[seven + 1:seven + 1 + len(self.CASES)], list(self.CASES))              # its cases come right under it, once each
        numbered = [text for style, text in written if style == "li"]
        self.assertEqual(sum(text.startswith("Security deposit.") for text in numbered), 1)             # the other six are unchanged lines

    def test_the_lines_say_what_the_code_does(self):
        self.assertEqual((pickup_rules.GRACE.total_seconds(), pickup_rules.LONG_NOTICE_DAYS, cancellation.ASK_DAYS), (24 * 3600, 10, 3))


class TermsMatchTheSystemTests(ThreePlaces):
    """A number written in the Terms is the number the code works with: change one and this says so."""

    def test_the_limits_in_the_text_are_the_limits_in_the_code(self):
        text = words(self.page())
        expected = {
            "up to five (5) gowns": reservation_limits.GOWNS_PER_BOOKING == 5,
            "rests for five (5) days": COOLDOWN_DAYS == 5,
            "held for twenty (20) minutes": RESERVATION_HOLD_MINUTES == 20,
            "two (2) times for each gown": gown_changes.CUSTOMER_LIMIT == 2,
            "three (3) days before the pick-up": gown_changes.CUSTOMER_DAYS_BEFORE == 3,
            "up to five (5) bookings online in one day": cancellation.DAILY_LIMIT == 5,
            "within three (3) days after": cancellation.ASK_DAYS == 3,
            "seven (7) or more days overdue": not_returned.REPORT_AFTER_DAYS == 7,
            "Booked 10 days or more": pickup_rules.LONG_NOTICE_DAYS == 10,
            "within 24 hours": date_requests.HOLD_HOURS == 24,
            "30 days after your last return": identity.PHOTOS_KEEP.days == 30,
            "after 12 hours": identity.WALKIN_CHECK_LIFE.total_seconds() == 12 * 3600,
            "twelve (12) months": identity.VALID_FOR.days == 365,
            "from 1:00 PM to 7:00 PM": (availability.PICKUP_OPENS.hour, availability.PICKUP_CLOSES.hour) == (13, 19),
            "5 attempts — your account is temporarily locked from starting a new reservation for 30 minutes":
                (services.CANCELLATION_LOCKOUT_TIER_1, services.CANCELLATION_LOCKOUT_TIER_1_MINUTES) == (5, 30),
            "10 attempts — a further temporary lockout of 2 hours": (services.CANCELLATION_LOCKOUT_TIER_2, services.CANCELLATION_LOCKOUT_TIER_2_HOURS) == (10, 2),
            "15 attempts — your account is automatically flagged": services.CANCELLATION_FLAG_THRESHOLD == 15,
        }
        for sentence, same in expected.items():
            with self.subTest(sentence=sentence):
                self.assertIn(sentence, text)
                self.assertTrue(same, "the rule in the code changed: change the Terms too")

    def test_what_the_system_does_not_do_is_no_longer_promised(self):
        everywhere = " ".join([words(self.page()), words(self.popup())] +
                              [words(self.client.get(reverse(name)).content.decode()) for name in ("gowns:faqs", "gowns:contact")])
        for promise in ("before confirming any further bookings", "before confirming further bookings", "agreed with you at the shop",
                        "outside shop hours"):
            self.assertNotIn(promise, everywhere)
        self.assertIn("A cancellation that is the shop's fault does not count", words(self.page()).replace("A cancellation", "A cancellation", 1))
        chat = (ROOT / "ai_recommendation" / "views.py").read_text(encoding="utf8")
        self.assertNotIn("agreed at the shop", chat)

    def test_lost_is_charged_the_same_way_in_the_short_list_and_in_section_six(self):
        popup = words(self.popup())
        self.assertIn("If it is lost, you pay to replace it. This can also happen if you still haven't returned it 7 days after your return date.", popup)
        self.assertIn("If the gown is lost, you are charged its replacement value, set by the shop for that gown.", popup)


class WiringTests(SimpleTestCase):
    """The browser side, read from the files (no database)."""

    def read(self, *parts):
        return (ROOT.joinpath(*parts)).read_text(encoding="utf8")

    def test_the_popup_unlocks_only_at_the_end_and_cannot_be_dismissed_by_escape_or_the_background(self):
        js = self.read("templates", "partials", "terms_gate.html")
        self.assertIn("var END_SLACK = 24;", js)
        self.assertIn("if (atEnd()) unlock();", js)
        self.assertIn("check.disabled = false;", js)
        self.assertNotIn("'Escape'", js)
        self.assertNotIn("backdrop').addEventListener", js)
        self.assertIn('<input type="checkbox" id="ara-terms-check" disabled>', js)
        self.assertIn('id="ara-terms-agree-btn" disabled', js)

    def test_the_agree_box_cannot_be_reached_by_keyboard_before_the_end(self):
        css = self.read("templates", "partials", "terms_gate.html")
        locked_rule = css[css.index(".ara-terms__agree {"):css.index(".ara-terms.is-unlocked .ara-terms__agree {")]
        self.assertIn("visibility: hidden", locked_rule)

    def test_proceed_asks_for_the_agreement_before_the_countdown_starts(self):
        js = self.read("static", "js", "reservation-flow.js")
        wrapper = js[js.index("window.beginReservationHold = function"):]
        self.assertLess(wrapper.index("askForTerms()"), wrapper.index("beginHold(storageKey, payload, true)"))
        self.assertIn("if (!needsTerms) return beginHold(storageKey, payload, false);", wrapper)
        self.assertIn("result.terms_required && !askedForTerms", js)

    def test_confirm_rental_asks_first_and_handles_a_server_refusal(self):
        html = self.read("templates", "reservation.html")
        self.assertIn("document.body.dataset.termsNeeded === 'true' && typeof window.arabelaRequireTerms === 'function'", html)
        self.assertIn("err.data.terms_required", html)

    def test_base_includes_the_popup_only_for_a_customer_who_still_has_to_agree(self):
        base = self.read("templates", "base.html")
        self.assertIn('{% if terms_needed %}{% include "partials/terms_gate.html" %}{% endif %}', base)
        self.assertIn('{% if terms_needed %}\n      data-terms-needed="true"{% endif %}', base.replace("\r\n", "\n"))
