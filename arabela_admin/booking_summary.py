"""What All Bookings says about one booking: its state (Ongoing, Returned, Not returned or Cancelled), the short notes under it, and its balance in words.

All Bookings is the record of what was agreed and paid. What happens to each gown (waiting, out, late, back, repair) belongs to Rental History and Active
Reservations, so All Bookings shows one state for the whole booking and only counts its gowns in the notes ("1 of 3 returned", "1 overdue").

Everything is read from what the page has already worked out -- the booking's progress, each gown's stage and the money statement. Nothing is saved
here, so it can never disagree with the other pages."""

# "Returned" and "Not returned" are Rental History's own words. "Not returned": every gown is dealt with, and one of them never came back.
ONGOING, RETURNED, NOT_RETURNED, CANCELLED = "Ongoing", "Returned", "Not returned", "Cancelled"
STATES = (ONGOING, RETURNED, NOT_RETURNED, CANCELLED)

# The progress words (views._reservation_progress) of a booking whose gowns all came back, of one with a gown that never did, and of one that never went
# ahead. Anything else is open.
_RETURNED = ("Completed", "Returned with repair", "Returned")
_CANCELLED = ("Cancelled", "No-show", "Rejected")


def state_of(progress):
    if progress in _RETURNED:
        return RETURNED
    if progress == "Not returned":
        return NOT_RETURNED
    return CANCELLED if progress in _CANCELLED else ONGOING


def _note(text, tone=""):
    return {"text": text, "tone": tone}                       # tones: "" plain, "warn" amber, "bad" red


def _counted(count, total, one, many=None):
    """"overdue" for a one-gown booking, "2 overdue" for a booking of several ("1 needs repair" / "2 need repair" when the words differ)."""
    if total == 1:
        return one
    return f"{count} {one if count == 1 else (many or one)}"


def notes_of(progress, stages, reason=""):
    """The notes under the state. `stages`: one word for each gown of the booking, as views._record_stage gives it; `reason`: why it was cancelled."""
    state = state_of(progress)
    if state == CANCELLED:
        if progress == "No-show":
            return [_note("no-show")]
        if progress == "Rejected":
            return [_note("not accepted")]
        return [_note(reason)] if reason else []
    if progress == "Pending approval":
        return [_note("waiting for approval", "warn")]
    # a gown the shop cancelled, or one nobody came for, is no longer part of what is rented
    rented = [stage for stage in stages if stage not in ("Cancelled", "No-show")]
    total = len(rented)
    if not total:
        return []
    count = rented.count
    repair, lost = count("Returned with repair"), count("Not returned")
    back = count("Returned") + repair
    overdue, missed = count("Overdue"), count("Not picked up")
    out, waiting = count("Reserved") + count("Return"), count("Pick-up")
    notes = []
    if state == ONGOING:
        if back:
            notes.append(_note(f"{back} of {total} returned"))
        elif waiting and out + overdue:                       # some gowns have gone out (late ones included), others are still in the shop
            notes.append(_note(f"{out + overdue} of {total} out with customer"))
        if overdue:
            notes.append(_note(_counted(overdue, total, "overdue"), "bad"))
    if lost and state == NOT_RETURNED and total > 1:          # the state already says "Not returned": the note only says how many
        notes.append(_note(f"{lost} of {total} gowns", "bad"))
    elif lost and state == ONGOING:
        notes.append(_note(_counted(lost, total, "not returned"), "bad"))
    if state == ONGOING and missed:
        notes.append(_note(_counted(missed, total, "not picked up"), "warn"))
    if repair:
        notes.append(_note(_counted(repair, total, "needs repair", "need repair"), "warn"))
    if not notes and state == ONGOING:                        # nothing wrong and nothing partly done: where the booking stands
        if out:
            notes.append(_note("out with customer"))
        elif waiting:
            notes.append(_note("waiting for pick-up"))
    no_show = stages.count("No-show")
    if no_show:
        notes.append(_note(f"{no_show} no-show", "warn"))
    return notes


def balance_of(money, deposit_status, awaiting_payment=False):
    """(the Balance cell, its tone) from the booking's money statement (reservations/ledger.py) -- the same rules as the page's payment line:
    what is still owed while anything is, else money to give back, else "Paid". A dash when there is nothing to say."""
    if awaiting_payment:
        return "Not paid yet", "due"
    if money.tracked and not money.cancelled and money.balance_due > 0:
        return f"₱{money.balance_due:,.2f}", "due"
    if money.tracked and money.refund_available > 0 and (money.cancelled or money.rental_to_return > 0):
        return f"₱{money.refund_available:,.2f} to give back", "give"
    if money.tracked and not money.cancelled and deposit_status in ("Held", "Return due", "Returned"):
        return "Paid", "ok"
    return "—", ""
