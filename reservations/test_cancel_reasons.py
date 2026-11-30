"""Why a booking was cancelled, and asking for the security deposit back: the customer's "Cancel reservation?" window, the days they may ask
in, the owner's decision (all, part or keep) and every place the shop sees it. The older refund rule itself: gowns/test_refund_rule.py."""
import json
from datetime import timedelta
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import AuditLog, CustomerMessage, UserProfile
from arabela_admin import dashboard_money, notifications
from gowns.test_refund_rule import RefundBase
from reservations import cancellation, ledger, payments
from reservations.models import CancellationRecord, Payment, Reservation, ReservationItem, ReservationStatusEvent
from reservations.test_ledger import make_booking

User = get_user_model()
P = Payment.Purpose
M = Payment.Method


def booked_long_before(reservation):
    """Booked months ahead, so cancelling keeps the deposit (reservations/pickup_rules.py)."""
    Reservation.objects.filter(pk=reservation.pk).update(created_at=timezone.now() - timedelta(days=90))


class Base(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user("cx_owner", "cx.owner@gmail.com", "x", is_staff=True, first_name="Olive")
        UserProfile.objects.update_or_create(user=cls.owner, defaults={"role": UserProfile.Role.OWNER})
        cls.staff = User.objects.create_user("cx_staff", "cx.staff@gmail.com", "x", is_staff=True, first_name="Maria")
        UserProfile.objects.update_or_create(user=cls.staff, defaults={"role": UserProfile.Role.STAFF, "permissions": "return_money"})
        cls.juan = User.objects.create_user("cx_juan", "cx.juan@gmail.com", "x", first_name="Juan")
        cls.rita = User.objects.create_user("cx_rita", "cx.rita@gmail.com", "x", first_name="Rita")

    def as_user(self, user):
        client = Client()
        client.force_login(user)
        return client

    def booking(self, *, paid="5500", **extra):
        """Juan's approved booking with nothing picked up yet: rental 3,500, deposit 2,000."""
        reservation = make_booking(customer=self.juan, pickup=5, ret=9, **extra)          # walk-in: nothing counts as paid until it is typed
        booked_long_before(reservation)
        if paid:
            payments.record_payment(reservation_id=reservation.pk, purpose=P.FULL if paid == "5500" else P.DEPOSIT, amount=D(paid), method=M.CASH, user=self.staff)
        return reservation

    def cancel(self, reservation, user=None, **body):
        item = reservation.items.order_by("id").first()
        body.setdefault("reason", "event_cancelled")
        with self.captureOnCommitCallbacks(execute=True):
            return self.as_user(user or self.juan).post(reverse("gowns:reservation_item_cancel", args=[item.pk]), data=json.dumps(body), content_type="application/json")

    def ask(self, reservation, user=None, **body):
        item = reservation.items.order_by("id").first()
        return self.as_user(user or self.juan).post(reverse("gowns:reservation_item_ask_deposit", args=[item.pk]), data=json.dumps(body), content_type="application/json")

    def decide(self, reservation, who=None, **body):
        with self.captureOnCommitCallbacks(execute=True):
            return self.as_user(who or self.owner).post(reverse("arabela_admin:deposit_exception", args=[reservation.pk]), data=json.dumps(body), content_type="application/json")

    def hand_back(self, reservation, amount):
        return payments.return_deposit(reservation_id=reservation.pk, amount=D(amount), method=M.CASH, user=self.staff)

    def statement(self, reservation):
        return ledger.statement(Reservation.objects.get(pk=reservation.pk))

    def record(self, reservation):
        return CancellationRecord.objects.get(reservation=reservation)

    def page(self, reservation, user=None):
        item = reservation.items.order_by("id").first()
        return self.as_user(user or self.juan).get(reverse("gowns:reservation_item_detail", args=[item.pk])).content.decode()

    def bell(self, user):
        return {item["key"].split(":")[0]: item for item in notifications.build_items(user)}


class CancelWindowTests(Base):
    def test_a_reason_is_needed_and_nothing_changes_without_one(self):
        reservation = self.booking()
        for body, said in (({"reason": ""}, "choose why"), ({"reason": "no_show"}, "choose why"), ({"reason": "made_up"}, "choose why"),
                           ({"reason": "other"}, "write your reason"), ({"reason": "other", "note": "   "}, "write your reason")):
            with self.subTest(body=body):
                response = self.cancel(reservation, **body)
                self.assertEqual(response.status_code, 400)
                self.assertIn(said, response.json()["error"].lower())
        for junk in (b"", b"not json", b"[1]"):
            item = reservation.items.get()
            response = self.as_user(self.juan).post(reverse("gowns:reservation_item_cancel", args=[item.pk]), data=junk, content_type="application/json")
            self.assertEqual(response.status_code, 400)
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, Reservation.Status.CONFIRMED)
        self.assertFalse(CancellationRecord.objects.exists())

    def test_the_reason_is_saved_and_shown_in_the_history(self):
        reservation = self.booking()
        self.assertEqual(self.cancel(reservation, reason="changed_date", note="not kept for this reason").status_code, 200)
        record = self.record(reservation)
        self.assertEqual((record.by, record.reason, record.note, record.asked_at), ("customer", "changed_date", "", None))
        event = ReservationStatusEvent.objects.get(reservation=reservation, label=cancellation.CUSTOMER_CANCEL_LABEL)
        self.assertEqual(event.detail, "Cancelled by the customer. Reason: Changed my date")
        body = CustomerMessage.objects.filter(recipient=self.juan).latest("id").body
        until = timezone.localdate() + timedelta(days=3)
        for words in ("not refunded", f"until {until:%b} {until.day}", "₱3,500.00 you paid besides it will be returned"):
            self.assertIn(words, body)

    def test_other_keeps_the_customers_own_words(self):
        reservation = self.booking()
        self.cancel(reservation, reason="other", note="  My   family moved  " + "x" * 200)
        record = self.record(reservation)
        self.assertEqual((record.reason, len(record.note)), ("other", 150))
        self.assertTrue(record.note.startswith("My family moved"))
        self.assertTrue(cancellation.reason_text(record).startswith("Other: My family moved"))

    def test_a_second_tap_changes_nothing(self):
        reservation = self.booking()
        self.assertEqual(self.cancel(reservation).status_code, 200)
        self.assertEqual(self.cancel(reservation, reason="unexpected_cost").status_code, 400)
        self.assertEqual(self.record(reservation).reason, "event_cancelled")
        self.assertEqual(ReservationStatusEvent.objects.filter(reservation=reservation, label=cancellation.CUSTOMER_CANCEL_LABEL).count(), 1)

    def test_only_the_customer_whose_booking_it_is(self):
        reservation = self.booking()
        self.assertEqual(self.cancel(reservation, user=self.rita).status_code, 404)
        self.assertEqual(self.ask(reservation, user=self.rita).status_code, 404)
        reservation.refresh_from_db()
        self.assertEqual(reservation.status, Reservation.Status.CONFIRMED)

    def test_both_pages_carry_the_window_and_its_facts(self):
        reservation = self.booking()
        for html in (self.page(reservation), self.as_user(self.juan).get(reverse("gowns:orders")).content.decode()):
            for piece in ('id="ara-cancel"', 'data-back="3,500.00"', 'data-kept="2,000.00"', 'data-can-ask="1"', f'data-reference="{reservation.reference_code}"',
                          "Event cancelled", "Found a gown somewhere else", "Changed my date", "Unexpected cost", ">Other<", "Keep reservation", "Confirm cancellation",
                          "Ask the shop to consider returning my deposit", "within 3 days"):
                self.assertIn(piece, html)
            self.assertEqual(html.count("window.cancelReservationItem = "), 1)
            self.assertNotIn("function cancelReservationItem", html)

    def test_a_booking_the_shop_has_not_checked_is_not_offered_the_deposit_question(self):
        reservation = make_booking(customer=self.juan, status=Reservation.Status.PENDING, pickup=5, ret=9)
        Reservation.objects.filter(pk=reservation.pk).update(reviewed_at=None)
        self.assertIn('data-can-ask="" ', self.page(reservation).replace('data-can-ask="" data-note', 'data-can-ask="" data-note'))
        self.assertEqual(self.cancel(reservation, ask_deposit=True).status_code, 200)
        self.assertIsNone(self.record(reservation).asked_at)

    def test_nothing_to_ask_for_when_no_deposit_was_paid(self):
        reservation = self.booking(paid="")
        self.assertEqual(self.cancel(reservation, ask_deposit=True).status_code, 200)
        self.assertIsNone(self.record(reservation).asked_at)
        self.assertEqual(self.ask(reservation).status_code, 409)

    def test_the_shops_cancel_saves_its_reason_too_and_cannot_be_asked_about_on_the_website(self):
        reservation = self.booking()
        cancellation.cancel_by_staff(reservation.pk, staff_name="Olive", reason_key="no_show", note="", typed_code=reservation.reference_code)
        record = self.record(reservation)
        self.assertEqual((record.by, record.reason, record.get_reason_display()), ("staff", "no_show", "Gown not picked up"))
        self.assertEqual(self.ask(reservation).status_code, 409)
        self.assertNotIn("Ask for my deposit back</button>", self.page(reservation))


