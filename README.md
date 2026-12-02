# Flame Wise Tattoo Collective – Invoices

Self-hosted invoice generator for the Ugreen NAS. Runs as one small container (~60 MB RAM).

- Accounts with roles: **Admin** (everything), **Studio Manager** (all invoices, no settings/accounts), **Advertising** (only invoices they created)
- Customizable: logo, accent color, business info, HST #, numbering, tax, default notes/terms, quick-add items, e-Transfer wording, email wording
- Clients get a private link to view, print/PDF and pay
- Payment: Interac e-Transfer to pay@flamewiseink.ca by default (main; can be changed per invoice), Helcim card checkout (optional)
- Card payments are confirmed with Helcim's API and marked paid automatically
- e-Transfers: record them yourself with "Record a payment"
- Shared client list: pick a client to prefill their details
- Saved items: prepared line items anyone can add (custom lines still allowed)
- e-Transfer email dropdown (default + other emails from Settings)
- Recurring billing: an invoice per billing period (every week, 2 weeks, 4 weeks, month, 3 months or year), created, marked sent and emailed automatically on the first day. It can start in the past: the billing periods that went by become drafts to check, are emailed, marked sent, or skipped
- Preview: see the email, the client's page and the PDF before saving or sending
- Reminders: emailed before, on and after the due date until it's paid. Set the default in Settings, change or remove them on any invoice
- Card payments with Helcim can be turned on or off for each invoice and each recurring billing (and the default for new ones in Settings)
- Card cost: the credit card fee as a percentage built into the invoice (default in Settings, changeable per invoice). By e-Transfer clients pay your price + tax, by card that plus the percentage
- Shipping: one cost for the order or a cost for each product, with method, address and tracking number
- Receipts emailed when a payment is recorded, and invoices attached to emails as PDFs
- Refunds and credit notes (recorded; you send the money)
- Reports: tax, received, invoiced, and who owes what
- CSV export for bookkeeping (the last columns are Shipping, e-Transfer discount, Refunded and Credit notes)
- Encrypted nightly backups to Cloudflare R2 (optional)

## How updates work

1. Code changes are pushed to `main` on GitHub.
2. GitHub Actions runs the tests, builds the image and pushes it to `ghcr.io/ar-va/flamewise-invoices`.
3. The workflow writes the new image tag into `docker-compose.yml` and commits it.
4. Portainer checks the repo every 5 minutes, sees the new commit, pulls the image and restarts the container.

If the tests fail, nothing is deployed.

## Install (about 30 minutes, once)

1. **GitHub token.** GitHub → Settings → Developer settings → Personal access tokens → Tokens (classic) → Generate. Scopes: `repo` and `read:packages`. No expiry or 1 year. Copy it.
2. **Registry in Portainer.** Portainer → Registries → Add registry → Custom registry. Name `GitHub`, URL `ghcr.io`, Authentication on, username = your GitHub username, password = the token.
3. **Stack from Git.** Portainer → Stacks → Add stack → name `invoices` → Repository.
   - Repository URL: `https://github.com/ar-va/web-invoices-flamewiseink-com`
   - Reference: `refs/heads/main`, Compose path: `docker-compose.yml`
   - Authentication on: GitHub username + the token
   - GitOps updates on → Polling → every `5m`. Turn on **Re-pull image**.
   - Environment variables: `ADMIN_EMAIL`, `ADMIN_PASSWORD`, `BASE_URL` (later: `HELCIM_API_TOKEN`, `SECURE_COOKIES`)
   - Deploy the stack.
4. **Check it runs.** Open `http://<NAS-IP>:8095` and log in.
5. **Publish it.** Cloudflare Zero Trust → Networks → Tunnels → your tunnel → Public hostname → add `invoices.flamewiseink.com` → service `http://<NAS-IP>:8095`.
6. **Lock cookies to https.** Stack → Environment variables → `SECURE_COOKIES` = `true` → Update the stack.
7. **Set up branding.** In the app: Settings → logo, HST #, quick-add items → Save. Then Accounts → add each person with the right role.

Secrets (passwords, Helcim token) live only in Portainer's environment variables, never in the repo.

## Turn on Helcim card payments

1. Helcim → All Tools → Integrations → API Access Configurations → New API Access.
2. Tick "I will use this token for a checkout integration" and enter `https://invoices.flamewiseink.com`.
3. Access: General **Read**, Settings **No Access**, Transaction Processing **Admin**. Create, copy the token.
4. In the app: Settings → Payments → paste into **Helcim API token** → Save settings. It shows **connected**.
5. Test with a $1.00 invoice to yourself, then refund it in Helcim.

## Card cost and e-Transfer

Settings → Payments → **Card cost %** → Save. Type your own prices on invoices; with 3% and 13% HST:

