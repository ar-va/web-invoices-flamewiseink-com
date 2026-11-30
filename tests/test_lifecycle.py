"""Table tests for app/lifecycle.py: every rule agreed for invoice statuses.

Run: python -I -m unittest discover -s tests -p "test_lifecycle.py"
"""
import os
import sys
import unittest
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
import lifecycle as L  # noqa: E402

TODAY = date(2026, 11, 19)
ADMIN = L.Actor(1, L.ADMIN)
MANAGER = L.Actor(2, L.MANAGER)
AD = L.Actor(3, L.ADVERTISING)
OTHER_AD = L.Actor(4, L.ADVERTISING)


def inv(status="sent", total=10000, paid=0, due="2026-12-03", owner=3, shared=()):
    return L.Invoice(status=status, total_cents=total, paid_cents=paid, due_date=due, owner_id=owner,
                     shared_with=frozenset(shared))


class RefundsAndCredits(unittest.TestCase):
    def i(self, **kw):
        return L.Invoice(**{**inv(total=11300, status="paid", paid=11300).__dict__, **kw})

    def test_refund_with_credit_note_leaves_the_balance_alone(self):
        self.assertEqual(L.after_refund(self.i(), 5000, False), L.RefundOutcome("paid", 5000, 0))
        self.assertEqual(L.after_refund(self.i(), 11300, False), L.RefundOutcome("paid", 11300, 0))
        p = self.i(status="partial", paid_cents=5000)
        self.assertEqual(L.after_refund(p, 2000, False), L.RefundOutcome("partial", 2000, 0))
        self.assertEqual(L.after_refund(p, 5000, False).status, "sent")
        after = self.i(refunded_cents=11300, credited_cents=11300)
        self.assertEqual((L.balance(after), L.net_paid(after)), (0, 0))

    def test_refund_still_owed_reopens_the_balance(self):
        self.assertEqual(L.after_refund(self.i(), 11300, True), L.RefundOutcome("sent", 0, 0))
        self.assertEqual(L.after_refund(self.i(), 300, True), L.RefundOutcome("partial", 0, 0))
        self.assertEqual(L.balance(self.i(refunded_cents=300)), 300)

    def test_etransfer_discount_goes_back_in_proportion(self):
        p = self.i(paid_cents=11060, credit_cents=240)
        self.assertEqual(L.after_refund(p, 11060, False), L.RefundOutcome("paid", 11300, 240))
        self.assertEqual(L.after_refund(p, 5530, False), L.RefundOutcome("paid", 5650, 120))
        self.assertEqual(L.after_refund(p, 11060, True), L.RefundOutcome("sent", 0, 240))

    def test_never_more_than_received(self):
        for inv_, amount in ((self.i(), 11301), (self.i(refunded_cents=11000), 301), (self.i(), 0), (self.i(), -1)):
            with self.assertRaises(L.LifecycleError):
                L.after_refund(inv_, amount, False)

    def test_credit_note_on_what_is_owed(self):
        s = self.i(status="sent", paid_cents=0)
        self.assertEqual((L.after_credit(s, 1300), L.after_credit(s, 11300)), ("sent", "paid"))
        self.assertEqual(L.after_credit(self.i(status="partial", paid_cents=10000), 1300), "paid")
        self.assertEqual(L.balance(self.i(status="sent", paid_cents=0, credited_cents=1300)), 10000)
        for amount in (0, 11301):
            with self.assertRaises(L.LifecycleError):
                L.after_credit(s, amount)

    def test_undo(self):
        self.assertEqual(L.after_undo(self.i(refunded_cents=5000, credited_cents=5000), 5000, 5000, 0), "paid")
        self.assertEqual(L.after_undo(self.i(refunded_cents=11060, paid_cents=11060, credited_cents=11300), 11060, 11300, 240), "paid")
        self.assertEqual(L.after_undo(self.i(status="paid", paid_cents=10000, credited_cents=1300), 0, 1300, 0), "partial")
        with self.assertRaisesRegex(L.LifecycleError, "paid since"):
            L.after_undo(self.i(paid_cents=22600, refunded_cents=11300), 11300, 0, 0)

    def test_payments_and_edits_after_a_refund(self):
        p = self.i(refunded_cents=5000, credited_cents=5000)
        with self.assertRaisesRegex(L.LifecycleError, "refund first"):
            L.after_payment_removed(p, 11300)
        self.assertEqual(L.after_edit(p, 11300), "paid")
        self.assertEqual(L.after_edit(p, 12000), "partial")
        with self.assertRaisesRegex(L.LifecycleError, "credited"):
            L.after_edit(p, 11299)
        o = self.i(status="sent", refunded_cents=11300)
        self.assertEqual(L.after_payment(o, 11300), "paid")
        self.assertEqual(L.after_card_payment(o, 11300).status, "paid")

    def test_who_may(self):
        for actor, refund in ((ADMIN, True), (MANAGER, True), (AD, False)):
            self.assertEqual(L.REFUND in L.allowed_actions(self.i(), actor), refund)
            self.assertEqual(L.CREDIT in L.allowed_actions(self.i(status="sent", paid_cents=0), actor), refund)
        self.assertNotIn(L.CREDIT, L.allowed_actions(self.i(), ADMIN))
        self.assertNotIn(L.REFUND, L.allowed_actions(self.i(refunded_cents=11300), ADMIN))
        for st in ("draft", "void"):
            self.assertFalse({L.REFUND, L.CREDIT} & L.allowed_actions(self.i(status=st), ADMIN))
        c = self.i(status="sent", paid_cents=0, credited_cents=100)
        self.assertFalse({L.VOID_IT, L.REOPEN} & L.allowed_actions(c, ADMIN))
        self.assertIn(L.UNDO_REFUND, L.allowed_actions(c, ADMIN))
        self.assertNotIn(L.UNDO_REFUND, L.allowed_actions(c, MANAGER))

    def test_tax_in_credit_notes_adds_up(self):
        self.assertEqual(L.credit_note_tax(1300, 11300, 0, 0, 5650), 650)
        self.assertEqual(L.credit_note_tax(1300, 11300, 5650, 650, 5650), 650)
        self.assertEqual(L.credit_note_tax(0, 11300, 0, 0, 100), 0)
        done = tax = 0
        for a in (3333, 3333, 3333, 1301):
            t = L.credit_note_tax(1300, 11300, done, tax, a); done += a; tax += t
        self.assertEqual((done, tax), (11300, 1300))