class AskingTests(Base):
    def test_asking_while_cancelling(self):
        reservation = self.booking()
        self.assertEqual(self.cancel(reservation, ask_deposit=True, note="My event was moved").status_code, 200)
        record = self.record(reservation)
        self.assertTrue(record.waiting)
        self.assertEqual((record.ask_note, record.note), ("My event was moved", ""))
        self.assertIn("You asked the shop to consider", CustomerMessage.objects.filter(recipient=self.juan).latest("id").body)
        self.assertTrue(ReservationStatusEvent.objects.filter(reservation=reservation, label=cancellation.ASKED_EVENT).exists())
        html = self.page(reservation)
        self.assertIn("ara-ask__chip--wait", html)
        self.assertNotIn("Ask for my deposit back</button>", html)
        s = self.statement(reservation)
        self.assertEqual((s.refund_available, s.kept), (D("3500"), D("2000")))        # asking changes no money

    def test_asking_later_once_within_three_days(self):
        reservation = self.booking()
        self.cancel(reservation)
        until = timezone.localdate() + timedelta(days=3)
        html = self.page(reservation)
        self.assertIn("Ask for my deposit back</button>", html)
        self.assertIn(f"{until:%b} {until.day}, {until.year}", html)
        CancellationRecord.objects.filter(reservation=reservation).update(cancelled_at=timezone.now() - timedelta(days=3))
        self.assertEqual(self.ask(reservation, note="Please").status_code, 200)       # the third day still counts
        self.assertEqual(self.record(reservation).ask_note, "Please")
        self.assertEqual(self.ask(reservation).status_code, 409)                      # once only
        self.assertEqual(ReservationStatusEvent.objects.filter(reservation=reservation, label=cancellation.ASKED_EVENT).count(), 1)

    def test_the_days_run_out(self):
        reservation = self.booking()
        self.cancel(reservation)
        CancellationRecord.objects.filter(reservation=reservation).update(cancelled_at=timezone.now() - timedelta(days=4))
        self.assertNotIn("Ask for my deposit back</button>", self.page(reservation))
        response = self.ask(reservation)
        self.assertEqual(response.status_code, 409)
        self.assertIn("contact the shop", response.json()["error"])
        self.assertIsNone(self.record(reservation).asked_at)

    def test_a_booking_cancelled_before_reasons_has_no_button_and_says_so_to_staff(self):
        reservation = self.booking()
        Reservation.objects.filter(pk=reservation.pk).update(status=Reservation.Status.CANCELLED, refunds_rental=True)
        self.assertNotIn("Ask for my deposit back</button>", self.page(reservation))
        self.assertEqual(self.ask(reservation).status_code, 409)
        records = self.as_user(self.owner).get(reverse("arabela_admin:reservation_records")).context["records"]
        cancel = next(r for r in records if r["id"] == reservation.pk)["cancel"]
        self.assertEqual((cancel["why"], cancel["reason"], cancel["waiting"], cancel["request"]), ("No reason recorded", "No reason recorded", False, ""))