| | $100 item |
|---|---|
| By e-Transfer | $100.00 + HST = **$113.00** |
| By card | $113.00 + 3% = **$116.39** (the invoice shows $103.00 + HST) |
| The client saves by e-Transfer | $3.39 |

- It's in every amount you type: prices, shipping, the discount and lines below $0, so card is always 3% above e-Transfer. Record a deposit that was already paid as a payment, not as a line.
- It's fixed on each invoice and each recurring billing when they're made. If some drafts or recurring billings have none, Settings → Payments lists them with a button that adds it. Sent invoices never change.
- When you record an e-Transfer of the lower amount, the invoice is settled; the CSV shows the discount separately from what was paid.
- Quote clients the card price, and don't use it together with Helcim's convenience fee.
- **Extra e-Transfer discount %** (same place) takes a further percentage off the price before tax; the tax stays as invoiced.

## Charge the card fee to clients

1. Helcim → All Tools → Settings → Payments: turn on **Online Fee Saver**. Under ACH Bank Payment Settings, set invoicing to **Credit Card and ACH Payment**.
2. In the app: Settings → Payments → tick **Pass Helcim's convenience fee to the client** → Save settings.
3. **Check with Helcim** at the bottom of Settings. Nothing is charged.
4. After the first real card payment, compare it with Helcim: the payment on the invoice should say "incl. $… convenience fee".

Checkout never opens without the fee. If Helcim refuses it, or a card payment arrives without it, the invoice's activity and Settings say so and Admins are emailed (at most once a day). Keep digital wallets off: Helcim doesn't charge the fee on them.

## Turn on email sending

Settings → **Email sending** → fill in the server, port, security, username, password and "Send as" → Save settings → **Send test**.
For SiteGround: server from Site Tools → Email → Accounts → Mail Configuration → Manual Settings, port 465, SSL.

These are saved with your invoices (in the data volume), so redeploys don't touch them. `HELCIM_API_TOKEN` / `SMTP_*` in Portainer still work and override the Settings page if set.

## Daily use

1. **+ New invoice** → pick client (past clients autofill) → add lines (or quick-add buttons) → Create.
2. **Mark as sent** → Copy link / Open in email app / Email (if SMTP is set).
3. e-Transfer arrives → open the invoice → **Record a payment** → method e-Transfer → Save.
4. Card payments record themselves.

