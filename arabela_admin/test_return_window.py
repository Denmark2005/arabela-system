""""Mark as returned": the pop-up's totals are exactly what gets saved, the repair charge is saved with the check-in (or neither), every receipt
shows it, and nothing wrong can be typed in."""
import json
from datetime import timedelta
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.urls import reverse

from accounts.models import AuditLog, CustomerMessage, UserProfile
from arabela_admin import gown_return
from arabela_admin.test_admin_flow_phase3 import Base
from arabela_admin.tests import _make_gown
from reservations import ledger, payments
from reservations.models import Deduction, Payment, Reservation, ReservationItem
from reservations.test_ledger import make_booking

Stage = ReservationItem.Stage
P = Payment.Purpose
GOOD, REPAIR = "Good", "Needs Repair"


class Returns(Base):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.staff)

    def out(self, *, back=0, gowns=1, **kw):
        """A paid booking whose gown(s) are with the customer, due `back` days from today (negative: that many days late)."""
        rental, deposit = D(3500) * gowns, D(2000) * gowns
        booking = make_booking(stage=Stage.RESERVED, pickup=back - 4, ret=back, gowns=gowns, rental=str(rental), deposit=str(deposit), **kw)
        self.record(booking, P.FULL, str(rental + deposit))
        return booking, list(booking.items.order_by("pk"))

    def preview(self, item, charge=None, repair=None):
        repair = charge is not None if repair is None else repair
        query = f"?repair={'1' if repair else '0'}&charge={'' if charge is None else charge}"
        return self.client.get(reverse("arabela_admin:reservation_item_return_preview", args=[item.pk]) + query)

    def give_back(self, item, condition=GOOD, **extra):
        return self.client.post(reverse("arabela_admin:reservation_item_mark_returned", args=[item.pk]),
                                data=json.dumps({"condition": condition, **extra}), content_type="application/json")

    def statement(self, booking):
        return ledger.statement(Reservation.objects.get(pk=booking.pk))

    def rows(self, data):
        return {r["label"]: (r["amount"], r["sign"]) for r in data["rows"]}

    @staticmethod
    def number(text):
        return D(text.replace(",", ""))

    def check_adds_up(self, data):
        """Every gown back and nothing unpaid: the lines add up to the answer."""
        net = sum((-1 if r["sign"] == "minus" else 1) * self.number(r["amount"]) for r in data["rows"])
        answer = self.number(data["total"]["amount"])
        self.assertEqual(net, -answer if data["total"]["tone"] == "pay" else answer, data)