class ETransferDiscount(unittest.TestCase):
    def i(self, **kw):
        return L.Invoice(**{**inv(total=11300).__dict__, **kw})

    def test_offer_follows_the_balance(self):
        self.assertEqual(L.etransfer_discount(self.i(), 240), 240)
        self.assertEqual(L.etransfer_discount(self.i(paid_cents=5650), 240), 120)
        self.assertEqual(L.etransfer_discount(self.i(paid_cents=11300), 240), 0)
        self.assertEqual(L.etransfer_discount(self.i(), 0), 0)
        self.assertEqual(L.etransfer_discount(self.i(total_cents=0), 240), 0)
        self.assertEqual(L.etransfer_discount(self.i(total_cents=3, paid_cents=1), 1), 1)      # rounds half up

    def test_discounted_amount_settles_it(self):
        self.assertEqual(L.after_etransfer(self.i(), 11060, 240), ("paid", 240))
        self.assertEqual(L.after_etransfer(self.i(), 11200, 240), ("paid", 100))               # sent a bit more: smaller discount
        self.assertEqual(L.after_etransfer(self.i(), 11300, 240), ("paid", 0))                 # paid in full anyway
        self.assertEqual(L.after_etransfer(self.i(), 11059, 240), ("partial", 0))              # a cent short of the offer
        self.assertEqual(L.after_etransfer(self.i(paid_cents=5650), 5530, 120), ("paid", 120))
        for amount in (0, -5, 11301):
            with self.assertRaises(L.LifecycleError):
                L.after_etransfer(self.i(), amount, 240)

    def test_discount_counts_as_settled_everywhere(self):
        p = self.i(paid_cents=11060, credit_cents=240, status="paid")
        self.assertEqual((L.balance(p), L.settled(p)), (0, 11300))
        self.assertEqual(L.after_edit(p, 11300), "paid")
        self.assertEqual(L.after_edit(p, 12000), "partial")
        with self.assertRaisesRegex(L.LifecycleError, "received or discounted"):
            L.after_edit(p, 11299)
        self.assertNotIn(L.RECORD_PAYMENT, L.allowed_actions(p, ADMIN))
        self.assertEqual(L.after_payment_removed(p, 11300), "sent")
        self.assertEqual(L.after_card_payment(self.i(paid_cents=11000, credit_cents=240), 60).status, "paid")