Statuses: Draft (client can't open the link yet) → Sent → Partly paid → Paid. Overdue = sent and past due. Void = cancelled.

## Receipts, refunds and reports

- **Receipts:** Settings → Receipts. On by default once email sending is set up. Untick the box on a single payment to leave it out. Receipts more than 2 days late aren't sent.
- **Refund or credit:** on the invoice page (Admin, Studio Manager). A refund records money given back; send the money itself in Helcim or by e-Transfer. Unless the client still owes it, a credit note is made with its share of the tax. Only Admins can remove one entered by mistake.
- **Reports:** Admin and Studio Manager. Tax is counted on the invoice date, less credit notes. Check with your accountant before filing.

## Reminders

Settings → **Reminders**: pick the days, check the two messages, tick **Email clients these reminders by default** and save. They're off until you do.

- On any invoice (new or Edit → **Reminders**): use the default, choose its own, or none. The invoice page lists which were sent and which are planned.
- Sent between 9 am and 8 pm Toronto time. Each goes out once. If the email fails it's tried 3 times, an hour or more apart.
- Not sent for draft, paid or void invoices, without a client email, while a bank payment is on its way, or for days up to the day the invoice was sent.
- e-Transfers: record them when they arrive, otherwise the client can get a reminder for something already paid.

## Bank payments on their way

A bank payment can take a few business days to clear. Meanwhile the client page doesn't ask for the money again and no reminders go out. The app asks Helcim every hour and records the payment once Helcim approves it. You can also settle it yourself on the invoice page after checking Helcim.

## Backups

Everything lives in the Docker volume `invoices_invoices_data` (Portainer → Volumes). On disk: `/volume1/@docker/volumes/invoices_invoices_data/_data` (`invoices.db` + `uploads/`).

Every night at 3:00 (Toronto) the app copies the database and uploads, encrypts them, test-restores the copy and uploads it to a private Cloudflare R2 bucket. If a try fails it tries again every hour. If there has been no good backup for over a day, it emails the Admins (needs email sending set up). Settings → **Backups** shows how it's going and has **Back up now**.

### Turn on nightly backups (once)

1. **Bucket.** Sign in with `cf auth login`, then create a private bucket. Backups can't be changed or deleted for 30 days, and are removed after a year:
   ```bash
   cf r2 buckets create --name flamewise-invoices-backups --location-hint enam
   cf r2 buckets locks update flamewise-invoices-backups --rules '[{"id":"keep-30-days","enabled":true,"prefix":"nightly/","condition":{"type":"Age","maxAgeSeconds":2592000}}]'
   cf r2 buckets lifecycle update flamewise-invoices-backups --rules '[{"id":"delete-after-1-year","enabled":true,"conditions":{"prefix":"nightly/"},"deleteObjectsTransition":{"condition":{"type":"Age","maxAge":31536000}}}]'
   ```
   Leave public access off.
2. **Token.** Cloudflare dashboard → R2 → Account Details → API Tokens → Manage → Create Account API token. Permission **Object Read & Write**, only the bucket `flamewise-invoices-backups`. Copy the Access Key ID, Secret Access Key and endpoint.
3. **Passphrase.** Run `openssl rand -base64 32` and save the result in a password manager **first**. Without it the backups can't be opened by anyone, so the NAS must not be the only place it's kept.
4. **Portainer.** Stack `invoices` → Environment variables → add these → Update the stack:
   - `BACKUP_R2_ENDPOINT` = `https://<account id>.r2.cloudflarestorage.com`
   - `BACKUP_R2_BUCKET` = `flamewise-invoices-backups`
   - `BACKUP_R2_ACCESS_KEY_ID`, `BACKUP_R2_SECRET_ACCESS_KEY`
   - `BACKUP_PASSPHRASE`
5. **Check.** The first backup runs within about 10 minutes. Settings → Backups should say **working**. Then do the first two restore steps below once, to see that it opens.

Changing the passphrase later only affects new backups: keep the old one for as long as the old backups exist.

### Restore

1. Portainer → Containers → invoices → Console:
   ```bash
   python backup.py list
   python backup.py restore latest /data/restored
   ```
   Instead of `latest` you can give a name from the list, or a `.fwbk` file downloaded from the Cloudflare dashboard. This only writes to the new folder; live data isn't touched.
2. Check the counts it prints.
3. To go live with it: stop the container, then on the NAS (SSH, as root with `sudo -i`):
   ```bash
   cd /volume1/@docker/volumes/invoices_invoices_data/_data
   mkdir before-restore && mv invoices.db* uploads before-restore/
   mv restored/invoices.db . && { mv restored/uploads . 2>/dev/null || mkdir uploads; }
   ```
4. Start the container and check the app. Then delete `restored` and `before-restore`.

If the NAS is lost: install on the new one (above) with the same `BACKUP_…` values, then restore. A new, empty install doesn't back itself up, so `latest` is still the real one until an invoice is created.

### Copy the database by hand

Console: `python backup.py copy /data/backup-$(date +%F).db`. Don't use `cp` on `invoices.db` while the app runs: the newest changes can still be in `invoices.db-wal`.

## Optional extra protection

Cloudflare Zero Trust → Access → Applications → protect `invoices.flamewiseink.com` for staff only, and add a bypass policy for paths `/i/*`, `/static/*`, `/uploads/*` so clients can still open and pay invoices.

## Updating

Push to `main`. Within about 10 minutes the new version is live. Data is kept in the volume.

To force it right away: Portainer → Stacks → invoices → Pull and redeploy.
To roll back: revert the last "Deploy ..." commit on GitHub.

## Files

- `app/app.py` – the application (pages, saving, Helcim)
- `app/lifecycle.py` – every invoice status, balance and permission rule, in one place
- `app/billing.py` – how often recurring billing repeats and its billing period dates
- `app/backup.py` – nightly encrypted backups and restore
- `app/colors.py` – readable version of the accent colour
- `app/reminders.py` – reminder rules
- `app/pdf.py`, `app/fonts/` – PDFs and their fonts (Montserrat, Open Sans, DejaVu Sans; licences in the folder)
- `app/static/fonts/` – Montserrat and Open Sans for the web (licences in the folder)
- `app/reports.py` – report periods
- `app/gunicorn.conf.py` – starts the scheduler: recurring billing, bank payments, receipts, reminders, backups (every 10 minutes, one process)
- `GLOSSARY.md` – what each invoice term and status means
- `app/templates/` – pages (`_doc.html` is the invoice layout itself)
- `app/static/` – styles and scripts
- `app/Dockerfile` – image recipe
- `docker-compose.yml` – Portainer stack (image tag set by GitHub Actions)
- `.github/workflows/build.yml` – test, build, deploy
- `tests/test_lifecycle.py` – rule-by-rule tests for `lifecycle.py`
- `tests/test_billing.py` – billing period date tests
- `tests/test_backup.py` – backup, encryption, restore and schedule tests
- `tests/test_reminders.py` – reminder rule tests
- `tests/test_reports.py` – report period tests
- `tests/test_app.py` – end-to-end tests through the real pages