class TotalsTests(Returns):
    def case(self, back, charge, expected_tone, expected_amount):
        booking, [item] = self.out(back=back)
        data = self.preview(item, charge).json()
        self.assertEqual((data["total"]["tone"], data["total"]["amount"]), (expected_tone, expected_amount), data)
        self.check_adds_up(data)
        # nothing was saved by looking
        item.refresh_from_db()
        self.assertEqual((item.stage, item.returned_on, Deduction.objects.filter(reservation=booking).count()), (Stage.RESERVED, None, 0))
        # and saving it gives exactly the same money
        extra = {} if charge is None else {"repair_charge": str(charge), "repairs": ["Tear / Rip"]}
        saved = self.give_back(item, GOOD if charge is None else REPAIR, **extra)
        self.assertEqual(saved.status_code, 200, saved.content)
        money = self.statement(booking)
        self.assertEqual(money.balance_due if expected_tone == "pay" else money.refund_available, self.number(expected_amount))
        return booking, data, saved.json()

    def test_on_time_and_good(self):
        _, data, saved = self.case(0, None, "back", "2,000")
        self.assertEqual(self.rows(data), {"Security deposit": ("2,000", ""), "Early pick-up and late return fees": ("0", "minus")})
        self.assertEqual((saved["charge"], saved["money"]["toHandBack"], saved["money"]["stillOwed"]), ("", "2,000.00", ""))

    def test_three_days_late(self):
        _, data, _ = self.case(-3, None, "back", "1,400")
        self.assertEqual(self.rows(data)["Early pick-up and late return fees"], ("600", "minus"))

    def test_late_with_a_repair(self):
        _, data, saved = self.case(-3, 800, "back", "600")
        self.assertEqual(self.rows(data)["Repair charge"], ("800", "minus"))
        self.assertEqual((saved["charge"], saved["money"]["toHandBack"]), ("800.00", "600.00"))

    def test_over_the_deposit(self):
        _, _, saved = self.case(-6, 1500, "pay", "700")
        self.assertEqual((saved["money"]["stillOwed"], saved["money"]["toHandBack"], saved["money"]["statementUrl"]), ("700.00", "", ""))

    def test_the_deposit_used_exactly(self):
        booking, _, saved = self.case(-3, 1400, "back", "0")
        self.assertEqual(saved["money"]["statementUrl"], reverse("arabela_admin:payment_statement", args=[booking.pk]))

    def test_centavos(self):
        self.case(0, "800.50", "back", "1,199.50")

    def test_several_gowns_hold_the_deposit_until_all_are_back(self):
        booking, items = self.out(gowns=3)
        data = self.preview(items[0], 500).json()
        self.assertEqual((data["total"], data["note"]), ({"label": "Deposit left", "amount": "5,500", "tone": "hold"}, "Held until all gowns are back"))
        self.give_back(items[0], REPAIR, repair_charge="500", repairs=["Hem Repair"])
        self.assertEqual(self.statement(booking).refund_available, D(0))
        self.give_back(items[1])
        last = self.preview(items[2], 300).json()
        self.assertEqual(self.rows(last)["Earlier charges"], ("500", "minus"))
        self.assertEqual(last["total"], {"label": "Refund to customer", "amount": "5,200", "tone": "back"})
        self.check_adds_up(last)
        saved = self.give_back(items[2], REPAIR, repair_charge="300", note="small stain")
        self.assertEqual(saved.json()["money"]["toHandBack"], "5,200.00")

    def test_a_deposit_not_paid_yet_is_said(self):
        booking = make_booking(stage=Stage.RESERVED, pickup=-4, ret=0)
        data = self.preview(booking.items.get(), 800).json()
        self.assertEqual(self.rows(data)["Rental and deposit not yet paid"], ("5,500", ""))
        self.assertEqual(data["total"], {"label": "Customer pays", "amount": "6,300", "tone": "pay"})
        self.give_back(booking.items.get(), REPAIR, repair_charge="800", repairs=["Zipper Repair"])
        self.assertEqual(self.statement(booking).balance_due, D("6300"))

    def test_extra_days_already_paid_over_the_deposit_count(self):
        booking, [item] = self.out(back=-12)                                      # 12 days x 200 = 2,400: 400 over the deposit
        payments.record_payment(reservation_id=booking.pk, purpose=P.EXTRA, amount=D("400"), method=Payment.Method.CASH, user=self.owner)
        data = self.preview(item, 300).json()
        self.assertEqual(self.rows(data)["Paid over the deposit"], ("400", "plus"))
        self.assertEqual(data["total"], {"label": "Customer pays", "amount": "300", "tone": "pay"})
        self.check_adds_up(data)

    def test_a_gown_booked_again_says_when(self):
        gown = _make_gown(7)
        booking, [item] = self.out()
        later = make_booking(pickup=4, ret=8)
        ReservationItem.objects.filter(reservation__in=[booking, later]).update(gown=gown)
        self.assertEqual(self.preview(item, 0).json()["bookedAgain"], f"{self.today + timedelta(days=4):%b} {(self.today + timedelta(days=4)).day}")
        Reservation.objects.filter(pk=later.pk).update(status=Reservation.Status.CANCELLED)
        self.assertEqual(self.preview(item, 0).json()["bookedAgain"], "")

    def test_good_condition_never_shows_a_repair_line(self):
        _, [item] = self.out()
        data = self.preview(item).json()
        self.assertNotIn("Repair charge", self.rows(data))
        ignored = self.client.get(reverse("arabela_admin:reservation_item_return_preview", args=[item.pk]) + "?repair=0&charge=900").json()
        self.assertEqual(ignored["total"]["amount"], "2,000")


