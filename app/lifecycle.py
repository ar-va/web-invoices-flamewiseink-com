"""Invoice lifecycle: every rule about an Invoice's status, Balance and allowed actions.

Pure functions, no database or web code. Routes load an Invoice, ask this module
what is allowed and what the next status is, then save the answer.
Terms follow GLOSSARY.md.
"""
from dataclasses import dataclass, replace
from datetime import date

# Stored statuses. "overdue" is never stored; see display_status().
DRAFT, SENT, PARTIAL, PAID, VOID = "draft", "sent", "partial", "paid", "void"
OPEN_STATUSES = (SENT, PARTIAL)          # the ones that can become Overdue

# Roles (see GLOSSARY.md)
ADMIN, MANAGER, ADVERTISING = "admin", "manager", "advertising"
SEES_ALL_ROLES = (ADMIN, MANAGER)

# Actions a person can take on an Invoice
EDIT, SEND, EMAIL, VOID_IT, REOPEN, SHARE = "edit", "send", "email", "void", "reopen", "share"
RECORD_PAYMENT, REMOVE_PAYMENT, DELETE = "record_payment", "remove_payment", "delete"
REFUND, CREDIT, UNDO_REFUND = "refund", "credit", "undo_refund"


class LifecycleError(ValueError):
    """An action the rules don't allow. The message is safe to show to the user."""


@dataclass(frozen=True)
class Invoice:
    status: str
    total_cents: int
    paid_cents: int
    due_date: str            # ISO date, e.g. "2026-12-03"
    owner_id: int | None     # account that created it
    shared_with: frozenset = frozenset()   # Advertising accounts it was shared with
    bank_pending: bool = False             # a Bank payment is on its way (not a Payment yet)
    etransfer_on_way: bool = False         # the Client said they sent an e-Transfer in the last few days (not a Payment yet)
    credit_cents: int = 0                  # e-Transfer discount given (settles the Invoice, isn't money received)
    refunded_cents: int = 0                # money given back
    credited_cents: int = 0                # Credit notes: no longer owed

    @classmethod
    def from_row(cls, row, shared_with=frozenset(), bank_pending=False, etransfer_on_way=False):
        return cls(status=row["status"], total_cents=row["total_cents"], paid_cents=row["paid_cents"],
                   due_date=row["due_date"], owner_id=row["created_by"], shared_with=frozenset(shared_with),
                   bank_pending=bool(bank_pending), etransfer_on_way=bool(etransfer_on_way),
                   **{k: row[k] for k in ("credit_cents", "refunded_cents", "credited_cents") if k in row.keys()})


@dataclass(frozen=True)
class Actor:
    id: int
    role: str


@dataclass(frozen=True)
class RefundOutcome:
    status: str
    credit_note_cents: int      # Credit note that goes with it (0 when the Client still owes the money)
    discount_back_cents: int    # e-Transfer discount taken back in proportion


@dataclass(frozen=True)
class CardOutcome:
    """Result of recording an approved card payment."""
    applied_cents: int       # counted toward the Invoice (never more than the Balance)
    extra_cents: int         # charged on top of that (convenience fee or overpayment)
    status: str              # new stored status
    needs_review: bool       # money arrived on a Void Invoice or above the Balance


# ---------------------------------------------------------------- reading


def settled(inv: Invoice) -> int:
    """What no longer has to be paid: Payments less Refunds, plus any e-Transfer discount given."""
    return net_paid(inv) + inv.credit_cents


def net_paid(inv: Invoice) -> int:
    return inv.paid_cents - inv.refunded_cents


def owed_total(inv: Invoice) -> int:
    """The total less Credit notes."""
    return max(0, inv.total_cents - inv.credited_cents)


def balance(inv: Invoice) -> int:
    return max(0, owed_total(inv) - settled(inv))