class DecisionTests(Base):
    def asked(self):
        reservation = self.booking()
        self.cancel(reservation, ask_deposit=True)
        return reservation

    def test_any_staff_decides_and_a_customer_never_can(self):
        reservation = self.asked()
        self.assertEqual(self.decide(reservation, who=self.juan, choice="all", message="ok then").status_code, 401)
        self.assertTrue(self.record(reservation).waiting)
        self.assertEqual(self.decide(reservation, who=self.staff, choice="all", message="ok then").status_code, 200)
        self.assertFalse(self.record(reservation).waiting)

    def test_what_a_decision_needs(self):
        reservation = self.asked()
        for body, said in (({"choice": "maybe"}, "Choose"), ({"choice": "all", "message": ""}, "message"), ({"choice": "keep", "message": ""}, "message"),
                           ({"choice": "part", "amount": "", "message": "fine"}, "numbers"), ({"choice": "part", "amount": "0", "message": "fine"}, "numbers"),
                           ({"choice": "part", "amount": "2000", "message": "fine"}, "below"), ({"choice": "part", "amount": "5000", "message": "fine"}, "below")):
            with self.subTest(body=body):
                response = self.decide(reservation, **body)
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn(said, response.json()["error"])
        self.assertTrue(self.record(reservation).waiting)
        self.assertEqual(self.statement(reservation).refund_available, D("3500"))

    def test_return_all(self):
        reservation = self.asked()
        self.assertEqual(self.decide(reservation, choice="all", message="Your event was cancelled.").status_code, 200)
        s = self.statement(reservation)
        self.assertEqual((s.refund_available, s.kept, s.deposit_return, s.deposit_back_too), (D("5500"), D("0"), D("2000"), True))
        record = self.record(reservation)
        self.assertEqual((record.decision, record.decided_by_name, record.waiting), ("all", "Olive", False))
        self.assertIn("also return your ₱2,000.00", CustomerMessage.objects.filter(recipient=self.juan).latest("id").body)
        self.assertIn("ara-ask__chip--yes", self.page(reservation))

    def test_return_part_keeps_the_rest(self):
        reservation = self.asked()
        response = self.decide(reservation, choice="part", amount="1,200", message="Half is fair here")
        self.assertEqual(response.status_code, 200, response.content)
        s = self.statement(reservation)
        self.assertEqual((s.refund_available, s.kept, s.deposit_return), (D("4700"), D("800"), D("1200")))
        detail = response.json()["detail"]
        self.assertEqual((detail["peso"]["deposit_return"], detail["peso"]["deposit_stays"], detail["cancelInfo"]["waiting"]), ("1,200.00", "800.00", False))
        self.assertIn("Your answer: return part", detail["cancelInfo"]["answer"])
        self.assertEqual([(m["label"], m["amount"]) for m in detail["money"]],
                         [("Gown rental paid", "3,500.00"), ("Security deposit", "1,200.00"), ("Security deposit, the rest", "800.00")])
        self.assertIn("will return ₱1,200.00 of your ₱2,000.00", CustomerMessage.objects.filter(recipient=self.juan).latest("id").body)
        html = self.page(reservation)
        for piece in ("Partly approved", "PHP 1,200", "keep PHP 800", "Half is fair here"):
            self.assertIn(piece, html)
        # no more than the amount may be handed back, and the receipt says both parts
        with self.assertRaises(payments.PaymentError):
            self.hand_back(reservation, "4701")
        receipt = self.hand_back(reservation, "4700")
        self.assertEqual((receipt.snapshot["return"]["deposit_back_amount"], receipt.snapshot["return"]["deposit_kept_amount"]), ("1200.00", "800.00"))
        paper = self.as_user(self.juan).get(reverse("gowns:receipt_view", args=[receipt.pk])).content.decode()
        for piece in ("&#8369;", "returned,", "kept", "keeps ₱800.00"):
            self.assertIn(piece, paper)
        s = self.statement(reservation)
        self.assertEqual((s.refund_available, s.kept), (D("0"), D("800")))
        self.assertEqual(cancellation.deposit_outcome(Reservation.objects.get(pk=reservation.pk), s), "₱1,200.00 returned, ₱800.00 kept")

    def test_keep_answers_the_request_and_moves_no_money(self):
        reservation = self.asked()
        self.assertEqual(self.decide(reservation, choice="keep", message="The gown was already held for you").status_code, 200)
        s = self.statement(reservation)
        self.assertEqual((s.refund_available, s.kept, s.deposit_back_too), (D("3500"), D("2000"), False))
        self.assertEqual(self.record(reservation).decision, "keep")
        self.assertIn("keeps the ₱2,000.00 security deposit: The gown was already held for you.", CustomerMessage.objects.filter(recipient=self.juan).latest("id").body)
        self.assertIn("ara-ask__chip--no", self.page(reservation))
        self.assertEqual(self.decide(reservation, choice="keep", message="again please").status_code, 409)      # already answered

    def test_a_decision_may_change_until_the_money_has_left(self):
        reservation = self.asked()
        self.decide(reservation, choice="all", message="Agreed in full")
        self.assertEqual(self.decide(reservation, choice="all", message="Agreed in full").status_code, 409)
        self.assertEqual(self.decide(reservation, choice="part", amount="500", message="Only part").status_code, 200)
        self.assertEqual(self.statement(reservation).refund_available, D("4000"))
        self.hand_back(reservation, "4000")                                         # the rental and the ₱500
        response = self.decide(reservation, choice="keep", message="changed my mind")
        self.assertEqual(response.status_code, 409)
        self.assertIn("already handed back", response.json()["error"])
        self.assertEqual((self.record(reservation).decision, self.statement(reservation).deposit_return), ("part", D("500")))
        self.assertEqual(self.decide(reservation, choice="all", message="Give the rest too").status_code, 200)
        self.assertEqual(self.statement(reservation).refund_available, D("1500"))

    def test_the_owner_may_decide_without_a_request(self):
        reservation = self.booking()
        cancellation.cancel_by_staff(reservation.pk, staff_name="Olive", reason_key="customer_asked", note="", typed_code=reservation.reference_code)
        self.assertEqual(self.decide(reservation, choice="part", amount="1000", message="Called us early").status_code, 200, "decide")
        self.assertEqual((self.statement(reservation).refund_available, self.record(reservation).decision), (D("4500"), "part"))
        line = AuditLog.objects.filter(action="payment.deposit_exception").latest("id")
        self.assertIn("will give back ₱1000 of the security deposit", line.summary)

    def test_a_running_booking_cannot_be_decided(self):
        reservation = self.booking()
        self.assertEqual(self.decide(reservation, choice="all", message="too early").status_code, 409)


