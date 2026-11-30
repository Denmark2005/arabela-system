"""The "Mark as returned" window shows its totals at once, worked out in the browser (partials/return_totals.html). These run that script (with
node) and reservations/ledger.statement over many bookings of every kind: the two must say exactly the same, the page must carry the same numbers
as the server, and what the window shows must be what is saved."""
import html
import json
import random
import re
import shutil
import subprocess
import unittest
from collections import Counter
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path

from django.conf import settings
from django.urls import reverse
from django.utils import timezone

from arabela_admin import gown_return
from arabela_admin.test_return_window import GOOD, REPAIR, Returns
from arabela_admin.tests import _make_gown
from arabela_admin.views import _SCHEDULED_STATUSES
from reservations.models import Deduction, Payment, Reservation, ReservationItem
from reservations.test_ledger import make_booking

Stage = ReservationItem.Stage
P, Way = Payment.Purpose, Payment.Direction
NODE = shutil.which("node")
SCRIPT = Path(settings.BASE_DIR) / "templates" / "arabela_admin" / "partials" / "return_totals.html"
SHOWN = ("rows", "total", "more", "note")


def browser(body, data):
    """Runs the window's own script, then `body` (JavaScript that may use `t` and `data`), and gives back what it printed."""
    source = SCRIPT.read_text(encoding="utf-8")
    script = source[source.index("<script>") + len("<script>"):source.index("</script>")]
    program = ("const window = {};\n" + script + "\nconst t = window.arabelaReturnTotals;\n"
               "const data = JSON.parse(require('fs').readFileSync(0, 'utf8'));\nconsole.log(JSON.stringify(" + body + "));")
    done = subprocess.run([NODE, "-e", program], input=json.dumps(data), capture_output=True, text=True, encoding="utf-8", timeout=120)
    if done.returncode:
        raise AssertionError(done.stderr)
    return json.loads(done.stdout)


def totals(cases):
    """[{"figures", "charge": as typed, "repair"}] -> the totals the browser shows for each."""
    return browser("data.map(c => t.work(c.figures, c.repair ? t.charge(c.charge) : 0, c.repair))", cases)