class BankPaymentOnItsWay(unittest.TestCase):
    def test_client_is_not_asked_to_pay_again(self):
        for status, paid in (("sent", 0), ("partial", 2500)):
            i = inv(status=status, paid=paid)
            self.assertTrue(L.client_should_pay(i) and L.client_can_pay_online(i))
            p = L.Invoice(**{**i.__dict__, "bank_pending": True})
            self.assertFalse(L.client_should_pay(p) or L.client_can_pay_online(p))

    def test_it_is_not_a_payment_yet(self):
        p = L.Invoice(**{**inv().__dict__, "bank_pending": True})
        self.assertEqual((L.balance(p), p.status), (10000, "sent"))
        self.assertIn(L.RECORD_PAYMENT, L.allowed_actions(p, ADMIN))

    def test_nothing_to_pay(self):
        for status, paid in (("draft", 0), ("void", 0), ("paid", 10000)):
            self.assertFalse(L.client_should_pay(inv(status=status, paid=paid)))


class Reading(unittest.TestCase):
    def test_balance_never_negative(self):
        self.assertEqual(L.balance(inv(total=10000, paid=2500)), 7500)
        self.assertEqual(L.balance(inv(total=10000, paid=12000)), 0)

    def test_overdue_starts_day_after_due_date(self):
        cases = [
            ("sent", "2026-11-19", "sent"),        # due today: not yet
            ("sent", "2026-11-18", "overdue"),     # due yesterday
            ("partial", "2026-11-18", "overdue"),
            ("paid", "2026-11-01", "paid"),
            ("draft", "2026-11-01", "draft"),
            ("void", "2026-11-01", "void"),
        ]
        for status, due, expected in cases:
            with self.subTest(status=status, due=due):
                self.assertEqual(L.display_status(inv(status=status, due=due), TODAY), expected)

    def test_client_can_pay_online(self):
        self.assertTrue(L.client_can_pay_online(inv("sent")))
        self.assertTrue(L.client_can_pay_online(inv("partial", paid=100)))
        for st in ("draft", "paid", "void"):
            self.assertFalse(L.client_can_pay_online(inv(st)))


class Permissions(unittest.TestCase):
    def test_advertising_only_sees_own(self):
        self.assertTrue(L.can_view(inv(owner=3), AD))
        self.assertFalse(L.can_view(inv(owner=3), OTHER_AD))
        self.assertEqual(L.allowed_actions(inv(owner=3), OTHER_AD), frozenset())
        self.assertTrue(L.can_view(inv(owner=3), MANAGER))
        self.assertFalse(L.can_view(inv(owner=3), None))

    def test_action_matrix(self):
        A = L.allowed_actions
        # draft, no payments
        self.assertEqual(A(inv("draft"), AD), {"edit", "email", "send", "void", "record_payment"})
        self.assertEqual(A(inv("draft"), ADMIN), {"edit", "email", "send", "void", "record_payment", "delete", "share"})
        # sent, no payments: can go back to draft
        self.assertEqual(A(inv("sent"), AD), {"edit", "email", "void", "reopen", "record_payment"})
        # partly paid: no void, no reopen; only admin/manager remove payments
        self.assertEqual(A(inv("partial", paid=5000), AD), {"edit", "email", "record_payment"})
        self.assertEqual(A(inv("partial", paid=5000), MANAGER), {"edit", "email", "record_payment", "remove_payment", "share", "refund", "credit"})
        # paid: no payments, admin can't delete
        self.assertEqual(A(inv("paid", paid=10000), ADMIN), {"edit", "email", "remove_payment", "share", "refund"})
        # void: only reopen (+ delete for admin)
        self.assertEqual(A(inv("void"), AD), {"reopen"})
        self.assertEqual(A(inv("void"), ADMIN), {"reopen", "delete", "share"})
        self.assertEqual(A(inv("void"), MANAGER), {"reopen", "share"})

    def test_shared_invoice_works_like_own(self):
        mine = inv("sent", owner=3)
        shared = inv("sent", owner=2, shared=[4])          # manager's invoice shared with OTHER_AD
        self.assertEqual(L.allowed_actions(shared, OTHER_AD), L.allowed_actions(mine, AD))
        self.assertTrue(L.can_view(shared, OTHER_AD))
        self.assertFalse(L.can_view(shared, AD))           # not shared with this Advertising account
        self.assertNotIn("share", L.allowed_actions(shared, OTHER_AD))
        self.assertNotIn("remove_payment", L.allowed_actions(inv("partial", paid=100, owner=2, shared=[4]), OTHER_AD))
        with self.assertRaisesRegex(L.LifecycleError, "Only Admin and Studio Manager accounts can share"):
            L.require(shared, OTHER_AD, L.SHARE)

    def test_require_gives_readable_reason(self):
        with self.assertRaisesRegex(L.LifecycleError, "can't be voided"):
            L.require(inv("partial", paid=100), ADMIN, L.VOID_IT)
        with self.assertRaisesRegex(L.LifecycleError, "can't open"):
            L.require(inv(owner=3), OTHER_AD, L.EDIT)
        with self.assertRaisesRegex(L.LifecycleError, "Only Admins can delete"):
            L.require(inv("paid", paid=10000), ADMIN, L.DELETE)
        L.require(inv("draft"), ADMIN, L.DELETE)  # allowed: no raise