class ShopPagesTests(Base):
    def test_all_bookings_carries_the_reason_the_request_and_the_search(self):
        reservation = self.booking()
        self.cancel(reservation, reason="better_gown", ask_deposit=True, note="Saw another one")
        response = self.as_user(self.staff).get(reverse("arabela_admin:reservation_records"))
        record = next(r for r in response.context["records"] if r["id"] == reservation.pk)
        self.assertEqual((record["cancel"]["by"], record["cancel"]["why"], record["cancel"]["reason"], record["cancel"]["waiting"]),
                         ("Customer", "Found a gown somewhere else", "Found a gown somewhere else", True))
        self.assertIn("Saw another one", record["cancel"]["request"])
        self.assertIn("found a gown somewhere else", record["q"])
        self.assertEqual(record["depositLinkLabel"], "Answer the deposit request in Payments")
        html = response.content.decode()
        for piece in ("Why cancelled:", "reasonCounts", "Deposit asked", "viewing.cancel.request"):
            self.assertIn(piece, html)

    def test_the_customer_record_lists_their_cancellations(self):
        first = self.booking()
        self.cancel(first, reason="unexpected_cost")
        second = self.booking()
        self.cancel(second, reason="other", note="Moving away", ask_deposit=True)
        customers = self.as_user(self.staff).get(reverse("arabela_admin:clients")).context["customers"]
        rows = json.loads(next(c for c in customers if c.pk == self.juan.pk).cancellations_json)
        self.assertEqual([(r["reference"], r["by"], r["reason"], r["waiting"]) for r in rows],
                         [(second.reference_code, "Customer", "Other: Moving away", True), (first.reference_code, "Customer", "Unexpected cost", False)])
        self.assertEqual([r["deposit"] for r in rows], ["Asked back: waiting for the owner", "₱2,000.00 kept"])
        self.assertEqual(json.loads(next(c for c in customers if c.pk == self.rita.pk).cancellations_json), [])

    def test_the_customer_record_asks_the_same_number_of_questions_for_more_bookings(self):
        self.cancel(self.booking())
        client = self.as_user(self.owner)
        url = reverse("arabela_admin:clients")
        client.get(url)
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as one:
            client.get(url)
        for _ in range(4):
            self.cancel(self.booking())
        with CaptureQueriesContext(connection) as five:
            client.get(url)
        self.assertEqual(len(five.captured_queries), len(one.captured_queries))

    def test_payments_lists_the_request_and_shows_it_in_the_window(self):
        reservation = self.booking()
        self.cancel(reservation, ask_deposit=True)
        client = self.as_user(self.owner)
        response = client.get(reverse("arabela_admin:payments"))
        self.assertEqual(response.context["counts"]["asked"], 1)
        html = response.content.decode()
        for piece in ('data-asked="1"', "Deposit requests", "pm-chip--asked", "Answer the request", "Save decision"):
            self.assertIn(piece, html)
        detail = client.get(reverse("arabela_admin:payment_detail", args=[reservation.pk])).json()
        self.assertEqual((detail["canDecide"], detail["cancelInfo"]["waiting"], detail["cancelInfo"]["by"], detail["cancelInfo"]["reason"]),
                         (True, True, "customer", "Event cancelled"))
        self.decide(reservation, choice="keep", message="Sorry, it stays")
        response = client.get(reverse("arabela_admin:payments"))
        self.assertEqual(response.context["counts"]["asked"], 0)
        self.assertNotIn(">Deposit requests ", response.content.decode())

    def test_the_bell_tells_everyone_of_the_cancel_and_of_the_request(self):
        plain = self.booking()
        self.cancel(plain, reason="changed_date")
        for who in (self.owner, self.staff):
            item = self.bell(who)["cancelled"]
            self.assertEqual((item["text"], item["subject"]), ("cancelled (changed my date):", plain.reference_code))
        asked = self.booking()
        self.cancel(asked, ask_deposit=True)
        owner = self.bell(self.owner)
        self.assertEqual((owner["depositask"]["subject"], owner["depositask"]["level"]), (asked.reference_code, "warning"))
        self.assertIn(f"?open={asked.pk}", owner["depositask"]["url"])
        keys = [item["key"] for item in notifications.build_items(self.owner)]
        self.assertNotIn(f"cancelled:{asked.pk}", keys)                                 # said once
        self.assertIn("depositask", self.bell(self.staff))                                # any staff can answer it
        self.assertNotIn(f"cancelled:{asked.pk}", [item["key"] for item in notifications.build_items(self.staff)])
        CancellationRecord.objects.filter(reservation=asked).update(cancelled_at=timezone.now() - timedelta(days=9))
        self.assertIn("depositask", self.bell(self.owner))                              # waits however old the cancellation is
        self.assertNotIn(f"cancelled:{asked.pk}", [item["key"] for item in notifications.build_items(self.staff)])
        CancellationRecord.objects.filter(reservation=asked).update(cancelled_at=timezone.now())
        self.decide(asked, choice="keep", message="Sorry, it stays")
        self.assertNotIn("depositask", self.bell(self.owner))
        self.assertNotIn(f"cancelled:{asked.pk}", [item["key"] for item in notifications.build_items(self.owner)])      # no old news back

    def test_security_deposits_and_the_money_boxes_follow_a_partial_return(self):
        reservation = self.booking()
        self.cancel(reservation, ask_deposit=True)
        before = dashboard_money.money_between()["kept_cancelled"]
        self.decide(reservation, choice="part", amount="1200", message="Part of it")
        self.assertEqual((before, dashboard_money.money_between()["kept_cancelled"]), (D("2000"), D("800")))
        rows = self.as_user(self.owner).get(reverse("arabela_admin:security_deposits")).context["reservations"]
        deposit = next(r for r in rows if r.pk == reservation.pk).dep
        self.assertEqual((deposit["state"], deposit["to_hand_back"], deposit["deposit_held"]), ("Return due", D("1200"), D("1200")))
        self.assertIn("₱800.00 stays with the shop", deposit["notes"][0])
        self.hand_back(reservation, "4700")
        rows = self.as_user(self.owner).get(reverse("arabela_admin:security_deposits")).context["reservations"]
        deposit = next(r for r in rows if r.pk == reservation.pk).dep
        self.assertEqual((deposit["state"], deposit["deposit_held"]), ("Returned", D("0")))
        self.assertIn("₱800.00 kept by the shop", deposit["notes"][0])
        self.assertEqual(dashboard_money.money_between()["kept_cancelled"], D("800"))


class OnlineMoneyTests(RefundBase):
    def test_part_of_the_deposit_goes_back_online_with_the_rest_of_the_payment(self):
        reservation = self.full()
        self.customer_cancels(reservation)
        owner = self.client_of(self.owner)
        decided = self.post("deposit_exception", reservation.pk, body={"choice": "part", "amount": "500", "message": "Part of it"}, client=owner)
        self.assertEqual(decided.status_code, 200, decided.content)
        total = reservation.rental_subtotal + D("500")
        self.assertEqual(self.statement(reservation).refund_available, total)
        self.assertEqual(self.give_back(reservation, total + D("1"), "PayMongo").status_code, 400)
        response = self.give_back(reservation, total, "PayMongo")
        self.assertEqual(response.status_code, 200, response.content)
        s = self.statement(reservation)
        self.assertEqual((s.refund_available, s.kept), (D("0"), reservation.security_deposit - D("500")))
