# Flame Wise Tattoo Collective – Invoices

Self-hosted invoice app for Flame Wise Tattoo Collective (Toronto tattoo studio).
Flask + SQLite, runs on a Ugreen NAS via Portainer, public at https://invoices.flamewiseink.com (Cloudflare Tunnel).

## Rules for working in this repo

- Commits are authored as `ARVA <github@ar-va.com>`. Never add `Co-Authored-By` or any Claude/AI attribution lines to commits or PR text.
- Push to `main` deploys to production automatically (see "How updates ship"). Run all tests before pushing.
- Never commit secrets. Passwords, the Helcim token and SMTP settings live in the app's Settings page (stored in the database on the NAS) or in Portainer environment variables.
- Customer-facing copy says "Flame Wise Tattoo Collective", never "Flame Wise Ink".
- Use the words in `GLOSSARY.md` (Invoice, Client, Shipping, Card cost, Card payments, e-Transfer discount, Payment, Refund, Credit note, Receipt, Bank payment on its way, e-Transfer on its way, Balance, Reminder, Recurring billing, Billing period, Preview, Shared, Saved item, roles).
- Tests must not depend on today's date (use `A.today()` / `A.now_iso()` in `tests/test_app.py`).
- The Dockerfile copies `app/*.py`; any new Python module must live in `app/`.
- Card-payment routes (`/i/<token>/helcim/*`) must always answer JSON and never use HTTP 502/504 (Cloudflare replaces those with its own page).

