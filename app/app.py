"""Flame Wise Tattoo Collective - self-hosted invoice generator.

Flask + SQLite. Multi-user (admin / studio manager / advertising), customizable branding and
templates, Interac e-Transfer instructions, optional Helcim card payments via
HelcimPay.js.
"""
import csv
import hashlib
import hmac
import io
import json
import logging
import os
import re
import secrets
import smtplib
import sqlite3
import time
from collections import defaultdict
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from functools import wraps
from zoneinfo import ZoneInfo

import requests
from flask import (Flask, Response, abort, flash, g, jsonify, redirect,
                   render_template, request, send_from_directory, session,
                   url_for)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

import addresses as AD
import backup as K
import billing as B
import colors as C
import lifecycle as L
import pdf as PDF
import reminders as R
import reports as RP

# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------
DATA_DIR = os.environ.get("DATA_DIR", "/data")
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
DB_PATH = os.path.join(DATA_DIR, "invoices.db")
os.makedirs(UPLOAD_DIR, exist_ok=True)

HELCIM_API = os.environ.get("HELCIM_API_URL", "https://api.helcim.com/v2").rstrip("/")
BASE_URL = os.environ.get("BASE_URL", "").rstrip("/")

ROLES = {
    "admin": ("Admin", "everything, including settings and accounts"),
    "manager": ("Studio Manager", "all invoices, no settings or accounts"),
    "advertising": ("Advertising", "invoices they created or that were shared with them"),
}
SEE_ALL_ROLES = L.SEES_ALL_ROLES
OLD_ROLE_NAMES = {"staff": "manager", "artist": "advertising"}
STATUSES = [L.DRAFT, L.SENT, L.PARTIAL, L.PAID, L.VOID]
PAY_METHODS = ["e-Transfer", "Helcim (card)", "Helcim (bank)", "Cash", "Debit/Credit (terminal)", "Other"]

log = logging.getLogger("invoices")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def _secret_key():
    env = os.environ.get("SECRET_KEY", "").strip()
    if env:
        return env
    path = os.path.join(DATA_DIR, "secret_key")
    if not os.path.exists(path):
        with open(path, "w") as f:
            f.write(secrets.token_hex(32))
        os.chmod(path, 0o600)
    with open(path) as f:
        return f.read().strip()


app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.config.update(
    SECRET_KEY=_secret_key(),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("SECURE_COOKIES", "false").lower() == "true",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    MAX_CONTENT_LENGTH=5 * 1024 * 1024,
)

DEFAULTS = {
    "business_name": "Flame Wise Tattoo Collective",
    "business_address": "219 Dufferin St, Unit 206B\nToronto, ON M6V 0B2",
    "business_email": "team@flamewise.ca",
    "business_phone": "",
    "business_website": "",
    "tax_number_label": "HST #",
    "tax_number": "",
    "logo": "",
    "accent_color": "#df620c",
    "invoice_title": "Invoice",
    "invoice_prefix": "FW-",
    "next_number": "1001",
    "default_due_days": "14",
    "tax_name": "HST",
    "tax_rate": "13",
    "currency": "CAD",
    "show_artist": "1",
    "creator_label": "Prepared by",
    "default_notes": "Thank you for choosing Flame Wise Tattoo Collective!",
    "default_terms": "",
    "quick_items": "",
    "etransfer_enabled": "1",
    "etransfer_discount": "0",
    "card_cost": "0",
    "etransfer_email": "pay@flamewiseink.ca",
    "smtp_host": "",
    "smtp_port": "465",
    "smtp_security": "ssl",
    "smtp_user": "",
    "smtp_from": "",
    "etransfer_emails": "",
    "etransfer_instructions": (
        "Send an Interac e-Transfer for {amount} to {email}.\n"
        "Put invoice number {number} in the message so we can match your payment."
    ),
    "helcim_enabled": "1",
    "helcim_default": "1",           # Card payments on new invoices and recurring billing
    "helcim_fee": "0",
    "email_subject": "Invoice {number} from {business}",
    "email_body": (
        "Hi {client},\n\n"
        "Here is invoice {number} from {business} for {amount}, due {due_date}. "
        "The details are below.\n\n"
        "Thank you,\n{business}"
    ),
    "attach_pdf": "1",
    "receipts_enabled": "1",
    "receipt_subject": "Receipt for invoice {number}",
    "receipt_body": (
        "Hi {client},\n\n"
        "Thank you. We received your payment of {payment} for invoice {number}.\n\n"
        "{business}"
    ),
    "credit_subject": "Credit note {credit_number} for invoice {number}",
    "credit_body": (
        "Hi {client},\n\n"
        "{credit_sentence}\n\n"
        "The credit note is attached for your records.\n\n"
        "{business}"
    ),
    "next_credit_number": "1001",
    "reminders_enabled": "0",
    "reminders_default": R.dump(R.DEFAULT),
    "reminder_subject": "Reminder: invoice {number} is due {due_date}",
    "reminder_body": (
        "Hi {client},\n\n"
        "This is a reminder that invoice {number} from {business} for {balance} is due {due_date}.\n\n"
        "If you've already sent your payment, thank you. You can ignore this email.\n\n"
        "{business}"
    ),
    "overdue_subject": "Invoice {number} was due {due_date}",
    "overdue_body": (
        "Hi {client},\n\n"
        "Invoice {number} from {business} was due {due_date}, and {balance} is still unpaid.\n\n"
        "If you've already sent your payment, thank you. You can ignore this email. "
        "If something isn't right, reply and we'll sort it out.\n\n"
        "{business}"
    ),
}

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL COLLATE NOCASE, name TEXT NOT NULL,
  password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'advertising', active INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS invoices(
  id INTEGER PRIMARY KEY, number TEXT UNIQUE NOT NULL, token TEXT UNIQUE NOT NULL,
  status TEXT NOT NULL DEFAULT 'draft',
  client_name TEXT NOT NULL, client_email TEXT, client_phone TEXT, client_address TEXT,
  issue_date TEXT NOT NULL, due_date TEXT NOT NULL,
  tax_name TEXT, tax_rate TEXT NOT NULL DEFAULT '0', discount_cents INTEGER NOT NULL DEFAULT 0,
  notes TEXT, terms TEXT,
  subtotal_cents INTEGER NOT NULL DEFAULT 0, tax_cents INTEGER NOT NULL DEFAULT 0,
  total_cents INTEGER NOT NULL DEFAULT 0, paid_cents INTEGER NOT NULL DEFAULT 0,
  created_by INTEGER REFERENCES users(id), created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  sent_at TEXT, viewed_at TEXT, paid_at TEXT);
