# Flame Wise Tattoo Collective Invoices

Invoices the studio issues to its clients, and the payments that settle them.

## Language

**Invoice**:
A numbered request for payment from the studio to one Client, made of Line items.
_Avoid_: Bill, quote

**Client**:
The person or business an Invoice is addressed to; saved Clients form one Client list shared by every account.
_Avoid_: Customer, account

**Saved item**:
A prepared Line item (name, description, quantity, price, tax) that anyone can add to an Invoice or Monthly billing.
_Avoid_: Product, preset, quick item

**Monthly billing**:
An agreement to invoice one Client the same Line items every Billing period until it is stopped.
_Avoid_: Subscription, recurring invoice, plan

**Billing period**:
One month of Monthly billing, from its start day to the day before that day next month (e.g. Nov 15 – Dec 14); its Invoice is created, sent and emailed on the first day.
_Avoid_: Cycle, term

**Line item**:
One priced entry on an Invoice: description, quantity and unit price.
_Avoid_: Item, row

**Shipping**:
An optional part of one Invoice for products sent to the Client: method, cost, address and tracking number. One cost for the order, or a cost for each product. It's added after the discount and isn't a Line item.
_Avoid_: Delivery, freight, postage

**Payment**:
Money received against one Invoice, never more than that Invoice's Balance; a card convenience fee is noted on the Payment, not counted toward the Invoice.
_Avoid_: Transaction, deposit (a deposit is a Line item)

**Bank payment on its way**:
A bank payment a Client started through Helcim that hasn't cleared. It isn't a Payment yet, but the Client isn't asked to pay again and gets no Reminders. It ends when it clears (it becomes a Payment) or doesn't go through (the Client can pay again).
_Avoid_: Pending payment, processing

**e-Transfer on its way**:
A Client said they sent an e-Transfer ("I've sent it") that staff haven't recorded. It isn't a Payment. For 3 days the Client isn't asked to pay again and gets no Reminders. It ends when staff record it or say it hasn't arrived, when the Client takes it back, or after the 3 days.
_Avoid_: Claim, pending e-Transfer

**Reminder**:
An email sent to the Client automatically about an Invoice with a Balance, a set number of days before, on or after its due date. Never sent for a Draft, Paid or Void Invoice, or while a Bank payment is on its way.
_Avoid_: Notification, nudge, dunning, chaser

**Default reminders**:
The Reminders set in Settings (off until an Admin turns them on). Every Invoice follows them, including Monthly billing Invoices, unless it has its own.
_Avoid_: Reminder template, schedule

**Card cost**:
What card payments cost the studio, as a percentage included in every Line item's unit price. Fixed when the Invoice or Monthly billing is made. Clients see the price with it, not a separate line, and pay without it by e-Transfer. Shipping and lines at $0 or less (deposits, credits) don't include it.
_Avoid_: Markup, price increase, surcharge, card fee

**e-Transfer discount**:
What a Client saves by paying the rest of an Invoice by e-Transfer: the Card cost and the tax on it, plus an optional extra percentage off the price before tax. It settles the Invoice but isn't a Payment: no money was received for it. The tax inside it is credited in Reports on the day of the Payment; the extra percentage leaves the tax as invoiced.
_Avoid_: Cash discount, rebate, credit

**Convenience fee**:
What Helcim adds when a Client pays an Invoice online by card. Helcim keeps it, so it's noted on the Payment and never counts toward the Balance. Bank payments and e-Transfers have none.
_Avoid_: Surcharge, card fee, processing fee

**Refund**:
Money received on an Invoice given back to the Client. Recorded here; the money itself is sent in Helcim or by e-Transfer. Usually comes with a Credit note. Without one, the Client still owes it.
_Avoid_: Chargeback, reversal

**Credit note**:
A numbered document (CN-1001) that lowers what an Invoice asks for, including its share of the tax.
_Avoid_: Credit memo, adjustment

**Receipt**:
An email confirming one Payment.
_Avoid_: Confirmation

**Balance**:
What the Client still owes on an Invoice: its total minus Credit notes, its Payments (less Refunds) and any e-Transfer discount given. Staff pages say Balance; Clients see it as "Amount due" on the pay page and in emails, and "Balance due" on the invoice document.
_Avoid_: Outstanding

## Invoice status

**Draft**:
An Invoice the Client cannot open yet.
_Avoid_: Unsent

**Sent**:
An Invoice the Client can open and pay, with no Payments yet.
_Avoid_: Open, issued

**Partly paid**:
A Sent Invoice with at least one Payment and a Balance above zero.
_Avoid_: Partial

**Paid**:
A Sent Invoice with a Balance of zero, including an Invoice whose total is $0.
_Avoid_: Settled, closed

**Void**:
A cancelled Invoice with no Payments.
_Avoid_: Cancelled, deleted

**Overdue**:
A Sent or Partly paid Invoice from the day after its due date (Toronto time); a view of the status, never stored.
_Avoid_: Late

## People

**Admin**:
An account that can do everything, including settings, accounts and deleting Draft or Void Invoices.
_Avoid_: Owner, superuser

**Studio Manager**:
An account that works with every Invoice but cannot change settings, accounts or delete Invoices.
_Avoid_: Staff, manager

**Advertising**:
An account that works only with the Invoices it created or that were Shared with it, and cannot remove Payments.
_Avoid_: Artist, sales

**Shared**:
An Invoice an Admin or Studio Manager has opened to chosen Advertising accounts, who then work on it like their own.
_Avoid_: Assigned, delegated