def typed(centavos):
    return f"{centavos // 100}.{centavos % 100:02d}" if centavos % 100 else str(centavos // 100)


def charges(f, rng):
    """Repair charges worth trying on a booking: none, the biggest, some in between, and one centavo around every point where the answer turns."""
    used_up = f["deposit"] - f["late"] - f["earlier"]
    values = {0, 1, 50000, f["max"], rng.randint(1, 600000)}
    for turn in (used_up, used_up + f["covered"], used_up + f["extra"], used_up + f["covered"] + f["extra"], used_up - f["given"], used_up + f["extra"] - f["given"]):
        values.update((turn - 1, turn, turn + 1))
    return sorted(v for v in values if 0 <= v <= f["max"])


class Bookings(Returns):
    def money(self, booking, purpose, amount, *, way=Way.IN, void=False, extra_part=0, rental_part=0):
        self.receipt = getattr(self, "receipt", 0) + 1
        Payment.objects.create(reservation=booking, direction=way, purpose=purpose, amount=amount, extra_part=extra_part, rental_part=rental_part,
                               status=Payment.Status.VOID if void else Payment.Status.RECORDED, receipt_number=f"PR-RND-{self.receipt:06d}")

    def random_booking(self, rng, gowns_to_use=()):
        """(booking, the gown being checked in): any mix of dates, stages, free days, payments, refunds, charges and cancelled gowns."""
        today = self.today
        count = rng.choice([1, 1, 1, 2, 3])
        rental = D(rng.choice(["3500", "1500", "9000.60", "4200"]))
        deposit = D(rng.choice(["0", "500", "1999.50", "2000", "3000"]))
        back = rng.randint(-12, 5)
        pickup = min(0, back - rng.randint(0, 6))
        booking = make_booking(
            gowns=count, rental=str(rental), deposit=str(deposit), stage=Stage.RESERVED, pickup=pickup, ret=back, rate=rng.choice([0, 200, 250]),
            status=rng.choice(_SCHEDULED_STATUSES), channel=rng.choice([Reservation.Channel.WALK_IN, Reservation.Channel.WALK_IN, Reservation.Channel.ONLINE]),
            pays_over_deposit=rng.random() < .5)
        items = list(booking.items.order_by("pk"))
        target = rng.choice(items)
        for item in items:
            change = {}
            if item.pk == target.pk:
                change["stage"] = rng.choice([Stage.RESERVED, Stage.RETURN, Stage.OVERDUE])
            else:
                change["stage"] = rng.choices([Stage.RETURNED, Stage.CANCELLED, Stage.RESERVED, Stage.PICKUP], [5, 3, 2, 1])[0]
                if change["stage"] == Stage.RETURNED:
                    change["returned_on"] = today - timedelta(days=rng.randint(0, 4))
                if change["stage"] == Stage.CANCELLED:
                    change["rental_dropped"] = rng.random() < .8
                if change["stage"] == Stage.PICKUP:
                    change.update(picked_up_on=None, rental_date=today + timedelta(days=1), return_date=today + timedelta(days=4))
            if rng.random() < .45:                                          # booked with free days around the event
                change["free_pickup_date"] = item.rental_date + timedelta(days=rng.randint(0, 5))
                change["free_return_date"] = item.return_date - timedelta(days=rng.randint(-1, 5))
            if rng.random() < .3:
                change["original_return_date"] = item.return_date - timedelta(days=rng.randint(-2, 6))
            if gowns_to_use and rng.random() < .6:
                change["gown"] = rng.choice(gowns_to_use)
            ReservationItem.objects.filter(pk=item.pk).update(**change)

        paid = rng.choice(["nothing", "deposit", "full", "full", "full", "part"])
        if paid == "deposit":
            self.money(booking, P.DEPOSIT, deposit or D("100"))
        elif paid == "full":
            over = D(rng.choice(["0", "0", "400", "1250.50"]))
            self.money(booking, P.FULL, rental + deposit + over, extra_part=over)
        elif paid == "part":
            self.money(booking, P.BALANCE, D(rng.choice(["300", "1999.75", "2600"])))
        if rng.random() < .35:
            self.money(booking, P.EXTRA, D(rng.choice(["50", "400", "799.99", "5000"])), void=rng.random() < .15)
        if rng.random() < .2:
            self.money(booking, P.DEPOSIT_RETURN, D(rng.choice(["100", "500.25", "1500"])), way=Way.OUT, void=rng.random() < .2)
        if rng.random() < .1:
            part = D(rng.choice(["500", "1500"]))
            self.money(booking, P.DEPOSIT_RETURN, part, way=Way.OUT, rental_part=part)
        for _ in range(rng.choice([0, 0, 0, 1, 2])):
            Deduction.objects.create(reservation=booking, amount=D(rng.choice(["100", "350.50", "1800"])), reason="stain",
                                     status=Deduction.Status.VOID if rng.random() < .2 else Deduction.Status.RECORDED)
        if rng.random() < .4:                                           # a gown changed since: a cheaper one holds money, a dearer one owes it
            now = max(rental + D(rng.choice(["-1500", "-700.25", "-200", "900"])), D(0))
            Reservation.objects.filter(pk=booking.pk).update(rental_subtotal=now, total_amount=now + deposit, gown_changed=True)
        return booking, ReservationItem.objects.get(pk=target.pk)

    def ask(self, booking, item, centavos=0, repair=False):
        return gown_return.preview(item.pk, booking.pk, charge=D(centavos) / 100, needs_repair=repair, listed_statuses=_SCHEDULED_STATUSES)

    def loaded(self, booking, item):
        fresh = Reservation.objects.prefetch_related("items", "payments", "deductions", "receipt_records").get(pk=booking.pk)
        return fresh, next(i for i in fresh.items.all() if i.pk == item.pk)


@unittest.skipUnless(NODE, "node is needed to run the window's own script")
class BrowserTotalsTests(Bookings):
    def test_the_browser_says_exactly_what_payments_works_out(self):
        rng, cases, expected, seen = random.Random(20261130), [], [], Counter()
        for number in range(220):
            booking, item = self.random_booking(rng)
            f = self.ask(booking, item)["figures"]
            for name in ("late", "earlier", "extra", "covered", "given", "rentalBack", "unpaid", "change"):
                seen[name] += f[name] > 0
            seen["held" if not f["allBack"] else "all back"] += 1
            for centavos, repair in [(0, False)] + [(c, True) for c in charges(f, rng)]:
                server = self.ask(booking, item, centavos, repair)
                cases.append({"figures": f, "charge": typed(centavos), "repair": repair})
                expected.append((number, centavos, repair, {key: server[key] for key in SHOWN}))
                seen[server["total"]["tone"]] += 1
        shown = totals(cases)
        self.assertEqual(len(shown), len(expected))
        wrong = [(number, centavos, repair, got, want) for got, (number, centavos, repair, want) in zip(shown, expected) if got != want]
        self.assertEqual(wrong[:3], [], f"{len(wrong)} of {len(expected)} differ")
        # the bookings really covered every kind of money, so agreeing means something
        self.assertGreater(len(expected), 1500)
        for kind in ("late", "earlier", "extra", "covered", "given", "rentalBack", "unpaid", "change", "held", "all back", "pay", "back", "hold"):
            self.assertGreaterEqual(seen[kind], 8, f"too few cases with {kind}: {dict(seen)}")

    def test_what_the_window_shows_is_what_gets_saved(self):
        rng, plans = random.Random(77), []
        for _ in range(90):
            booking, item = self.random_booking(rng)
            f = self.ask(booking, item)["figures"]
            centavos = rng.choice(charges(f, rng))
            plans.append((booking, item, f, centavos, centavos > 0 or rng.random() < .5))
        shown = totals([{"figures": f, "charge": typed(c), "repair": repair} for _, _, f, c, repair in plans])
        saved = refused = 0
        for (booking, item, f, centavos, repair), window in zip(plans, shown):
            fresh, row = self.loaded(booking, item)
            would = gown_return._statement_if_back(fresh, row, self.today, D(centavos) / 100)
            # Payments' own rule: no charge once so much was handed back that it can't be taken from the deposit any more
            no = centavos > 0 and (would.refunded > would.refundable_total or would.deposit_given > would.deposit_refundable)
            extra = {"repair_charge": typed(centavos), "repairs": ["Tear / Rip"]} if repair else {}
            response = self.give_back(item, REPAIR if repair else GOOD, **extra)
            with self.subTest(booking=booking.pk, charge=centavos):
                self.assertEqual(response.status_code, 409 if no else 200, response.content)
                if no:
                    refused += 1
                    item.refresh_from_db()
                    self.assertNotEqual(item.stage, Stage.RETURNED)
                    continue
                saved += 1
                money, total, more = self.statement(booking), self.number(window["total"]["amount"]), {m["label"]: self.number(m["amount"]) for m in window["more"]}
                tone = window["total"]["tone"]
                if tone == "pay":
                    self.assertEqual((money.balance_due, money.refund_available), (total, more.get("Also give back", 0)))
                elif tone == "back":
                    self.assertEqual((money.balance_due, money.refund_available, money.all_returned), (0, total, True))
                else:
                    self.assertEqual((money.balance_due, money.deposit_refundable, money.rental_to_return, money.all_returned),
                                     (0, total, more.get("Give back now", 0), False))
                after = response.json()["money"]
                self.assertEqual((after["stillOwed"], after["toHandBack"]),
                                 tuple(f"{v:,.2f}" if v > 0 else "" for v in (money.balance_due, money.refund_available)))
                self.assertEqual(sum(d.amount for d in Deduction.objects.filter(reservation=booking, reason__contains="Tear / Rip")), D(centavos) / 100)
        self.assertGreater(saved, 70, (saved, refused))

    def test_the_typed_amount_is_read_the_way_the_server_reads_it(self):
        words = ["", "0", "5", "5.", ".5", "800.5", "800.50", "0.01", "100000", "100000.00", "100000.01", "999999999", ".", "1.234", "1..2"]
        read = browser("data.map(w => t.charge(w))", words)
        for word, centavos in zip(words, read):
            with self.subTest(word=word):
                try:
                    server = int(gown_return.parse_charge(word) * 100)
                except gown_return.ReturnError:
                    server = "refused"
                mine = "refused" if centavos is None or centavos > int(gown_return.CHARGE_MAX * 100) else centavos
                self.assertEqual(mine, server)


class PageFiguresTests(Bookings):
    def buttons(self):
        page = self.client.get(reverse("arabela_admin:active_reservations")).content.decode()
        found = re.findall(r'class="resv-mark-returned-btn[^>]*?data-item-id="(\d+)"[^>]*?data-totals="([^"]*)"', page)
        return page, {int(pk): json.loads(html.unescape(text)) for pk, text in found}

    def test_the_page_carries_the_same_numbers_the_server_gives(self):
        rng = random.Random(5)
        gowns = [_make_gown(n) for n in (1, 2, 3)]
        made = [self.random_booking(rng, gowns) for _ in range(45)]
        for days, gown in ((2, gowns[0]), (6, gowns[0]), (3, gowns[1])):                  # these gowns are booked again
            later = make_booking(pickup=days, ret=days + 4)
            ReservationItem.objects.filter(reservation=later).update(gown=gown)
        page, carried = self.buttons()
        out = ReservationItem.objects.filter(stage__in=[Stage.RESERVED, Stage.RETURN, Stage.OVERDUE], reservation__status__in=_SCHEDULED_STATUSES)
        self.assertEqual(set(carried), set(out.values_list("pk", flat=True)))
        self.assertTrue(any(f["bookedAgain"] for f in carried.values()))
        for booking, item in made:
            if item.pk in carried:
                with self.subTest(item=item.pk):
                    self.assertEqual(carried[item.pk], self.ask(booking, item)["figures"])
                    # the very same text order, so the window's quiet check sees "nothing changed"
                    self.assertEqual(list(carried[item.pk]), list(self.ask(booking, item)["figures"]))
        self.assertEqual(page.count("window.arabelaReturnTotals ="), 1)

    def test_working_the_numbers_out_asks_the_database_nothing_and_changes_nothing(self):
        booking, items = self.out(back=-3, gowns=3)
        fresh, row = self.loaded(booking, items[0])
        before = (row.stage, row.returned_on)
        with self.assertNumQueries(0):
            f = gown_return.figures(fresh, row, self.today)
        self.assertEqual((row.stage, row.returned_on), before)
        # three gowns, three days late each: all of them count toward the fee, the one being checked in and the two still out
        self.assertEqual((f["deposit"], f["late"], f["allBack"], f["bookedAgain"]), (600000, 180000, False, ""))

    def test_the_window_check_answers_with_the_new_numbers_after_a_payment(self):
        booking = make_booking(stage=Stage.RESERVED, pickup=-4, ret=0)
        item = booking.items.get()
        _, carried = self.buttons()
        self.assertEqual(carried[item.pk]["unpaid"], 550000)
        self.record(booking, P.FULL, "5500")
        answer = self.client.get(reverse("arabela_admin:reservation_item_return_preview", args=[item.pk])).json()
        self.assertEqual((answer["figures"]["unpaid"], answer["figures"]["deposit"]), (0, 200000))
        self.assertEqual(answer["total"], {"label": "Refund to customer", "amount": "2,000", "tone": "back"})

    def test_the_next_booking_of_a_gown_is_found_without_a_query(self):
        booking, [item] = self.out()
        gown = _make_gown(9)
        later = make_booking(pickup=4, ret=8)
        ReservationItem.objects.filter(reservation__in=[booking, later]).update(gown=gown)
        _, carried = self.buttons()
        day = self.today + timedelta(days=4)
        self.assertEqual(carried[item.pk]["bookedAgain"], f"{day:%b} {day.day}")
        Reservation.objects.filter(pk=later.pk).update(status=Reservation.Status.CANCELLED)
        self.assertEqual(self.buttons()[1][item.pk]["bookedAgain"], "")