CREATE TABLE IF NOT EXISTS items(
  id INTEGER PRIMARY KEY, invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
  position INTEGER NOT NULL, description TEXT NOT NULL, qty TEXT NOT NULL,
  unit_cents INTEGER NOT NULL, taxable INTEGER NOT NULL DEFAULT 1, amount_cents INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS payments(
  id INTEGER PRIMARY KEY, invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
  method TEXT NOT NULL, amount_cents INTEGER NOT NULL, paid_on TEXT NOT NULL, reference TEXT,
  helcim_transaction_id TEXT UNIQUE, note TEXT, created_by INTEGER, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS helcim_sessions(
  id INTEGER PRIMARY KEY, invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
  checkout_token TEXT UNIQUE NOT NULL, secret_token TEXT NOT NULL, amount_cents INTEGER NOT NULL,
  created_at TEXT NOT NULL, used INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY, invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
  at TEXT NOT NULL, text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS clients(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT, phone TEXT, address TEXT, notes TEXT,
  created_by INTEGER, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS idx_clients_name ON clients(name COLLATE NOCASE);
CREATE TABLE IF NOT EXISTS catalog(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL, qty TEXT NOT NULL DEFAULT '1',
  unit_cents INTEGER NOT NULL DEFAULT 0, taxable INTEGER NOT NULL DEFAULT 1,
  created_by INTEGER, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS recurring(
  id INTEGER PRIMARY KEY, client_id INTEGER NOT NULL REFERENCES clients(id),
  start_date TEXT NOT NULL, anchor_day INTEGER NOT NULL, next_period_start TEXT NOT NULL, stop_after TEXT,
  status TEXT NOT NULL DEFAULT 'active',
  tax_name TEXT, tax_rate TEXT NOT NULL DEFAULT '0', discount_cents INTEGER NOT NULL DEFAULT 0,
  notes TEXT, terms TEXT, etransfer_email TEXT,
  created_by INTEGER NOT NULL REFERENCES users(id), created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS recurring_items(
  id INTEGER PRIMARY KEY, recurring_id INTEGER NOT NULL REFERENCES recurring(id) ON DELETE CASCADE,
  position INTEGER NOT NULL, description TEXT NOT NULL, qty TEXT NOT NULL,
  unit_cents INTEGER NOT NULL, taxable INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS invoice_shares(
  invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
  user_id INTEGER NOT NULL REFERENCES users(id), shared_by INTEGER, created_at TEXT NOT NULL,
  PRIMARY KEY(invoice_id, user_id));
CREATE TABLE IF NOT EXISTS pending_bank(
  id INTEGER PRIMARY KEY, invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
  helcim_transaction_id TEXT UNIQUE NOT NULL, amount_cents INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL, checked_at TEXT, resolved_at TEXT);
CREATE TABLE IF NOT EXISTS etransfer_sent(
  id INTEGER PRIMARY KEY, invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
  amount_cents INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'open', at TEXT NOT NULL, resolved_at TEXT,
  notified INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS idx_etransfer_inv ON etransfer_sent(invoice_id);
CREATE TABLE IF NOT EXISTS hand_reminders(
  invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE, day TEXT NOT NULL, PRIMARY KEY(invoice_id, day));
CREATE TABLE IF NOT EXISTS reminders_sent(
  id INTEGER PRIMARY KEY, invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
  offset_days INTEGER NOT NULL, due_date TEXT NOT NULL, outcome TEXT NOT NULL, tries INTEGER NOT NULL DEFAULT 1,
  at TEXT NOT NULL, UNIQUE(invoice_id, offset_days, due_date));
CREATE TABLE IF NOT EXISTS credit_notes(
  id INTEGER PRIMARY KEY, number TEXT UNIQUE NOT NULL, invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
  issued_on TEXT NOT NULL, reason TEXT NOT NULL, amount_cents INTEGER NOT NULL, tax_cents INTEGER NOT NULL,
  created_by INTEGER, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS refunds(
  id INTEGER PRIMARY KEY, invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
  amount_cents INTEGER NOT NULL, method TEXT NOT NULL, refunded_on TEXT NOT NULL, reason TEXT NOT NULL, reference TEXT,
  discount_back_cents INTEGER NOT NULL DEFAULT 0, credit_note_id INTEGER REFERENCES credit_notes(id),
  created_by INTEGER, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_credit_inv ON credit_notes(invoice_id);
CREATE INDEX IF NOT EXISTS idx_refund_inv ON refunds(invoice_id);
CREATE INDEX IF NOT EXISTS idx_pending_inv ON pending_bank(invoice_id);
CREATE INDEX IF NOT EXISTS idx_shares_user ON invoice_shares(user_id);
CREATE INDEX IF NOT EXISTS idx_items_inv ON items(invoice_id);
CREATE INDEX IF NOT EXISTS idx_pay_inv ON payments(invoice_id);
"""


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _seed_once(con):
    """One-time moves: past invoice clients -> client list, Settings quick items -> saved items."""
    done = {r[0] for r in con.execute("SELECT key FROM settings WHERE key LIKE 'seeded_%'")}
    ts = now_iso()
    if "seeded_clients" not in done:
        con.execute("""INSERT OR IGNORE INTO clients(name,email,phone,address,created_by,created_at,updated_at)
                       SELECT client_name, client_email, client_phone, client_address, created_by, ?, ?
                       FROM invoices WHERE id IN (SELECT MAX(id) FROM invoices GROUP BY lower(client_name))""",
                    (ts, ts))
        con.execute("UPDATE invoices SET client_id=(SELECT id FROM clients c WHERE c.name=invoices.client_name "
                    "COLLATE NOCASE) WHERE client_id IS NULL")
        con.execute("INSERT INTO settings(key,value) VALUES('seeded_clients','1')")
    if "seeded_catalog" not in done:
        row = con.execute("SELECT value FROM settings WHERE key='quick_items'").fetchone()
        for line in (row[0] if row else "").splitlines():
            if "|" in line:
                d, price = (part.strip() for part in line.rsplit("|", 1))
                try:
                    cents = to_cents(price)
                except ValueError:
                    cents = 0
                if d:
                    con.execute("INSERT INTO catalog(name,description,unit_cents,created_at,updated_at) "
                                "VALUES(?,?,?,?,?)", (d, d, cents, ts, ts))
        con.execute("INSERT INTO settings(key,value) VALUES('seeded_catalog','1')")


def _set_prices_once(con, new):
    """Dec 2026: start with a 3% Card cost, left out of the e-Transfer price. Once, on the studio's own database; Settings
    decides after. Not while card clients already pay Helcim's convenience fee: they would pay both."""
    have = dict(con.execute("SELECT key, value FROM settings WHERE key IN ('prices_2026_12', 'helcim_fee')"))
    if "prices_2026_12" in have:
        return
    done = "new" if new else ("skipped" if have.get("helcim_fee") == "1" else "set")
    if done == "set":
        con.executemany("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
                        [("card_cost", "3"), ("etransfer_discount", "0")])
    elif done == "skipped":
        log.warning("Card cost not set: the convenience fee is on.")
    con.execute("INSERT INTO settings(key,value) VALUES('prices_2026_12',?)", (done,))


def bootstrap():
    con = sqlite3.connect(DB_PATH)
    con.executescript(SCHEMA)
    cols = {r[1] for r in con.execute("PRAGMA table_info(invoices)")}
    for col in ("etransfer_email TEXT", "client_id INTEGER", "recurring_id INTEGER", "period_start TEXT",
                "reminders TEXT", "ship INTEGER NOT NULL DEFAULT 0", "ship_method TEXT",
                "ship_cents INTEGER NOT NULL DEFAULT 0", "ship_taxable INTEGER NOT NULL DEFAULT 1", "ship_to TEXT",
                "ship_tracking TEXT", "ship_mode TEXT", "etransfer_discount TEXT", "card_cost TEXT", "client_address_parts TEXT", "ship_to_parts TEXT",
                "credit_cents INTEGER NOT NULL DEFAULT 0", "refunded_cents INTEGER NOT NULL DEFAULT 0",
                "credited_cents INTEGER NOT NULL DEFAULT 0"):
        if col.split()[0] not in cols:
            con.execute(f"ALTER TABLE invoices ADD COLUMN {col}")
    for table, name, col in (("items", "ship_cents", "INTEGER NOT NULL DEFAULT 0"),
                             ("catalog", "ship_cents", "INTEGER NOT NULL DEFAULT 0"),
                             ("clients", "address_parts", "TEXT"),        # its fields (addresses.py); NULL: only the text in address
                             ("items", "base_cents", "INTEGER"),          # the price before the Card cost; NULL: the same
                             ("items", "ship_base_cents", "INTEGER"), ("invoices", "ship_base_cents", "INTEGER"),          # likewise
                             ("invoices", "discount_base_cents", "INTEGER"),
                             ("invoices", "card_payments", "INTEGER"), ("recurring", "card_payments", "INTEGER"),          # 0: off for this one; NULL: on
                             ("invoices", "card_cost_was", "TEXT"),          # the Card cost it had when Card payments were turned off
                             ("payments", "discount_cents", "INTEGER NOT NULL DEFAULT 0"), ("payments", "receipt", "TEXT"),
                             ("payments", "discount_tax_cents", "INTEGER NOT NULL DEFAULT 0"),          # the tax inside the discount
                             ("refunds", "discount_back_tax_cents", "INTEGER NOT NULL DEFAULT 0")):
        if name not in {r[1] for r in con.execute(f"PRAGMA table_info({table})")}:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {col}")
    if "card_cost" not in {r[1] for r in con.execute("PRAGMA table_info(recurring)")}:
        # Recurring billing already agreed with clients keeps its prices and the discount it had
        con.execute("ALTER TABLE recurring ADD COLUMN card_cost TEXT")
        con.execute("ALTER TABLE recurring ADD COLUMN etransfer_discount TEXT")
        row = con.execute("SELECT value FROM settings WHERE key='etransfer_discount'").fetchone()
        con.execute("UPDATE recurring SET card_cost='0', etransfer_discount=?", (row[0] if row else "0",))
    if "repeat" not in {r[1] for r in con.execute("PRAGMA table_info(recurring)")}:
        con.execute("ALTER TABLE recurring ADD COLUMN repeat TEXT")            # how often (billing.REPEATS); NULL: every month
    if "fee" not in {r[1] for r in con.execute("PRAGMA table_info(helcim_sessions)")}:
        con.execute("ALTER TABLE helcim_sessions ADD COLUMN fee INTEGER")      # NULL: opened before this was recorded
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_inv_period ON invoices(recurring_id, period_start) "
                "WHERE recurring_id IS NOT NULL")
    _seed_once(con)
    for old, new in OLD_ROLE_NAMES.items():
        con.execute("UPDATE users SET role=? WHERE role=?", (new, old))
    count = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    _set_prices_once(con, new=count == 0)
    if count == 0:
        email = os.environ.get("ADMIN_EMAIL", "").strip()
        pw = os.environ.get("ADMIN_PASSWORD", "")
        if email and pw:
            con.execute(
                "INSERT INTO users(email,name,password_hash,role,created_at) VALUES(?,?,?,?,?)",
                (email, os.environ.get("ADMIN_NAME", "Admin"), generate_password_hash(pw), "admin", now_iso()),
            )
            log.info("Created first admin account %s", email)
        else:
            log.warning("No accounts exist. Set ADMIN_EMAIL and ADMIN_PASSWORD and restart.")
    con.commit()
    con.close()


# --------------------------------------------------------------------------
# DB helpers
# --------------------------------------------------------------------------


def db():
    if "db" not in g:
        con = sqlite3.connect(DB_PATH, timeout=15)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        g.db = con
    return g.db


@app.teardown_appcontext
def _close_db(_exc):
    con = g.pop("db", None)
    if con is not None:
        con.close()


class _NeverSaved(sqlite3.Connection):
    """Changes made through it are seen by it alone, then thrown away."""

    def commit(self):
        pass

    def __exit__(self, *exc):
        return False


@contextmanager
def never_saved():
    """Everything inside works on the database as usual, and nothing of it stays: what would this look like?"""
    keep = g.pop("db", None)
    con = sqlite3.connect(DB_PATH, timeout=15, factory=_NeverSaved)
    try:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        g.db = con
        g.pop("settings", None)
        yield con
    finally:
        con.rollback()
        con.close()
        g.pop("settings", None)
        g.pop("db", None)
        if keep is not None:
            g.db = keep


def q(sql, args=(), one=False):
    rows = db().execute(sql, args).fetchall()
    if one:
        return rows[0] if rows else None
    return rows


def x(sql, args=()):
    cur = db().execute(sql, args)
    db().commit()
    return cur.lastrowid


def settings():
    if "settings" not in g:
        s = dict(DEFAULTS)
        s.update({r["key"]: r["value"] for r in q("SELECT key, value FROM settings") if not r["key"].startswith("secret_")})
        g.settings = s
    return g.settings


def secret(key):
    """Passwords/tokens saved in Settings. Kept out of settings() so no page can print them."""
    row = q("SELECT value FROM settings WHERE key=?", (f"secret_{key}",), one=True)
    return (row["value"] if row else "") or ""


def helcim_token():
    """Portainer's HELCIM_API_TOKEN wins if set; otherwise the token saved in Settings."""
    return os.environ.get("HELCIM_API_TOKEN", "").strip() or secret("helcim_token").strip()


def smtp_config():
    """Email sending settings: from Portainer (SMTP_HOST set) or from the Settings page."""
    if os.environ.get("SMTP_HOST", "").strip():
        e = os.environ.get
        return {"host": e("SMTP_HOST", "").strip(), "port": e("SMTP_PORT", "587"), "security": e("SMTP_SECURITY", "starttls"),
                "user": e("SMTP_USER", ""), "password": e("SMTP_PASSWORD", ""), "from": e("SMTP_FROM", ""),
                "source": "portainer"}
    st = settings()
    return {"host": st["smtp_host"], "port": st["smtp_port"] or "465", "security": st["smtp_security"] or "ssl",
            "user": st["smtp_user"], "password": secret("smtp_password"), "from": st["smtp_from"], "source": "app"}


def save_settings(values):
    con = db()
    with con:
        for k, v in values.items():
            con.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (k, v))
    g.pop("settings", None)


def add_event(invoice_id, text, con=None):
    """Log to the invoice's activity. Pass con to join the caller's transaction."""
    sql, args = "INSERT INTO events(invoice_id,at,text) VALUES(?,?,?)", (invoice_id, now_iso(), text)
    if con is not None:
        con.execute(sql, args)
    else:
        x(sql, args)


# --------------------------------------------------------------------------
# Money & formatting
# --------------------------------------------------------------------------


def to_cents(value):
    s = str(value if value is not None else "").replace("$", "").replace(",", "").strip()
    if not s:
        return 0
    try:
        return int((Decimal(s) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except InvalidOperation:
        raise ValueError(f"enter the amount as a number, not '{value}'")


def to_decimal(value, what="number"):
    s = str(value or "").replace(",", "").strip()
    if not s:
        raise ValueError(f"Missing {what}")
    try:
        d = Decimal(s)
    except InvalidOperation:
        raise ValueError(f"enter the {what} as a number, not '{value}'")
    if not d.is_finite():
        raise ValueError(f"enter the {what} as a number, not '{value}'")
    return d


bootstrap()   # needs to_cents for one-time moves


@app.template_filter("money")
def money(cents):
    cents = int(cents or 0)
    d = (Decimal(abs(cents)) / 100).quantize(Decimal("0.01"))
    return f"{'-' if cents < 0 else ''}${d:,}"


@app.template_filter("plain_money")
def plain_money(cents):
    return f"{(Decimal(int(cents or 0)) / 100).quantize(Decimal('0.01'))}"


@app.template_filter("qty")
def fmt_qty(q_):
    d = Decimal(str(q_))
    return f"{d.normalize():f}" if d == d.to_integral() else f"{d.normalize()}"


@app.template_filter("datefmt")
def datefmt(s):
    if not s:
        return ""
    try:
        return datetime.strptime(s[:10], "%Y-%m-%d").strftime("%b %-d, %Y")
    except ValueError:
        return s


@app.template_filter("shortday")
def shortday(s):
    """'Nov 14' this year, 'Nov 14, 2025' otherwise, from a date or a saved time."""
    if not s:
        return ""
    day = " ".join((localtime(s) if len(s) > 10 else datefmt(s)).split(" ")[:3])
    return day.removesuffix(f", {today().year}")


@app.template_filter("localtime")
def localtime(s):
    if not s:
        return ""
    try:
        dt = datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        tzname = os.environ.get("TZ")
        if tzname:
            from zoneinfo import ZoneInfo
            dt = dt.astimezone(ZoneInfo(tzname))
        return dt.strftime("%b %-d, %Y %-I:%M %p")
    except Exception:
        return s


def compute_totals(items, tax_rate, discount_cents, ship_cents=0, ship_taxable=True):
    """The discount is on the line items only, never on shipping."""
    subtotal = sum(i["amount_cents"] for i in items)
    taxable = sum(i["amount_cents"] for i in items if i["taxable"])
    disc = max(0, min(discount_cents, subtotal))
    taxable_after = Decimal(taxable)
    if subtotal and disc:
        taxable_after -= Decimal(disc) * Decimal(taxable) / Decimal(subtotal)
    if ship_taxable:
        taxable_after += ship_cents
    tax = int((taxable_after * Decimal(str(tax_rate)) / 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return {"subtotal": subtotal, "discount": disc, "tax": tax, "total": subtotal - disc + ship_cents + tax}


def line_amount(qty, unit_cents):
    return int((Decimal(qty) * unit_cents).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def raised(cents, percent):
    """An amount with the Card cost: prices, shipping, the discount and lines below $0 alike, so paying by card always costs the
    e-Transfer amount plus the same percentage."""
    return int((Decimal(cents) * (100 + Decimal(str(percent or "0"))) / 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def price_example(s, cents=10000):
    """What an item of $100 comes to with these settings, tax included: by card and by e-Transfer. covers is the highest card
    rate the Card cost pays for: cards charge it on the total, tax included. None while the form holds something unusable."""
    try:
        cost, tax = (Decimal(str(s[k] or "0")) for k in ("card_cost", "tax_rate"))
    except InvalidOperation:
        return None
    if not all(v.is_finite() and 0 <= v <= 100 for v in (cost, tax)):
        return None

    def total(unit):
        return compute_totals([{"amount_cents": unit, "taxable": True}], tax, 0)["total"]
    covers = cost / ((100 + cost) * (100 + tax)) * 10000
    return {"item": cents, "price": raised(cents, cost), "card": total(raised(cents, cost)), "etransfer": total(cents),
            "covers": fmt_qty(covers.quantize(Decimal("0.01"), rounding=ROUND_DOWN))}


app.jinja_env.globals["price_example"] = price_example

SHIP_FIELDS = ("ship", "ship_mode", "ship_method", "ship_cents", "ship_taxable", "ship_to", "ship_to_parts", "ship_tracking", "ship_base_cents")
NO_SHIPPING = {"ship": 0, "ship_mode": "total", "ship_method": "", "ship_cents": 0, "ship_taxable": 1, "ship_to": "", "ship_to_parts": None,
               "ship_tracking": "", "ship_base_cents": None}


def shipping_of(data):
    """The shipping part of an invoice (row or form data), with every field filled in."""
    keys = data.keys()
    return {k: (data[k] if k in keys and data[k] is not None else NO_SHIPPING[k]) for k in SHIP_FIELDS}


def invoice_totals(items, data):
    """Totals of an invoice, shipping included."""
    s_ = shipping_of(data)
    return compute_totals(items, data["tax_rate"], data["discount_cents"], s_["ship_cents"] if s_["ship"] else 0,
                          bool(s_["ship_taxable"]))


def today():
    """Today's date in the studio's time zone (overdue and payment dates use it)."""
    try:
        return datetime.now(ZoneInfo(os.environ.get("TZ") or "America/Toronto")).date()
    except Exception:  # noqa: BLE001 - bad TZ value
        return datetime.now(ZoneInfo("America/Toronto")).date()


def shared_with(iid):
    """Advertising accounts an invoice is shared with (cached per request)."""
    cache = g.setdefault("_shares", {})
    if iid not in cache:
        cache[iid] = frozenset(r["user_id"] for r in q("SELECT user_id FROM invoice_shares WHERE invoice_id=?", (iid,)))
    return cache[iid]


def bank_pending(iid):
    """The Bank payment on its way for this invoice, or None. At most one at a time."""
    return q("SELECT * FROM pending_bank WHERE invoice_id=? AND status='pending' ORDER BY id LIMIT 1", (iid,), one=True)


# A client can say they sent an e-Transfer. For this long they aren't asked to pay again and get no Reminders.
SAID_DAYS = 3


def etransfer_said(iid):
    """What the client last said about an e-Transfer, if staff haven't recorded it or answered, or None."""
    return q("SELECT * FROM etransfer_sent WHERE invoice_id=? AND status='open' ORDER BY id DESC LIMIT 1", (iid,), one=True)


def etransfer_on_way(iid):
    """The same, while it's recent enough to wait for it."""
    said = etransfer_said(iid)
    since = (datetime.now(timezone.utc) - timedelta(days=SAID_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    return said if said and said["at"] >= since else None


def close_etransfer(con, iid, status):
    con.execute("UPDATE etransfer_sent SET status=?, resolved_at=? WHERE invoice_id=? AND status='open'", (status, now_iso(), iid))


app.jinja_env.globals.update(etransfer_said=etransfer_said, etransfer_on_way=etransfer_on_way)


def state(inv):
    return L.Invoice.from_row(inv, shared_with(inv["id"]), bank_pending(inv["id"]), etransfer_on_way(inv["id"]))


def display_status(inv):
    return L.display_status(L.Invoice.from_row(inv), today())


def balance_of(inv):
    return L.balance(L.Invoice.from_row(inv))


app.jinja_env.globals.update(display_status=display_status, balance_of=balance_of, ROLES=ROLES,
                             PAY_METHODS=PAY_METHODS)


def etransfer_email_for(inv):
    """The invoice's own e-Transfer email, or the default from Settings."""
    try:
        own = inv["etransfer_email"]
    except (KeyError, IndexError):
        own = None
    return own or settings()["etransfer_email"]


NEW_ETRANSFER = "__new__"


def chosen_etransfer(form):
    """The e-Transfer email picked in the dropdown, or the new one typed after '+ Add a new email…'."""
    value = form.get("etransfer_email", "").strip()
    if value == NEW_ETRANSFER:
        return form.get("etransfer_email_new", "").strip(), True
    return value, False


def remember_etransfer(email):
    """Add a newly typed e-Transfer email to Settings → Other e-Transfer emails (once)."""
    if not email or email.lower() in (e.lower() for e in etransfer_email_options()):
        return False
    current = settings()["etransfer_emails"].strip()
    save_settings({"etransfer_emails": (current + "\n" if current else "") + email})
    return True


def etransfer_email_options():
    s = settings()
    opts = [s["etransfer_email"]] + [l.strip() for l in s["etransfer_emails"].splitlines()]
    return [e for i, e in enumerate(opts) if e and e not in opts[:i]]


app.jinja_env.globals.update(etransfer_email_for=etransfer_email_for, etransfer_email_options=etransfer_email_options)


def etransfer_offer(inv):
    """What paying the rest by e-Transfer costs: {"discount", "due", "tax"} in cents. No discount: due is the Balance.

    The Card cost comes off with the tax on it, so the client pays the price staff typed; tax is the part of the discount that
    is tax. An extra percentage, if any, is off the price before tax and leaves the tax as invoiced.
    """
    i = L.Invoice.from_row(inv)
    none = {"discount": 0, "due": L.balance(i), "tax": 0}
    if settings()["etransfer_enabled"] != "1" or L.balance(i) <= 0:
        return none
    price, cost, tax = inv["subtotal_cents"] - inv["discount_cents"] + inv["ship_cents"], 0, 0
    if Decimal(str(inv["card_cost"] or "0")) > 0:
        items = [{"amount_cents": line_amount(r["qty"], base_of(r)), "taxable": r["taxable"]}
                 for r in q("SELECT * FROM items WHERE invoice_id=?", (inv["id"],))]
        base = compute_totals(items, inv["tax_rate"], base_of(inv, "discount_cents"), base_of(inv, "ship_cents"), bool(inv["ship_taxable"]))
        cost, tax = inv["total_cents"] - base["total"], inv["tax_cents"] - base["tax"]
        price -= cost - tax
    extra = int((price * Decimal(str(inv["etransfer_discount"] or "0")) / 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    off = L.etransfer_discount(i, cost + extra)
    return {"discount": off, "due": L.balance(i) - off, "tax": L.share(tax, off, cost + extra)}


app.jinja_env.globals["etransfer_offer"] = etransfer_offer


def fill_template(template, inv, etransfer=False, extra=None):
    """etransfer: the text is e-Transfer instructions, so {amount} is the e-Transfer amount."""
    s = settings()
    due = L.balance(L.Invoice.from_row(inv))
    to_send = etransfer_offer(inv)["due"]
    tokens = {
        "number": inv["number"],
        "business": s["business_name"],
        "client": inv["client_name"],
        "amount": money((to_send if etransfer else due) if due > 0 else inv["total_cents"]),
        "etransfer_amount": money(to_send),
        "total": money(inv["total_cents"]),
        "balance": money(due),
        "due_date": datefmt(inv["due_date"]),
        "link": public_url(inv),
        "email": etransfer_email_for(inv),
    }
    tokens.update(extra or {})
    return re.sub(r"\{(\w+)\}", lambda m: tokens.get(m.group(1), m.group(0)), template or "")


app.jinja_env.globals["fill_template"] = fill_template


def public_url(inv):
    path = url_for("public_invoice", token=inv["token"])
    if BASE_URL:
        return BASE_URL + path
    try:
        return url_for("public_invoice", token=inv["token"], _external=True)
    except RuntimeError:
        return path


app.jinja_env.globals["public_url"] = public_url


def site_url(path):
    """A full address for a path on this site (link previews need one)."""
    return (BASE_URL or request.url_root.rstrip("/")) + path


app.jinja_env.globals["site_url"] = site_url

# --------------------------------------------------------------------------
# Auth, CSRF, permissions
# --------------------------------------------------------------------------


def csrf_token():
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_urlsafe(32)
    return session["_csrf"]


app.jinja_env.globals["csrf_token"] = csrf_token


@app.before_request
def _csrf_protect():
    if request.method == "POST" and not request.path.startswith("/i/"):
        sent = request.form.get("_csrf") or request.headers.get("X-CSRF-Token") or ""
        if not sent or not hmac.compare_digest(sent, session.get("_csrf", "")):
            abort(400, "This form expired. Go back, reload the page and try again.")


def current_user():
    if "user" not in g:
        uid = session.get("uid")
        g.user = q("SELECT * FROM users WHERE id=? AND active=1", (uid,), one=True) if uid else None
    return g.user


app.jinja_env.globals["current_user"] = current_user


def login_required(*roles):
    def deco(f):
        @wraps(f)
        def wrapper(*a, **kw):
            u = current_user()
            if not u:
                return redirect(url_for("login", next=request.full_path))
            if roles and u["role"] not in roles:
                abort(403)
            return f(*a, **kw)
        return wrapper
    return deco


def actor():
    u = current_user()
    return L.Actor(u["id"], u["role"]) if u else None


def can_see(inv):
    return L.can_view(state(inv), actor())


def sees_all():
    return L.sees_all(actor())


def allowed(inv):
    return L.allowed_actions(state(inv), actor())


app.jinja_env.globals.update(sees_all=sees_all, allowed=allowed)


def get_invoice(iid):
    inv = q("SELECT i.*, u.name AS artist_name FROM invoices i LEFT JOIN users u ON u.id=i.created_by WHERE i.id=?",
            (iid,), one=True)
    if not inv:
        abort(404)
    if not can_see(inv):
        abort(403)
    return inv


_login_failures = defaultdict(list)


def _too_many_failures(key):
    cutoff = time.time() - 900
    _login_failures[key] = [t for t in _login_failures[key] if t > cutoff]
    return len(_login_failures[key]) >= 8


@app.route("/login", methods=["GET", "POST"])
def login():
    no_users = q("SELECT COUNT(*) c FROM users", one=True)["c"] == 0
    if request.method == "POST":
        ip = request.remote_addr or "?"
        email = request.form.get("email", "").strip()
        if _too_many_failures(ip) or _too_many_failures(email.lower()):
            flash("Too many failed attempts. Wait 15 minutes and try again.", "error")
            return render_template("login.html", no_users=no_users), 429
        u = q("SELECT * FROM users WHERE email=? AND active=1", (email,), one=True)
        if u and check_password_hash(u["password_hash"], request.form.get("password", "")):
            session.clear()
            session.permanent = True
            session["uid"] = u["id"]
            nxt = request.args.get("next", "")
            if not nxt.startswith("/") or nxt.startswith("//"):
                nxt = url_for("dashboard")
            return redirect(nxt)
        _login_failures[ip].append(time.time())
        _login_failures[email.lower()].append(time.time())
        flash("Wrong email or password.", "error")
    return render_template("login.html", no_users=no_users)


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# --------------------------------------------------------------------------
# Dashboard
# --------------------------------------------------------------------------


# The same sum as lifecycle.balance(), for totals in SQL
OWED_SQL = "MAX(total_cents-credited_cents-(paid_cents-refunded_cents)-credit_cents,0)"


@app.route("/")
@login_required()
def dashboard():
    u = current_user()
    where, args = ["1=1"], []
    if not sees_all():
        where.append("(i.created_by=? OR i.id IN (SELECT invoice_id FROM invoice_shares WHERE user_id=?))")
        args += [u["id"], u["id"]]
    base_where, base_args = list(where), list(args)

    f = request.args.get("f", "open")
    day = today()
    open_in = ",".join(f"'{st}'" for st in L.OPEN_STATUSES)
    if f == "open":
        where.append(f"i.status IN ('{L.DRAFT}',{open_in})")
    elif f == "overdue":
        where.append(f"i.status IN ({open_in}) AND i.due_date < ?")
        args.append(day.isoformat())
    elif f in STATUSES:
        where.append("i.status=?")
        args.append(f)
    search = request.args.get("q", "").strip()
    if search:
        where.append("(i.number LIKE ? OR i.client_name LIKE ? OR i.client_email LIKE ?)")
        args += [f"%{search}%"] * 3

    sort = request.args.get("sort") if request.args.get("sort") in SORTS else "new"
    invoices = q(f"""SELECT i.*, u.name AS artist_name FROM invoices i LEFT JOIN users u ON u.id=i.created_by
                    WHERE {' AND '.join(where)} ORDER BY {SORTS[sort][1]} LIMIT 500""", args)
    bw = " AND ".join(base_where)
    stats = {
        "outstanding": q(f"SELECT COALESCE(SUM({OWED_SQL}),0) v FROM invoices i WHERE {bw} AND status IN ({open_in})", base_args, one=True)["v"],
        "overdue": q(f"SELECT COUNT(*) v FROM invoices i WHERE {bw} AND status IN ({open_in}) AND due_date < ?", base_args + [day.isoformat()], one=True)["v"],
        "drafts": q(f"SELECT COUNT(*) v FROM invoices i WHERE {bw} AND status='draft'", base_args, one=True)["v"],
        "paid_month": q(f"""SELECT COALESCE(SUM(p.amount_cents),0) v FROM payments p JOIN invoices i ON i.id=p.invoice_id
                           WHERE {bw} AND p.paid_on >= ?""", base_args + [day.replace(day=1).isoformat()], one=True)["v"],
    }
    stats["paid_month"] -= q(f"""SELECT COALESCE(SUM(r.amount_cents),0) v FROM refunds r JOIN invoices i ON i.id=r.invoice_id
                                 WHERE {bw} AND r.refunded_on >= ?""", base_args + [day.replace(day=1).isoformat()], one=True)["v"]
    owed_late = q(f"""SELECT COALESCE(SUM({OWED_SQL}),0) v FROM invoices i
                     WHERE {bw} AND status IN ({open_in}) AND due_date < ?""", base_args + [day.isoformat()], one=True)["v"]
    stats["overdue_cents"] = owed_late
    return render_template("dashboard.html", invoices=invoices, stats=stats, f=f, search=search, sort=sort, sorts=SORTS,
                           remindable=len(to_remind(bw, base_args, day)) if f == "overdue" and smtp_ready() else 0,
                           todo=to_do(bw, base_args, day) if f == "open" and not search else [])


SORTS = {"new": ("Newest", "i.id DESC"), "due": ("Due first", "i.due_date, i.id DESC"),
         "owed": ("Most owed", f"CASE WHEN i.status='void' THEN -1 ELSE {OWED_SQL} END DESC, i.id DESC"),
         "client": ("Client A to Z", "i.client_name COLLATE NOCASE, i.id DESC"), "old": ("Oldest", "i.id")}


def to_remind(where, args, day):
    """Late invoices a person can remind about now: not reminded in the last 20 hours, nothing on its way."""
    since = (datetime.now(timezone.utc) - timedelta(hours=20)).strftime("%Y-%m-%d %H:%M:%S")
    out = []
    for i in q(f"""SELECT i.* FROM invoices i WHERE {where} AND i.status IN (?,?) AND i.due_date < ? AND COALESCE(i.client_email,'')<>''
                  AND NOT EXISTS (SELECT 1 FROM events e WHERE e.invoice_id=i.id AND e.at>=? AND e.text LIKE 'Reminder%emailed to%')
                  AND NOT EXISTS (SELECT 1 FROM hand_reminders h WHERE h.invoice_id=i.id AND h.day=?)
                  ORDER BY i.due_date LIMIT 50""", args + [*L.OPEN_STATUSES, day.isoformat(), since, day.isoformat()]):
        if L.client_should_pay(state(i)):
            out.append(i)
    return out


@app.post("/invoices/remind-late")
@login_required()
def remind_late():
    u, day = current_user(), today()
    where, args = ("1=1", []) if sees_all() else ("(i.created_by=? OR i.id IN (SELECT invoice_id FROM invoice_shares WHERE user_id=?))", [u["id"], u["id"]])
    ids = [i["id"] for i in to_remind(where, args, day)] if smtp_ready() else []
    if not ids:
        flash("Nobody to remind right now.", "info")
        return redirect(url_for("dashboard", f="overdue"))
    _kick(lambda: send_hand_reminders(ids, u["name"], day))
    flash(f"Emailing {len(ids)} reminder{'s' if len(ids) != 1 else ''} now. Each one shows in its invoice's Activity.", "ok")
    return redirect(url_for("dashboard", f="overdue"))


def send_hand_reminders(ids, who, day):
    """One reminder for each of these invoices. Claimed first, so pressing the button twice never emails anyone twice."""
    sent = []
    for iid in ids:
        with db() as con:
            if not con.execute("INSERT OR IGNORE INTO hand_reminders(invoice_id,day) VALUES(?,?)", (iid, day.isoformat())).rowcount:
                continue
        inv = q("SELECT * FROM invoices WHERE id=?", (iid,), one=True)
        if not inv or not inv["client_email"] or not L.client_should_pay(state(inv)):
            continue
        try:
            send_invoice_email(inv, inv["client_email"], "overdue")
        except Exception as e:  # noqa: BLE001
            log.exception("Reminder failed for %s", inv["number"])
            x("DELETE FROM hand_reminders WHERE invoice_id=? AND day=?", (iid, day.isoformat()))
            add_event(iid, f"Reminder to {inv['client_email']} failed: {e}")
            continue
        add_event(iid, f"Reminder emailed to {inv['client_email']} by {who}")
        sent.append(iid)
    return sent


def to_do(where, args, day):
    """What needs someone's attention, most urgent first: e-Transfers to check, late invoices, bank payments on their way, drafts."""
    open_in = ",".join(f"'{st}'" for st in L.OPEN_STATUSES)
    out, seen = [], set()
    for i in q(f"SELECT i.*, e.amount_cents AS said_cents FROM invoices i JOIN etransfer_sent e ON e.invoice_id=i.id AND e.status='open' "
               f"WHERE {where} AND i.status IN ({open_in}) ORDER BY e.at LIMIT 6", args):
        if i["id"] not in seen and L.balance(L.Invoice.from_row(i)) > 0:
            seen.add(i["id"])
            out.append((i, f"Says they sent {money(i['said_cents'])} by e-Transfer", "Check and record"))
    for i in q(f"SELECT i.* FROM invoices i WHERE {where} AND status IN ({open_in}) AND due_date < ? ORDER BY due_date LIMIT 6",
               args + [day.isoformat()]):
        if i["id"] in seen:
            continue
        if bank_pending(i["id"]):
            out.append((i, "Bank payment on its way", "Open"))
        else:
            out.append((i, due_words(i), "Follow up"))
    for i in q(f"SELECT i.* FROM invoices i WHERE {where} AND status='draft' ORDER BY id DESC LIMIT 4", args):
        out.append((i, "Not sent yet", "Finish and send"))
    return out[:6]


def due_words(inv):
    """When it's due, in words: '9 days late', 'due tomorrow'. '' once nothing is owed."""
    if inv["status"] not in L.OPEN_STATUSES:
        return ""
    days = (date.fromisoformat(inv["due_date"]) - today()).days
    if days < 0:
        return f"{-days} day{'s' if days != -1 else ''} late"
    return "due today" if days == 0 else ("due tomorrow" if days == 1 else f"due in {days} days")


app.jinja_env.globals["due_words"] = due_words


def tax_number_missing(inv=None):
    """Tax is charged but the registration number isn't in Settings. CRA asks for it on invoices of $100 or more."""
    s = settings()
    if s["tax_number"].strip():
        return False
    if inv is not None:
        return inv["tax_cents"] > 0 and inv["total_cents"] >= 10000
    return Decimal(s["tax_rate"] or "0") > 0 if _is_number(s["tax_rate"]) else False


def _is_number(v):
    try:
        return Decimal(str(v)).is_finite()
    except InvalidOperation:
        return False


app.jinja_env.globals["tax_number_missing"] = tax_number_missing

# Which field a form error is about, so the error summary can link to it
ERROR_FIELDS = (("Client name", "client_name"), ("Client email", "client_email"), ("Postal code", "addr_postal"), ("Country", "addr_country"),
                ("Ship to: enter", "ship_addr_line1"), ("Ship to: Postal code", "ship_addr_postal"), ("Ship to: Country", "ship_addr_country"), ("Ship to", "ship_addr_region"),
                ("Province or territory", "addr_region"), ("State", "addr_region"), ("Prefecture", "addr_region"), ("Emirate", "addr_region"), ("Area", "addr_region"), ("Issue date", "issue_date"),
                ("Due date", "due_date"), ("Line ", "items"), ("Add at least one line", "items"), ("Discount", "discount"),
                ("Shipping cost", "ship_cost"), ("Reminder", "reminders"), ("Use at most", "reminders"),
                ("e-Transfer discount", "etransfer_discount"), ("Card cost", "card_cost"), ("Tax rate", "tax_rate"), ("tax rate", "tax_rate"),
                ("Invoice number", "number"), ("Next invoice number", "next_number"), ("Accent", "accent_color"),
                ("Email port", "smtp_port"), ("Refund", "refund"), ("Credit", "credit"), ("Report dates", "from"), ("Default due days", "default_due_days"), ("Wrong email", "email"),
                ("How often", "repeat"), ("First billing date", "start_date"), ("Stop after", "stop_after"), ("Past billing periods", "past"), ("Choose a client", "client_id"))


def error_field(message):
    return next((field for start, field in ERROR_FIELDS if message.startswith(start)), "")


app.jinja_env.globals["error_field"] = error_field
app.jinja_env.globals.update(address_format=AD.format_of, address_formats=AD.formats_for_page, country_list=AD.country_list, home_country=AD.HOME)


# --------------------------------------------------------------------------
# Invoice create / edit
# --------------------------------------------------------------------------


def address_from(form, *known, prefix="addr"):
    """(text, fields as JSON, fields, errors) from the address part of a form (its fields start with prefix).

    known: (text, JSON) already saved. An address nobody changed keeps its text exactly, even if we'd write it differently.
    """
    typed = {k: form.get(f"{prefix}_{k}", "") for k in ("country", AD.NAME, *AD.FIELDS)}
    parts, errors = AD.clean(typed)
    for text, saved in known:
        if AD.clean(AD.load(saved, text))[0] == parts and (text or AD.is_blank(parts)):
            return text or "", saved, parts, errors
    return AD.compose(parts), AD.dump(parts), (dict(typed, country=parts["country"]) if errors else parts), errors


def saved_addresses(name):
    """What the client list has for this name."""
    return [(r["address"], r["address_parts"]) for r in q("SELECT address, address_parts FROM clients WHERE name=? COLLATE NOCASE", (name,))]


def parse_invoice_form(form, keep_increase="0", old=None):
    """keep_increase: the Card cost to use when the form has no field for it. old: the invoice being edited."""
    errors = []
    data = {
        "client_name": form.get("client_name", "").strip(),
        "client_email": form.get("client_email", "").strip(),
        "client_phone": form.get("client_phone", "").strip(),
        "client_address": form.get("client_address", "").strip(),
        "issue_date": form.get("issue_date", "").strip(),
        "due_date": form.get("due_date", "").strip(),
        "tax_name": form.get("tax_name", "").strip(),
        "tax_rate": form.get("tax_rate", "0").strip() or "0",
        "notes": form.get("notes", "").strip(),
        "terms": form.get("terms", "").strip(),
        "number": form.get("number", "").strip(),
        "discount": form.get("discount", "").strip(),
        "etransfer_email": "",
    }
    data["client_address_parts"] = None
    if "addr_country" in form:
        known = ([(old["client_address"], old["client_address_parts"])] if old else []) + saved_addresses(data["client_name"])
        data["client_address"], data["client_address_parts"], data["addr"], addr_errors = address_from(form, *known)
        errors += addr_errors
    data["etransfer_email"], data["etransfer_is_new"] = chosen_etransfer(form)
    if data["etransfer_is_new"] and not data["etransfer_email"]:
        errors.append("Type the new e-Transfer email, or pick one from the list.")
    if data["etransfer_email"] and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", data["etransfer_email"]):
        errors.append("e-Transfer email doesn't look right.")
    if not data["client_name"]:
        errors.append("Client name: enter who the invoice is for.")
    if data["client_email"] and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", data["client_email"]):
        errors.append("Client email doesn't look right.")
    for k in ("issue_date", "due_date"):
        try:
            datetime.strptime(data[k], "%Y-%m-%d")
        except ValueError:
            errors.append(f"{'Issue' if k == 'issue_date' else 'Due'} date: choose a date.")
    try:
        rate = to_decimal(data["tax_rate"], "tax rate")
        if rate < 0 or rate > 100:
            raise ValueError("Tax rate must be between 0 and 100.")
        data["tax_rate"] = str(rate)
    except ValueError as e:
        errors.append(str(e))
    try:
        data["discount_base_cents"] = max(0, to_cents(data["discount"]))
    except ValueError as e:
        errors.append(f"Discount: {e}")
        data["discount_base_cents"] = 0

    data["card_payments"] = read_card_payments(form, old)
    data["card_cost"] = form.get("card_cost", keep_increase or "0").strip() or "0"
    try:
        if not data["card_payments"]:               # none, unless amounts stayed when it was turned off (something was paid)
            data["card_cost"] = (old["card_cost"] or "0") if old and not card_on(old) else "0"
        data["card_cost"] = percent = check_percent(data["card_cost"], "Card cost")
    except ValueError as e:
        errors.append(str(e))
        percent = "0"
    data["discount_cents"] = raised(data["discount_base_cents"], percent)
    items, item_errors = parse_items(form, percent)
    errors += item_errors
    data["save_client"] = form.get("save_client") == "1"
    data["reminders_given"], data["reminders"], rem_errors = parse_reminders(form)
    data["ship_given"], shipping, ship_errors = parse_shipping(form, items, old, percent)
    data.update(shipping)
    data["discount_given"] = "etransfer_discount" in form
    data["etransfer_discount"] = form.get("etransfer_discount", "").strip() or "0"
    try:
        data["etransfer_discount"] = check_etransfer_discount(data["etransfer_discount"])
    except ValueError as e:
        errors.append(str(e))
    return data, items, errors + rem_errors + ship_errors


def read_card_payments(form, old=None):
    """Card payments on an invoice or recurring billing form: 1 or 0. A form without it keeps what old has; a new one follows Settings."""
    if form.get("card_form"):
        return 1 if form.get("card_payments") == "1" else 0
    return int(card_on(old)) if old else int(settings()["helcim_default"])


def card_on(row):
    """Card payments aren't turned off for this invoice or recurring billing."""
    return row["card_payments"] != 0


def check_percent(text, name):
    pct = to_decimal(text or "0", name)
    if pct < 0 or pct > MOST_DISCOUNT:
        raise ValueError(f"{name} must be between 0 and {MOST_DISCOUNT}%.")
    if pct != round(pct, 2):
        raise ValueError(f"{name} can have two decimals at most, like 2.75.")
    return fmt_qty(pct)


def check_etransfer_discount(text):
    return check_percent(text, "e-Transfer discount")


MOST_DISCOUNT = 20


def parse_shipping(form, items, old=None, percent="0"):
    """The Shipping section of the invoice form -> (was it there, fields, errors). old: the invoice being edited."""
    if not form.get("ship_form"):
        return False, {}, []
    if form.get("ship") != "1":
        for it in items:
            it["ship_cents"] = it["ship_base_cents"] = 0
        return True, dict(NO_SHIPPING, ship_cost=""), []
    errors, raw = [], form.get("ship_cost", "").strip()
    per_item = form.get("ship_mode") == "items"
    out = {"ship": 1, "ship_mode": "items" if per_item else "total", "ship_method": form.get("ship_method", "").strip()[:80], "ship_cost": raw, "ship_cents": 0,
           "ship_taxable": 1 if form.get("ship_taxable") else 0,
           "ship_to": form.get("ship_to", "").replace("\r\n", "\n").strip()[:500], "ship_to_parts": None,
           "ship_tracking": form.get("ship_tracking", "").strip()[:100], "ship_where": form.get("ship_where", "")}
    if out["ship_where"] == "other":
        known = [(old["ship_to"], old["ship_to_parts"])] if old and old["ship_to"] else []
        out["ship_to"], out["ship_to_parts"], out["ship_addr"], addr_errors = address_from(form, *known, prefix="ship_addr")
        errors += [f"Ship to: {e}" for e in addr_errors]
        if not out["ship_to"] and not addr_errors:
            errors.append("Ship to: enter the address, or choose the client's address.")
    elif out["ship_where"] == "client":
        out["ship_to"] = ""
    if per_item:
        for it in items:
            it["ship_cents"] = raised(it["ship_base_cents"], percent)
        out["ship_cents"], out["ship_base_cents"] = (sum(line_shipping(it, k) for it in items) for k in ("ship_cents", "ship_base_cents"))
        return True, out, errors
    for it in items:
        it["ship_cents"] = it["ship_base_cents"] = 0
    try:
        base = to_cents(raw)
        if base < 0:
            raise ValueError("can't be less than $0")
    except ValueError as e:
        errors.append(f"Shipping cost: {e}")
        base = 0
    out.update(ship_base_cents=base, ship_cents=raised(base, percent))
    return True, out, errors


def line_shipping(it, key="ship_cents"):
    """Shipping of one line when each product has its own cost: quantity x cost."""
    if not it.get(key):
        return 0
    return int((Decimal(str(it.get("qty") or 0)) * it[key]).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def parse_reminders(form):
    """The Reminders card on the invoice form -> (was it there, stored value, errors). None follows the default."""
    mode = form.get("reminder_mode")
    if mode == "default":
        return True, None, []
    if mode == "none":
        return True, "", []
    if mode == "custom":
        offsets, errors = R.from_form(form.getlist("rem_days"), form.getlist("rem_when"))
        return True, R.dump(offsets), errors
    return False, None, []


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def parse_items(form, increase="0"):
    """Line items from the shared editor, with the Card cost added. Returns (items, errors)."""
    items, errors = [], []
    descs = form.getlist("item_desc")
    qtys = form.getlist("item_qty")
    prices = form.getlist("item_price")
    taxables = form.getlist("item_taxable")
    ships = form.getlist("item_ship")
    for idx, desc in enumerate(descs):
        desc = desc.strip()
        qty_s = qtys[idx] if idx < len(qtys) else ""
        price_s = prices[idx] if idx < len(prices) else ""
        taxable = (taxables[idx] if idx < len(taxables) else "1") == "1"
        if not desc and not price_s.strip():
            continue
        ship_s = ships[idx].strip() if idx < len(ships) else ""
        row = {"description": desc, "qty": qty_s, "price": price_s, "taxable": taxable, "ship": ship_s, "ship_cents": 0, "ship_base_cents": 0}
        try:
            if not desc:
                raise ValueError("needs a description")
            qty = to_decimal(qty_s or "1", "quantity")
            base = to_cents(price_s)
            unit = raised(base, increase)
            row["ship_base_cents"] = row["ship_cents"] = to_cents(ship_s)          # parse_shipping() adds the increase
            if row["ship_cents"] < 0:
                raise ValueError("shipping can't be less than $0")
            row.update(qty=str(qty), unit_cents=unit, base_cents=base,
                       amount_cents=int((qty * unit).quantize(Decimal("1"), rounding=ROUND_HALF_UP)))
        except ValueError as e:
            errors.append(f"Line {idx + 1}: {e}")
            row.update(unit_cents=0, amount_cents=0, ship_cents=0, ship_base_cents=0)
        items.append(row)
    if not items:
        errors.append("Add at least one line item.")
    return items, errors


def client_map():
    """Shared client list for prefilling: name -> contact details."""
    return {r["name"]: {"id": r["id"], "email": r["email"] or "", "phone": r["phone"] or "",
                        "address": r["address"] or "", "parts": AD.load(r["address_parts"], r["address"])}
            for r in q("SELECT * FROM clients ORDER BY name COLLATE NOCASE LIMIT 5000")}


def catalog_items():
    return q("SELECT * FROM catalog ORDER BY name COLLATE NOCASE")


def _form_context(inv, items, is_new):
    offsets, default_on = default_reminders()
    own = R.load(inv["reminders"] if "reminders" in inv else None)
    addr = inv.get("addr") or AD.load(inv.get("client_address_parts"), inv.get("client_address"))
    ship_addr = inv.get("ship_addr") or AD.load(inv.get("ship_to_parts"), inv.get("ship_to"))
    return dict(inv=inv, items=items, is_new=is_new, clients=client_map(), catalog=catalog_items(), addr=addr, ship_addr=ship_addr,
                rem_mode="default" if own is None else ("custom" if own else "none"), rem_rows=own or offsets,
                rem_default=R.describe(offsets), rem_default_on=default_on)


def read_new_invoice(form):
    s = settings()
    data, items, errors = parse_invoice_form(form, s["card_cost"])
    if not data["discount_given"] and not errors:
        data["etransfer_discount"] = s["etransfer_discount"]
    return data, items, errors


def read_invoice_edit(form, inv):
    """(fields, lines, errors, the status it will have) of an invoice being edited."""
    data, items, errors = parse_invoice_form(form, inv["card_cost"], inv)
    if not data["reminders_given"]:
        data["reminders"] = inv["reminders"]
    if not data["ship_given"]:
        data.update(shipping_of(inv), ship_mode="total")       # the lines' own costs weren't sent: keep the sum
    if not data["discount_given"]:
        data["etransfer_discount"] = inv["etransfer_discount"]
    if data["number"] and data["number"] != inv["number"]:
        if q("SELECT 1 FROM invoices WHERE number=? AND id<>?", (data["number"], inv["id"]), one=True):
            errors.append(f"Invoice number {data['number']} is already used.")
    new_status = inv["status"]
    if not errors:
        try:
            new_status = L.after_edit(state(inv), invoice_totals(items, data)["total"])
        except L.LifecycleError as e:
            errors.append(str(e))
    return data, items, errors, new_status


@app.route("/invoices/new", methods=["GET", "POST"])
@login_required()
def invoice_new():
    s = settings()
    if request.method == "POST":
        data, items, errors = read_new_invoice(request.form)
        if errors:
            for e in errors:
                flash(e, "error")
            return render_template("invoice_form.html", **_form_context(data, items, True)), 400
        iid = save_invoice(None, data, items)
        _remember_new_etransfer(data)
        flash("Invoice created.", "ok")
        return redirect(url_for("invoice_view", iid=iid))
    day = today()
    c = q("SELECT * FROM clients WHERE id=?", (request.args.get("client_id", type=int),), one=True)
    inv = {
        "client_name": c["name"] if c else "", "client_email": (c["email"] if c else "") or "",
        "client_phone": (c["phone"] if c else "") or "", "client_address": (c["address"] if c else "") or "",
        "client_address_parts": c["address_parts"] if c else None,
        "issue_date": day.isoformat(),
        "due_date": (day + timedelta(days=int(s["default_due_days"] or 0))).isoformat(),
        "tax_name": s["tax_name"], "tax_rate": s["tax_rate"], "notes": s["default_notes"], "terms": s["default_terms"],
        "etransfer_email": s["etransfer_email"], "etransfer_discount": s["etransfer_discount"],
        "card_cost": s["card_cost"], "card_payments": int(s["helcim_default"]), "number": "", "discount": "",
    }
    items = [{"description": "", "qty": "1", "price": "", "taxable": True}]
    return render_template("invoice_form.html", **_form_context(inv, items, True))


def _remember_new_etransfer(data):
    if data.get("etransfer_is_new") and remember_etransfer(data["etransfer_email"]):
        flash(f"{data['etransfer_email']} was added to the e-Transfer email list.", "ok")


def refuse(iid, err):
    flash(str(err), "error")
    return redirect(url_for("invoice_view", iid=iid))


@app.route("/invoices/<int:iid>/edit", methods=["GET", "POST"])
@login_required()
def invoice_edit(iid):
    inv = get_invoice(iid)
    try:
        L.require(state(inv), actor(), L.EDIT)
    except L.LifecycleError as e:
        return refuse(iid, e)
    if request.method == "POST":
        data, items, errors, new_status = read_invoice_edit(request.form, inv)
        if errors:
            for e in errors:
                flash(e, "error")
            return render_template("invoice_form.html", **_form_context(dict(data, id=iid), items, False)), 400
        save_invoice(iid, data, items, old=inv, new_status=new_status)
        _remember_new_etransfer(data)
        flash("Invoice saved.", "ok")
        return redirect(url_for("invoice_view", iid=iid))
    rows = q("SELECT * FROM items WHERE invoice_id=? ORDER BY position", (iid,))
    items = [{"description": r["description"], "qty": fmt_qty(r["qty"]), "price": plain_money(base_of(r)),
              "taxable": bool(r["taxable"]), "ship": plain_money(base_of(r, "ship_cents")) if r["ship_cents"] else ""}
             for r in rows]
    data = dict(inv)
    if any(r["base_cents"] is None for r in rows):
        data["card_cost"] = "0"            # these prices are final: don't add it to them
    data["discount"] = plain_money(base_of(inv, "discount_cents")) if inv["discount_cents"] else ""
    data["ship_cost"] = plain_money(base_of(inv, "ship_cents")) if inv["ship_cents"] else ""
    return render_template("invoice_form.html", **_form_context(data, items, False))


def base_of(row, key="unit_cents"):
    """What staff typed, before the Card cost: a line's price or shipping, an invoice's discount or shipping."""
    base = row["base_cents" if key == "unit_cents" else key.replace("_cents", "_base_cents")]
    return row[key] if base is None else base


def _next_number(con):
    row = con.execute("SELECT value FROM settings WHERE key='next_number'").fetchone()
    nxt = int(row[0]) if row else int(DEFAULTS["next_number"])
    prefix = settings()["invoice_prefix"]
    number = f"{prefix}{nxt}"
    while con.execute("SELECT 1 FROM invoices WHERE number=?", (number,)).fetchone():
        nxt += 1
        number = f"{prefix}{nxt}"
    con.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('next_number',?)", (str(nxt + 1),))
    return number


def _client_id_for(con, data, user_id):
    """Link to a saved client by name; add a new one if asked."""
    row = con.execute("SELECT id FROM clients WHERE name=? COLLATE NOCASE", (data["client_name"],)).fetchone()
    if row:
        return row[0]
    if data.get("save_client"):
        ts = now_iso()
        cur = con.execute("INSERT INTO clients(name,email,phone,address,address_parts,created_by,created_at,updated_at) "
                          "VALUES(?,?,?,?,?,?,?,?)", (data["client_name"], data["client_email"], data["client_phone"],
                                                      data["client_address"], data.get("client_address_parts"), user_id, ts, ts))
        return cur.lastrowid
    return None


def _insert_invoice(con, data, items, owner_id, status, created_event, recurring_id=None, period_start=None):
    """Insert a new invoice and its line items inside the caller's transaction."""
    totals = invoice_totals(items, data)
    ts = now_iso()
    sent_at = ts if status in (L.SENT, L.PARTIAL, L.PAID) else None
    cur = con.execute(
        """INSERT INTO invoices(number,token,status,client_name,client_email,client_phone,client_address,client_id,
           issue_date,due_date,tax_name,tax_rate,discount_cents,notes,terms,subtotal_cents,tax_cents,total_cents,
           etransfer_email,created_by,created_at,updated_at,sent_at,paid_at,recurring_id,period_start,reminders)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (_next_number(con), secrets.token_urlsafe(18), status, data["client_name"], data["client_email"],
         data["client_phone"], data["client_address"], data.get("client_id"), data["issue_date"], data["due_date"],
         data["tax_name"], data["tax_rate"], totals["discount"], data["notes"], data["terms"], totals["subtotal"],
         totals["tax"], totals["total"], data.get("etransfer_email") or None, owner_id, ts, ts, sent_at,
         ts if status == L.PAID else None, recurring_id, period_start, data.get("reminders")))
    iid = cur.lastrowid
    _save_shipping(con, iid, data)
    _insert_items(con, "items", "invoice_id", iid, items, with_amount=True)
    add_event(iid, created_event, con)
    if status == L.PAID:
        add_event(iid, "Paid in full", con)
    return iid


def _save_shipping(con, iid, data):
    s_ = shipping_of(data)
    con.execute("UPDATE invoices SET " + ",".join(f"{k}=?" for k in SHIP_FIELDS) + ", etransfer_discount=?, card_cost=?, client_address_parts=?, "
                "discount_base_cents=?, card_payments=? WHERE id=?",
                [s_[k] for k in SHIP_FIELDS] + [data.get("etransfer_discount"), data.get("card_cost"), data.get("client_address_parts"),
                                                data.get("discount_base_cents"), data.get("card_payments"), iid])


def _insert_items(con, table, key, owner_id, items, with_amount):
    for pos, it in enumerate(items):
        # an invoice keeps both prices; recurring billing keeps what was typed and adds the increase each time
        base = it.get("base_cents", it["unit_cents"])
        cols = f"{key},position,description,qty,unit_cents,taxable" + (",amount_cents,ship_cents,base_cents,ship_base_cents" if with_amount else "")
        vals = [owner_id, pos, it["description"], it["qty"], it["unit_cents"] if with_amount else base, 1 if it["taxable"] else 0]
        if with_amount:
            vals += [it["amount_cents"], it.get("ship_cents", 0), base, it.get("ship_base_cents")]
        con.execute(f"INSERT INTO {table}({cols}) VALUES({','.join('?' * len(vals))})", vals)


def has_card_cost(row):
    return (row["card_cost"] or "0") != "0"


def with_card_cost(inv, percent):
    """A saved invoice's lines, and its discount and shipping, with this Card cost on what was typed."""
    items = []
    for r in q("SELECT * FROM items WHERE invoice_id=? ORDER BY position", (inv["id"],)):
        base, ship = base_of(r), base_of(r, "ship_cents")
        unit = raised(base, percent)
        items.append({"description": r["description"], "qty": r["qty"], "unit_cents": unit, "base_cents": base, "taxable": bool(r["taxable"]),
                      "amount_cents": line_amount(r["qty"], unit), "ship_cents": raised(ship, percent), "ship_base_cents": ship})
    disc, ship = base_of(inv, "discount_cents"), base_of(inv, "ship_cents")
    per_item = inv["ship_mode"] == "items"
    return items, {"discount_base_cents": disc, "discount_cents": raised(disc, percent), "ship_base_cents": ship,
                   "ship_cents": sum(line_shipping(it) for it in items) if per_item else raised(ship, percent)}


def reprice(con, inv, percent, extra):
    """Put this Card cost (and extra e-Transfer discount) on a saved invoice, in the caller's transaction. Its new total."""
    items, amounts = with_card_cost(inv, percent)
    t = invoice_totals(items, dict(dict(inv), **amounts))
    con.execute("""UPDATE invoices SET card_cost=?, etransfer_discount=?, discount_base_cents=?, discount_cents=?, ship_base_cents=?, ship_cents=?,
                   subtotal_cents=?, tax_cents=?, total_cents=?, updated_at=? WHERE id=?""",
                (percent, extra, amounts["discount_base_cents"], t["discount"], amounts["ship_base_cents"], amounts["ship_cents"],
                 t["subtotal"], t["tax"], t["total"], now_iso(), inv["id"]))
    con.execute("DELETE FROM items WHERE invoice_id=?", (inv["id"],))
    _insert_items(con, "items", "invoice_id", inv["id"], items, with_amount=True)
    return t["total"]


def card_switch(inv):
    """What turning Card payments on or off does to an invoice: (the Card cost it will have, whether its amounts change).

    Off: no Card cost, so the total is what an e-Transfer costs. On: the one it had, or Settings'. Once money moved, amounts stay.
    """
    i, s = L.Invoice.from_row(inv), settings()
    now, then = inv["card_cost"] or "0", "0"
    if not card_on(inv):
        then = inv["card_cost_was"] if inv["card_cost_was"] is not None else s["card_cost"] or "0"
        if s["helcim_fee"] == "1":                  # clients would pay both
            then = "0"
    moved = i.paid_cents or i.credited_cents or i.refunded_cents or inv["credit_cents"] or bank_pending(inv["id"])
    return (now, False) if moved else (then, then != now)


def card_choice(inv):
    """For the invoice page: what its Card payments switch would do, or None when there's nothing to switch."""
    if not helcim_ready() or inv["status"] == L.VOID or L.balance(L.Invoice.from_row(inv)) <= 0 or L.EDIT not in allowed(inv):
        return None
    percent, changes = card_switch(inv)
    total = inv["total_cents"]
    if changes:
        items, amounts = with_card_cost(inv, percent)
        total = invoice_totals(items, dict(dict(inv), **amounts))["total"]
    return {"on": card_on(inv), "total": total, "changes": total != inv["total_cents"]}


@app.post("/invoices/<int:iid>/card")
@login_required()
def invoice_card(iid):
    """Turn Card payments on or off for one invoice. What an e-Transfer costs never changes."""
    inv = get_invoice(iid)
    try:
        L.require(state(inv), actor(), L.EDIT)
    except L.LifecycleError as e:
        return refuse(iid, e)
    on = request.form.get("on") == "1"
    with db() as con:
        con.execute("UPDATE invoices SET updated_at=? WHERE id=?", (now_iso(), iid))      # takes the lock: no payment in between
        inv = get_invoice(iid)
        if on == card_on(inv):
            return redirect(url_for("invoice_view", iid=iid))
        percent, changes = card_switch(inv)
        what = f"Card payments turned {'on' if on else 'off'} by {current_user()['name']}"
        con.execute("UPDATE invoices SET card_payments=?, card_cost_was=? WHERE id=?", (int(on), None if on else inv["card_cost"], iid))
        if changes:
            total = reprice(con, inv, percent, inv["etransfer_discount"])
            what += f" (total {money(inv['total_cents'])} → {money(total)})"
            set_status(con, inv, L.after_edit(state(inv), total))
        add_event(iid, what, con)
    flash(f"Card payments are {'on' if on else 'off'} for this invoice." + (f" The total is now {money(total)}." if changes else ""), "ok")
    return redirect(url_for("invoice_view", iid=iid))


def without_card_cost():
    """(recurring billings, drafts) that don't have the Card cost yet: their clients pay the typed price by card too."""
    return (q("""SELECT r.*, c.name AS client_name FROM recurring r JOIN clients c ON c.id=r.client_id
                 WHERE r.status!='ended' AND COALESCE(r.card_cost,'0')='0' AND COALESCE(r.card_payments,1)=1 ORDER BY c.name COLLATE NOCASE"""),
            q("SELECT * FROM invoices WHERE status=? AND paid_cents=0 AND total_cents>0 AND COALESCE(card_cost,'0')='0' AND COALESCE(card_payments,1)=1 ORDER BY id", (L.DRAFT,)))


def save_invoice(iid, data, items, old=None, new_status=L.DRAFT):
    """Create (iid=None) or update an invoice and its line items in one transaction."""
    totals = invoice_totals(items, data)
    con = db()
    ts = now_iso()
    user = current_user()
    with con:
        data["client_id"] = _client_id_for(con, data, user["id"])
        if iid is None:
            iid = _insert_invoice(con, data, items, user["id"], L.DRAFT, f"Created by {user['name']}")
        else:
            number = data["number"] or old["number"]
            con.execute(
                """UPDATE invoices SET number=?,client_name=?,client_email=?,client_phone=?,client_address=?,client_id=?,
                   issue_date=?,due_date=?,tax_name=?,tax_rate=?,discount_cents=?,notes=?,terms=?,subtotal_cents=?,
                   tax_cents=?,total_cents=?,etransfer_email=?,reminders=?,updated_at=? WHERE id=?""",
                (number, data["client_name"], data["client_email"], data["client_phone"], data["client_address"],
                 data["client_id"], data["issue_date"], data["due_date"], data["tax_name"], data["tax_rate"],
                 totals["discount"], data["notes"], data["terms"], totals["subtotal"], totals["tax"], totals["total"],
                 data.get("etransfer_email") or None, data.get("reminders"), ts, iid))
            _save_shipping(con, iid, data)
            con.execute("DELETE FROM items WHERE invoice_id=?", (iid,))
            _insert_items(con, "items", "invoice_id", iid, items, with_amount=True)
            change = (f" (total {money(old['total_cents'])} → {money(totals['total'])})"
                      if old["total_cents"] != totals["total"] else "")
            add_event(iid, f"Edited by {user['name']}{change}", con)
            if data.get("ship_tracking") and data["ship_tracking"] != (old["ship_tracking"] or ""):
                add_event(iid, f"Tracking number set to {data['ship_tracking']}", con)
            if old["reminders"] != data.get("reminders"):
                own = R.load(data.get("reminders"))
                add_event(iid, "Reminders changed to " + ("the default" if own is None else R.describe(own)), con)
            if card_on(old) and data.get("card_payments") == 0:
                con.execute("UPDATE invoices SET card_cost_was=? WHERE id=?", (old["card_cost"], iid))
            if card_on(old) != (data.get("card_payments") != 0):
                add_event(iid, f"Card payments turned {'off' if card_on(old) else 'on'} by {user['name']}", con)
            set_status(con, old, new_status)
    g.pop("settings", None)
    return iid


def set_status(con, inv, new_status, event=None, paid_delta=0, credit_delta=0):
    """Write a status decided by the lifecycle module, inside the caller's transaction."""
    ts = now_iso()
    con.execute(
        """UPDATE invoices SET status=?, paid_cents=paid_cents+?, credit_cents=credit_cents+?,
             sent_at=CASE WHEN ? IN ('sent','partial','paid') THEN COALESCE(sent_at, ?) ELSE sent_at END,
             paid_at=CASE WHEN ?='paid' THEN COALESCE(paid_at, ?) ELSE NULL END
           WHERE id=?""",
        (new_status, paid_delta, credit_delta, new_status, ts, new_status, ts, inv["id"]))
    if new_status in (L.PAID, L.VOID, L.DRAFT):
        close_etransfer(con, inv["id"], "closed")
    if event:
        add_event(inv["id"], event, con)
    if new_status == L.PAID and inv["status"] != L.PAID:
        add_event(inv["id"], "Paid in full", con)


# --------------------------------------------------------------------------
# Invoice view & actions
# --------------------------------------------------------------------------


def invoice_bundle(iid):
    items = q("SELECT * FROM items WHERE invoice_id=? ORDER BY position", (iid,))
    payments = q("SELECT p.*, u.name AS by_name FROM payments p LEFT JOIN users u ON u.id=p.created_by "
                 "WHERE invoice_id=? ORDER BY paid_on, id", (iid,))
    return items, payments


@app.route("/invoices/<int:iid>")
@login_required()
def invoice_view(iid):
    inv = get_invoice(iid)
    items, payments = invoice_bundle(iid)
    events = q("SELECT * FROM events WHERE invoice_id=? ORDER BY id DESC LIMIT 50", (iid,))
    mail_subject, mail_text, _ = invoice_email_parts(inv)
    share_ids = shared_with(iid)
    shared_people = [r["name"] for r in q("SELECT name FROM users WHERE id IN (%s) ORDER BY name"
                                          % ",".join("?" * len(share_ids)), tuple(share_ids))] if share_ids else []
    ad_users = q("SELECT id, name FROM users WHERE role=? AND active=1 AND id<>? ORDER BY name",
                 (L.ADVERTISING, inv["created_by"] or 0))
    return render_template("invoice_view.html", inv=inv, items=items, payments=payments, events=events,
                           smtp=smtp_ready(), today=today().isoformat(), acts=allowed(inv),
                           share_ids=share_ids, shared_people=shared_people, ad_users=ad_users,
                           mail_subject=mail_subject, mail_text=mail_text, bank_pending=bank_pending(iid),
                           rem_list=reminder_list(inv), rem_own=inv["reminders"] is not None, card=card_choice(inv))


def as_sent(iid, to="", kind="invoice"):
    """What the client gets, for the Preview: the email and their page. Call inside never_saved(): a draft shows as sent."""
    inv = get_invoice(iid)
    if inv["status"] == L.DRAFT:
        with db() as con:
            set_status(con, inv, L.after_send(state(inv)))
        inv = get_invoice(iid)
    items, payments = invoice_bundle(iid)
    page = render_template("public_invoice.html", inv=inv, items=items, payments=payments, preview=False, just_paid=False,
                           bank_pending=bank_pending(iid), public=True)
    out = {"number": inv["number"], "total": money(inv["total_cents"]), "page": _inert(page)}
    if smtp_ready():
        subject, _, html = invoice_email_parts(inv, for_preview=True, kind=kind)
        out["email"] = {"to": to or inv["client_email"] or "", "subject": subject, "html": _inert(html),
                        "file": pdf_name("Invoice", inv["number"]) if settings()["attach_pdf"] == "1" else ""}
    return out


def _inert(html):
    """For the Preview's frame, which runs no scripts and opens nothing: a link there does nothing instead of replacing the preview."""
    return re.sub(r"<head[^>]*>", lambda m: m.group(0) + '<base target="_blank">', html, count=1)


def _preview_errors(errors):
    return jsonify(errors=errors), 400


def _preview_invoice(iid, data, items, old=None, new_status=L.DRAFT):
    """The Preview of an invoice form: saved, shown, and thrown away."""
    with never_saved():
        shown = save_invoice(iid, data, items, old=old, new_status=new_status)
        if request.args.get("as") == "pdf":
            inv = get_invoice(shown)
            return _send_pdf(invoice_pdf_bytes(inv), pdf_name("Invoice", inv["number"]))
        return jsonify(as_sent(shown))


@app.post("/invoices/preview")
@login_required()
def invoice_new_preview():
    data, items, errors = read_new_invoice(request.form)
    return _preview_errors(errors) if errors else _preview_invoice(None, data, items)


@app.route("/invoices/<int:iid>/preview", methods=["GET", "POST"])
@login_required()
def invoice_preview(iid):
    inv = get_invoice(iid)
    if request.method == "GET":
        kind = request.args.get("kind") if request.args.get("kind") in BY_HAND else "invoice"
        with never_saved():
            return jsonify(as_sent(iid, request.args.get("to", "").strip()[:200], kind))
    try:
        L.require(state(inv), actor(), L.EDIT)
    except L.LifecycleError as e:
        return _preview_errors([str(e)])
    data, items, errors, new_status = read_invoice_edit(request.form, inv)
    return _preview_errors(errors) if errors else _preview_invoice(iid, data, items, inv, new_status)


@app.post("/invoices/<int:iid>/share")
@login_required()
def invoice_share(iid):
    inv = get_invoice(iid)
    try:
        L.require(state(inv), actor(), L.SHARE)
    except L.LifecycleError as e:
        return refuse(iid, e)
    allowed_ids = {r["id"]: r["name"] for r in q("SELECT id, name FROM users WHERE role=? AND active=1",
                                                  (L.ADVERTISING,))}
    wanted = {int(v) for v in request.form.getlist("user_id") if v.isdigit() and int(v) in allowed_ids}
    wanted.discard(inv["created_by"])
    current = set(shared_with(iid))
    added, removed = wanted - current, current - wanted
    who = current_user()["name"]
    with db() as con:
        for uid in added:
            con.execute("INSERT OR IGNORE INTO invoice_shares(invoice_id,user_id,shared_by,created_at) VALUES(?,?,?,?)",
                        (iid, uid, current_user()["id"], now_iso()))
        for uid in removed:
            con.execute("DELETE FROM invoice_shares WHERE invoice_id=? AND user_id=?", (iid, uid))
        if added:
            add_event(iid, f"Shared with {', '.join(sorted(allowed_ids[u] for u in added))} by {who}", con)
        if removed:
            names = sorted(allowed_ids.get(u) or q("SELECT name FROM users WHERE id=?", (u,), one=True)["name"]
                           for u in removed)
            add_event(iid, f"Stopped sharing with {', '.join(names)} by {who}", con)
    flash("Sharing updated." if added or removed else "No changes to sharing.", "ok")
    return redirect(url_for("invoice_view", iid=iid))


STATUS_ACTIONS = {
    "sent": (L.SEND, L.after_send, "Marked as sent"),
    "void": (L.VOID_IT, L.after_void, "Voided"),
    "reopen": (L.REOPEN, L.after_reopen, "Moved back to draft"),
}


@app.post("/invoices/<int:iid>/status")
@login_required()
def invoice_status(iid):
    inv = get_invoice(iid)
    if request.form.get("action") not in STATUS_ACTIONS:
        abort(400)
    action, after, label = STATUS_ACTIONS[request.form["action"]]
    try:
        L.require(state(inv), actor(), action)
        new_status = after(state(inv))
    except L.LifecycleError as e:
        return refuse(iid, e)
    with db() as con:
        set_status(con, inv, new_status, f"{label} by {current_user()['name']}")
    flash(f"{label}.", "ok")
    return redirect(url_for("invoice_view", iid=iid))


@app.post("/invoices/<int:iid>/payments")
@login_required()
def payment_add(iid):
    inv = get_invoice(iid)
    try:
        L.require(state(inv), actor(), L.RECORD_PAYMENT)
        amount = to_cents(request.form.get("amount"))
        credit = credit_tax = 0
        if request.form.get("method") == "e-Transfer":
            offer = etransfer_offer(inv)
            new_status, credit = L.after_etransfer(state(inv), amount, offer["discount"])
            credit_tax = L.share(offer["tax"], credit, offer["discount"])
        else:
            new_status = L.after_payment(state(inv), amount)
        paid_on = request.form.get("paid_on") or today().isoformat()
        datetime.strptime(paid_on, "%Y-%m-%d")
    except (L.LifecycleError, ValueError) as e:
        return refuse(iid, f"Payment not saved: {e}")
    method = request.form.get("method") if request.form.get("method") in PAY_METHODS else "Other"
    pend = bank_pending(iid) if method == "Helcim (bank)" else None
    if pend and pend["amount_cents"] != amount:
        pend = None
    with db() as con:
        con.execute("""INSERT INTO payments(invoice_id,method,amount_cents,paid_on,reference,note,created_by,created_at,
                       helcim_transaction_id,discount_cents,discount_tax_cents) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (iid, method, amount, paid_on, request.form.get("reference", "").strip(),
                     request.form.get("note", "").strip(), current_user()["id"], now_iso(),
                     pend["helcim_transaction_id"] if pend else None, credit, credit_tax))
        _want_receipt(con, inv, not request.form.get("receipt_form") or request.form.get("send_receipt") == "1")
        if method == "e-Transfer":
            close_etransfer(con, iid, "arrived")
        if pend:            # the Bank payment on its way is this one: don't record it again when it clears
            con.execute("UPDATE pending_bank SET status='cleared', resolved_at=? WHERE id=?", (now_iso(), pend["id"]))
        set_status(con, inv, new_status, f"{money(amount)} {method} payment recorded by {current_user()['name']}"
                   + (f" ({money(credit)} e-Transfer discount)" if credit else ""), paid_delta=amount, credit_delta=credit)
    _kick(run_receipts)
    flash(f"{money(amount)} payment recorded." + (f" The {money(credit)} e-Transfer discount was applied." if credit else ""), "ok")
    return redirect(url_for("invoice_view", iid=iid))


@app.post("/invoices/<int:iid>/payments/<int:pid>/delete")
@login_required()
def payment_delete(iid, pid):
    inv = get_invoice(iid)
    p = q("SELECT * FROM payments WHERE id=? AND invoice_id=?", (pid, iid), one=True)
    if not p:
        abort(404)
    try:
        L.require(state(inv), actor(), L.REMOVE_PAYMENT)
        new_status = L.after_payment_removed(state(inv), p["amount_cents"] + p["discount_cents"])
    except L.LifecycleError as e:
        return refuse(iid, e)
    with db() as con:
        con.execute("DELETE FROM payments WHERE id=?", (pid,))
        set_status(con, inv, new_status,
                   f"{money(p['amount_cents'])} {p['method']} payment removed by {current_user()['name']}",
                   paid_delta=-p["amount_cents"], credit_delta=-p["discount_cents"])
    flash("Payment removed.", "ok")
    return redirect(url_for("invoice_view", iid=iid))


@app.post("/invoices/<int:iid>/duplicate")
@login_required()
def invoice_duplicate(iid):
    inv = get_invoice(iid)
    s = settings()
    day = today()
    data = {k: inv[k] for k in ("client_name", "client_email", "client_phone", "client_address", "tax_name",
                                 "tax_rate", "notes", "terms", "etransfer_email", "reminders", "etransfer_discount",
                                 "card_cost", "client_address_parts", "card_payments")}
    if not has_card_cost(inv) and has_card_cost(s) and card_on(inv):         # made before there was one: the copy follows Settings
        data.update(card_cost=s["card_cost"], etransfer_discount=s["etransfer_discount"])
    data.update(issue_date=day.isoformat(),
                due_date=(day + timedelta(days=int(s["default_due_days"] or 0))).isoformat(), number="", save_client=False)
    items, amounts = with_card_cost(inv, data["card_cost"])
    data.update(shipping_of(inv), **amounts)
    data["ship_tracking"] = ""                              # a new parcel gets its own tracking number
    new_id = save_invoice(None, data, items)
    flash(f"Copied {inv['number']} into a new draft.", "ok")
    return redirect(url_for("invoice_edit", iid=new_id))


@app.post("/invoices/<int:iid>/delete")
@login_required()
def invoice_delete(iid):
    inv = get_invoice(iid)
    try:
        L.require(state(inv), actor(), L.DELETE)
    except L.LifecycleError as e:
        return refuse(iid, e)
    x("DELETE FROM invoices WHERE id=?", (iid,))
    flash(f"Invoice {inv['number']} deleted.", "ok")
    return redirect(url_for("dashboard"))


# --------------------------------------------------------------------------
# Email
# --------------------------------------------------------------------------


EMAIL_KINDS = {"invoice": ("email_subject", "email_body"), "reminder": ("reminder_subject", "reminder_body"),
               "overdue": ("overdue_subject", "overdue_body"), "receipt": ("receipt_subject", "receipt_body"),
               "credit": ("credit_subject", "credit_body")}
BY_HAND = ("invoice", "reminder", "overdue")        # the kinds a person can send or preview from the invoice page


def invoice_email_parts(inv, for_preview=False, kind="invoice", extra=None, receipt=None):
    """Subject, plain text and HTML for an invoice email: the message from Settings plus a full summary."""
    s = settings()
    subject_key, body_key = EMAIL_KINDS[kind]
    items = q("SELECT * FROM items WHERE invoice_id=? ORDER BY position", (inv["id"],))
    payments = q("SELECT * FROM payments WHERE invoice_id=? ORDER BY paid_on, id", (inv["id"],))
    message = fill_template(s[body_key], inv, extra=extra)
    ctx = dict(inv=inv, items=items, payments=payments, message=message, link=public_url(inv),
               balance=L.balance(L.Invoice.from_row(inv)), bank_pending=bank_pending(inv["id"]), on_way=etransfer_on_way(inv["id"]),
               etransfer=etransfer_email_for(inv),
               offer=etransfer_offer(inv), receipt=receipt,
               logo_src=(url_for("uploads", name=s["logo"]) if for_preview else "cid:logo") if s["logo"] else "")
    return (fill_template(s[subject_key], inv, extra=extra), render_template("email_invoice.txt", **ctx),
            render_template("email_invoice.html", **ctx))


def send_invoice_email(inv, to, kind="invoice", extra=None, receipt=None, files=None):
    s = settings()
    subject, text, html = invoice_email_parts(inv, kind=kind, extra=extra, receipt=receipt)
    files = list(files or [])
    if not files and s["attach_pdf"] == "1":
        try:
            files = [(pdf_name("Invoice", inv["number"]), invoice_pdf_bytes(inv))]
        except Exception:  # noqa: BLE001 - the email matters more than its attachment
            log.exception("No PDF for %s", inv["number"])
    send_email(to, subject, text, reply_to=s["business_email"] or None, html=html,
               logo_path=os.path.join(UPLOAD_DIR, s["logo"]) if s["logo"] else None, files=files)


# --------------------------------------------------------------------------
# PDF
# --------------------------------------------------------------------------


def pdf_name(kind, number):
    return f"{kind} {re.sub(r'[^A-Za-z0-9_-]+', '-', number)}.pdf"


def _pdf_base(inv, title, state_, footer):
    s = settings()
    accent = s["accent_color"] if re.fullmatch(r"#[0-9a-fA-F]{6}", s["accent_color"] or "") else "#df620c"
    return {"title": title, "state": state_, "accent": accent, "footer": footer,
            "logo": os.path.join(UPLOAD_DIR, s["logo"]) if s["logo"] else "",
            "business": [s["business_name"], s["business_address"], s["business_phone"], s["business_email"],
                         s["business_website"], f"{s['tax_number_label']} {s['tax_number']}" if s["tax_number"] else ""],
            "bill_to": [inv["client_name"], inv["client_address"], inv["client_email"], inv["client_phone"]],
            "other_title": "", "other": []}


def invoice_pdf_bytes(inv):
    s = settings()
    items, payments = invoice_bundle(inv["id"])
    bal, offer, tax = L.balance(L.Invoice.from_row(inv)), etransfer_offer(inv), inv["tax_name"] or "Tax"
    d = _pdf_base(inv, s["invoice_title"], status_label(doc_state(inv)) if doc_state(inv) else "", f"{s['invoice_title']} {inv['number']}")
    d["meta"] = [("Invoice #", inv["number"]), ("Issued", datefmt(inv["issue_date"])), ("Due", datefmt(inv["due_date"])),
                 ("Balance due", money(bal))]
    if inv["ship"]:
        here = "pickup" in (inv["ship_method"] or "").lower()
        d.update(other_title="Shipping", other=[inv["ship_to"] or ("" if here else inv["client_address"]), inv["ship_method"],
                                                f"Tracking: {inv['ship_tracking']}" if inv["ship_tracking"] else ""])
    d["lines"] = []
    for it in items:
        notes = [] if it["taxable"] or not inv["tax_cents"] else [f"No {tax}"]
        if inv["ship"] and inv["ship_mode"] == "items" and it["ship_cents"]:
            notes.append(f"Shipping {money(it['ship_cents'])}" + ("" if float(it["qty"]) == 1 else " each"))
        d["lines"].append((it["description"], ", ".join(notes), fmt_qty(it["qty"]), money(it["unit_cents"]), money(it["amount_cents"])))
    t = [("Subtotal", money(inv["subtotal_cents"]), "")]
    if inv["discount_cents"]:
        t.append(("Discount", f"-{money(inv['discount_cents'])}", ""))
    if inv["ship"]:
        t.append(("Shipping", money(inv["ship_cents"]), ""))
    if inv["tax_cents"] or float(inv["tax_rate"] or 0) > 0:
        t.append((f"{tax} ({fmt_qty(inv['tax_rate'])}%)", money(inv["tax_cents"]), ""))
    t.append((f"Total {s['currency']}", money(inv["total_cents"]), "grand"))
    for p in payments:
        t.append((f"Paid {datefmt(p['paid_on'])}, {p['method']}", f"-{money(p['amount_cents'])}", ""))
        if p["discount_cents"]:
            t.append(("e-Transfer discount" + (f" ({tax} {money(p['discount_tax_cents'])} incl.)" if p["discount_tax_cents"] else ""),
                      f"-{money(p['discount_cents'])}", ""))
    for r in refunds_of(inv):
        t.append((f"Refunded {datefmt(r['refunded_on'])}, {r['method']}", money(r["amount_cents"] + r["discount_back_cents"]), ""))
    for c in credits_of(inv):
        t.append((f"Credit note {c['number']}", f"-{money(c['amount_cents'])}", ""))
    if payments or credits_of(inv):
        t.append(("Balance due", money(bal), "grand"))
    pay = bal > 0 and inv["status"] != L.VOID and not bank_pending(inv["id"]) and not etransfer_on_way(inv["id"])
    if pay and offer["discount"]:
        t.append((f"By e-Transfer (save {money(offer['discount'])}" + (f", {tax} incl.)" if offer["tax"] else ")"), money(offer["due"]), "save"))
    d["totals"] = t
    how = []
    if pay and s["etransfer_enabled"] == "1":
        how.append(fill_template(s["etransfer_instructions"], inv, True))
    if pay and card_ready(inv):
        how.append(f"Pay {'by card or bank' if s['helcim_fee'] == '1' else 'by credit or debit card'} online: {public_url(inv)}")
    d["sections"] = [("How to pay", "\n".join(how)), ("", inv["notes"]), ("", inv["terms"])]
    return PDF.make(d)


def credit_pdf_bytes(inv, note):
    """What Canada's credit note rules ask for: that it is one, both names, the registration number, the dates, the tax."""
    s, tax = settings(), inv["tax_name"] or "Tax"
    d = _pdf_base(inv, "Credit note", "", f"Credit note {note['number']} for invoice {inv['number']}")
    d["meta"] = [("Credit note #", note["number"]), ("Date", datefmt(note["issued_on"])), ("For invoice", inv["number"]),
                 ("Invoice date", datefmt(inv["issue_date"]))]
    net = note["amount_cents"] - note["tax_cents"]
    d["lines"] = [(note["reason"], f"Credit for invoice {inv['number']}", "1", money(net), money(net))]
    d["totals"] = [("Price credited", money(net), ""), (f"{tax} credited ({fmt_qty(inv['tax_rate'])}%)", money(note["tax_cents"]), ""),
                   (f"Total credited {s['currency']}", money(note["amount_cents"]), "grand")]
    d["sections"] = [("", f"This is a credit note. It lowers invoice {inv['number']} by {money(note['amount_cents'])}"
                          + (f", including {money(note['tax_cents'])} {tax}." if note["tax_cents"] else "."))]
    return PDF.make(d)


def _send_pdf(data, name):
    return Response(data, mimetype="application/pdf", headers={"Content-Disposition": f'inline; filename="{name}"',
                                                             "Cache-Control": "private, no-store", "X-Robots-Tag": "noindex"})


@app.route("/invoices/<int:iid>/pdf")
@login_required()
def invoice_pdf(iid):
    inv = get_invoice(iid)
    return _send_pdf(invoice_pdf_bytes(inv), pdf_name("Invoice", inv["number"]))


@app.route("/invoices/<int:iid>/credit/<int:cid>")
@login_required()
def invoice_credit_pdf(iid, cid):
    inv = get_invoice(iid)
    note = q("SELECT * FROM credit_notes WHERE id=? AND invoice_id=?", (cid, iid), one=True)
    if not note:
        abort(404)
    return _send_pdf(credit_pdf_bytes(inv, note), pdf_name("Credit note", note["number"]))


@app.route("/i/<token>/pdf")
def public_pdf(token):
    inv = public_invoice_or_404(token)
    if inv["status"] == L.DRAFT and not can_see(inv):
        abort(404)
    return _send_pdf(invoice_pdf_bytes(inv), pdf_name("Invoice", inv["number"]))


@app.route("/i/<token>/credit/<int:cid>")
def public_credit_pdf(token, cid):
    inv = public_invoice_or_404(token)
    note = q("SELECT * FROM credit_notes WHERE id=? AND invoice_id=?", (cid, inv["id"]), one=True)
    if not note:
        abort(404)
    return _send_pdf(credit_pdf_bytes(inv, note), pdf_name("Credit note", note["number"]))


# --------------------------------------------------------------------------
# Receipts
# --------------------------------------------------------------------------


def _want_receipt(con, inv, wanted=True):
    """Mark the Payment just added so a receipt is emailed. In the caller's transaction."""
    if wanted and inv["client_email"] and settings()["receipts_enabled"] == "1" and smtp_ready():
        con.execute("UPDATE payments SET receipt='due' WHERE id=(SELECT MAX(id) FROM payments WHERE invoice_id=?)", (inv["id"],))


def _kick(job):
    """Run a job now, without making the person wait. The scheduler runs it again later if this is cut short."""
    import threading

    def go():
        try:
            with app.test_request_context(base_url=BASE_URL or "http://localhost/"):
                job()
        except Exception:  # noqa: BLE001
            log.exception("%s failed", job.__name__)

    threading.Thread(target=go, daemon=True, name=job.__name__).start()


def run_receipts():
    """Email every receipt that is due, each claimed first so it can't go out twice."""
    if not smtp_ready():
        return []
    sent = []
    old = (datetime.now(timezone.utc) - timedelta(hours=48)).strftime("%Y-%m-%d %H:%M:%S")
    for p in q("SELECT * FROM payments WHERE receipt='due'"):
        state_ = "sending" if p["created_at"] > old else "skipped"
        with db() as con:
            if not con.execute("UPDATE payments SET receipt=? WHERE id=? AND receipt='due'", (state_, p["id"])).rowcount:
                continue
        if state_ == "sending" and send_receipt(p):
            sent.append(p["id"])
    return sent


def send_receipt(p):
    inv = q("SELECT * FROM invoices WHERE id=?", (p["invoice_id"],), one=True)
    extra = {"payment": money(p["amount_cents"]), "payment_method": p["method"], "payment_date": datefmt(p["paid_on"])}
    try:
        send_invoice_email(inv, inv["client_email"], "receipt", extra=extra, receipt=p)
    except Exception as e:  # noqa: BLE001
        log.exception("Receipt failed for %s", inv["number"])
        x("UPDATE payments SET receipt='failed' WHERE id=?", (p["id"],))
        add_event(inv["id"], f"Receipt for {money(p['amount_cents'])} to {inv['client_email']} failed: {e}")
        return False
    x("UPDATE payments SET receipt='sent' WHERE id=?", (p["id"],))
    add_event(inv["id"], f"Receipt for {money(p['amount_cents'])} emailed to {inv['client_email']}")
    return True


@app.post("/invoices/<int:iid>/payments/<int:pid>/receipt")
@login_required()
def payment_receipt(iid, pid):
    inv = get_invoice(iid)
    p = q("SELECT * FROM payments WHERE id=? AND invoice_id=?", (pid, iid), one=True)
    if not p:
        abort(404)
    if not inv["client_email"] or not smtp_ready():
        flash("Receipt: add a client email and set up email sending first.", "error")
    elif send_receipt(p):
        flash(f"Receipt emailed to {inv['client_email']}.", "ok")
    else:
        flash("Receipt: the email couldn't be sent. Try again in a few minutes.", "error")
    return redirect(url_for("invoice_view", iid=iid))


# --------------------------------------------------------------------------
# Refunds and credit notes (recorded here; the money itself is sent back in Helcim or by e-Transfer)
# --------------------------------------------------------------------------


def refunds_of(inv):
    return q("SELECT * FROM refunds WHERE invoice_id=? ORDER BY refunded_on, id", (inv["id"],))


def credits_of(inv):
    return q("SELECT * FROM credit_notes WHERE invoice_id=? ORDER BY issued_on, id", (inv["id"],))


def doc_state(inv):
    """The word stamped on the document, or ''."""
    st = display_status(inv)
    i = L.Invoice.from_row(inv)
    if i.refunded_cents and L.net_paid(i) == 0 and L.balance(i) == 0:
        return "refunded"
    return st if st in (L.PAID, L.VOID, "overdue") else ""


app.jinja_env.globals.update(refunds_of=refunds_of, credits_of=credits_of, doc_state=doc_state)


def _reversal_form(what):
    """(amount, date, reason) from the refund or credit form; LifecycleError says what to fix."""
    try:
        amount = to_cents(request.form.get("amount"))
    except ValueError as e:
        raise L.LifecycleError(f"{what} amount: {e}.") from None
    try:
        on = date.fromisoformat(request.form.get("on") or today().isoformat())
    except ValueError:
        raise L.LifecycleError(f"{what} date: choose a date.") from None
    reason = request.form.get("reason", "").strip()[:300]
    if not reason:
        raise L.LifecycleError(f"{what} reason: say what it's for. It's printed on the credit note.")
    return amount, on.isoformat(), reason


def _add_credit_note(con, inv, amount, on, reason):
    before = con.execute("SELECT COALESCE(SUM(amount_cents),0), COALESCE(SUM(tax_cents),0) FROM credit_notes WHERE invoice_id=?",
                         (inv["id"],)).fetchone()
    tax = L.credit_note_tax(inv["tax_cents"], inv["total_cents"], before[0], before[1], amount)
    row = con.execute("SELECT value FROM settings WHERE key='next_credit_number'").fetchone()
    n = int(row[0]) if row else int(DEFAULTS["next_credit_number"])
    while con.execute("SELECT 1 FROM credit_notes WHERE number=?", (f"CN-{n}",)).fetchone():
        n += 1
    con.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('next_credit_number',?)", (str(n + 1),))
    cid = con.execute("INSERT INTO credit_notes(number,invoice_id,issued_on,reason,amount_cents,tax_cents,created_by,created_at) "
                      "VALUES(?,?,?,?,?,?,?,?)", (f"CN-{n}", inv["id"], on, reason, amount, tax, current_user()["id"], now_iso())).lastrowid
    return cid, f"CN-{n}"


def _move(con, inv, refunded=0, credited=0):
    """Change the refund and credit totals, unless someone else changed them since this page was loaded."""
    if not con.execute("UPDATE invoices SET refunded_cents=refunded_cents+?, credited_cents=credited_cents+? "
                       "WHERE id=? AND refunded_cents=? AND credited_cents=? AND paid_cents=?",
                       (refunded, credited, inv["id"], inv["refunded_cents"], inv["credited_cents"], inv["paid_cents"])).rowcount:
        raise L.LifecycleError("This invoice just changed. Check it and try again.")


@app.post("/invoices/<int:iid>/refund")
@login_required()
def invoice_refund(iid):
    inv = get_invoice(iid)
    try:
        L.require(state(inv), actor(), L.REFUND)
        amount, on, reason = _reversal_form("Refund")
        out = L.after_refund(state(inv), amount, request.form.get("still_owed") == "1")
        method = request.form.get("method") if request.form.get("method") in PAY_METHODS else "Other"
        with db() as con:
            cid, number = _add_credit_note(con, inv, out.credit_note_cents, on, reason) if out.credit_note_cents else (None, "")
            given = con.execute("SELECT COALESCE(SUM(discount_cents),0), COALESCE(SUM(discount_tax_cents),0) FROM payments "
                                "WHERE invoice_id=?", (iid,)).fetchone()
            back = con.execute("SELECT COALESCE(SUM(discount_back_cents),0), COALESCE(SUM(discount_back_tax_cents),0) FROM refunds "
                               "WHERE invoice_id=?", (iid,)).fetchone()
            back_tax = L.share(given[1], back[0] + out.discount_back_cents, given[0]) - back[1] if out.discount_back_cents else 0
            con.execute("""INSERT INTO refunds(invoice_id,amount_cents,method,refunded_on,reason,reference,discount_back_cents,
                           credit_note_id,created_by,created_at,discount_back_tax_cents) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                        (iid, amount, method, on, reason, request.form.get("reference", "").strip()[:100], out.discount_back_cents,
                         cid, current_user()["id"], now_iso(), back_tax))
            _move(con, inv, refunded=amount, credited=out.credit_note_cents)
            set_status(con, inv, out.status, f"{money(amount)} {method} refund recorded by {current_user()['name']}: {reason}"
                       + (f" (credit note {number})" if number else " (still owed)"), credit_delta=-out.discount_back_cents)
    except L.LifecycleError as e:
        return refuse(iid, e)
    flash(f"{money(amount)} refund recorded." + (f" Credit note {number} was made." if number else ""), "ok")
    _email_credit(iid, cid, f"We refunded {money(amount)} for invoice {inv['number']}.")
    return redirect(url_for("invoice_view", iid=iid))


@app.post("/invoices/<int:iid>/credit")
@login_required()
def invoice_credit(iid):
    inv = get_invoice(iid)
    try:
        L.require(state(inv), actor(), L.CREDIT)
        amount, on, reason = _reversal_form("Credit")
        new_status = L.after_credit(state(inv), amount)
        with db() as con:
            cid, number = _add_credit_note(con, inv, amount, on, reason)
            _move(con, inv, credited=amount)
            set_status(con, inv, new_status, f"Credit note {number} for {money(amount)} by {current_user()['name']}: {reason}")
    except L.LifecycleError as e:
        return refuse(iid, e)
    flash(f"Credit note {number} for {money(amount)} was made.", "ok")
    _email_credit(iid, cid, f"We lowered invoice {inv['number']} by {money(amount)}.")
    return redirect(url_for("invoice_view", iid=iid))


def _email_credit(iid, cid, sentence):
    """Email the Credit note, if asked to. A failed email never undoes what was recorded."""
    inv = q("SELECT * FROM invoices WHERE id=?", (iid,), one=True)
    if not cid or request.form.get("email") != "1" or not inv["client_email"] or not smtp_ready():
        return
    note = q("SELECT * FROM credit_notes WHERE id=?", (cid,), one=True)
    try:
        send_invoice_email(inv, inv["client_email"], "credit", extra={"credit_number": note["number"], "credit_sentence": sentence},
                           files=[(pdf_name("Credit note", note["number"]), credit_pdf_bytes(inv, note))])
    except Exception as e:  # noqa: BLE001
        log.exception("Credit note email failed")
        flash(f"Credit note {note['number']} was saved, but the email couldn't be sent: {e}", "error")
        return
    add_event(iid, f"Credit note {note['number']} emailed to {inv['client_email']}")


@app.post("/invoices/<int:iid>/refund/<int:rid>/delete")
@login_required()
def invoice_refund_delete(iid, rid):
    inv = get_invoice(iid)
    r = q("SELECT * FROM refunds WHERE id=? AND invoice_id=?", (rid, iid), one=True)
    if not r:
        abort(404)
    note = q("SELECT * FROM credit_notes WHERE id=?", (r["credit_note_id"],), one=True) if r["credit_note_id"] else None
    try:
        L.require(state(inv), actor(), L.UNDO_REFUND)
        amount = note["amount_cents"] if note else 0
        new_status = L.after_undo(state(inv), r["amount_cents"], amount, r["discount_back_cents"])
        with db() as con:
            _move(con, inv, refunded=-r["amount_cents"], credited=-amount)
            con.execute("DELETE FROM refunds WHERE id=?", (rid,))
            if note:
                con.execute("DELETE FROM credit_notes WHERE id=?", (note["id"],))
            set_status(con, inv, new_status, f"{money(r['amount_cents'])} refund removed by {current_user()['name']}"
                       + (f" (credit note {note['number']} cancelled)" if note else ""), credit_delta=r["discount_back_cents"])
    except L.LifecycleError as e:
        return refuse(iid, e)
    flash("Refund removed.", "ok")
    return redirect(url_for("invoice_view", iid=iid))


@app.post("/invoices/<int:iid>/credit/<int:cid>/delete")
@login_required()
def invoice_credit_delete(iid, cid):
    inv = get_invoice(iid)
    note = q("SELECT * FROM credit_notes WHERE id=? AND invoice_id=?", (cid, iid), one=True)
    if not note:
        abort(404)
    try:
        L.require(state(inv), actor(), L.UNDO_REFUND)
        if q("SELECT 1 FROM refunds WHERE credit_note_id=?", (cid,), one=True):
            raise L.LifecycleError("This credit note belongs to a refund. Remove the refund instead.")
        new_status = L.after_undo(state(inv), 0, note["amount_cents"], 0)
        with db() as con:
            _move(con, inv, credited=-note["amount_cents"])
            con.execute("DELETE FROM credit_notes WHERE id=?", (cid,))
            set_status(con, inv, new_status, f"Credit note {note['number']} cancelled by {current_user()['name']}")
    except L.LifecycleError as e:
        return refuse(iid, e)
    flash(f"Credit note {note['number']} cancelled.", "ok")
    return redirect(url_for("invoice_view", iid=iid))


# --------------------------------------------------------------------------
# Reports (Admin + Studio Manager)
# --------------------------------------------------------------------------


@app.route("/reports")
@login_required(*SEE_ALL_ROLES)
def reports_page():
    name, first, last, problem = RP.chosen(request.args, today())
    if problem:
        flash(f"Report dates: {problem}", "error")
    return render_template("reports.html", r=report_data(first, last), name=name, first=first, last=last, periods=RP.PERIODS,
                           aging=aging_data(today()))


def report_data(first, last):
    span = (first.isoformat(), last.isoformat())
    done = "i.status IN ('sent','partial','paid')"
    got = {r["method"]: {"n": r["n"], "in": r["v"], "out": 0} for r in q(
        "SELECT method, COUNT(*) n, SUM(amount_cents) v FROM payments WHERE paid_on BETWEEN ? AND ? GROUP BY method", span)}
    for r in q("SELECT method, SUM(amount_cents) v FROM refunds WHERE refunded_on BETWEEN ? AND ? GROUP BY method", span):
        got.setdefault(r["method"], {"n": 0, "in": 0, "out": 0})["out"] = r["v"]
    inv = q(f"""SELECT COUNT(*) n, COALESCE(SUM(subtotal_cents),0) subtotal, COALESCE(SUM(discount_cents),0) discount,
                COALESCE(SUM(ship_cents),0) ship, COALESCE(SUM(tax_cents),0) tax, COALESCE(SUM(total_cents),0) total
                FROM invoices i WHERE {done} AND issue_date BETWEEN ? AND ?""", span, one=True)
    notes = q("SELECT COUNT(*) n, COALESCE(SUM(amount_cents),0) v, COALESCE(SUM(tax_cents),0) tax FROM credit_notes "
              "WHERE issued_on BETWEEN ? AND ?", span, one=True)
    taxes = {}
    for r in q(f"""SELECT COALESCE(NULLIF(tax_name,''),'Tax') name, tax_rate rate, SUM(tax_cents) v FROM invoices i
                   WHERE {done} AND issue_date BETWEEN ? AND ? GROUP BY 1,2""", span):
        taxes[(r["name"], r["rate"])] = [r["v"], 0]
    for r in q("""SELECT COALESCE(NULLIF(i.tax_name,''),'Tax') name, i.tax_rate rate, SUM(c.tax_cents) v FROM credit_notes c
                  JOIN invoices i ON i.id=c.invoice_id WHERE c.issued_on BETWEEN ? AND ? GROUP BY 1,2""", span):
        taxes.setdefault((r["name"], r["rate"]), [0, 0])[1] = r["v"]
    # the tax inside e-Transfer discounts was never collected: it's credited on the day of the Payment, and comes back with a Refund
    for sign, sql in ((1, "SELECT i.tax_name, i.tax_rate, SUM(p.discount_tax_cents) v FROM payments p JOIN invoices i ON i.id=p.invoice_id "
                          "WHERE p.paid_on BETWEEN ? AND ? GROUP BY 1,2"),
                      (-1, "SELECT i.tax_name, i.tax_rate, SUM(r.discount_back_tax_cents) v FROM refunds r JOIN invoices i ON i.id=r.invoice_id "
                           "WHERE r.refunded_on BETWEEN ? AND ? GROUP BY 1,2")):
        for r in q(sql, span):
            if r["v"]:
                taxes.setdefault((r["tax_name"] or "Tax", r["tax_rate"]), [0, 0])[1] += sign * r["v"]
    discounts = q("SELECT COALESCE(SUM(discount_cents),0) v FROM payments WHERE paid_on BETWEEN ? AND ?", span, one=True)["v"] \
        - q("SELECT COALESCE(SUM(discount_back_cents),0) v FROM refunds WHERE refunded_on BETWEEN ? AND ?", span, one=True)["v"]
    months = []
    for m in RP.months_between(first, last)[-24:]:
        a, b = max(m, first).isoformat(), min(RP.period("this_month", m)[1], last).isoformat()
        months.append((m, q(f"SELECT COALESCE(SUM(total_cents),0) v FROM invoices i WHERE {done} AND issue_date BETWEEN ? AND ?", (a, b), one=True)["v"],
                       q("SELECT COALESCE(SUM(amount_cents),0) v FROM payments WHERE paid_on BETWEEN ? AND ?", (a, b), one=True)["v"]
                       - q("SELECT COALESCE(SUM(amount_cents),0) v FROM refunds WHERE refunded_on BETWEEN ? AND ?", (a, b), one=True)["v"]))
    return {"got": sorted(got.items(), key=lambda kv: -kv[1]["in"]), "received": sum(g["in"] for g in got.values()),
            "refunded": sum(g["out"] for g in got.values()), "inv": inv, "notes": notes, "discounts": discounts, "months": months,
            "taxes": [(n, rate, v[0], v[1]) for (n, rate), v in sorted(taxes.items()) if v[0] or v[1]],
            "tax_net": sum(v[0] - v[1] for v in taxes.values())}


def aging_data(day):
    groups, clients = [0] * len(RP.AGES), {}
    for i in q("SELECT * FROM invoices WHERE status IN (?,?)", L.OPEN_STATUSES):
        owed = L.balance(L.Invoice.from_row(i))
        if not owed:
            continue
        k = RP.age_group(date.fromisoformat(i["due_date"]), day)
        groups[k] += owed
        c = clients.setdefault(i["client_name"], {"owed": 0, "late": 0, "n": 0, "oldest": i["due_date"]})
        c["owed"] += owed
        c["late"] += owed if k else 0
        c["n"] += 1
        c["oldest"] = min(c["oldest"], i["due_date"])
    return {"groups": list(zip(RP.AGES, groups)), "total": sum(groups),
            "clients": sorted(clients.items(), key=lambda kv: (-kv[1]["late"], -kv[1]["owed"]))}


@app.route("/reports/payments.csv")
@login_required(*SEE_ALL_ROLES)
def reports_payments_csv():
    _name, first, last, _problem = RP.chosen(request.args, today())
    span = (first.isoformat(), last.isoformat())
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Date", "Type", "Invoice", "Client", "Method", "Amount", "e-Transfer discount", "Reference", "Note"])
    rows = [(r["paid_on"], "Payment", r["number"], r["client_name"], r["method"], plain_money(r["amount_cents"]),
             plain_money(r["discount_cents"]), r["reference"], r["note"]) for r in q(
        "SELECT p.*, i.number, i.client_name FROM payments p JOIN invoices i ON i.id=p.invoice_id WHERE p.paid_on BETWEEN ? AND ?", span)]
    rows += [(r["refunded_on"], "Refund", r["number"], r["client_name"], r["method"], "-" + plain_money(r["amount_cents"]),
              "-" + plain_money(r["discount_back_cents"]) if r["discount_back_cents"] else "0.00", r["reference"], r["reason"]) for r in q(
        "SELECT f.*, i.number, i.client_name FROM refunds f JOIN invoices i ON i.id=f.invoice_id WHERE f.refunded_on BETWEEN ? AND ?", span)]
    for r in sorted(rows, key=lambda r: (r[0], r[2])):
        w.writerow([csv_safe(v) for v in r])
    return Response(out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=payments-{first}-to-{last}.csv"})


def csv_safe(v):
    """Text a client typed can't become a spreadsheet formula. Amounts are left alone."""
    v = "" if v is None else str(v)
    risky = v.startswith(("=", "+", "@", "\t", "\r")) or (v.startswith("-") and not re.fullmatch(r"-\d+(\.\d+)?", v))
    return "'" + v if risky else v


@app.route("/invoices/<int:iid>/email-preview")
@login_required()
def invoice_email_preview(iid):
    kind = request.args.get("kind") if request.args.get("kind") in BY_HAND else "invoice"
    inv = get_invoice(iid)
    subject, _, html = invoice_email_parts(inv, for_preview=True, kind=kind)
    return html.replace("<title></title>", f"<title>{escape_html(subject)}</title>", 1)


def escape_html(t):
    from markupsafe import escape
    return str(escape(t))


def smtp_ready():
    c = smtp_config()
    return bool(c["host"] and c["from"])


def send_email(to, subject, body, reply_to=None, html=None, logo_path=None, files=()):
    """Send an email. With html, it's sent as text + HTML (logo embedded, not loaded from the web)."""
    msg = EmailMessage()
    cfg = smtp_config()
    msg["From"] = cfg["from"]
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    sender_domain = (re.search(r"@([\w.-]+)", cfg["from"] or "") or [None, None])[1]
    msg["Message-ID"] = make_msgid(domain=sender_domain)
    if reply_to:
        msg["Reply-To"] = reply_to
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")
        if logo_path and os.path.exists(logo_path):
            ext = logo_path.rsplit(".", 1)[-1].lower()
            with open(logo_path, "rb") as f:
                msg.get_payload()[1].add_related(f.read(), maintype="image",
                                                  subtype="jpeg" if ext in ("jpg", "jpeg") else ext, cid="<logo>")
    for name, data in files:
        msg.add_attachment(data, maintype="application", subtype="pdf", filename=name)
    host = cfg["host"]
    port = int(cfg["port"] or 587)
    security = (cfg["security"] or "starttls").lower()
    if security == "ssl":
        server = smtplib.SMTP_SSL(host, port, timeout=20)
    else:
        server = smtplib.SMTP(host, port, timeout=20)
        if security == "starttls":
            server.starttls()
    try:
        if cfg["user"]:
            server.login(cfg["user"], cfg["password"])
        server.send_message(msg)
    finally:
        server.quit()


@app.post("/invoices/<int:iid>/email")
@login_required()
def invoice_email(iid):
    inv = get_invoice(iid)
    try:
        L.require(state(inv), actor(), L.EMAIL)
    except L.LifecycleError as e:
        return refuse(iid, e)
    to = request.form.get("to", "").strip() or inv["client_email"]
    if not to:
        flash("Add a client email first.", "error")
        return redirect(url_for("invoice_view", iid=iid))
    if not smtp_ready():
        flash("Email sending isn't set up (SMTP settings). Use 'Open in email app' instead.", "error")
        return redirect(url_for("invoice_view", iid=iid))
    kind = request.form.get("kind") if request.form.get("kind") in BY_HAND else "invoice"
    if kind != "invoice" and not L.client_should_pay(state(inv)):
        flash("There's nothing to remind the client about right now.", "error")
        return redirect(url_for("invoice_view", iid=iid))
    try:
        send_invoice_email(inv, to, kind)
    except Exception as e:  # noqa: BLE001
        log.exception("Email failed")
        flash(f"Email failed: {e}", "error")
        return redirect(url_for("invoice_view", iid=iid))
    with db() as con:
        new_status = L.after_send(state(inv)) if inv["status"] == L.DRAFT else inv["status"]
        set_status(con, inv, new_status, f"{'Emailed' if kind == 'invoice' else 'Reminder emailed'} to {to} by {current_user()['name']}")
    flash(f"{'Invoice' if kind == 'invoice' else 'Reminder'} emailed to {to}.", "ok")
    return redirect(url_for("invoice_view", iid=iid))


# --------------------------------------------------------------------------
# Public (client-facing) invoice page + Helcim
# --------------------------------------------------------------------------


def public_invoice_or_404(token):
    inv = q("SELECT i.*, u.name AS artist_name FROM invoices i LEFT JOIN users u ON u.id=i.created_by WHERE token=?",
            (token,), one=True)
    if not inv:
        abort(404)
    return inv


def helcim_ready():
    return bool(helcim_token()) and settings()["helcim_enabled"] == "1"


def card_ready(inv):
    """The client may pay this invoice online with Helcim."""
    return helcim_ready() and card_on(inv)


app.jinja_env.globals.update(helcim_ready=helcim_ready, card_ready=card_ready, card_on=card_on)


# Chat apps and mail scanners fetch a link to preview or check it. "(?<!cu)bot": CUBOT is a phone brand.
MACHINES = re.compile(r"(?<!cu)bot\b|crawl|spider|preview|facebookexternalhit|whatsapp/|skypeuri|embedly|pagerenderer|"
                      r"imageproxy|headless|safelinks|proofpoint|mimecast|barracuda|curl/|wget/|python-|go-http|okhttp|"
                      r"java/|libwww|httpclient|axios/|node-fetch|undici", re.I)


def fetched_by_machine():
    """This request looks like a link preview, a scanner or a prefetch, not a person opening the page."""
    h = request.headers
    agent = h.get("User-Agent", "")
    if request.method == "HEAD" or not agent or MACHINES.search(agent):
        return True
    if "prefetch" in (h.get("Sec-Purpose", "") + h.get("Purpose", "") + h.get("X-Moz", "")).lower():
        return True
    return h.get("Sec-Fetch-Mode", "navigate") != "navigate"


@app.route("/i/<token>")
def public_invoice(token):
    inv = public_invoice_or_404(token)
    preview = can_see(inv)
    if inv["status"] == L.DRAFT and not preview:
        return render_template("public_invoice.html", inv=inv, updating=True, public=True)
    if not current_user() and not inv["viewed_at"] and not fetched_by_machine():
        x("UPDATE invoices SET viewed_at=? WHERE id=?", (now_iso(), inv["id"]))
        add_event(inv["id"], "Client opened the invoice link")
    items, payments = invoice_bundle(inv["id"])
    return render_template("public_invoice.html", inv=inv, items=items, payments=payments, preview=preview,
                           just_paid=request.args.get("paid") == "1", bank_pending=bank_pending(inv["id"]), public=True)


@app.post("/i/<token>/etransfer")
def client_said_etransfer(token):
    """The client says they sent an e-Transfer (or takes it back). Nothing is recorded as paid."""
    inv = public_invoice_or_404(token)
    page = redirect(url_for("public_invoice", token=token))
    if can_see(inv):
        flash("This is a preview, so nothing was saved. Only your client can use this button.", "info")
        return page
    said = etransfer_said(inv["id"])
    if request.form.get("action") == "undo":
        if said:
            with db() as con:
                close_etransfer(con, inv["id"], "taken back")
                add_event(inv["id"], "Client said they haven't sent the e-Transfer after all", con)
        return page
    used = q("SELECT COUNT(*) n FROM etransfer_sent WHERE invoice_id=?", (inv["id"],), one=True)["n"]
    if settings()["etransfer_enabled"] == "1" and L.client_should_pay(state(inv)) and used < 10:
        amount = etransfer_offer(inv)["due"]
        with db() as con:
            close_etransfer(con, inv["id"], "said again")
            con.execute("INSERT INTO etransfer_sent(invoice_id,amount_cents,at) VALUES(?,?,?)", (inv["id"], amount, now_iso()))
            add_event(inv["id"], f"Client says they sent {money(amount)} by e-Transfer", con)
        _kick(tell_about_etransfers)
    return page


@app.post("/invoices/<int:iid>/etransfer-not-arrived")
@login_required()
def etransfer_not_arrived(iid):
    inv = get_invoice(iid)
    try:
        L.require(state(inv), actor(), L.RECORD_PAYMENT)
    except L.LifecycleError as e:
        return refuse(iid, e)
    if etransfer_said(iid):
        with db() as con:
            close_etransfer(con, iid, "not arrived")
            add_event(iid, f"e-Transfer hasn't arrived, marked by {current_user()['name']}", con)
        flash("Noted. The client is asked to pay again, and Reminders continue.", "ok")
    return redirect(url_for("invoice_view", iid=iid))


def tell_about_etransfers():
    """Email the invoice's creator and the Admins, once for each e-Transfer a client says they sent."""
    if not smtp_ready():
        return []
    told = []
    since = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    for e in q("SELECT e.id AS said_id, e.amount_cents, i.id, i.number, i.client_name, i.created_by FROM etransfer_sent e "
               "JOIN invoices i ON i.id=e.invoice_id "
               "WHERE e.status='open' AND e.notified=0 AND e.at>=?", (since,)):
        with db() as con:
            if not con.execute("UPDATE etransfer_sent SET notified=1 WHERE id=? AND notified=0", (e["said_id"],)).rowcount:
                continue
        people = q("SELECT DISTINCT email FROM users WHERE active=1 AND (role='admin' OR id=?)", (e["created_by"],))
        body = (f"{e['client_name']} says they sent {money(e['amount_cents'])} by e-Transfer for invoice {e['number']}.\n\n"
                f"Check that it arrived, then record it here: {BASE_URL or ''}/invoices/{e['id']}\n\n"
                f"Until then the client isn't asked to pay again, and Reminders wait {SAID_DAYS} days.")
        for p in people:
            try:
                send_email(p["email"], f"e-Transfer to check: {e['number']}, {money(e['amount_cents'])}", body)
                told.append(p["email"])
            except Exception:  # noqa: BLE001
                log.exception("Couldn't tell %s about an e-Transfer", p["email"])
    return told


def helcim_headers():
    return {"accept": "application/json", "content-type": "application/json", "api-token": helcim_token()}


@app.post("/i/<token>/helcim/start")
def helcim_start(token):
    inv = public_invoice_or_404(token)
    if not card_ready(inv):
        return jsonify(error="Card payments are not available for this invoice. Please use e-Transfer."), 404
    if bank_pending(inv["id"]):
        return jsonify(error="A bank payment for this invoice is already on its way. There's no need to pay again."), 400
    if not L.client_can_pay_online(state(inv)):
        return jsonify(error="This invoice can't be paid online right now."), 400
    due = L.balance(state(inv))
    hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    recent = q("SELECT COUNT(*) c FROM helcim_sessions WHERE invoice_id=? AND created_at>?", (inv["id"], hour_ago),
               one=True)["c"]
    if recent >= 20:
        return jsonify(error="Too many attempts. Please try again later."), 429
    payload = {
        "paymentType": "purchase",
        "amount": float(Decimal(due) / 100),
        "currency": settings()["currency"] or "CAD",
        "language": "en",
        "confirmationScreen": False,
    }
    fee_on = settings()["helcim_fee"] == "1"
    if fee_on:
        payload.update(FEE_SAVER)
    unavailable = "Card payments are unavailable right now. Please use e-Transfer or try again later."
    # Errors use 400, not 502/504: Cloudflare replaces those with its own web page.
    try:
        r, body = _helcim_initialize(payload)
    except Exception:  # noqa: BLE001
        log.exception("Helcim initialize failed")
        return jsonify(error=unavailable), 400
    if fee_on and _fee_refused(r, body):
        # The card fee is on, so checkout never opens without it. The client is sent to e-Transfer instead.
        log.error("Helcim refused the convenience fee: %s", str(body)[:200])
        add_event(inv["id"], "Online checkout didn't open: Helcim refused the convenience fee. Turn on Online Fee Saver "
                             "and ACH bank payments for invoicing in Helcim's settings")
        _fee_problem("Helcim refused the convenience fee, so clients can't pay online. In Helcim, turn on Online Fee "
                     "Saver, and set ACH invoicing to credit card and ACH.")
        return jsonify(error=unavailable), 400
    if r.status_code >= 300 or "checkoutToken" not in body:
        log.error("Helcim initialize HTTP %s: %s", r.status_code, str(body)[:500])
        return jsonify(error=unavailable), 400
    x("INSERT INTO helcim_sessions(invoice_id,checkout_token,secret_token,amount_cents,created_at,fee) "
      "VALUES(?,?,?,?,?,?)", (inv["id"], body["checkoutToken"], body["secretToken"], due, now_iso(), int(fee_on)))
    return jsonify(checkoutToken=body["checkoutToken"])


# Helcim Fee Saver: cards pay the convenience fee; the bank (ACH) option is the required no-fee choice.
# Digital wallets skip the fee, and stay off because we never turn them on.
FEE_SAVER = {"hasConvenienceFee": 1, "paymentMethod": "cc-ach"}


def _fee_refused(r, body):
    return 400 <= r.status_code < 500 and "fee" in str(body).lower()


def _fee_problem(text):
    """Show a card fee problem in Settings and email the admins, at most once a day."""
    last = settings().get("helcim_fee_alert_at", "")
    day_ago = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    save_settings({"helcim_fee_problem": text, "helcim_fee_problem_at": now_iso()})
    if not smtp_ready() or day_ago < last <= now_iso():
        return
    save_settings({"helcim_fee_alert_at": now_iso()})
    email_admins(f"Card fee problem: {settings()['business_name']} invoices",
                 f"{text}\n\nDetails: {BASE_URL or ''}/settings#payments")


def email_admins(subject, body):
    for r in q("SELECT email FROM users WHERE role='admin' AND active=1"):
        try:
            send_email(r["email"], subject, body)
        except Exception:  # noqa: BLE001
            log.exception("Email to %s failed: %s", r["email"], subject)


def _helcim_initialize(payload):
    r = requests.post(f"{HELCIM_API}/helcim-pay/initialize", json=payload, headers=helcim_headers(), timeout=20)
    try:
        body = r.json() if r.content else {}
    except ValueError:
        body = {"raw": r.text[:300]}
    return r, body


def _find_txn(obj, depth=0):
    """Find the transaction dict + hash in a HelcimPay.js eventMessage (shape varies)."""
    if depth > 4:
        return None, None
    if isinstance(obj, str):
        try:
            obj = json.loads(obj)
        except ValueError:
            return None, None
    if isinstance(obj, dict):
        d = obj.get("data")
        if isinstance(d, str):
            try:
                d = json.loads(d)
            except ValueError:
                d = None
        if isinstance(d, dict):
            if "transactionId" in d:
                return d, obj.get("hash")
            found = _find_txn(d, depth + 1)
            if found[0]:
                return found
        if "transactionId" in obj:
            return obj, None
    return None, None


def _hash_ok(txn, given_hash, secret):
    if not given_hash or not txn:
        return False
    compact = json.dumps(txn, separators=(",", ":"))
    candidates = {compact, compact.replace("/", "\\/"), json.dumps(txn, separators=(",", ":"), ensure_ascii=False),
                  json.dumps(txn, separators=(",", ":"), ensure_ascii=False).replace("/", "\\/")}
    for c in candidates:
        if hmac.compare_digest(hashlib.sha256((c + secret).encode("utf-8")).hexdigest(), str(given_hash)):
            return True
    return False


# devdocs.helcim.com/docs/ach-payments. Codes it doesn't list are left alone, so the payment stays on its way.
ACH_AUTH = {"1": "APPROVED", "2": "DECLINED", "4": "CANCELLED", "5": "PENDING"}
ACH_CLEARING = {"0": "OPENED", "1": "CLEARED", "4": "REJECTED"}


def _ach_transaction(j, tid):
    """A bank (ACH) lookup in the shape HelcimPay.js uses: not wrapped, and words instead of number codes."""
    t = dict(j["transaction"]) if isinstance(j.get("transaction"), dict) else dict(j)
    found = t.get("transactionId", t.get("id"))
    if found is not None and str(found) != str(tid):
        log.error("Helcim returned bank transaction %s for %s", found, tid)
        return None
    for key, words in (("statusAuth", ACH_AUTH), ("statusClearing", ACH_CLEARING)):
        if t.get(key) is not None:
            t[key] = words.get(str(t[key]), str(t[key]).upper())
    return t


def helcim_get_transaction(tid, ach=False):
    try:
        path = "ach/transactions" if ach else "card-transactions"
        r = requests.get(f"{HELCIM_API}/{path}/{int(tid)}", headers=helcim_headers(), timeout=20)
        if r.ok:
            j = r.json()
            if isinstance(j, list):
                j = j[0] if j else None
            if not isinstance(j, dict):
                return None
            return _ach_transaction(j, tid) if ach else j
        log.warning("Helcim lookup %s -> HTTP %s %s", tid, r.status_code, r.text[:300])
    except Exception:  # noqa: BLE001
        log.exception("Helcim transaction lookup failed")
    return None


@app.post("/i/<token>/helcim/confirm")
def helcim_confirm(token):
    inv = public_invoice_or_404(token)
    body = request.get_json(silent=True) or {}
    sess = q("SELECT * FROM helcim_sessions WHERE checkout_token=? AND invoice_id=?",
             (str(body.get("checkoutToken", "")), inv["id"]), one=True)
    fail_msg = ("We couldn't confirm the payment automatically. If your card was charged, please don't pay again. "
                "We'll confirm it on our side.")
    if not sess:
        return jsonify(error="Payment session not found. Please reload and try again."), 400
    if sess["used"]:
        return jsonify(ok=True)
    txn, given_hash = _find_txn(body.get("eventMessage"))
    if not txn or not txn.get("transactionId"):
        log.error("Helcim confirm: no transaction in message for %s", inv["number"])
        return jsonify(error=fail_msg), 400
    tid = str(txn["transactionId"])
    if q("SELECT 1 FROM payments WHERE helcim_transaction_id=?", (tid,), one=True):
        x("UPDATE helcim_sessions SET used=1 WHERE id=?", (sess["id"],))
        return jsonify(ok=True)

    hash_ok = _hash_ok(txn, given_hash, sess["secret_token"])
    is_bank = _is_bank_txn(txn)
    api_txn = helcim_get_transaction(tid, ach=is_bank)
    source = api_txn or (txn if hash_ok else None)
    if not source:
        add_event(inv["id"], f"Card payment attempt (Helcim transaction {tid}) could not be verified - check Helcim")
        return jsonify(error=fail_msg), 400
    try:
        charged = to_cents(source.get("amount"))
    except ValueError:
        charged = 0
    if is_bank:
        return _record_bank_payment(inv, sess, tid, source, charged, verified=bool(api_txn))
    status = str(source.get("status", "")).upper()
    if status != "APPROVED" or charged <= 0:
        add_event(inv["id"], f"Helcim transaction {tid} not approved (status {status or 'unknown'})")
        return jsonify(error="The payment was not approved."), 400
    mismatch = _txn_mismatch(source, charged, sess)
    if mismatch:
        log.warning("Helcim txn %s rejected for %s: %s", tid, inv["number"], mismatch)
        add_event(inv["id"], f"Card payment claim rejected (Helcim #{tid}): {mismatch} - check Helcim")
        return jsonify(error=fail_msg), 400

    had_fee = settings()["helcim_fee"] == "1" if sess["fee"] is None else bool(sess["fee"])
    fee = charged - sess["amount_cents"] if had_fee else 0
    out = L.after_card_payment(state(inv), charged, fee_expected=bool(fee) and
                               fee <= sess["amount_cents"] * MOST_FEE and charged - fee <= L.balance(state(inv)))
    notes = []
    if fee and not out.needs_review:
        notes.append(f"Card charged {money(charged)} incl. {money(fee)} convenience fee")
    elif out.extra_cents:
        notes.append(f"Card charged {money(charged)}: {money(out.extra_cents)} above the balance")
    no_fee = had_fee and not fee
    if no_fee:
        notes.append("No convenience fee was charged: check Helcim")
    if not api_txn:
        notes.append("verified by hash only")
    event = f"Client paid {money(out.applied_cents)} by card (Helcim #{tid})"
    if out.needs_review:
        reason = "invoice was void" if inv["status"] == L.VOID else f"{money(out.extra_cents)} above the balance"
        event += f" - check: may need a refund ({reason})"
    try:
        with db() as con:
            con.execute("""INSERT INTO payments(invoice_id,method,amount_cents,paid_on,reference,helcim_transaction_id,
                           note,created_at) VALUES(?,?,?,?,?,?,?,?)""",
                        (inv["id"], "Helcim (card)", out.applied_cents, today().isoformat(),
                         f"Helcim #{tid}" + (f" / approval {source.get('approvalCode')}"
                                             if source.get("approvalCode") else ""),
                         tid, "; ".join(notes), now_iso()))
            con.execute("UPDATE helcim_sessions SET used=1 WHERE id=?", (sess["id"],))
            set_status(con, inv, out.status, event, paid_delta=out.applied_cents)
            _want_receipt(con, inv)
            if no_fee:
                add_event(inv["id"], f"No convenience fee was charged on Helcim #{tid} - check Helcim", con)
    except sqlite3.IntegrityError:
        return jsonify(ok=True)
    try:                                        # the payment is saved: nothing here may fail it
        if no_fee:
            _fee_problem(f"Invoice {inv['number']} was paid by card without the convenience fee (Helcim #{tid}). "
                         "Check that Online Fee Saver is on in Helcim.")
        elif fee:
            save_settings({"helcim_fee_problem": "", "helcim_fee_ok_at": now_iso()})
    except Exception:  # noqa: BLE001
        log.exception("Card fee check failed")
    _kick(run_receipts)
    return jsonify(ok=True)


MOST_FEE = 0.06                     # Helcim's highest online fee is 5% (3% + Amex 0.5% + international 1.5%)


BANK_FAILED = ("DECLINED", "FAILED", "RETURNED", "REJECTED", "CANCELLED", "CANCELED", "VOID", "VOIDED", "REFUNDED")


def _is_bank_txn(txn):
    """HelcimPay.js bank (ACH) responses carry bank fields instead of card fields."""
    return "cardToken" not in txn and any(k in txn for k in ("bankToken", "bankAccountNumber", "statusAuth",
                                                                 "statusClearing"))


def _record_bank_payment(inv, sess, tid, source, charged, verified):
    """Bank (ACH) payments clear over a few business days. Record them only when Helcim says approved;
    otherwise log them for staff and tell the client it's on its way."""
    auth = str(source.get("statusAuth") or source.get("status") or "").upper()
    clearing = str(source.get("statusClearing") or "").upper()
    if charged <= 0 or auth in BANK_FAILED or clearing in BANK_FAILED:
        add_event(inv["id"], f"Bank payment (Helcim #{tid}) was not approved (status {auth or clearing or 'unknown'})")
        return jsonify(error="The bank payment was not approved."), 400
    mismatch = _txn_mismatch(source, charged, sess)
    if not mismatch and charged != sess["amount_cents"]:        # bank payments have no fee
        mismatch = f"{money(charged)}, checkout was for {money(sess['amount_cents'])}"
    if mismatch:
        add_event(inv["id"], f"Bank payment claim rejected (Helcim #{tid}): {mismatch} - check Helcim")
        return jsonify(error="We couldn't confirm the bank payment automatically. Please don't pay again. "
                             "We'll check it on our side."), 400
    if auth != "APPROVED":
        try:
            with db() as con:
                con.execute("INSERT INTO pending_bank(invoice_id,helcim_transaction_id,amount_cents,created_at) "
                            "VALUES(?,?,?,?)", (inv["id"], tid, charged, now_iso()))
                con.execute("UPDATE helcim_sessions SET used=1 WHERE id=?", (sess["id"],))
                add_event(inv["id"], f"Client started a {money(charged)} bank payment (Helcim #{tid}, status "
                                     f"{auth or 'unknown'}). It's recorded here once it clears", con)
        except sqlite3.IntegrityError:          # this transaction is already known
            x("UPDATE helcim_sessions SET used=1 WHERE id=?", (sess["id"],))
        return jsonify(ok=True, pending=True)
    out = L.after_card_payment(state(inv), charged, fee_expected=False)
    note = "Bank payment: can take a few business days to clear. If Helcim shows it returned, remove this payment"
    if not verified:
        note += "; verified by hash only"
    event = f"Client paid {money(out.applied_cents)} by bank payment (Helcim #{tid})"
    if out.needs_review:
        event += " - check: may need a refund"
    try:
        with db() as con:
            con.execute("""INSERT INTO payments(invoice_id,method,amount_cents,paid_on,reference,helcim_transaction_id,
                           note,created_at) VALUES(?,?,?,?,?,?,?,?)""",
                        (inv["id"], "Helcim (bank)", out.applied_cents, today().isoformat(), f"Helcim #{tid}",
                         tid, note, now_iso()))
            con.execute("UPDATE helcim_sessions SET used=1 WHERE id=?", (sess["id"],))
            set_status(con, inv, out.status, event, paid_delta=out.applied_cents)
            _want_receipt(con, inv)
    except sqlite3.IntegrityError:
        pass
    _kick(run_receipts)
    return jsonify(ok=True)


def settle_bank_payment(pend, by="Helcim"):
    """A Bank payment on its way cleared: record it as a Payment. False if someone else already settled it."""
    inv = q("SELECT * FROM invoices WHERE id=?", (pend["invoice_id"],), one=True)
    out = L.after_card_payment(state(inv), pend["amount_cents"], fee_expected=False)
    tid = pend["helcim_transaction_id"]
    event = f"Bank payment of {money(pend['amount_cents'])} cleared (Helcim #{tid}), confirmed by {by}"
    if out.needs_review:
        event += " - check: may need a refund"
    try:
        with db() as con:
            if not con.execute("UPDATE pending_bank SET status='cleared', resolved_at=? WHERE id=? AND status='pending'",
                               (now_iso(), pend["id"])).rowcount:
                return False
            con.execute("""INSERT INTO payments(invoice_id,method,amount_cents,paid_on,reference,helcim_transaction_id,
                           note,created_at) VALUES(?,?,?,?,?,?,?,?)""",
                        (inv["id"], "Helcim (bank)", out.applied_cents, today().isoformat(), f"Helcim #{tid}", tid,
                         "Bank payment. If Helcim shows it returned, remove this payment", now_iso()))
            set_status(con, inv, out.status, event, paid_delta=out.applied_cents)
            _want_receipt(con, inv)
    except sqlite3.IntegrityError:              # already a Payment
        x("UPDATE pending_bank SET status='cleared', resolved_at=? WHERE id=?", (now_iso(), pend["id"]))
        return False
    _kick(run_receipts)
    return True


def fail_bank_payment(pend, why):
    """A Bank payment on its way didn't go through: the client can pay again."""
    with db() as con:
        if not con.execute("UPDATE pending_bank SET status='failed', resolved_at=? WHERE id=? AND status='pending'",
                           (now_iso(), pend["id"])).rowcount:
            return False
        add_event(pend["invoice_id"], f"Bank payment of {money(pend['amount_cents'])} didn't go through (Helcim "
                                      f"#{pend['helcim_transaction_id']}, {why}). The client can pay again", con)
    return True


def check_bank_payments():
    """Ask Helcim, at most once an hour each, about Bank payments on their way. No answer leaves them as they are."""
    if not helcim_token():
        return
    hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    for pend in q("SELECT * FROM pending_bank WHERE status='pending' AND COALESCE(checked_at,created_at)<=?", (hour_ago,)):
        x("UPDATE pending_bank SET checked_at=? WHERE id=?", (now_iso(), pend["id"]))
        txn = helcim_get_transaction(pend["helcim_transaction_id"], ach=True)
        if not txn:
            continue
        auth = str(txn.get("statusAuth") or txn.get("status") or "").upper()
        clearing = str(txn.get("statusClearing") or "").upper()
        try:
            same = to_cents(txn.get("amount")) == pend["amount_cents"]
        except ValueError:
            same = False
        if auth in BANK_FAILED or clearing in BANK_FAILED:
            fail_bank_payment(pend, f"status {clearing if clearing in BANK_FAILED else auth}")
        elif auth == "APPROVED" and same:
            settle_bank_payment(pend)


@app.post("/invoices/<int:iid>/bank/<int:pid>")
@login_required()
def bank_payment_resolve(iid, pid):
    get_invoice(iid)
    pend = q("SELECT * FROM pending_bank WHERE id=? AND invoice_id=?", (pid, iid), one=True)
    if not pend:
        abort(404)
    action = request.form.get("action")
    if action == "cleared":
        ok = settle_bank_payment(pend, current_user()["name"])
    elif action == "failed":
        ok = fail_bank_payment(pend, f"marked by {current_user()['name']}")
    else:
        abort(400)
    if not ok:
        flash("This bank payment was already settled.", "error")
    elif action == "cleared":
        flash(f"{money(pend['amount_cents'])} bank payment recorded.", "ok")
    else:
        flash("Marked as not gone through. The client can pay again.", "ok")
    return redirect(url_for("invoice_view", iid=iid))


def _txn_mismatch(txn, charged_cents, sess):
    """Why a Helcim transaction can't belong to this checkout session, or '' if it can."""
    if charged_cents < sess["amount_cents"]:
        return f"charged {money(charged_cents)}, checkout was for {money(sess['amount_cents'])}"
    created = str(txn.get("dateCreated") or "")[:19]
    if created:
        try:
            txn_at = datetime.strptime(created, "%Y-%m-%d %H:%M:%S")
            opened = datetime.strptime(sess["created_at"], "%Y-%m-%d %H:%M:%S")
            # Helcim's timestamp time zone isn't documented: allow a day of slack
            if txn_at < opened - timedelta(days=1):
                return f"transaction from {created}, before this checkout started"
        except ValueError:
            pass
    return ""


# --------------------------------------------------------------------------
# Clients (shared list: everyone adds, Admin + Studio Manager edit/delete)
# --------------------------------------------------------------------------


def _client_form(form, old=None):
    data = {k: form.get(k, "").strip() for k in ("name", "email", "phone", "address", "notes")}
    errors = []
    data["address_parts"] = None
    if "addr_country" in form:
        data["address"], data["address_parts"], data["addr"], errors = address_from(
            form, *([(old["address"], old["address_parts"])] if old else []))
    if not data["name"]:
        errors.append("Client name is required.")
    if data["email"] and not EMAIL_RE.match(data["email"]):
        errors.append("Client email doesn't look right.")
    return data, errors


@app.route("/clients", methods=["GET", "POST"])
@login_required()
def clients_page():
    if request.method == "POST":
        data, errors = _client_form(request.form)
        if not errors and q("SELECT 1 FROM clients WHERE name=? COLLATE NOCASE", (data["name"],), one=True):
            errors.append(f"{data['name']} is already in the client list.")
        if not errors:
            ts = now_iso()
            x("INSERT INTO clients(name,email,phone,address,address_parts,notes,created_by,created_at,updated_at) "
              "VALUES(?,?,?,?,?,?,?,?,?)", (data["name"], data["email"], data["phone"], data["address"], data["address_parts"],
                                            data["notes"], current_user()["id"], ts, ts))
            flash(f"{data['name']} added to clients.", "ok")
            return redirect(url_for("clients_page"))
        for e in errors:
            flash(e, "error")
    search = request.args.get("q", "").strip()
    where, args = "", []
    if search:
        where = "WHERE c.name LIKE ? OR c.email LIKE ? OR c.phone LIKE ?"
        args = [f"%{search}%"] * 3
    rows = q(f"""SELECT c.*, (SELECT COUNT(*) FROM invoices i WHERE i.client_id=c.id) AS invoice_count,
                        (SELECT COUNT(*) FROM recurring r WHERE r.client_id=c.id AND r.status!='ended') AS plan_count
                 FROM clients c {where} ORDER BY c.name COLLATE NOCASE LIMIT 1000""", args)
    new = data if request.method == "POST" else {}
    return render_template("clients.html", clients=rows, search=search, new=new,
                           addr=new.get("addr") or AD.blank()), 400 if new else 200


@app.route("/clients/<int:cid>/edit", methods=["GET", "POST"])
@login_required(*SEE_ALL_ROLES)
def client_edit(cid):
    c = q("SELECT * FROM clients WHERE id=?", (cid,), one=True)
    if not c:
        abort(404)
    if request.method == "POST":
        data, errors = _client_form(request.form, c)
        if not errors and q("SELECT 1 FROM clients WHERE name=? COLLATE NOCASE AND id<>?", (data["name"], cid), one=True):
            errors.append(f"{data['name']} is already in the client list.")
        if errors:
            for e in errors:
                flash(e, "error")
            return render_template("client_edit.html", c=dict(c, **data), addr=data.get("addr") or AD.parse(data["address"])), 400
        x("UPDATE clients SET name=?,email=?,phone=?,address=?,address_parts=?,notes=?,updated_at=? WHERE id=?",
          (data["name"], data["email"], data["phone"], data["address"], data["address_parts"], data["notes"], now_iso(), cid))
        flash("Client saved. Existing invoices keep the details they were sent with.", "ok")
        return redirect(url_for("clients_page"))
    return render_template("client_edit.html", c=c, addr=AD.load(c["address_parts"], c["address"]))


@app.post("/clients/<int:cid>/delete")
@login_required(*SEE_ALL_ROLES)
def client_delete(cid):
    c = q("SELECT * FROM clients WHERE id=?", (cid,), one=True)
    if not c:
        abort(404)
    if q("SELECT 1 FROM recurring WHERE client_id=? AND status!='ended'", (cid,), one=True):
        flash(f"{c['name']} has active recurring billing. Stop it first.", "error")
        return redirect(url_for("client_edit", cid=cid))
    with db() as con:
        con.execute("UPDATE invoices SET client_id=NULL WHERE client_id=?", (cid,))
        con.execute("DELETE FROM recurring_items WHERE recurring_id IN (SELECT id FROM recurring WHERE client_id=?)", (cid,))
        con.execute("DELETE FROM recurring WHERE client_id=?", (cid,))
        con.execute("DELETE FROM clients WHERE id=?", (cid,))
    flash(f"{c['name']} removed from clients. Their invoices are kept.", "ok")
    return redirect(url_for("clients_page"))


# --------------------------------------------------------------------------
# Saved line items (everyone can manage)
# --------------------------------------------------------------------------


def _catalog_form(form):
    errors = []
    data = {"name": form.get("name", "").strip(), "description": form.get("description", "").strip(),
            "taxable": 1 if form.get("taxable") else 0}
    if not data["name"]:
        errors.append("Give the saved item a name.")
    data["description"] = data["description"] or data["name"]
    try:
        data["qty"] = str(to_decimal(form.get("qty") or "1", "quantity"))
        data["unit_cents"] = max(0, to_cents(form.get("price")))
        data["ship_cents"] = max(0, to_cents(form.get("ship")))
    except ValueError as e:
        errors.append(str(e))
    return data, errors


@app.route("/items", methods=["GET", "POST"])
@login_required()
def catalog_page():
    if request.method == "POST":
        data, errors = _catalog_form(request.form)
        if errors:
            for e in errors:
                flash(e, "error")
        else:
            ts = now_iso()
            x("INSERT INTO catalog(name,description,qty,unit_cents,taxable,ship_cents,created_by,created_at,updated_at) "
              "VALUES(?,?,?,?,?,?,?,?,?)", (data["name"], data["description"], data["qty"], data["unit_cents"],
                                            data["taxable"], data["ship_cents"], current_user()["id"], ts, ts))
            flash(f"Saved item '{data['name']}' added.", "ok")
        return redirect(url_for("catalog_page"))
    return render_template("catalog.html", catalog=catalog_items())


@app.post("/items/<int:item_id>")
@login_required()
def catalog_update(item_id):
    if not q("SELECT 1 FROM catalog WHERE id=?", (item_id,), one=True):
        abort(404)
    if request.form.get("delete"):
        x("DELETE FROM catalog WHERE id=?", (item_id,))
        flash("Saved item removed.", "ok")
        return redirect(url_for("catalog_page"))
    data, errors = _catalog_form(request.form)
    if errors:
        for e in errors:
            flash(e, "error")
    else:
        x("UPDATE catalog SET name=?,description=?,qty=?,unit_cents=?,taxable=?,ship_cents=?,updated_at=? WHERE id=?",
          (data["name"], data["description"], data["qty"], data["unit_cents"], data["taxable"], data["ship_cents"],
           now_iso(), item_id))
        flash(f"Saved item '{data['name']}' updated.", "ok")
    return redirect(url_for("catalog_page"))


# --------------------------------------------------------------------------
# Recurring billing (recurring invoices)
# --------------------------------------------------------------------------


def plan_or_404(rid):
    r = q("""SELECT r.*, c.name AS client_name, c.email AS client_email, u.name AS owner_name
             FROM recurring r JOIN clients c ON c.id=r.client_id LEFT JOIN users u ON u.id=r.created_by
             WHERE r.id=?""", (rid,), one=True)
    if not r:
        abort(404)
    if not (sees_all() or r["created_by"] == current_user()["id"]):
        abort(403)
    return r


def plan_items(rid):
    """The lines each invoice gets: what was typed, with this Recurring billing's Card cost added."""
    percent = q("SELECT card_cost FROM recurring WHERE id=?", (rid,), one=True)["card_cost"]
    out = []
    for r in q("SELECT * FROM recurring_items WHERE recurring_id=? ORDER BY position", (rid,)):
        unit = raised(r["unit_cents"], percent)
        out.append({"description": r["description"], "qty": r["qty"], "unit_cents": unit, "base_cents": r["unit_cents"],
                    "taxable": bool(r["taxable"]),
                    "amount_cents": line_amount(r["qty"], unit)})
    return out


def plan_total(r, card=True):
    """What each invoice comes to. card=False: as typed, what it costs by e-Transfer (leaving out an extra discount)."""
    items = plan_items(r["id"])
    if not card:
        items = [dict(it, amount_cents=line_amount(it["qty"], it["base_cents"])) for it in items]
    return compute_totals(items, r["tax_rate"], raised(r["discount_cents"], r["card_cost"]) if card else r["discount_cents"])["total"]


def plan_next_label(r):
    if r["status"] != "active":
        return ""
    nxt = date.fromisoformat(r["next_period_start"])
    if r["stop_after"] and nxt > date.fromisoformat(r["stop_after"]):
        return ""
    return f"{datefmt(nxt.isoformat())} ({B.period_label(B.Schedule.from_row(r), nxt)})"


def plan_schedule(r):
    """e.g. 'Every week, Thursday to Wednesday'."""
    return f"{B.repeat_label(r['repeat'])}, {B.schedule_label(B.Schedule.from_row(r))}"


def plan_period(r, inv):
    return B.period_label(B.Schedule.from_row(r), date.fromisoformat(inv["period_start"]))


app.jinja_env.globals.update(plan_total=plan_total, plan_next_label=plan_next_label, plan_schedule=plan_schedule,
                             plan_period=plan_period, repeat_label=B.repeat_label, REPEATS=B.REPEATS)

# What to do with billing periods that went by before Recurring billing is set up
PAST = ("draft", "email", "sent", "skip")


def _parse_plan_form(form, keep=None):
    """keep: the Recurring billing being edited, for what the form leaves out."""
    errors = []
    data = {k: form.get(k, "").strip() for k in ("tax_name", "notes", "terms",
                                                  "start_date", "stop_after", "discount")}
    data["client_id"] = form.get("client_id", type=int)
    data["repeat"] = form.get("repeat", (keep["repeat"] if keep else None) or "1m")
    data["past"] = form.get("past") if form.get("past") in PAST else "skip"
    data["past_dates"] = "today" if form.get("past_dates") == "today" else "period"
    data["etransfer_email"], data["etransfer_is_new"] = chosen_etransfer(form)
    if data["etransfer_is_new"] and not data["etransfer_email"]:
        errors.append("Type the new e-Transfer email, or pick one from the list.")
    data["tax_rate"] = form.get("tax_rate", "0").strip() or "0"
    if not data["client_id"] or not q("SELECT 1 FROM clients WHERE id=?", (data["client_id"],), one=True):
        errors.append("Choose a client from the client list.")
    if data["repeat"] not in B.REPEATS:
        errors.append("How often: choose one from the list.")
        data["repeat"] = "1m"
    try:
        data["start"] = date.fromisoformat(data["start_date"])
        if not 2000 <= data["start"].year <= 2100:
            raise ValueError
    except ValueError:
        errors.append("First billing date is missing or invalid.")
        data["start"] = None
    data["stop"] = None
    if data["stop_after"]:
        try:
            data["stop"] = date.fromisoformat(data["stop_after"])
        except ValueError:
            errors.append("Stop date is invalid.")
    if data["stop"] and data["start"] and data["stop"] < data["start"]:
        errors.append("Stop after: choose a date after the first billing date.")
    data["schedule"] = B.Schedule(data["start"], data["repeat"]) if data["start"] else None
    data["schedule_new"] = not keep or (keep["start_date"], keep["repeat"] or "1m") != (data["start_date"], data["repeat"])
    if data["schedule"] and data["schedule_new"]:
        errors += _past_errors(data)
    if data["etransfer_email"] and not EMAIL_RE.match(data["etransfer_email"]):
        errors.append("e-Transfer email doesn't look right.")
    try:
        rate = to_decimal(data["tax_rate"], "tax rate")
        if rate < 0 or rate > 100:
            raise ValueError("Tax rate must be between 0 and 100.")
        data["tax_rate"] = str(rate)
    except ValueError as e:
        errors.append(str(e))
    try:
        data["discount_cents"] = max(0, to_cents(data["discount"]))
    except ValueError as e:
        errors.append(f"Discount: {e}")
        data["discount_cents"] = 0
    data["card_payments"] = read_card_payments(form, keep)
    for key, name in (("card_cost", "Card cost"), ("etransfer_discount", "e-Transfer discount")):
        data[key] = form.get(key, (keep or settings())[key] or "").strip() or "0"
        if key == "card_cost" and not data["card_payments"]:
            data[key] = "0"
        try:
            data[key] = check_percent(data[key], name)
        except ValueError as e:
            errors.append(str(e))
    items, item_errors = parse_items(form)            # as typed; plan_items() adds the increase
    return data, items, errors + item_errors


def billing_started(s, stop):
    """The billing periods that started by today, and how many of them are over."""
    day = min(today(), stop) if stop else today()
    started = B.index_of(s, day) + 1 if s.start <= day else 0
    over = started - 1 if started and B.period_end(s, B.nth(s, started - 1)) >= today() else started
    return started, over


def _past_errors(data):
    started, over = billing_started(data["schedule"], data["stop"])
    if not over:
        data["past"] = "skip"                        # nothing went by: the form's choice doesn't matter
    if data["past"] == "skip":
        if over and over == started:
            return ["Stop after: that date has passed, so no invoice would be created. Choose what to do with the billing periods that went by."]
        return []
    if started > B.MOST_AT_ONCE:
        return [f"First billing date: that makes {started} invoices at once. {B.MOST_AT_ONCE} is the most, so choose a later date."]
    client = q("SELECT name, email FROM clients WHERE id=?", (data["client_id"],), one=True)
    if data["past"] == "email" and not smtp_ready():
        return ["Past billing periods: email sending isn't set up, so make drafts or mark them sent."]
    if data["past"] == "email" and client and not client["email"]:
        return [f"Past billing periods: {client['name']} has no email on the client list, so make drafts or mark them sent."]
    return []


def _plan_form_context(plan, items, is_new, locked_start=False):
    return dict(plan=plan, items=items, is_new=is_new, locked_start=locked_start, smtp=smtp_ready(),
                clients=q("SELECT id, name, email FROM clients ORDER BY name COLLATE NOCASE"),
                catalog=catalog_items())


@app.route("/billing")
@login_required()
def plans_page():
    where, args = "", []
    if not sees_all():
        where, args = "WHERE r.created_by=?", [current_user()["id"]]
    plans = q(f"""SELECT r.*, c.name AS client_name, u.name AS owner_name FROM recurring r
                  JOIN clients c ON c.id=r.client_id LEFT JOIN users u ON u.id=r.created_by {where}
                  ORDER BY CASE r.status WHEN 'active' THEN 0 WHEN 'paused' THEN 1 ELSE 2 END,
                           r.next_period_start""", args)
    return render_template("plans.html", plans=plans)


@app.route("/billing/new", methods=["GET", "POST"])
@login_required()
def plan_new():
    if request.method == "POST":
        data, items, errors = _parse_plan_form(request.form)
        if errors:
            for e in errors:
                flash(e, "error")
            return render_template("plan_form.html", **_plan_form_context(data, items, True)), 400
        with db() as con:
            rid, made = _insert_plan(con, data, items)
        _remember_new_etransfer(data)
        return _after_schedule(rid, data, made, "Recurring billing set up.")
    s = settings()
    plan = {"client_id": request.args.get("client_id", type=int), "start_date": today().isoformat(),
            "stop_after": "", "repeat": "1m", "past": "draft", "past_dates": "period",
            "tax_name": s["tax_name"], "tax_rate": s["tax_rate"], "discount": "",
            "notes": s["default_notes"], "terms": s["default_terms"], "etransfer_email": s["etransfer_email"],
            "card_cost": s["card_cost"], "etransfer_discount": s["etransfer_discount"], "card_payments": int(s["helcim_default"])}
    return render_template("plan_form.html", **_plan_form_context(
        plan, [{"description": "", "qty": "1", "price": "", "taxable": True}], True))


def _insert_plan(con, data, items):
    """Save new Recurring billing and the invoices for the periods that went by, in the caller's transaction."""
    ts = now_iso()
    first = B.first_period_start(data["schedule"], today(), data["past"] != "skip")
    rid = con.execute(
        """INSERT INTO recurring(client_id,start_date,anchor_day,next_period_start,stop_after,status,tax_name,
           tax_rate,discount_cents,notes,terms,etransfer_email,created_by,created_at,updated_at,
           card_cost,etransfer_discount,repeat,card_payments)
           VALUES(?,?,?,?,?,'active',?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (data["client_id"], data["start"].isoformat(), data["start"].day, first.isoformat(),
         data["stop"].isoformat() if data["stop"] else None, data["tax_name"], data["tax_rate"],
         data["discount_cents"], data["notes"], data["terms"], data["etransfer_email"] or None,
         current_user()["id"], ts, ts, data["card_cost"], data["etransfer_discount"], data["repeat"], data["card_payments"])).lastrowid
    _insert_items(con, "recurring_items", "recurring_id", rid, items, with_amount=False)
    return rid, _bill_past(con, rid, data)


def _bill_past(con, rid, data):
    """Invoices for every billing period that already started, as chosen on the form, in the caller's transaction: either all
    of them are made or none. Nothing is emailed here.
    """
    if data["past"] == "skip":
        return []
    r = con.execute("SELECT * FROM recurring WHERE id=?", (rid,)).fetchone()
    s, made, day = B.Schedule.from_row(r), [], today()
    starts = B.due_period_starts(s, date.fromisoformat(r["next_period_start"]), day, data["stop"])
    for start in starts:
        made.append(_period_invoice(con, r, start, day, draft=data["past"] != "sent", emailed=False,
                                    issued=day if data["past_dates"] == "today" else start))
    if starts:
        nxt = B.next_period_start(s, starts[-1])
        con.execute("UPDATE recurring SET next_period_start=?, status=CASE WHEN ? THEN 'ended' ELSE status END WHERE id=?",
                    (nxt.isoformat(), bool(data["stop"] and nxt > data["stop"]), rid))
    return made


def _after_schedule(rid, data, made, msg):
    """After saving a schedule: email what was asked for, say what happened."""
    if not made:
        now = run_billing()
        flash(msg + (" The first invoice was created and sent now." if now else ""), "ok")
        return redirect(url_for("plan_view", rid=rid))
    n = f"{len(made)} invoice{'s' if len(made) != 1 else ''}"
    if data["past"] == "email":
        who = current_user()["name"]
        _kick(lambda: send_drafts(made, who))
        flash(f"{msg} Emailing {n} now.", "ok")
        return redirect(url_for("plan_view", rid=rid, sending=len(made)))
    flash(f"{msg} {n} made" + (" as drafts. Check them, then send." if data["past"] == "draft" else " and marked sent."), "ok")
    return redirect(url_for("plan_view", rid=rid))


@app.route("/billing/periods")
@login_required()
def plan_periods():
    """For the form: what a schedule means, in words and numbers."""
    try:
        s = B.Schedule(date.fromisoformat(request.args.get("start", "")), request.args.get("repeat", "1m"))
        stop = date.fromisoformat(request.args["stop"]) if request.args.get("stop") else None
        if s.repeat not in B.REPEATS or not 2000 <= s.start.year <= 2100 or (stop and stop < s.start):
            raise ValueError
    except ValueError:
        return jsonify(ok=False)
    started, over = billing_started(s, stop)
    first = [B.nth(s, k) for k in range(3)]
    first = [d for d in first if not stop or d <= stop]
    shown = min(started, B.MOST_AT_ONCE)
    return jsonify(ok=True, repeat=B.repeat_label(s.repeat), first=[B.period_label(s, d) for d in first],
                   more=not stop or B.nth(s, 3) <= stop, started=started, over=over, most=B.MOST_AT_ONCE,
                   periods=[B.period_label(s, B.nth(s, k)) for k in range(shown)],
                   current=B.period_label(s, B.nth(s, started - 1)) if started > over else "",
                   next=datefmt(B.nth(s, started).isoformat()) if not stop or B.nth(s, started) <= stop else "",
                   due=datefmt((today() + timedelta(days=int(settings()["default_due_days"] or 0))).isoformat()))


@app.post("/billing/preview")
@login_required()
def plan_preview():
    """The Preview of a Recurring billing form: its first invoice."""
    old = plan_or_404(request.args.get("rid", type=int)) if request.args.get("rid") else None
    form = request.form.copy()
    if old and "start_date" not in form:
        form["start_date"] = old["start_date"]
    data, items, errors = _parse_plan_form(form, old)
    if errors:
        return _preview_errors(errors)
    with never_saved() as con:
        rid, _ = _insert_plan(con, dict(data, past="skip"), items)
        r = con.execute("SELECT * FROM recurring WHERE id=?", (rid,)).fetchone()
        many = data["past"] != "skip"
        start = date.fromisoformat(old["next_period_start"]) if old and not data["schedule_new"] else B.first_period_start(data["schedule"], today(), many)
        iid = _period_invoice(con, r, start, max(start, today()), draft=True, emailed=False,
                              issued=today() if many and data["past_dates"] == "today" else start)
        if request.args.get("as") == "pdf":
            inv = get_invoice(iid)
            return _send_pdf(invoice_pdf_bytes(inv), pdf_name("Invoice", inv["number"]))
        return jsonify(as_sent(iid))


@app.route("/billing/<int:rid>")
@login_required()
def plan_view(rid):
    r = plan_or_404(rid)
    invoices = q("SELECT * FROM invoices WHERE recurring_id=? ORDER BY period_start DESC", (rid,))
    return render_template("plan_view.html", r=r, items=plan_items(rid), invoices=invoices, smtp=smtp_ready(),
                           drafts=drafts_to_send(rid), sending=request.args.get("sending", type=int))


def drafts_to_send(rid):
    """This Recurring billing's drafts that the person may email."""
    return [i for i in q("SELECT * FROM invoices WHERE recurring_id=? AND status=? ORDER BY period_start", (rid, L.DRAFT)) if L.EMAIL in allowed(i)]


@app.post("/billing/<int:rid>/email-drafts")
@login_required()
def plan_email_drafts(rid):
    plan_or_404(rid)
    ids = [i["id"] for i in drafts_to_send(rid) if i["client_email"]] if smtp_ready() else []
    if not ids:
        flash("There are no drafts to email right now.", "info")
        return redirect(url_for("plan_view", rid=rid))
    who = current_user()["name"]
    _kick(lambda: send_drafts(ids, who))
    flash(f"Emailing {len(ids)} invoice{'s' if len(ids) != 1 else ''} now. Each one shows in its Activity.", "ok")
    return redirect(url_for("plan_view", rid=rid, sending=len(ids)))


def send_drafts(ids, who):
    """Email each draft and mark it sent. Claimed first, so it can't go out twice; one that fails is a draft again."""
    sent = []
    for iid in ids:
        inv = q("SELECT * FROM invoices WHERE id=?", (iid,), one=True)
        if not inv or inv["status"] != L.DRAFT or not inv["client_email"]:
            continue
        new = L.after_send(state(inv))
        with db() as con:
            if not con.execute("UPDATE invoices SET status=? WHERE id=? AND status=?", (new, iid, L.DRAFT)).rowcount:
                continue
            set_status(con, inv, new)
        if new == L.PAID:
            add_event(iid, "Not emailed: nothing to pay")
            continue
        try:
            send_invoice_email(q("SELECT * FROM invoices WHERE id=?", (iid,), one=True), inv["client_email"])
        except Exception as e:  # noqa: BLE001
            log.exception("Email failed for %s", inv["number"])
            with db() as con:
                con.execute("UPDATE invoices SET status=?, sent_at=NULL WHERE id=? AND status=? AND viewed_at IS NULL", (L.DRAFT, iid, new))
                add_event(iid, f"Email to {inv['client_email']} failed: {e}", con)
            continue
        add_event(iid, f"Emailed to {inv['client_email']} by {who}")
        sent.append(iid)
    return sent


@app.route("/billing/<int:rid>/edit", methods=["GET", "POST"])
@login_required()
def plan_edit(rid):
    r = plan_or_404(rid)
    if r["status"] == "ended":
        flash("This recurring billing has ended. Set up a new one instead.", "error")
        return redirect(url_for("plan_view", rid=rid))
    has_invoices = bool(q("SELECT 1 FROM invoices WHERE recurring_id=?", (rid,), one=True))
    if request.method == "POST":
        form = request.form.copy()
        if has_invoices:
            form["start_date"], form["repeat"] = r["start_date"], r["repeat"] or "1m"     # fixed once billing started
        data, items, errors = _parse_plan_form(form, r)
        if errors:
            for e in errors:
                flash(e, "error")
            return render_template("plan_form.html", **_plan_form_context(dict(data, id=rid), items, False,
                                                                          has_invoices)), 400
        nxt = r["next_period_start"]
        if data["schedule_new"]:
            nxt = B.first_period_start(data["schedule"], today(), data["past"] != "skip").isoformat()
        with db() as con:
            con.execute("""UPDATE recurring SET client_id=?,start_date=?,anchor_day=?,next_period_start=?,stop_after=?,
                           tax_name=?,tax_rate=?,discount_cents=?,notes=?,terms=?,etransfer_email=?,updated_at=?,
                           card_cost=?,etransfer_discount=?,repeat=?,card_payments=? WHERE id=?""",
                        (data["client_id"], data["start"].isoformat(), data["start"].day, nxt,
                         data["stop"].isoformat() if data["stop"] else None, data["tax_name"], data["tax_rate"],
                         data["discount_cents"], data["notes"], data["terms"], data["etransfer_email"] or None,
                         now_iso(), data["card_cost"], data["etransfer_discount"], data["repeat"], data["card_payments"], rid))
            con.execute("DELETE FROM recurring_items WHERE recurring_id=?", (rid,))
            _insert_items(con, "recurring_items", "recurring_id", rid, items, with_amount=False)
            made = _bill_past(con, rid, data) if data["schedule_new"] else []
        _remember_new_etransfer(data)
        return _after_schedule(rid, data, made, "Saved. Invoices already created keep their original details." if has_invoices else "Saved.")
    plan = dict(r, repeat=r["repeat"] or "1m", past="draft", past_dates="period")
    plan["discount"] = plain_money(r["discount_cents"]) if r["discount_cents"] else ""
    items = [{"description": i["description"], "qty": fmt_qty(i["qty"]), "price": plain_money(i["base_cents"]),
              "taxable": i["taxable"]} for i in plan_items(rid)]
    return render_template("plan_form.html", **_plan_form_context(plan, items, False, has_invoices))


@app.post("/billing/<int:rid>/status")
@login_required()
def plan_status(rid):
    r = plan_or_404(rid)
    action = request.form.get("action")
    if action == "pause" and r["status"] == "active":
        x("UPDATE recurring SET status='paused', updated_at=? WHERE id=?", (now_iso(), rid))
        flash("Paused. No invoices will be created until you resume.", "ok")
    elif action == "resume" and r["status"] == "paused":
        # skip periods that started while paused
        nxt = max(date.fromisoformat(r["next_period_start"]),
                  B.first_period_start(B.Schedule.from_row(r), today()))
        x("UPDATE recurring SET status='active', next_period_start=?, updated_at=? WHERE id=?",
          (nxt.isoformat(), now_iso(), rid))
        made = run_billing()
        flash("Resumed." + (" The current billing period's invoice was created and sent." if made else ""), "ok")
    elif action == "stop" and r["status"] != "ended":
        x("UPDATE recurring SET status='ended', updated_at=? WHERE id=?", (now_iso(), rid))
        flash("Recurring billing stopped. Invoices already sent are not affected.", "ok")
    return redirect(url_for("plan_view", rid=rid))


@app.post("/billing/run")
@login_required(*SEE_ALL_ROLES)
def plans_run():
    made = run_billing()
    flash(f"Billing check done: {len(made)} invoice(s) created." if made else
          "Billing check done: nothing due today.", "ok")
    return redirect(url_for("plans_page"))


def run_billing(day=None):
    """Create (and email) every Recurring billing invoice that is due. Safe to run any time, from any process."""
    day = day or today()
    created = []
    for r in q("SELECT * FROM recurring WHERE status='active'"):
        s, stop = B.Schedule.from_row(r), date.fromisoformat(r["stop_after"]) if r["stop_after"] else None
        for start in B.due_period_starts(s, date.fromisoformat(r["next_period_start"]), day, stop):
            iid = _create_period_invoice(r, start, day)
            x("UPDATE recurring SET next_period_start=? WHERE id=? AND next_period_start<=?",
              (B.next_period_start(s, start).isoformat(), r["id"], start.isoformat()))
            if iid:
                created.append(iid)
                _email_period_invoice(iid)
        r2 = q("SELECT next_period_start FROM recurring WHERE id=?", (r["id"],), one=True)
        if stop and date.fromisoformat(r2["next_period_start"]) > stop:
            x("UPDATE recurring SET status='ended', updated_at=? WHERE id=?", (now_iso(), r["id"]))
    return created


def _create_period_invoice(r, start, day):
    try:
        with db() as con:
            return _period_invoice(con, r, start, day)
    except sqlite3.IntegrityError:
        return None          # another process already created this period


def _period_invoice(con, r, start, day, draft=False, emailed=True, issued=None):
    """One billing period's invoice, inside the caller's transaction. It's due counting from the day it's made (or issued, if
    later), so one for a period that went by isn't late at once.
    """
    client = q("SELECT * FROM clients WHERE id=?", (r["client_id"],), one=True)
    if not client:
        log.error("Recurring billing #%s: client %s missing", r["id"], r["client_id"])
        return None
    label, issued = B.period_label(B.Schedule.from_row(r), start), issued or start
    items = [dict(it, description=f"{it['description']} ({label})") for it in plan_items(r["id"])]
    data = {"client_name": client["name"], "client_email": client["email"] or "", "client_phone": client["phone"] or "",
            "client_address": client["address"] or "", "client_address_parts": client["address_parts"], "client_id": client["id"],
            "issue_date": issued.isoformat(),
            "due_date": (max(issued, day) + timedelta(days=int(settings()["default_due_days"] or 0))).isoformat(),
            "tax_name": r["tax_name"], "tax_rate": r["tax_rate"], "discount_base_cents": r["discount_cents"],
            "discount_cents": raised(r["discount_cents"], r["card_cost"]),
            "notes": r["notes"], "terms": r["terms"], "etransfer_email": r["etransfer_email"],
            "etransfer_discount": r["etransfer_discount"], "card_cost": r["card_cost"], "card_payments": r["card_payments"]}
    total = compute_totals(items, r["tax_rate"], data["discount_cents"])["total"]
    status = L.DRAFT if draft else L.after_send(L.Invoice(L.DRAFT, total, 0, data["due_date"], r["created_by"]))
    what = "Created as a draft" if draft else ("Created and marked sent" if emailed else "Created and marked sent, not emailed,")
    return _insert_invoice(con, data, items, r["created_by"], status, f"{what} by recurring billing ({label})",
                           recurring_id=r["id"], period_start=start.isoformat())


def _email_period_invoice(iid):
    inv = q("SELECT * FROM invoices WHERE id=?", (iid,), one=True)
    if inv["status"] == L.PAID:
        return
    if not smtp_ready():
        add_event(iid, "Not emailed automatically: email sending isn't set up")
        return
    if not inv["client_email"]:
        add_event(iid, "Not emailed automatically: the client has no email")
        return
    s = settings()
    try:
        send_invoice_email(inv, inv["client_email"])
        add_event(iid, f"Emailed automatically to {inv['client_email']}")
    except Exception as e:  # noqa: BLE001
        log.exception("Automatic email failed for %s", inv["number"])
        add_event(iid, f"Automatic email to {inv['client_email']} failed: {e}")


def start_scheduler(interval=600):
    """Run recurring billing, bank payment checks, Reminders and the nightly backup if due, every `interval`
    seconds in one process (file lock), started per worker."""
    import fcntl
    import threading

    def loop():
        lock = open(os.path.join(DATA_DIR, "billing.lock"), "w")
        holder = False
        while True:
            if not holder:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    holder = True
                    log.info("Recurring billing scheduler running (pid %s)", os.getpid())
                except OSError:
                    pass
            if holder:
                try:
                    with app.test_request_context(base_url=BASE_URL or "http://localhost/"):
                        made = run_billing()
                    if made:
                        log.info("Recurring billing created invoices %s", made)
                except Exception:  # noqa: BLE001
                    log.exception("Recurring billing run failed")
                for job in (check_bank_payments, run_receipts, tell_about_etransfers, run_reminders):        # in this order: no Reminder once it cleared
                    try:
                        with app.test_request_context(base_url=BASE_URL or "http://localhost/"):
                            job()
                    except Exception:  # noqa: BLE001
                        log.exception("%s failed", job.__name__)
                try:
                    with app.app_context():
                        backup_if_due()
                except Exception:  # noqa: BLE001
                    log.exception("Backup check failed")
            time.sleep(interval)

    threading.Thread(target=loop, daemon=True, name="recurring-billing").start()


# --------------------------------------------------------------------------
# Reminders (reminders.py has the rules; here: settings, sending and what was sent)
# --------------------------------------------------------------------------


def default_reminders():
    """(offsets, on) from Settings."""
    s_ = settings()
    return R.load(s_["reminders_default"]) or (), s_["reminders_enabled"] == "1"


def reminders_for(inv):
    return R.effective(R.load(inv["reminders"]), *default_reminders())


def _sent_day(inv):
    """The day, in the studio, the invoice was first sent."""
    if not inv["sent_at"]:
        return None
    at = datetime.strptime(inv["sent_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return at.astimezone(_studio_now().tzinfo).date()


def reminder_list(inv):
    """[(label, day, what happened or will happen)] for the invoice page."""
    due, day_now = date.fromisoformat(inv["due_date"]), today()
    log_ = {r["offset_days"]: r for r in q("SELECT * FROM reminders_sent WHERE invoice_id=? AND due_date=?",
                                           (inv["id"], inv["due_date"]))}
    planned = {o: (day, ok) for o, day, ok in R.schedule(due, reminders_for(inv), _sent_day(inv))}
    out = []
    for o in sorted(set(planned) | set(log_)):
        day, ok = planned.get(o, (R.day_for(due, o), False))
        if o in log_:
            what = {"sent": "sent", "failed": "failed"}.get(log_[o]["outcome"], "sending")
        elif not ok or day + timedelta(days=R.CATCH_UP) < day_now or inv["status"] in (L.PAID, L.VOID):
            what = "not sent"
        else:
            what = "planned"
        out.append((R.label(o), day.isoformat(), what))
    return out


def run_reminders(now=None):
    """Email every Reminder that is due. Safe to run any time, from any process: each is claimed before it's sent."""
    now = now or _studio_now()
    if not R.in_hours(now.hour) or not smtp_ready():
        return []
    sent = []
    for r in q("SELECT id FROM invoices WHERE status IN (?,?)", L.OPEN_STATUSES):
        inv = q("SELECT * FROM invoices WHERE id=?", (r["id"],), one=True)      # fresh: it may have just been paid
        if not inv or not inv["client_email"] or not L.client_should_pay(state(inv)):
            continue
        offsets = reminders_for(inv)
        if not offsets:
            continue
        retry_before = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        done = [d["offset_days"] for d in q("SELECT * FROM reminders_sent WHERE invoice_id=? AND due_date=?",
                                            (inv["id"], inv["due_date"]))
                if not (d["outcome"] == "failed" and d["tries"] < R.TRIES and d["at"] <= retry_before)]
        o = R.due_now(date.fromisoformat(inv["due_date"]), offsets, _sent_day(inv), done, now.date())
        if o is None or not _claim_reminder(inv, o, retry_before):
            continue
        key = (inv["id"], o, inv["due_date"])
        try:
            send_invoice_email(inv, inv["client_email"], "overdue" if R.is_overdue_kind(o) else "reminder")
        except Exception as e:  # noqa: BLE001
            log.exception("Reminder failed for %s", inv["number"])
            x("UPDATE reminders_sent SET outcome='failed' WHERE invoice_id=? AND offset_days=? AND due_date=?", key)
            add_event(inv["id"], f"Reminder ({R.label(o)}) to {inv['client_email']} failed: {e}")
            continue
        x("UPDATE reminders_sent SET outcome='sent' WHERE invoice_id=? AND offset_days=? AND due_date=?", key)
        add_event(inv["id"], f"Reminder ({R.label(o)}) emailed to {inv['client_email']}")
        sent.append((inv["id"], o))
    return sent


def _claim_reminder(inv, offset, retry_before):
    """Reserve one Reminder before sending it, so it can't go out twice."""
    with db() as con:
        if con.execute("INSERT OR IGNORE INTO reminders_sent(invoice_id,offset_days,due_date,outcome,at) "
                       "VALUES(?,?,?,'sending',?)", (inv["id"], offset, inv["due_date"], now_iso())).rowcount:
            return True
        return bool(con.execute("""UPDATE reminders_sent SET outcome='sending', tries=tries+1, at=? WHERE invoice_id=?
                                   AND offset_days=? AND due_date=? AND outcome='failed' AND tries<? AND at<=?""",
                                (now_iso(), inv["id"], offset, inv["due_date"], R.TRIES, retry_before)).rowcount)


# --------------------------------------------------------------------------
# Backups (backup.py does the work; here: when, and how it went)
# --------------------------------------------------------------------------


def _stamp(key):
    """A saved backup time as an aware datetime, or None."""
    try:
        return datetime.strptime(settings().get(key, ""), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _studio_now():
    try:
        return datetime.now(ZoneInfo(os.environ.get("TZ") or "America/Toronto"))
    except Exception:  # noqa: BLE001 - bad TZ value
        return datetime.now(ZoneInfo("America/Toronto"))


def backup_status():
    """What the Settings page shows. No secrets."""
    cfg, problem = K.config_from(os.environ)
    s_ = settings()
    return {"ready": bool(cfg), "problem": problem, "bucket": cfg.bucket if cfg else "",
            "ok_at": s_.get("backup_ok_at", ""), "try_at": s_.get("backup_try_at", ""),
            "error": s_.get("backup_error", ""), "size": s_.get("backup_size", ""),
            "stale": K.is_stale(_studio_now(), _stamp("backup_ok_at"))}


def _has_invoices():
    return q("SELECT 1 FROM invoices LIMIT 1", one=True) is not None


def backup_if_due():
    """The nightly check. A brand-new empty install is skipped, so after a NAS loss it can't become the
    latest backup before the real one is restored."""
    if not K.config_from(os.environ)[0] or not _has_invoices():
        return False
    if not K.is_due(_studio_now(), _stamp("backup_ok_at"), _stamp("backup_try_at")):
        return False
    return backup_now()


def backup_now():
    """Make one backup and record how it went. False if it failed, isn't set up or is already running."""
    import fcntl

    cfg, _problem = K.config_from(os.environ)
    if not cfg:
        return False
    with open(os.path.join(DATA_DIR, "backup.lock"), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        save_settings({"backup_try_at": now_iso()})
        try:
            done = K.run(cfg, DATA_DIR, APP_VERSION)
        except Exception as e:  # noqa: BLE001
            log.exception("Backup failed")
            save_settings({"backup_error": (str(e) or type(e).__name__)[:300]})
            _alert_backup_failed()
            return False
        save_settings({"backup_ok_at": now_iso(), "backup_error": "", "backup_size": str(done["size"])})
        log.info("Backup saved: %s (%s bytes, %s)", done["key"], done["size"], done["rows"])
        return True


def _alert_backup_failed():
    """Email the admins, at most once a day, and only when there's no recent good backup."""
    if not smtp_ready() or not K.should_alert(_studio_now(), _stamp("backup_ok_at"), _stamp("backup_alert_at")):
        return
    save_settings({"backup_alert_at": now_iso()})
    s_ = settings()
    last = localtime(s_.get("backup_ok_at", "")) or "never"
    body = (f"The nightly backup of the invoices app isn't working.\n\nProblem: {s_.get('backup_error', '')}\n"
            f"Last good backup: {last}\n\nIt tries again every hour. Details: "
            f"{BASE_URL or ''}/settings#backups")
    for r in q("SELECT email FROM users WHERE role='admin' AND active=1"):
        try:
            send_email(r["email"], f"Backup problem: {s_['business_name']} invoices", body)
        except Exception:  # noqa: BLE001
            log.exception("Backup alert to %s failed", r["email"])


def _backup_in_background():
    try:
        with app.app_context():
            backup_now()
    except Exception:  # noqa: BLE001
        log.exception("Backup failed")


@app.post("/settings/backup-now")
@login_required("admin")
def settings_backup_now():
    import threading

    if not K.config_from(os.environ)[0]:
        flash("Backups aren't set up yet.", "error")
    else:
        threading.Thread(target=_backup_in_background, daemon=True, name="backup-now").start()
        flash("Backup started. Reload this page in a minute to see how it went.", "ok")
    return redirect(url_for("settings_page") + "#backups")


@app.route("/uploads/<path:name>")
def uploads(name):
    return send_from_directory(UPLOAD_DIR, name, max_age=86400)


# --------------------------------------------------------------------------
# Settings, users, account
# --------------------------------------------------------------------------

TEXT_SETTINGS = ["business_name", "business_address", "business_email", "business_phone", "business_website",
                 "tax_number_label", "tax_number", "accent_color", "invoice_title", "invoice_prefix", "next_number",
                 "default_due_days", "tax_name", "tax_rate", "currency", "default_notes", "default_terms",
                 "creator_label", "etransfer_email", "etransfer_discount", "card_cost", "etransfer_emails", "etransfer_instructions", "email_subject", "email_body",
                 "smtp_host", "smtp_port", "smtp_security", "smtp_user", "smtp_from"]
@app.post("/settings/card-cost")
@login_required("admin")
def add_card_cost():
    """Put Settings' Card cost on the recurring billings and drafts that don't have it. Invoices already sent never change."""
    cfg, who = settings(), current_user()["name"]
    percent, extra = cfg["card_cost"], cfg["etransfer_discount"]
    if percent in ("0", "") or cfg["helcim_fee"] == "1":
        flash("Card cost: set it first, with Helcim's convenience fee off.", "error")
        return redirect(url_for("settings_page") + "#payments")
    plans, drafts = without_card_cost()
    with db() as con:
        for r in plans:
            con.execute("UPDATE recurring SET card_cost=?, etransfer_discount=?, updated_at=? WHERE id=?", (percent, extra, now_iso(), r["id"]))
        for inv in drafts:
            total = reprice(con, inv, percent, extra)
            add_event(inv["id"], f"{percent}% card cost added by {who} (total {money(inv['total_cents'])} → {money(total)})", con)
    flash(f"The {percent}% card cost was added to " + both_words(len(plans), len(drafts)) + ".", "ok")
    return redirect(url_for("settings_page") + "#payments")


def both_words(plans, drafts):
    parts = [f"{plans} recurring billing{'s' if plans != 1 else ''}"] * bool(plans) + [f"{drafts} draft{'s' if drafts != 1 else ''}"] * bool(drafts)
    return " and ".join(parts) or "nothing"


app.jinja_env.globals.update(without_card_cost=without_card_cost, both_words=both_words)


BOOL_SETTINGS = ["show_artist", "etransfer_enabled", "helcim_enabled", "helcim_fee"]


SETTINGS_SECTIONS = {"business": "Business", "look": "Look", "defaults": "Invoice defaults", "payments": "Payments", "email": "Email sending",
                     "message": "Email message", "receipts": "Receipts", "reminders": "Reminders", "backups": "Backups"}
app.jinja_env.globals["SETTINGS_SECTIONS"] = SETTINGS_SECTIONS


@app.route("/settings", methods=["GET", "POST"])
@login_required("admin")
def settings_page():
    if request.method == "POST":
        vals = {k: request.form.get(k, "").replace("\r\n", "\n").strip() for k in TEXT_SETTINGS}
        for k in BOOL_SETTINGS + (["helcim_default"] if request.form.get("helcim_default_form") else []):
            vals[k] = "1" if request.form.get(k) else "0"
        errors = []
        if not re.match(r"^#[0-9a-fA-F]{6}$", vals["accent_color"]):
            errors.append("Accent color must look like #df620c.")
        if not vals["next_number"].isdigit():
            errors.append("Next invoice number must be digits only.")
        if not vals["default_due_days"].isdigit():
            errors.append("Default due days must be a whole number.")
        try:
            to_decimal(vals["tax_rate"], "tax rate")
        except ValueError as e:
            errors.append(str(e))
        try:
            vals["etransfer_discount"] = check_etransfer_discount(vals["etransfer_discount"])
        except ValueError as e:
            errors.append(str(e))
        try:
            vals["card_cost"] = check_percent(vals["card_cost"], "Card cost")
        except ValueError as e:
            errors.append(str(e))
        if vals["currency"] not in ("CAD", "USD"):
            errors.append("Currency must be CAD or USD (Helcim supports these).")
        if vals["smtp_port"] and not vals["smtp_port"].isdigit():
            errors.append("Email port must be a number, e.g. 465.")
        if vals["smtp_security"] not in ("ssl", "starttls", "none"):
            vals["smtp_security"] = "ssl"
        for key in ("helcim_token", "smtp_password"):       # blank keeps what's saved
            new = request.form.get(key, "").strip()
            if request.form.get(f"remove_{key}"):
                vals[f"secret_{key}"] = ""
            elif new:
                vals[f"secret_{key}"] = new
        if request.form.get("reminders_form"):
            offsets, rem_errors = R.from_form(request.form.getlist("rem_days"), request.form.getlist("rem_when"))
            errors += rem_errors
            vals["reminders_default"] = R.dump(offsets)
            vals["reminders_enabled"] = "1" if request.form.get("reminders_enabled") else "0"
            for k in ("reminder_subject", "reminder_body", "overdue_subject", "overdue_body"):
                vals[k] = request.form.get(k, "").replace("\r\n", "\n").strip() or DEFAULTS[k]
        if request.form.get("mail_form"):
            for k in ("attach_pdf", "receipts_enabled"):
                vals[k] = "1" if request.form.get(k) else "0"
            for k in ("receipt_subject", "receipt_body"):
                vals[k] = request.form.get(k, "").replace("\r\n", "\n").strip() or DEFAULTS[k]
        logo = request.files.get("logo")
        if logo and logo.filename:
            ext = logo.filename.rsplit(".", 1)[-1].lower() if "." in logo.filename else ""
            if ext not in ("png", "jpg", "jpeg", "webp"):
                errors.append("Logo must be PNG, JPG or WEBP.")
            else:
                name = f"logo-{secrets.token_hex(4)}.{ext}"
                logo.save(os.path.join(UPLOAD_DIR, name))
                vals["logo"] = name
        if request.form.get("remove_logo"):
            vals["logo"] = ""
        if errors:
            for e in errors:
                flash(e, "error")
            return render_template("settings.html", **_settings_context(dict(settings(), **vals))), 400
        save_settings(vals)
        flash("Settings saved.", "ok")
        return redirect(url_for("settings_page") + (f"#{request.form['section']}" if request.form.get("section") in SETTINGS_SECTIONS else ""))
    return render_template("settings.html", **_settings_context(settings()))


def _settings_context(s_):
    return dict(s=s_, helcim_token=bool(helcim_token()), smtp=smtp_ready(),
                helcim_source="portainer" if os.environ.get("HELCIM_API_TOKEN", "").strip() else "app",
                helcim_saved=bool(secret("helcim_token")), smtp_source=smtp_config()["source"],
                smtp_password_saved=bool(secret("smtp_password")), backup=backup_status(),
                fee_problem=s_.get("helcim_fee_problem", "") if s_["helcim_fee"] == "1" else "",
                fee_problem_at=s_.get("helcim_fee_problem_at", ""), fee_ok_at=s_.get("helcim_fee_ok_at", ""),
                rem_rows=R.load(s_["reminders_default"]) or (),
                rem_following=q("SELECT COUNT(*) AS n FROM invoices WHERE status IN (?,?) AND reminders IS NULL",
                                L.OPEN_STATUSES, one=True)["n"])


@app.post("/settings/check-fee")
@login_required("admin")
def settings_check_fee():
    """Ask Helcim for a $1 checkout with the fee. Nothing is charged: it's never opened and expires in an hour."""
    back = redirect(url_for("settings_page") + "#payments")
    if not helcim_token() or settings()["helcim_fee"] != "1":
        flash("Save the Helcim token and turn on the convenience fee first.", "error")
        return back
    try:
        r, body = _helcim_initialize({"paymentType": "purchase", "amount": 1.0, "currency": settings()["currency"] or "CAD",
                                      "language": "en", **FEE_SAVER})
    except Exception:  # noqa: BLE001
        log.exception("Helcim fee check failed")
        flash("Couldn't reach Helcim. Try again in a minute.", "error")
        return back
    if r.status_code < 300 and "checkoutToken" in body:
        if "refused" in settings().get("helcim_fee_problem", ""):
            save_settings({"helcim_fee_problem": ""})
        flash("Helcim accepts checkouts with the convenience fee. The first real card payment confirms it's charged.", "ok")
    else:
        log.error("Helcim fee check HTTP %s: %s", r.status_code, str(body)[:300])
        problem = str(body.get("errors", body) if isinstance(body, dict) else body)[:200]
        flash(f"Helcim refused a checkout with the convenience fee ({r.status_code}): {problem}", "error")
    return back


@app.post("/settings/test-email")
@login_required("admin")
def settings_test_email():
    to = request.form.get("to", "").strip() or current_user()["email"]
    if not smtp_ready():
        flash("Fill in the email server and From address, save, then send a test.", "error")
        return redirect(url_for("settings_page") + "#email")
    try:
        send_email(to, f"Test email from {settings()['business_name']} invoices",
                   "Email sending works. Invoices and recurring billing emails will be sent from this address.",
                   reply_to=settings()["business_email"] or None)
    except Exception as e:  # noqa: BLE001
        log.exception("Test email failed")
        flash(f"Test email failed: {e}", "error")
        return redirect(url_for("settings_page") + "#email")
    flash(f"Test email sent to {to}. Check that inbox (and spam).", "ok")
    return redirect(url_for("settings_page") + "#email")


@app.route("/users", methods=["GET", "POST"])
@login_required("admin")
def users_page():
    if request.method == "POST":
        email = request.form.get("email", "").strip()
        name = request.form.get("name", "").strip()
        role = request.form.get("role", "advertising")
        pw = request.form.get("password", "")
        if not email or not name or role not in ROLES or len(pw) < 10:
            flash("Fill in name, email and role. Password needs 10+ characters.", "error")
        elif q("SELECT 1 FROM users WHERE email=?", (email,), one=True):
            flash("That email already has an account.", "error")
        else:
            x("INSERT INTO users(email,name,password_hash,role,created_at) VALUES(?,?,?,?,?)",
              (email, name, generate_password_hash(pw), role, now_iso()))
            flash(f"Account created for {name}. Send them the URL, email and password.", "ok")
        return redirect(url_for("users_page"))
    return render_template("users.html", users=q("SELECT * FROM users ORDER BY active DESC, name"))


@app.post("/users/<int:uid>")
@login_required("admin")
def user_update(uid):
    u = q("SELECT * FROM users WHERE id=?", (uid,), one=True)
    if not u:
        abort(404)
    me = current_user()
    role = request.form.get("role", u["role"])
    active = 1 if request.form.get("active") else 0
    if uid == me["id"] and (role != "admin" or not active):
        flash("You can't remove your own admin access.", "error")
        return redirect(url_for("users_page"))
    if role not in ROLES:
        abort(400)
    x("UPDATE users SET role=?, active=? WHERE id=?", (role, active, uid))
    pw = request.form.get("password", "")
    if pw:
        if len(pw) < 10:
            flash("Password needs 10+ characters. Other changes saved.", "error")
            return redirect(url_for("users_page"))
        x("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(pw), uid))
    flash(f"Saved {u['name']}.", "ok")
    return redirect(url_for("users_page"))


@app.route("/account", methods=["GET", "POST"])
@login_required()
def account():
    u = current_user()
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        if name and name != u["name"]:
            x("UPDATE users SET name=? WHERE id=?", (name, u["id"]))
            flash("Name updated.", "ok")
        new = request.form.get("new_password", "")
        if new:
            if not check_password_hash(u["password_hash"], request.form.get("current_password", "")):
                flash("Current password is wrong.", "error")
            elif len(new) < 10:
                flash("New password needs 10+ characters.", "error")
            else:
                x("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(new), u["id"]))
                flash("Password changed.", "ok")
        return redirect(url_for("account"))
    return render_template("account.html")


@app.route("/export.csv")
@login_required(*SEE_ALL_ROLES)
def export_csv():
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Number", "Status", "Client", "Client email", "Issue date", "Due date", "Subtotal", "Discount",
                "Tax name", "Tax", "Total", "Paid", "Balance", "Created by", "Shipping", "e-Transfer discount", "Refunded", "Credit notes"])
    for r in q("""SELECT i.*, u.name AS artist_name FROM invoices i LEFT JOIN users u ON u.id=i.created_by
                  ORDER BY i.id"""):
        w.writerow([csv_safe(v) for v in (r["number"], r["status"], r["client_name"], r["client_email"], r["issue_date"], r["due_date"],
                    plain_money(r["subtotal_cents"]), plain_money(r["discount_cents"]), r["tax_name"],
                    plain_money(r["tax_cents"]), plain_money(r["total_cents"]), plain_money(r["paid_cents"]),
                    plain_money(L.balance(L.Invoice.from_row(r))), r["artist_name"], plain_money(r["ship_cents"]),
                    plain_money(r["credit_cents"]), plain_money(r["refunded_cents"]), plain_money(r["credited_cents"]))])
    return Response(out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=invoices-{today()}.csv"})


APP_VERSION = os.environ.get("APP_VERSION", "dev")
app.jinja_env.globals["APP_VERSION"] = APP_VERSION


@app.route("/favicon.ico")
def favicon():
    """Browsers ask for this on pages with no icon link of their own, such as a PDF opened in a tab."""
    return send_from_directory(os.path.join(app.static_folder, "icons"), "favicon.ico", max_age=86400, mimetype="image/x-icon")


@app.route("/version")
def version():
    return APP_VERSION


@app.route("/healthz")
def healthz():
    q("SELECT 1")
    return "ok"


def _is_json_path():
    return request.path.startswith("/i/") and "/helcim/" in request.path


@app.errorhandler(400)
@app.errorhandler(403)
@app.errorhandler(404)
@app.errorhandler(405)
def _err(e):
    if _is_json_path():
        return jsonify(error=getattr(e, "description", "Error")), e.code
    return render_template("error.html", code=e.code, message=getattr(e, "description", "")), e.code


@app.errorhandler(Exception)
def _crash(e):
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return e
    log.exception("Unhandled error on %s %s", request.method, request.path)
    if _is_json_path():
        return jsonify(error="Card payments hit a problem on our side. Please use e-Transfer or try again later."), 400
    return render_template("error.html", code=500, message="Something went wrong. Try again, and if it keeps "
                                                          "happening check the container logs in Portainer."), 500


@app.context_processor
def _inject():
    return {"s": settings(), "section": _section(), "accent_strong": C.readable_accent(settings()["accent_color"])}


SECTIONS = {"reports": ("reports_",), "invoices": ("dashboard", "invoice_"), "billing": ("plan",), "clients": ("client",),
            "items": ("catalog",), "account": ("settings_page", "users_page", "user_", "account")}


def _section():
    ep = request.endpoint or ""
    for name, prefixes in SECTIONS.items():
        if any(ep.startswith(p_) for p_ in prefixes):
            return name
    return ""


STATUS_LABELS = {"draft": "Draft", "sent": "Sent", "partial": "Partly paid", "paid": "Paid", "void": "Void",
                 "overdue": "Overdue", "active": "Active", "paused": "Paused", "ended": "Ended", "refunded": "Refunded"}


@app.template_filter("status_label")
def status_label(st):
    return STATUS_LABELS.get(st, str(st).capitalize())


@app.template_filter("initials")
def initials(name):
    parts = [w for w in str(name or "").split() if w]
    return ("".join(w[0] for w in parts[:2]) or "?").upper()


def greeting():
    hour = datetime.now(ZoneInfo(os.environ.get("TZ") or "America/Toronto")).hour
    return "Good morning" if hour < 12 else ("Good afternoon" if hour < 18 else "Good evening")


app.jinja_env.globals["greeting"] = greeting


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000, debug=os.environ.get("FLASK_DEBUG") == "1")