## Run the tests

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r app/requirements.txt
python -I -m unittest discover -s tests -p "test_lifecycle.py"
python -I -m unittest discover -s tests -p "test_billing.py"
python -I -m unittest discover -s tests -p "test_backup.py"
python -I -m unittest discover -s tests -p "test_reminders.py"
python -I -m unittest discover -s tests -p "test_reports.py"
python -I -m unittest discover -s tests -p "test_addresses.py"
python -I tests/test_app.py "$PWD/app" "$(mktemp -d)"
```

`test_app.py` is an end-to-end script (Flask test client, Helcim and SMTP mocked). Each section prints `... PASSED`.

## Run it locally

```bash
source .venv/bin/activate
cd app && DATA_DIR=/tmp/invoices-dev ADMIN_EMAIL=me@example.com ADMIN_PASSWORD=dev-password-1 FLASK_DEBUG=1 python app.py
```

Open http://127.0.0.1:8000.

## How updates ship

1. Push to `main`.
2. GitHub Actions (`.github/workflows/build.yml`): unit + end-to-end tests → build the image → start it and check `/healthz` → push `ghcr.io/ar-va/flamewise-invoices:<sha>` → commit "Deploy <sha>" that updates the `image:` line in `docker-compose.yml`.
3. Portainer (stack `invoices`, Git source, polling every 5 minutes) pulls the new image. The running version shows at the bottom of the account menu and at `/version`.

Only changes under `app/`, `tests/` or the workflow trigger a build. Roll back by reverting the latest "Deploy …" commit.

## Code map

- `app/app.py` – routes, saving, Helcim (card + bank via HelcimPay.js), email, clients, saved items, recurring billing, sharing, settings.
- `app/lifecycle.py` – every invoice status, balance and permission rule (pure functions; tests in `tests/test_lifecycle.py`).
- `app/billing.py` – how often Recurring billing repeats and its period dates (pure; tests in `tests/test_billing.py`). Always go through `B.Schedule.from_row(r)`; `recurring.repeat` NULL is every month, `anchor_day` is only kept for older versions. Periods that went by are billed only by `_bill_past()`, in the same transaction that saves the schedule, and only when the form asked for it (`past`); the scheduler never goes back. `send_drafts()` claims each draft before emailing.
- Preview: `never_saved()` gives a connection whose changes are thrown away; inside it the normal saving code runs and `as_sent()` renders the real email and client page. The dialog is `_preview.html` + `initPreview()`; its frame runs no scripts. Dialogs go in `{% block dialogs %}` (after `main`, so they don't count as the page's filled button).
- `app/backup.py` – nightly encrypted backups to R2, schedule rules, restore command (no Flask; tests in `tests/test_backup.py`). `BACKUP_…` values come only from Portainer, never the database. Keep old backups readable: never change the `FWBK1` format, add a new one.
- `app/addresses.py` – which address fields each country has, their names and order, postal code rules, and how an address is written (pure; tests in `tests/test_addresses.py`). `clients.address` / `invoices.client_address` are the text that's printed; `address_parts` / `client_address_parts` (and `ship_to_parts` for `ship_to`) its fields as JSON (NULL: text only, `AD.load()` makes a best guess to fill the form). `address_from()` keeps the text exactly when nobody changed the address.
- `app/reminders.py` – which Reminders an invoice gets and when (pure; tests in `tests/test_reminders.py`). `invoices.reminders` is NULL when it follows Settings, otherwise its own list (empty = none). `run_reminders()` in `app.py` claims each one in `reminders_sent` before emailing, so it can't go out twice.
- Bank payments on their way are in `pending_bank` (`app.py`): check `bank_pending()` before asking a client for money. e-Transfers on their way are in `etransfer_sent`: `etransfer_on_way()` while it's recent (no asking, no Reminders), `etransfer_said()` for staff until it's answered. `L.client_should_pay()` covers both.
- Reminding every late client (`remind_late`): each is claimed in `hand_reminders` before emailing, so it can't go out twice in a day.
- Settings: one form, one section shown at a time by `app.js`; saving saves every section. A new card needs `data-section`.
- Colors: only in the list at the top of `style.css` (a test checks). Breakpoints are in em, so they follow the reader's text size.
- Buttons that take a moment: `data-busy="Sending…"` on the submit button.
- Totals: use `invoice_totals()` for invoices (includes shipping), `compute_totals()` only for recurring billing, which has none.
- Balance: always `L.balance()` (total − credit notes − (payments − refunds) − `credit_cents`, the e-Transfer discount given); `OWED_SQL` is the same sum in SQL. `etransfer_offer(inv)` gives what an e-Transfer would cost. Never store a discount as a payment.
- Card cost: `raised()` in `app.py`, the same sum in `recalc()` in `app.js`, on every amount typed (prices, shipping, discount, lines below $0): by card it's always the e-Transfer amount plus the same percentage. `items.base_cents` is what staff typed (NULL: same as `unit_cents`), `items.unit_cents` what the client sees; likewise `ship_base_cents` and `discount_base_cents` (`base_of()`); forms always show the base, so it's never added twice. `recurring.discount_cents` is the base. `add_card_cost()` (Settings) puts it on drafts and Recurring billing without it, never on sent invoices. `recurring_items.unit_cents` is the base and `plan_items()` adds it. Fixed on each invoice (`card_cost`) and each recurring billing. `etransfer_offer()` takes it off again, tax included; `payments.discount_tax_cents` is the tax part, credited in Reports. Don't combine it with `helcim_fee`: card clients would pay both.
- Browser tab icon: always the regular two-color mark on a white background (`app/static/icons/`), never recolored or cropped. `/favicon.ico` covers tabs that aren't pages (PDFs).
- Logo files: `app/static/logo/` (`mark.svg`, `flame-wise.svg` with its text as outlines, `share.png` for link previews). The log-in page, client page and link preview use these; the header, invoice, PDF and emails use the logo uploaded in Settings. Link previews (`og:` tags in `base.html`) never name a client, number or amount.
- Client page: the invoice is open in the HTML, phones fold it, printing opens it. The check mark on the Paid page plays once (`?paid=1`, removed from the address by `app.js`). Copy buttons copy `data-value` (the amount without `$`).
- Sizes: 9 text sizes (.75 to 2rem) and 3 corners (6 code and focus, 10 controls, 14 cards; pills 999). Tests check both.
- Invoice page order: next step, the invoice (folded on phones), everything else. Less-used parts are folded (`details.more`). On the client page the payment instructions show in the panel; `.howto` in the invoice is for print and PDF only.
- "Opened by client": `fetched_by_machine()` leaves out link previews, scanners and prefetches.
- Fonts: Montserrat for titles and headline amounts, Open Sans for text (`--font-title`, `--font-text`). Bundled in `app/static/fonts/` (web) and `app/fonts/` (PDF). Never load fonts from a third party.
- Look: white and flat color. No gradients, no glows, no dark panels, no shadows: borders do the work (`--line` for cards, the darker `--field` for what floats: menus, toasts, save bar, client list). The logo is always the regular two-color one, whole, in its original layout, and never animated.
- Motion: opacity and transform only, under 300ms, `--ease-out`, never from `scale(0)`. Buttons shrink to .97 while pressed. Menus and sections ease in when opened with a pointer (`move()` in `app.js`), never from the keyboard. Hover colors only inside `@media (hover: hover) and (pointer: fine)`. Reduced motion: nothing moves, colors and fades stay. No motion on tabs, the client list, page changes or the logo.
- Interface: 44px controls, 4.5:1 text, a label on every field, one primary (filled) button per page's content ("+ New" turns outlined by itself when there is one), errors through `flash(..., "error")` with a prefix in `ERROR_FIELDS`. Tables that become cards on phones use `class="list cards"` and `data-label`.
- Card payments per invoice: `card_payments` on `invoices` and `recurring` (0 is off, NULL on). Anything that offers Helcim to a client asks `card_ready(inv)`, never `helcim_ready()` alone; confirming a payment never asks (a checkout that was open still counts). Off means Card cost 0, so the e-Transfer amount never changes; `invoice_card()` reprices only while nothing was paid (`card_switch()`), and `card_cost_was` brings the Card cost back.
- Card fee: `FEE_SAVER` in `app.py`. When `helcim_fee` is on, checkout must never open without it. `helcim_sessions.fee` says whether a checkout had it. Helcim's bank lookups are wrapped and use number codes: go through `helcim_get_transaction(ach=True)`.
- `app/pdf.py` – invoice and credit note PDFs (no Flask, fonts in `app/fonts/`). `app/reports.py` – report periods and age groups (pure; tests in `tests/test_reports.py`).
- Receipts: payments are marked `receipt='due'`, `run_receipts()` claims and emails them (`_kick` runs it at once, the scheduler as a fallback).
- Toasts: `flash(..., "ok")` becomes a toast, `"error"` never does. `Toasts` in `app.js` measures the page and never covers anything in `NEXT`; mark other next steps with `data-next`.
- `app/colors.py` – darkens the accent colour where it carries small text (pure). Use `--accent` for lines and large titles, `--accent-strong` for buttons, links and small text.
- `app/gunicorn.conf.py` – starts the scheduler: recurring billing, bank payment checks, receipts, Reminders, backups (in that order, every 10 minutes, one process via a file lock).
- `app/templates/` – pages; `_doc.html` is the printable invoice; `email_invoice.html/.txt` are the client emails.
- `app/static/` – `style.css`, `app.js` (bump `?v=` in `base.html` when changing them).

## Roles

- Admin: everything; deletes only Draft or Void invoices.
- Studio Manager (`manager`): all invoices, recurring billing, clients, sharing, removing payments; no settings or accounts.
- Advertising (`advertising`): own invoices, invoices shared with them, own recurring billing; can't remove payments or delete.
