""""Cancel wrong receipt" (reservations/payments.py void_payment) is only for a receipt recorded by mistake: one whose money really moved
online -- paid by the customer, or already sent back -- can't be cancelled, by anyone. Cancelling it would make the booking read as unpaid
although the shop has the money, or offer a deposit to be returned a second time."""
import json

from django.urls import reverse

from reservations import ledger, payments
from reservations.models import Payment
from reservations.test_online_deposit_refund import Base, helpers


class OnlineReceiptsStayTests(Base):
    def statement(self, booking):
        return ledger.statement(helpers.Reservation.objects.get(pk=booking.pk))

    def cancel(self, payment, who=None):
        return payments.void_payment(payment_id=payment.pk, reason="pressed by mistake", user=who or self.owner)

    def refused(self, payment):
        with self.assertRaises(payments.PaymentError) as caught:
            self.cancel(payment)
        self.assertEqual(caught.exception.status, 409)
        return caught.exception.message

    def test_money_the_customer_paid_online_cannot_be_cancelled(self):
        booking = self.returned_booking("full")
        paid = Payment.objects.get(reservation=booking)
        before = self.statement(booking)
        self.assertIn("the money really arrived", self.refused(paid))
        paid.refresh_from_db()
        self.assertEqual((paid.status, paid.void_reason), (Payment.Status.RECORDED, ""))
        after = self.statement(booking)
        self.assertEqual((after.received, after.balance_due, after.refund_available), (before.received, before.balance_due, before.refund_available))

    def test_a_deposit_sent_back_online_cannot_be_cancelled_so_it_is_never_offered_twice(self):
        booking = self.returned_booking("full")
        sent = self.refund(booking, "2000")
        self.assertIn("sent back online", self.refused(sent))
        self.assertEqual(self.statement(booking).refund_available, 0)
        with self.assertRaises(payments.PaymentError):
            self.refund(booking, "2000", request_id="second-try-0001")
        self.assertEqual(len(self.fake.refunds), 1)

    def test_an_online_refund_that_never_reached_the_service_can_still_be_cancelled(self):
        booking = self.returned_booking("full")
        sent = self.refund(booking, "2000")
        Payment.objects.filter(pk=sent.pk).update(provider_ref="")                      # the server stopped before the service answered
        self.cancel(sent)
        sent.refresh_from_db()
        self.assertEqual(sent.status, Payment.Status.VOID)

    def test_a_cash_receipt_is_still_cancelled_as_before(self):
        booking = self.returned_booking("full")
        cash = payments.return_deposit(reservation_id=booking.pk, amount=self.statement(booking).refund_available, method="Cash", user=self.owner)
        self.cancel(cash)
        cash.refresh_from_db()
        self.assertEqual(cash.status, Payment.Status.VOID)

    def test_the_window_is_told_which_receipts_have_the_button_and_the_server_refuses_the_rest(self):
        booking = self.returned_booking("full")
        paid = Payment.objects.get(reservation=booking)
        cash = payments.return_deposit(reservation_id=booking.pk, amount=self.statement(booking).refund_available, method="Cash", user=self.owner)
        self.client.force_login(self.owner)
        data = self.client.get(reverse("arabela_admin:payment_detail", args=[booking.pk])).json()
        rows = {p["id"]: p for p in data["payments"]}
        self.assertEqual((rows[paid.pk]["canCancel"], rows[cash.pk]["canCancel"]), (False, True))
        self.assertIn("paid online", rows[paid.pk]["onlineKeeps"])
        self.assertEqual(rows[cash.pk]["onlineKeeps"], "")
        response = self.client.post(reverse("arabela_admin:payment_void", args=[paid.pk]), data=json.dumps({"reason": "pressed by mistake"}),
                                    content_type="application/json")
        self.assertEqual(response.status_code, 409)
        self.assertIn("can't be cancelled", response.json()["error"])
        paid.refresh_from_db()
        self.assertEqual(paid.status, Payment.Status.RECORDED)

    def test_the_page_uses_the_clear_words(self):
        self.client.force_login(self.owner)
        html = self.client.get(reverse("arabela_admin:payments")).content.decode()
        for words in (">View receipt</button>", ">Email receipt</button>", ">Cancel wrong receipt</button>", "Yes, cancel this receipt", "Keep it",
                      "Charge for damage or missing item", "Online, back to customer\\u2019s ", "to customer'", "No money was sent."):
            with self.subTest(words=words):
                self.assertIn(words, html)
        for old in (">Void</button>", ">Send</button>", "Yes, void it", "Take an amount off the deposit", "Pay online (back to their"):
            with self.subTest(old=old):
                self.assertNotIn(old, html)
