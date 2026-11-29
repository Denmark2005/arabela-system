"""The customer's "Download receipt (PDF)": their own receipts only, saved as a file, saying the same things as the paper on screen."""
import io
from decimal import Decimal
from unittest import skipUnless

from django.contrib.auth import get_user_model
from django.template.loader import render_to_string
from django.urls import reverse

from gowns.test_customer_receipts import Base
from reservations import payments, receipt_pdf
from reservations.models import Deduction, Payment, Reservation, ReservationItem
from reservations.test_ledger import make_booking

try:
    from pypdf import PdfReader
except ImportError:                                                      # only the "read the file back" checks need it
    PdfReader = None

User = get_user_model()
D = Decimal
P = Payment.Purpose
M = Payment.Method


def words(payment):
    """Every line of the receipt as the file is given it, joined."""
    html = render_to_string("partials/receipt_paper.html", {"payment": payment, "r": payment.snapshot, "reprint": 0, "copy_label": "CUSTOMER COPY"})
    return "\n".join(" ".join(str(part) for part in block[1:3] if isinstance(part, str)) for block in receipt_pdf.blocks(html))


def text_of(response):
    return "\n".join(page.extract_text() for page in PdfReader(io.BytesIO(response.content)).pages)


class DownloadTests(Base):
    def download(self, payment, user=None):
        self.client.force_login(user or self.juan)
        return self.client.get(reverse("gowns:receipt_download", args=[payment.pk]))

    def test_the_file_is_saved_not_shown_and_is_named_after_the_receipt(self):
        payment = self.record(make_booking(customer=self.juan), P.DEPOSIT, "2000")
        response = self.download(payment)
        self.assertEqual((response.status_code, response["Content-Type"]), (200, "application/pdf"))
        self.assertEqual(response["Content-Disposition"], f'attachment; filename="Arabela-receipt-{payment.receipt_number}.pdf"')
        self.assertTrue(response.content.startswith(b"%PDF-"))
        self.assertIn("no-store", response["Cache-Control"])

    def test_nobody_else_can_download_it(self):
        payment = self.record(make_booking(customer=self.juan), P.DEPOSIT, "2000")
        url = reverse("gowns:receipt_download", args=[payment.pk])
        self.assertEqual(self.client.get(url).status_code, 302)
        for other in (self.rita, self.staff):
            self.assertEqual(self.download(payment, other).status_code, 404)
        self.client.force_login(self.juan)
        self.assertEqual(self.client.get(reverse("gowns:receipt_download", args=[999999])).status_code, 404)
        self.assertEqual(self.client.post(url).status_code, 405)

    def test_a_payment_from_before_the_payments_page_has_no_file(self):
        booking = make_booking(customer=self.juan, channel=Reservation.Channel.ONLINE)
        payments.ensure_rows(booking)
        self.assertEqual(self.download(Payment.objects.get()).status_code, 404)

    def test_downloading_never_counts_as_a_print_by_the_shop(self):
        payment = self.record(make_booking(customer=self.juan), P.DEPOSIT, "2000")
        self.download(payment)
        payment.refresh_from_db()
        self.assertEqual((payment.first_printed_at, payment.reprint_count), (None, 0))

    def test_the_lines_of_a_payment_receipt(self):
        booking = make_booking(customer=self.juan)
        payment = self.record(booking, P.DEPOSIT, "2000")
        said = words(payment)
        for piece in ("PAYMENT RECEIPT", "CUSTOMER COPY", payment.receipt_number, booking.reference_code, "Gown rental PHP 3,500.00", "Security deposit PHP 2,000.00",
                      "Amount received PHP 2,000.00", "BALANCE TO PAY AT SHOP PHP 3,500.00", "Thank you!"):
            with self.subTest(piece=piece):
                self.assertIn(piece, said)
        self.assertNotIn("₱", said)
        self.assertNotIn("rc-", said)

    def test_the_lines_of_a_deposit_return_with_fees_and_a_deduction(self):
        booking = make_booking(customer=self.juan, stage=ReservationItem.Stage.RETURNED, ret=-6, returned_on=-3)
        self.record(booking, P.FULL, "5500")
        Deduction.objects.create(reservation=booking, amount=D("300"), reason="Torn hem")
        out = payments.return_deposit(reservation_id=booking.pk, amount=D("1100"), method=M.CASH, user=self.staff)
        said = words(out)
        for piece in ("Overdue fee -PHP 600.00", "Deductions -PHP 300.00", "Torn hem: -PHP 300.00", "DEPOSIT RETURNED PHP 1,100.00", "Returned by Cash"):
            with self.subTest(piece=piece):
                self.assertIn(piece, said)

    def test_a_cancelled_receipt_says_void_in_the_file(self):
        payment = self.record(make_booking(customer=self.juan), P.DEPOSIT, "2000")
        payments.void_payment(payment_id=payment.pk, reason="typed on the wrong booking", user=self.staff)
        payment.refresh_from_db()
        html = render_to_string("partials/receipt_paper.html", {"payment": payment, "r": payment.snapshot, "reprint": 0, "copy_label": "CUSTOMER COPY"})
        kinds = [block[0] for block in receipt_pdf.blocks(html)]
        self.assertIn("stamp", kinds)
        self.assertIn("voidbox", kinds)
        self.assertEqual(self.download(payment).status_code, 200)

    def test_odd_and_very_long_names_never_break_the_file(self):
        booking = make_booking(customer=self.juan)
        ReservationItem.objects.filter(reservation=booking).update(gown_name="Niña <b>Gown</b> 中文 " + "A" * 150)
        payment = self.record(booking, P.DEPOSIT, "2000")
        said = words(payment)
        self.assertIn("Niña <b>Gown</b>", said)                          # written as text, never read as a tag
        self.assertIn("??", said)                                         # letters the PDF font does not have
        self.assertEqual(self.download(payment).status_code, 200)

    @skipUnless(PdfReader, "pypdf is not installed")
    def test_the_file_itself_holds_the_receipt_and_is_one_page(self):
        booking = make_booking(customer=self.juan)
        payment = self.record(booking, P.DEPOSIT, "2000")
        response = self.download(payment)
        self.assertEqual(len(PdfReader(io.BytesIO(response.content)).pages), 1)
        said = text_of(response)
        for piece in ("PAYMENT RECEIPT", "CUSTOMER COPY", payment.receipt_number, booking.reference_code, "PHP 3,500.00", "PHP 2,000.00", "Thank you!"):
            with self.subTest(piece=piece):
                self.assertIn(piece, said)