class SavingTests(Returns):
    def test_the_charge_is_saved_with_its_words_and_told(self):
        booking, [item] = self.out()
        Reservation.objects.filter(pk=booking.pk).update(customer=self.customer)
        response = self.give_back(item, REPAIR, repair_charge="800", repairs=["Stain Cleaning", "Tear / Rip"], note="  wine stain   on the skirt ")
        self.assertEqual(response.status_code, 200)
        [charge] = Deduction.objects.filter(reservation=booking)
        words = "Tear / Rip, Stain Cleaning: wine stain on the skirt"
        self.assertEqual((charge.amount, charge.reason, charge.recorded_by), (D("800.00"), words, self.staff))
        self.assertEqual(response.json()["reason"], words)
        item.refresh_from_db()
        self.assertEqual((item.stage, item.return_condition, item.returned_on), (Stage.RETURNED, REPAIR, self.today))
        note = booking.status_events.get(label__endswith="needs repair")
        self.assertIn(f"Repair: {words}.", note.detail)
        self.assertTrue(note.staff_only)
        message = CustomerMessage.objects.filter(recipient=self.customer, body__contains=words).get()
        self.assertIn("Deposit to get back: ₱1,200.00.", message.body)
        self.assertNotIn("more than the deposit", message.body)
        entry = AuditLog.objects.filter(action="item.return").latest("pk")
        self.assertIn("with a ₱800.00 repair charge", entry.summary)

    def test_the_customer_is_told_what_is_over_the_deposit(self):
        booking, [item] = self.out()
        Reservation.objects.filter(pk=booking.pk).update(customer=self.customer)
        self.give_back(item, REPAIR, repair_charge="2500", repairs=["Beadwork Repair"])
        body = CustomerMessage.objects.filter(recipient=self.customer, body__contains="Beadwork").get().body
        self.assertIn("₱500.00 more than the deposit is to be paid at the shop.", body)

    def test_with_several_gowns_the_reason_names_the_gown(self):
        booking, items = self.out(gowns=2)
        self.give_back(items[1], REPAIR, repair_charge="400", repairs=["Hem Repair"])
        self.assertEqual(Deduction.objects.get(reservation=booking).reason, "Wedding Gown 2 - Hem Repair")

    def test_a_very_long_gown_name_never_cuts_the_repair(self):
        booking, items = self.out(gowns=2)
        ReservationItem.objects.filter(pk=items[0].pk).update(gown_name="G" * 150)
        note = "n" * gown_return.NOTE_MAX
        self.assertEqual(self.give_back(items[0], REPAIR, repair_charge="100", repairs=list(gown_return.REPAIR_NAMES), note=note).status_code, 200)
        reason = Deduction.objects.get(reservation=booking).reason
        self.assertLessEqual(len(reason), 200)
        self.assertTrue(reason.endswith(note))

    def test_needs_repair_without_a_charge_keeps_the_note_and_takes_nothing(self):
        booking, [item] = self.out()
        self.assertEqual(self.give_back(item, REPAIR, repair_charge="", note="loose button").status_code, 200)
        self.assertEqual(Deduction.objects.count(), 0)
        self.assertIn("Repair: loose button.", booking.status_events.get(label__endswith="needs repair").detail)

    def test_any_staff_member_may_charge_at_the_return_but_not_in_payments(self):
        booking, [item] = self.out()
        UserProfile.objects.filter(user=self.staff).update(permissions={})
        refused = self.client.post(reverse("arabela_admin:deduction_add", args=[booking.pk]), data=json.dumps({"amount": "100", "reason": "stain"}),
                                   content_type="application/json")
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(self.give_back(item, REPAIR, repair_charge="100", repairs=["Stain Cleaning"]).status_code, 200)

    def test_wrong_input_changes_nothing(self):
        booking, [item] = self.out()
        cases = [
            (REPAIR, {"repair_charge": "-1", "note": "torn"}), (REPAIR, {"repair_charge": "abc", "note": "torn"}), (REPAIR, {"repair_charge": "1.234", "note": "torn"}),
            (REPAIR, {"repair_charge": "100001", "note": "torn"}), (REPAIR, {"repair_charge": "1e400", "note": "torn"}), (REPAIR, {"repair_charge": "NaN", "note": "torn"}),
            (REPAIR, {"repair_charge": True, "note": "torn"}), (REPAIR, {"repair_charge": [5], "note": "torn"}),
            (REPAIR, {"repair_charge": "100"}), (REPAIR, {"repair_charge": "100", "note": "ab"}),
            (REPAIR, {"repair_charge": "100", "repairs": ["Free money"]}), (REPAIR, {"repair_charge": "100", "repairs": "Hem Repair"}),
            (REPAIR, {"repair_charge": "100", "note": "x" * (gown_return.NOTE_MAX + 1)}), (REPAIR, {"repair_charge": "100", "note": 5}),
            (GOOD, {"repair_charge": "100"}),
        ]
        for condition, extra in cases:
            with self.subTest(extra=extra):
                response = self.give_back(item, condition, **extra)
                self.assertEqual(response.status_code, 400, response.content)
        item.refresh_from_db()
        self.assertEqual((item.stage, Deduction.objects.count()), (Stage.RESERVED, 0))

    def test_if_the_charge_cannot_be_saved_the_gown_is_not_checked_in(self):
        booking, [item] = self.out()
        events = booking.status_events.count()
        with mock.patch("reservations.payments.add_deduction", side_effect=payments.PaymentError("No.", status=409)):
            response = self.give_back(item, REPAIR, repair_charge="100", note="torn")
        self.assertEqual((response.status_code, response.json()["error"]), (409, "No."))
        item.refresh_from_db()
        self.assertEqual((item.stage, item.returned_on, booking.status_events.count()), (Stage.RESERVED, None, events))

    def test_pressed_twice_it_charges_once(self):
        booking, [item] = self.out()
        self.assertEqual(self.give_back(item, REPAIR, repair_charge="100", note="torn").status_code, 200)
        self.assertEqual(self.give_back(item, REPAIR, repair_charge="100", note="torn").status_code, 409)
        self.assertEqual(Deduction.objects.filter(reservation=booking).count(), 1)

    def test_a_gown_never_picked_up_cannot_be_charged(self):
        booking = make_booking(pickup=0, ret=4)
        self.assertEqual(self.give_back(booking.items.get(), REPAIR, repair_charge="100", note="torn").status_code, 400)
        self.assertEqual(Deduction.objects.count(), 0)

    def test_who_may_ask_for_totals(self):
        _, [item] = self.out()
        url = reverse("arabela_admin:reservation_item_return_preview", args=[item.pk])
        self.assertEqual(self.client.post(url).status_code, 405)
        self.assertIn("no-store", self.client.get(url)["Cache-Control"])
        self.assertEqual(self.preview(item, "-5").status_code, 400)
        self.client.force_login(self.customer)
        self.assertNotEqual(self.client.get(url).status_code, 200)
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 401)
        self.client.force_login(self.staff)
        self.give_back(item)
        self.assertEqual(self.preview(item).status_code, 400)                          # already back