def etransfer_discount(inv: Invoice, full_cents: int) -> int:
    """The e-Transfer discount on what's still owed: the full discount, in proportion to the Balance."""
    if inv.total_cents <= 0 or full_cents <= 0:
        return 0
    return min(balance(inv), (2 * full_cents * balance(inv) + inv.total_cents) // (2 * inv.total_cents))


def share(part: int, of: int, whole: int) -> int:
    """How much of part belongs to `of`, when part belongs to whole (rounded half up)."""
    return (2 * part * of + whole) // (2 * whole) if whole > 0 else 0


def is_overdue(inv: Invoice, today: date) -> bool:
    return inv.status in OPEN_STATUSES and inv.due_date < today.isoformat()


def display_status(inv: Invoice, today: date) -> str:
    return "overdue" if is_overdue(inv, today) else inv.status


def client_should_pay(inv: Invoice) -> bool:
    """Money is owed and none is on its way: show how to pay, and send Reminders."""
    return inv.status in OPEN_STATUSES and balance(inv) > 0 and not inv.bank_pending and not inv.etransfer_on_way


def client_can_pay_online(inv: Invoice) -> bool:
    return client_should_pay(inv)


# ---------------------------------------------------------------- who may do what


def sees_all(actor: Actor | None) -> bool:
    return bool(actor) and actor.role in SEES_ALL_ROLES


def can_view(inv: Invoice, actor: Actor | None) -> bool:
    """Admin/Studio Manager see all; others see Invoices they created or that were shared with them.

    A shared Invoice works exactly like one the person created.
    """
    return bool(actor) and (sees_all(actor) or inv.owner_id == actor.id or actor.id in inv.shared_with)


def allowed_actions(inv: Invoice, actor: Actor | None) -> frozenset:
    if not can_view(inv, actor):
        return frozenset()
    acts = set()
    if inv.status != VOID:
        acts |= {EDIT, EMAIL}
    if inv.status == DRAFT:
        acts.add(SEND)
    if inv.status != VOID and inv.paid_cents == 0 and inv.credited_cents == 0:
        acts.add(VOID_IT)
    if (inv.status == SENT and inv.paid_cents == 0 and inv.credited_cents == 0) or inv.status == VOID:
        acts.add(REOPEN)
    if actor.role in SEES_ALL_ROLES and inv.status in (SENT, PARTIAL, PAID):
        if net_paid(inv) > 0:
            acts.add(REFUND)
        if balance(inv) > 0:
            acts.add(CREDIT)
    if actor.role == ADMIN and (inv.refunded_cents or inv.credited_cents):
        acts.add(UNDO_REFUND)
    if inv.status != VOID and balance(inv) > 0:
        acts.add(RECORD_PAYMENT)
    if actor.role in SEES_ALL_ROLES and inv.paid_cents > 0:
        acts.add(REMOVE_PAYMENT)
    if actor.role == ADMIN and inv.status in (DRAFT, VOID):
        acts.add(DELETE)
    if actor.role in SEES_ALL_ROLES:
        acts.add(SHARE)
    return frozenset(acts)


def require(inv: Invoice, actor: Actor | None, action: str):
    if action in allowed_actions(inv, actor):
        return
    if not can_view(inv, actor):
        raise LifecycleError("Your account can't open this invoice.")
    raise LifecycleError(_REFUSALS.get(action, "That isn't allowed for this invoice."))


_REFUSALS = {
    EDIT: "Void invoices can't be edited. Move it back to draft first.",
    EMAIL: "Void invoices can't be emailed.",
    SEND: "Only drafts can be marked as sent.",
    VOID_IT: "Invoices with payments can't be voided. Remove the payments first, or edit the invoice to what was kept.",
    REOPEN: "Only sent invoices without payments, or void invoices, can go back to draft.",
    RECORD_PAYMENT: "This invoice can't take a payment (it's void or already paid).",
    REMOVE_PAYMENT: "Only Admin and Studio Manager accounts can remove payments.",
    DELETE: "Only Admins can delete, and only draft or void invoices. Void it instead.",
    SHARE: "Only Admin and Studio Manager accounts can share invoices.",
    REFUND: "Only Admin and Studio Manager accounts can refund, and only money that was received.",
    CREDIT: "Only Admin and Studio Manager accounts can issue a credit note, and only while something is owed.",
    UNDO_REFUND: "Only Admins can remove a refund or credit note.",
}


# ---------------------------------------------------------------- what an action changes


def _settle(base: str, total: int, paid: int) -> str:
    """Status implied by the money, for an Invoice that is past Draft and not Void."""
    if base in (DRAFT, VOID):
        return base
    if paid >= total:            # includes $0 invoices
        return PAID
    return PARTIAL if paid > 0 else SENT


def after_send(inv: Invoice) -> str:
    return _settle(SENT, owed_total(inv), settled(inv))


def after_void(inv: Invoice) -> str:
    return VOID


def after_reopen(inv: Invoice) -> str:
    return DRAFT


def after_edit(inv: Invoice, new_total_cents: int) -> str:
    least = settled(inv) + inv.credited_cents
    if new_total_cents < least:
        raise LifecycleError(f"The new total can't be less than the ${least / 100:,.2f} already received"
                             f"{' or discounted' if inv.credit_cents else ''}{' or credited' if inv.credited_cents else ''}.")
    base = DRAFT if inv.status == DRAFT else SENT
    return _settle(base, new_total_cents - inv.credited_cents, settled(inv))


def after_payment(inv: Invoice, amount_cents: int) -> str:
    """Manual payment (e-Transfer, cash, terminal). Capped at the Balance."""
    if amount_cents <= 0:
        raise LifecycleError("Amount must be more than $0.")
    if amount_cents > balance(inv):
        raise LifecycleError(
            f"That's more than the ${balance(inv) / 100:,.2f} still owed. "
            "Add a line item for tips or extras first.")
    return _settle(SENT, owed_total(inv), settled(inv) + amount_cents)


def after_etransfer(inv: Invoice, amount_cents: int, discount_cents: int) -> tuple[str, int]:
    """(status, discount given). The discount applies when the e-Transfer pays all that's left, less the discount."""
    short = balance(inv) - amount_cents
    if amount_cents > 0 and 0 < short <= discount_cents:
        return PAID, short
    return after_payment(inv, amount_cents), 0


def after_payment_removed(inv: Invoice, amount_cents: int) -> str:
    """amount_cents includes the e-Transfer discount that came with the Payment."""
    paid = settled(inv) - amount_cents
    if inv.refunded_cents and paid < 0:
        raise LifecycleError("Part of this payment was refunded. Remove the refund first.")
    base = DRAFT if inv.status == DRAFT else SENT
    return _settle(base, owed_total(inv), max(0, paid))


def _after(inv: Invoice) -> str:
    return _settle(SENT, owed_total(inv), settled(inv))


def after_refund(inv: Invoice, amount_cents: int, still_owed: bool) -> RefundOutcome:
    """Money given back. Normally the Client no longer owes it, so a Credit note goes with it; with still_owed they
    do (e.g. they'll pay another way). An e-Transfer discount is taken back in the same proportion."""
    if amount_cents <= 0:
        raise LifecycleError("Refund amount must be more than $0.")
    if amount_cents > net_paid(inv):
        raise LifecycleError(f"That's more than the ${net_paid(inv) / 100:,.2f} received.")
    back = (2 * inv.credit_cents * amount_cents + net_paid(inv)) // (2 * net_paid(inv))
    note = 0 if still_owed else amount_cents + back
    new = replace(inv, refunded_cents=inv.refunded_cents + amount_cents, credit_cents=inv.credit_cents - back,
                  credited_cents=inv.credited_cents + note)
    return RefundOutcome(_after(new), note, back)


def after_credit(inv: Invoice, amount_cents: int) -> str:
    """A Credit note on what is still owed."""
    if amount_cents <= 0:
        raise LifecycleError("Credit amount must be more than $0.")
    if amount_cents > balance(inv):
        raise LifecycleError(f"That's more than the ${balance(inv) / 100:,.2f} still owed. "
                             "To give back money already received, record a refund.")
    return _after(replace(inv, credited_cents=inv.credited_cents + amount_cents))


def after_undo(inv: Invoice, refund_cents: int, note_cents: int, back_cents: int) -> str:
    """A Refund and/or Credit note entered by mistake is removed."""
    new = replace(inv, refunded_cents=inv.refunded_cents - refund_cents, credit_cents=inv.credit_cents + back_cents,
                  credited_cents=inv.credited_cents - note_cents)
    if settled(new) > owed_total(new):
        raise LifecycleError("The client has paid since then. Remove that payment first.")
    return _after(new)


def credit_note_tax(tax_cents: int, total_cents: int, credited_before: int, tax_before: int, amount_cents: int) -> int:
    """The tax in a Credit note: its share of the Invoice's tax. The last one takes whatever is left."""
    if total_cents <= 0:
        return 0
    if credited_before + amount_cents >= total_cents:
        return tax_cents - tax_before
    return min(tax_cents - tax_before, (2 * tax_cents * amount_cents + total_cents) // (2 * total_cents))


def after_card_payment(inv: Invoice, charged_cents: int, fee_expected: bool = False) -> CardOutcome:
    """An approved card charge is real money: always recorded, never refused.

    A Void or Draft Invoice comes back as Sent/Partly paid; anything above the
    Balance is kept as extra; it is flagged for review unless a convenience fee
    was expected.
    """
    owed = balance(inv)
    applied = min(charged_cents, owed)
    status = _settle(SENT, owed_total(inv), settled(inv) + applied)
    extra = charged_cents - applied
    return CardOutcome(applied_cents=applied, extra_cents=extra, status=status,
                       needs_review=inv.status == VOID or (extra > 0 and not fee_expected))