class Transitions(unittest.TestCase):
    def test_send(self):
        self.assertEqual(L.after_send(inv("draft")), "sent")
        self.assertEqual(L.after_send(inv("draft", total=0)), "paid")          # $0 invoice
        self.assertEqual(L.after_send(inv("draft", paid=4000)), "partial")

    def test_void_and_reopen(self):
        self.assertEqual(L.after_void(inv("sent")), "void")
        self.assertEqual(L.after_reopen(inv("void")), "draft")

    def test_manual_payment(self):
        self.assertEqual(L.after_payment(inv("sent"), 4000), "partial")
        self.assertEqual(L.after_payment(inv("sent"), 10000), "paid")
        self.assertEqual(L.after_payment(inv("draft"), 4000), "partial")      # draft becomes sent
        self.assertEqual(L.after_payment(inv("partial", paid=4000), 6000), "paid")
        with self.assertRaisesRegex(L.LifecycleError, "more than the \\$100.00"):
            L.after_payment(inv("sent"), 10001)
        with self.assertRaisesRegex(L.LifecycleError, "more than \\$0"):
            L.after_payment(inv("sent"), 0)

    def test_payment_removed(self):
        self.assertEqual(L.after_payment_removed(inv("paid", paid=10000), 10000), "sent")
        self.assertEqual(L.after_payment_removed(inv("paid", paid=10000), 4000), "partial")

    def test_edit(self):
        self.assertEqual(L.after_edit(inv("paid", paid=10000), 15000), "partial")   # added a line
        self.assertEqual(L.after_edit(inv("partial", paid=5000), 5000), "paid")     # edited down to what was paid
        self.assertEqual(L.after_edit(inv("draft"), 0), "draft")                     # drafts stay drafts
        self.assertEqual(L.after_edit(inv("sent"), 0), "paid")                       # $0 once sent
        with self.assertRaisesRegex(L.LifecycleError, "can't be less than the \\$150.00"):
            L.after_edit(inv("partial", total=20000, paid=15000), 10000)

    def test_card_payment_always_recorded(self):
        o = L.after_card_payment(inv("sent"), 10000)
        self.assertEqual((o.applied_cents, o.extra_cents, o.status, o.needs_review), (10000, 0, "paid", False))
        # convenience fee on top, expected: not flagged
        o = L.after_card_payment(inv("sent"), 10350, fee_expected=True)
        self.assertEqual((o.applied_cents, o.extra_cents, o.needs_review), (10000, 350, False))
        # total lowered while client was paying: extra flagged
        o = L.after_card_payment(inv("sent", total=8000), 10000)
        self.assertEqual((o.applied_cents, o.extra_cents, o.status, o.needs_review), (8000, 2000, "paid", True))
        # voided while client was paying: comes back, flagged
        o = L.after_card_payment(inv("void"), 4000)
        self.assertEqual((o.status, o.needs_review), ("partial", True))
        # moved back to draft while paying: comes back as sent/partial
        self.assertEqual(L.after_card_payment(inv("draft"), 10000).status, "paid")


if __name__ == "__main__":
    unittest.main()