class ReceiptTests(Returns):
    def charge(self, back, amount):
        booking, [item] = self.out(back=back)
        self.give_back(item, REPAIR, repair_charge=str(amount), repairs=["Tear / Rip"], note="left sleeve")
        return booking

    def paper(self, payment):
        return self.client.get(reverse("arabela_admin:payment_receipt_print", args=[payment.pk]) + "?look=1").content.decode()

    def test_the_deposit_return_receipt_shows_the_repair(self):
        booking = self.charge(0, 800)
        paid = payments.return_deposit(reservation_id=booking.pk, amount=D("1200"), method=Payment.Method.CASH, user=self.owner)
        self.assertEqual(paid.snapshot["return"]["deductions"], [{"reason": "Tear / Rip: left sleeve", "amount": "800.00"}])
        html = self.paper(paid)
        self.assertIn("Tear / Rip: left sleeve: -&#8369;800", html)
        self.assertIn("1,200", html)

    def test_the_extra_charge_receipt_shows_why_it_is_owed(self):
        booking = self.charge(0, 2500)
        paid = self.record(booking, P.EXTRA, "500")
        self.assertEqual(paid.snapshot["extra"]["deductions"], [{"reason": "Tear / Rip: left sleeve", "amount": "2500.00"}])
        html = self.paper(paid)
        self.assertIn("WHY THIS IS OWED", html)
        self.assertIn("Tear / Rip: left sleeve", html)

    def test_the_deposit_statement_when_nothing_moves(self):
        booking = self.charge(-3, 1400)
        response = self.client.get(reverse("arabela_admin:payment_statement", args=[booking.pk]))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        for piece in ("DEPOSIT STATEMENT", "NOTHING TO RETURN", "Tear / Rip: left sleeve: -&#8369;1,400", "Overdue fee", "-&#8369;600",
                      "so there is nothing to give back", booking.reference_code):
            self.assertIn(piece, html)
        for gone in ("Receipt no.", "Returned by", "DEPOSIT RETURNED"):
            self.assertNotIn(gone, html)
        detail = self.client.get(reverse("arabela_admin:payment_detail", args=[booking.pk])).json()
        self.assertEqual(detail["statementUrl"], reverse("arabela_admin:payment_statement", args=[booking.pk]))

    def test_there_is_no_statement_while_money_moves_or_has_receipts(self):
        for amount in (800, 2500):
            with self.subTest(amount=amount):
                booking = self.charge(0, amount)
                self.assertEqual(self.client.get(reverse("arabela_admin:payment_statement", args=[booking.pk])).status_code, 404)
                self.assertEqual(self.client.get(reverse("arabela_admin:payment_detail", args=[booking.pk])).json()["statementUrl"], "")
        running, _ = self.out()
        self.assertEqual(self.client.get(reverse("arabela_admin:payment_statement", args=[running.pk])).status_code, 404)
        self.client.logout()
        self.assertNotEqual(self.client.get(reverse("arabela_admin:payment_statement", args=[running.pk])).status_code, 200)

    def test_the_customer_sees_it_on_their_booking(self):
        booking, [item] = self.out()
        Reservation.objects.filter(pk=booking.pk).update(customer=self.customer)
        self.give_back(item, REPAIR, repair_charge="800", repairs=["Zipper Repair"])
        self.client.force_login(self.customer)
        html = self.client.get(reverse("gowns:reservation_item_detail", args=[item.pk]), follow=True).content.decode()
        self.assertIn("Zipper Repair", html)


class PageTests(Returns):
    def test_the_button_opens_the_window_with_the_five_repairs(self):
        booking, [item] = self.out()
        html = self.client.get(reverse("arabela_admin:active_reservations")).content.decode()
        button = html[html.index('class="resv-mark-returned-btn'):]
        button = button[:button.index("</button>")]
        for piece in (f'data-ref="{booking.reference_code}"', reverse("arabela_admin:reservation_item_return_preview", args=[item.pk]),
                      reverse("arabela_admin:reservation_item_mark_returned", args=[item.pk])):
            self.assertIn(piece, button)
        for words in ("Tear / Rip &middot; &#8369;500", "Stain Cleaning &middot; &#8369;300", "Zipper Repair &middot; &#8369;800",
                      "Beadwork Repair &middot; &#8369;1,500", "Hem Repair &middot; &#8369;400", "Ready for cleaning and the next booking",
                      "Gown is blocked until repaired", "Confirm return"):
            self.assertIn(words, html)
        self.assertEqual(html.count('id="rt-win"'), 1)
        self.assertNotIn("Amount not known", html)
        for gone in ("resv-condition-btn", "conditionPopoverHtml"):
            self.assertNotIn(gone, html)
