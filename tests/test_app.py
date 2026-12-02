import json, os, re, sys, tempfile, hashlib
from unittest import mock

tmp = tempfile.mkdtemp()
os.environ.update(DATA_DIR=tmp, ADMIN_EMAIL="admin@x.ca", ADMIN_PASSWORD="supersecret1",
                  HELCIM_API_TOKEN="test-token", BASE_URL="https://invoices.example.ca", TZ="America/Toronto")
sys.path.insert(0, sys.argv[1])
import app as A  # noqa
A._kick = lambda job: None          # receipts are sent by hand in these tests, never from a thread
def _no_network(*a, **k): raise OSError("no network in tests")
A.smtplib.SMTP = A.smtplib.SMTP_SSL = _no_network          # tests that send put their own in

c = A.app.test_client()


def csrf(html):
    m = re.search(r'name="_csrf" value="([^"]+)"', html)
    return m.group(1)


def get(path, code=200):
    r = c.get(path)
    assert r.status_code == code, (path, r.status_code, r.data[:500])
    return r.get_data(as_text=True)


def post(path, data, code=302, page="/"):
    data = dict(data)
    data.setdefault("_csrf", TOK)
    r = c.post(path, data=data)
    assert r.status_code == code, (path, r.status_code, r.get_data(as_text=True)[:1500])
    return r


# login
h = get("/login")
TOK = csrf(h)
r = c.post("/login", data={"_csrf": TOK, "email": "admin@x.ca", "password": "nope"})
assert "Wrong email" in r.get_data(as_text=True)
r = c.post("/login", data={"_csrf": TOK, "email": "admin@x.ca", "password": "supersecret1"})
assert r.status_code == 302
TOK = csrf(get("/"))

# CSRF enforced
assert c.post("/invoices/new", data={}).status_code == 400

# settings
s = get("/settings")
post("/settings", {"business_name": "Flame Wise Tattoo Collective", "business_address": "219 Dufferin St",
                   "business_email": "ads@flamewiseink.ca", "accent_color": "#d9480f", "invoice_title": "Invoice",
                   "invoice_prefix": "FW-", "next_number": "1001", "default_due_days": "14", "tax_name": "HST",
                   "tax_rate": "13", "currency": "CAD", "etransfer_enabled": "on", "etransfer_email": "ads@flamewiseink.ca",
                   "etransfer_instructions": A.DEFAULTS["etransfer_instructions"], "helcim_enabled": "on",
                   "quick_items": "Tattoo session (hourly) | 150.00\nDeposit | 100", "email_subject": A.DEFAULTS["email_subject"],
                   "email_body": A.DEFAULTS["email_body"], "show_artist": "on", "tax_number_label": "HST #", "tax_number": "123"})

# new invoice form
post("/items", {"name": "Tattoo session (hourly)", "description": "Tattoo session", "qty": "1", "price": "150", "taxable": "on"})
h = get("/invoices/new")
assert "Tattoo session (hourly)" in h and 'data-price="150.00"' in h
# validation error
r = post("/invoices/new", {"client_name": "", "issue_date": "2026-11-19", "due_date": "2026-12-03", "tax_rate": "13"}, code=400)
# create
r = post("/invoices/new", {"client_name": "Jane Doe", "client_email": "jane@example.com", "issue_date": "2026-11-19",
                            "due_date": "2026-12-03", "tax_name": "HST", "tax_rate": "13", "discount": "10",
                            "item_desc": ["Tattoo session", "Aftercare kit"], "item_qty": ["2.5", "1"],
                            "item_price": ["150", "20.00"], "item_taxable": ["1", "0"], "notes": "Thanks!"})
loc = r.headers["Location"]
iid = int(loc.rstrip("/").split("/")[-1])
h = get(loc)
# subtotal 375+20=395; disc 10; taxable after = 375 - 10*375/395 = 365.5063; tax=47.52; total 395-10+47.52=432.52
assert "FW-1001" in h and "$432.52" in h, h[:3000]
with A.app.app_context():
    row = A.q("SELECT * FROM invoices WHERE id=?", (iid,), one=True)
    assert row["total_cents"] == 43252 and row["tax_cents"] == 4752, dict(row)
    token = row["token"]

# public draft hidden from anonymous
anon = A.app.test_client()
_d = anon.get(f"/i/{token}")
assert _d.status_code == 200 and "being updated" in _d.get_data(as_text=True)
assert "Jane Doe" not in _d.get_data(as_text=True) and "432.52" not in _d.get_data(as_text=True)
# preview works for logged in
assert "Preview" in get(f"/i/{token}")

# mark sent
post(f"/invoices/{iid}/status", {"action": "sent"})
ph = anon.get(f"/i/{token}").get_data(as_text=True)
assert "ads@flamewiseink.ca" in ph and "Pay $432.52 by card" in ph and "FW-1001" in ph, ph[:2000]
assert "secure.helcim.app/helcim-pay/services/start.js" in ph

# partial e-transfer payment
post(f"/invoices/{iid}/payments", {"amount": "100", "method": "e-Transfer", "paid_on": "2026-11-19", "reference": "CAabc"})
with A.app.app_context():
    row = A.q("SELECT * FROM invoices WHERE id=?", (iid,), one=True)
    assert row["status"] == "partial" and row["paid_cents"] == 10000

# Helcim flow (mocked)
class R:
    def __init__(self, code, body):
        self.status_code, self._b = code, body
        self.ok = code < 300
        self.content = json.dumps(body).encode()
        self.text = json.dumps(body)
    def json(self):
        return self._b

calls = {}
def fake_post(url, json=None, headers=None, timeout=None):
    calls["init"] = (url, json, headers)
    return R(200, {"checkoutToken": "ct123", "secretToken": "st456"})

def fake_get(url, headers=None, timeout=None):
    calls["get"] = url
    return R(200, {"transactionId": 999, "status": "APPROVED", "amount": 332.52, "type": "purchase", "approvalCode": "T1"})

with mock.patch.object(A.requests, "post", fake_post), mock.patch.object(A.requests, "get", fake_get):
    r = anon.post(f"/i/{token}/helcim/start")
    assert r.status_code == 200 and r.get_json()["checkoutToken"] == "ct123", r.data
    assert calls["init"][1]["amount"] == 332.52 and calls["init"][2]["api-token"] == "test-token"
    msg = json.dumps({"data": {"data": {"transactionId": "999", "status": "APPROVED", "amount": "332.52"}, "hash": "x"}})
    r = anon.post(f"/i/{token}/helcim/confirm", json={"checkoutToken": "ct123", "eventMessage": msg})
    assert r.status_code == 200, r.data
    assert calls["get"].endswith("/card-transactions/999")
    # replay is harmless
    r = anon.post(f"/i/{token}/helcim/confirm", json={"checkoutToken": "ct123", "eventMessage": msg})
    assert r.status_code == 200

with A.app.app_context():
    row = A.q("SELECT * FROM invoices WHERE id=?", (iid,), one=True)
    assert row["status"] == "paid" and row["paid_cents"] == 43252, dict(row)
    assert len(A.q("SELECT * FROM payments WHERE invoice_id=?", (iid,))) == 2
ph = anon.get(f"/i/{token}?paid=1").get_data(as_text=True)
assert "Paid in full. Thank you!" in ph and "paid-check play" in ph and "Pay $" not in ph

# hash-only fallback when API lookup fails
txn = {"transactionId": "1001", "status": "APPROVED", "amount": "5.00"}
post("/invoices/new", {"client_name": "Bob", "issue_date": "2026-11-19", "due_date": "2026-12-03", "tax_rate": "0",
                       "item_desc": ["Touch-up"], "item_qty": ["1"], "item_price": ["5"], "item_taxable": ["1"]})
with A.app.app_context():
    b = A.q("SELECT * FROM invoices WHERE client_name='Bob'", one=True)
post(f"/invoices/{b['id']}/status", {"action": "sent"})
def fake_post2(url, json=None, headers=None, timeout=None):
    return R(200, {"checkoutToken": "ct2", "secretToken": "sec2"})
def fake_get_fail(url, headers=None, timeout=None):
    return R(401, {"errors": "nope"})
h_ = hashlib.sha256((json.dumps(txn, separators=(",", ":")) + "sec2").encode()).hexdigest()
with mock.patch.object(A.requests, "post", fake_post2), mock.patch.object(A.requests, "get", fake_get_fail):
    anon.post(f"/i/{b['token']}/helcim/start")
    bad = anon.post(f"/i/{b['token']}/helcim/confirm", json={"checkoutToken": "ct2", "eventMessage": {"data": txn, "hash": "wrong"}})
    assert bad.status_code == 400
    good = anon.post(f"/i/{b['token']}/helcim/confirm", json={"checkoutToken": "ct2", "eventMessage": json.dumps({"data": txn, "hash": h_})})
    assert good.status_code == 200, good.data
with A.app.app_context():
    assert A.q("SELECT status FROM invoices WHERE id=?", (b["id"],), one=True)["status"] == "paid"

# advertising account sees only own
post("/users", {"name": "Artie", "email": "artie@x.ca", "role": "advertising", "password": "artistpass1"})
ac = A.app.test_client()
t2 = csrf(ac.get("/login").get_data(as_text=True))
assert ac.post("/login", data={"_csrf": t2, "email": "artie@x.ca", "password": "artistpass1"}).status_code == 302
d = ac.get("/").get_data(as_text=True)
assert "FW-1001" not in d
assert ac.get(f"/invoices/{iid}").status_code == 403
assert ac.get("/settings").status_code == 403
t2 = csrf(ac.get("/invoices/new").get_data(as_text=True))
r = ac.post("/invoices/new", data={"_csrf": t2, "client_name": "Jane Doe", "issue_date": "2026-11-19", "due_date": "2026-12-03",
                                   "tax_rate": "13", "item_desc": ["Flash piece"], "item_qty": ["1"], "item_price": ["200"],
                                   "item_taxable": ["1"]})
assert r.status_code == 302
assert "Flash piece" in ac.get(r.headers["Location"]).get_data(as_text=True)

# other pages render
for p in ["/", "/?f=all", "/?f=overdue", "/?q=Jane&f=all", "/users", "/account", "/export.csv", f"/invoices/{iid}/edit"]:
    get(p)
post(f"/invoices/{iid}/duplicate", {})
print("ALL TESTS PASSED")
open(os.path.join(sys.argv[2], "view.html"), "w").write(get(f"/invoices/{iid}"))
open(os.path.join(sys.argv[2], "public.html"), "w").write(anon.get(f"/i/{b['token']}").get_data(as_text=True))
open(os.path.join(sys.argv[2], "form.html"), "w").write(get("/invoices/new"))
open(os.path.join(sys.argv[2], "dash.html"), "w").write(get("/"))

# --- per-invoice e-Transfer email ---
post("/settings", {"business_name": "Flame Wise Tattoo Collective", "accent_color": "#d9480f", "invoice_title": "Invoice",
                   "invoice_prefix": "FW-", "next_number": "2000", "default_due_days": "14", "tax_name": "HST",
                   "tax_rate": "13", "currency": "CAD", "etransfer_enabled": "on", "etransfer_email": "ads@flamewiseink.ca",
                   "etransfer_emails": "artie@flamewiseink.ca\nads@flamewiseink.ca",
                   "etransfer_instructions": A.DEFAULTS["etransfer_instructions"], "helcim_enabled": "on",
                   "email_subject": A.DEFAULTS["email_subject"], "email_body": A.DEFAULTS["email_body"]})
f = get("/invoices/new")
import re as _re
_sel = f[f.index('<select name="etransfer_email" class="et-select">'):]
_sel = _sel[:_sel.index('</select>')]
assert _sel.count('value="artie@flamewiseink.ca"') == 1 and _sel.count('value="ads@flamewiseink.ca"') == 1, _sel
assert _re.search(r'value="ads@flamewiseink.ca"\s+selected>ads@flamewiseink.ca \(default\)', _sel), _sel
post("/invoices/new", {"client_name": "Carla", "issue_date": "2026-11-19", "due_date": "2026-12-03", "tax_rate": "0",
                       "etransfer_email": "bad-email", "item_desc": ["X"], "item_qty": ["1"], "item_price": ["5"], "item_taxable": ["1"]}, code=400)
r = post("/invoices/new", {"client_name": "Carla", "issue_date": "2026-11-19", "due_date": "2026-12-03", "tax_rate": "0",
                           "etransfer_email": "artie@flamewiseink.ca", "item_desc": ["X"], "item_qty": ["1"], "item_price": ["5"], "item_taxable": ["1"]})
cid = int(r.headers["Location"].split("/")[-1])
post(f"/invoices/{cid}/status", {"action": "sent"})
with A.app.app_context():
    ct = A.q("SELECT token FROM invoices WHERE id=?", (cid,), one=True)["token"]
pub = anon.get(f"/i/{ct}").get_data(as_text=True)
assert 'id="et-email" data-value="artie@flamewiseink.ca"' in pub and "to artie@flamewiseink.ca" in pub, pub[:3000]
assert "artie@flamewiseink.ca" in get(f"/invoices/{cid}")
assert _re.search(r'value="artie@flamewiseink.ca"\s+selected>', get(f"/invoices/{cid}/edit"))
# duplicate keeps it
r = post(f"/invoices/{cid}/duplicate", {})
assert _re.search(r'value="artie@flamewiseink.ca"\s+selected>', get(r.headers["Location"]))
# blank -> default
post(f"/invoices/{cid}/edit", {"client_name": "Carla", "issue_date": "2026-11-19", "due_date": "2026-12-03", "tax_rate": "0",
                               "etransfer_email": "", "item_desc": ["X"], "item_qty": ["1"], "item_price": ["5"], "item_taxable": ["1"]})
pub = anon.get(f"/i/{ct}").get_data(as_text=True)
assert 'id="et-email" data-value="ads@flamewiseink.ca"' in pub
print("ETRANSFER TESTS PASSED")

# --- Studio Manager: all invoices, no settings/accounts ---
post("/users", {"name": "Mona", "email": "mona@x.ca", "role": "manager", "password": "managerpass1"})
mc = A.app.test_client()
t3 = csrf(mc.get("/login").get_data(as_text=True))
assert mc.post("/login", data={"_csrf": t3, "email": "mona@x.ca", "password": "managerpass1"}).status_code == 302
md = mc.get("/?f=all").get_data(as_text=True)
assert "FW-1001" in md and "Export CSV" in md and ">By<" in md
assert mc.get(f"/invoices/{iid}").status_code == 200
assert mc.get("/settings").status_code == 403 and mc.get("/users").status_code == 403
assert mc.get("/export.csv").status_code == 200
assert "Settings</a>" not in md and "Accounts</a>" not in md
# advertising: no CSV, no By column
ad = ac.get("/").get_data(as_text=True)
assert "Export CSV" not in ad and ">By<" not in ad and ac.get("/export.csv").status_code == 403
# role labels on accounts page
up = get("/users")
assert "Studio Manager" in up and "Advertising" in up and ">Staff<" not in up
# invoice shows creator label
with A.app.app_context():
    A.save_settings({"show_artist": "1"})
assert "Prepared by" in get(f"/invoices/{iid}")
# old role names are migrated on start
with A.app.app_context():
    A.x("UPDATE users SET role='staff' WHERE email='mona@x.ca'")
    A.x("UPDATE users SET role='artist' WHERE email='artie@x.ca'")
A.bootstrap()
with A.app.app_context():
    roles = {r["email"]: r["role"] for r in A.q("SELECT email, role FROM users")}
assert roles["mona@x.ca"] == "manager" and roles["artie@x.ca"] == "advertising", roles
print("ROLE TESTS PASSED")

# --- Invoice lifecycle rules, end to end ---
def new_invoice(client, tok, name, price="100", tax="0"):
    r = client.post("/invoices/new", data={"_csrf": tok, "client_name": name, "client_email": f"{name.lower()}@x.ca",
                                           "issue_date": "2026-11-19", "due_date": "2026-12-03", "tax_rate": tax,
                                           "item_desc": ["Session"], "item_qty": ["1"], "item_price": [price],
                                           "item_taxable": ["1"]})
    assert r.status_code == 302, r.get_data(as_text=True)[:500]
    return int(r.headers["Location"].split("/")[-1])

def row(iid):
    with A.app.app_context():
        return dict(A.q("SELECT * FROM invoices WHERE id=?", (iid,), one=True))

def events(iid):
    with A.app.app_context():
        return [e["text"] for e in A.q("SELECT text FROM events WHERE invoice_id=? ORDER BY id", (iid,))]

def flashed(client, iid):
    import html as _html
    return _html.unescape(client.get(f"/invoices/{iid}").get_data(as_text=True))

TOK = csrf(get("/"))
L1 = new_invoice(c, TOK, "Lena")
post(f"/invoices/{L1}/status", {"action": "sent"})
# Q3 overpayment refused
post(f"/invoices/{L1}/payments", {"amount": "150", "method": "e-Transfer"})
assert row(L1)["paid_cents"] == 0 and "more than the $100.00 still owed" in flashed(c, L1)
post(f"/invoices/{L1}/payments", {"amount": "40", "method": "e-Transfer"})
assert row(L1)["status"] == "partial" and row(L1)["paid_cents"] == 4000
# Q1 void with payments refused
post(f"/invoices/{L1}/status", {"action": "void"})
assert row(L1)["status"] == "partial" and "can't be voided" in flashed(c, L1)
# Q6 reopen refused once paid
post(f"/invoices/{L1}/status", {"action": "reopen"})
assert row(L1)["status"] == "partial"
# Q7 edit below money received refused; edit up keeps partial
post(f"/invoices/{L1}/edit", {"client_name": "Lena", "issue_date": "2026-11-19", "due_date": "2026-12-03", "tax_rate": "0",
                              "item_desc": ["Session"], "item_qty": ["1"], "item_price": ["30"], "item_taxable": ["1"]}, code=400)
post(f"/invoices/{L1}/edit", {"client_name": "Lena", "issue_date": "2026-11-19", "due_date": "2026-12-03", "tax_rate": "0",
                              "item_desc": ["Session"], "item_qty": ["1"], "item_price": ["40"], "item_taxable": ["1"]})
assert row(L1)["status"] == "paid" and row(L1)["paid_at"]
assert any("total $100.00 → $40.00" in e for e in events(L1)), events(L1)
assert "Paid in full" in events(L1)
# Q8 Advertising can't remove payments (manager can)
with A.app.app_context():
    pid = A.q("SELECT id FROM payments WHERE invoice_id=?", (L1,), one=True)["id"]
# Q10 admin can't delete a paid invoice
post(f"/invoices/{L1}/delete", {})
assert row(L1)["status"] == "paid"
# Manager removes the payment -> sent
t3 = csrf(mc.get("/").get_data(as_text=True))
assert mc.post(f"/invoices/{L1}/payments/{pid}/delete", data={"_csrf": t3}).status_code == 302
assert row(L1)["status"] == "sent" and row(L1)["paid_cents"] == 0 and row(L1)["paid_at"] is None
# now void is allowed, then payments refused on void
post(f"/invoices/{L1}/status", {"action": "void"})
assert row(L1)["status"] == "void"
post(f"/invoices/{L1}/payments", {"amount": "10", "method": "Cash"})
assert row(L1)["paid_cents"] == 0
# void -> back to draft -> admin may delete draft
post(f"/invoices/{L1}/status", {"action": "reopen"})
assert row(L1)["status"] == "draft"

# Advertising: own invoice, can record payment but not remove it, can't delete
t2 = csrf(ac.get("/").get_data(as_text=True))
A1 = new_invoice(ac, t2, "Adele")
assert ac.post(f"/invoices/{A1}/payments", data={"_csrf": t2, "amount": "25", "method": "e-Transfer"}).status_code == 302
assert row(A1)["status"] == "partial" and row(A1)["sent_at"]              # Q5 draft + payment -> sent
with A.app.app_context():
    apid = A.q("SELECT id FROM payments WHERE invoice_id=?", (A1,), one=True)["id"]
ac.post(f"/invoices/{A1}/payments/{apid}/delete", data={"_csrf": t2})
assert row(A1)["paid_cents"] == 2500
_ap = ac.get(f"/invoices/{A1}").get_data(as_text=True)
assert f"/payments/{apid}/delete" not in _ap and "Delete permanently" not in _ap and "Void invoice" not in _ap
ac.post(f"/invoices/{A1}/delete", data={"_csrf": t2})
assert row(A1)["status"] == "partial"
# shared client list: a client added by the admin is offered to Advertising too
post("/clients", {"name": "Lena", "email": "lena@x.ca", "phone": "416-555-0100"})
form = ac.get("/invoices/new").get_data(as_text=True)
assert '"Lena": {"address": "", "email": "lena@x.ca"' in form or '"lena@x.ca"' in form, form[-800:]

# Q4 $0 invoice becomes paid when sent
Z = new_invoice(c, TOK, "Zero", price="0")
post(f"/invoices/{Z}/status", {"action": "sent"})
assert row(Z)["status"] == "paid"

# Admin deletes a draft
D = new_invoice(c, TOK, "Dora")
post(f"/invoices/{D}/delete", {})
with A.app.app_context():
    assert A.q("SELECT 1 FROM invoices WHERE id=?", (D,), one=True) is None

# Q9 overdue starts the day after the due date
with A.app.app_context():
    import datetime as _dt
    r_ = A.q("SELECT * FROM invoices WHERE id=?", (A1,), one=True)
    d = dict(r_); d["due_date"] = A.today().isoformat()
    assert A.L.display_status(A.L.Invoice.from_row(d), A.today()) == "partial"
    d["due_date"] = (A.today() - _dt.timedelta(days=1)).isoformat()
    assert A.L.display_status(A.L.Invoice.from_row(d), A.today()) == "overdue"

# Helcim: charge smaller than checkout is rejected; voided-while-paying is recorded and flagged
H = new_invoice(c, TOK, "Hana", price="80")
post(f"/invoices/{H}/status", {"action": "sent"})
Htok = row(H)["token"]
def hpost(path, **kw):
    return anon.post(path, **kw)
def init_ok(url, json=None, headers=None, timeout=None):
    return R(200, {"checkoutToken": "ctH" + str(len(calls)), "secretToken": "s"})
with mock.patch.object(A.requests, "post", init_ok), \
     mock.patch.object(A.requests, "get", lambda url, headers=None, timeout=None: R(200, {"transactionId": 7001, "status": "APPROVED", "amount": "5.00", "dateCreated": "2026-11-19 10:00:00"})):
    ct = hpost(f"/i/{Htok}/helcim/start").get_json()["checkoutToken"]
    r = hpost(f"/i/{Htok}/helcim/confirm", json={"checkoutToken": ct, "eventMessage": {"data": {"transactionId": 7001}}})
    assert r.status_code == 400 and row(H)["paid_cents"] == 0
    assert any("claim rejected" in e for e in events(H))
calls["n"] = 1
with mock.patch.object(A.requests, "post", init_ok), \
     mock.patch.object(A.requests, "get", lambda url, headers=None, timeout=None: R(200, {"transactionId": 7002, "status": "APPROVED", "amount": "80.00"})):
    ct = hpost(f"/i/{Htok}/helcim/start").get_json()["checkoutToken"]
    post(f"/invoices/{H}/status", {"action": "void"})                       # staff voids while client pays
    assert row(H)["status"] == "void"
    r = hpost(f"/i/{Htok}/helcim/confirm", json={"checkoutToken": ct, "eventMessage": {"data": {"transactionId": 7002}}})
    assert r.status_code == 200, r.data
assert row(H)["status"] == "paid" and row(H)["paid_cents"] == 8000
assert any("may need a refund (invoice was void)" in e for e in events(H)), events(H)
print("LIFECYCLE E2E TESTS PASSED")

# --- contact email shown to clients ---
assert A.DEFAULTS["business_email"] == "team@flamewise.ca"
with A.app.app_context():
    A.save_settings({"business_email": "team@flamewise.ca"})
_pp = anon.get(f"/i/{Htok}").get_data(as_text=True)
assert 'Questions? <a href="mailto:team@flamewise.ca?subject=Invoice' in _pp
print("CONTACT EMAIL TESTS PASSED")

# ===================== Clients, saved items, e-Transfer dropdown, recurring billing =====================
import datetime as _dt
TOK = csrf(get("/"))

# -- client list: new name on an invoice is added when "save_client" is ticked
r = c.post("/invoices/new", data={"_csrf": TOK, "client_name": "Mira Studio", "client_email": "mira@x.ca",
                                  "issue_date": "2026-11-19", "due_date": "2026-12-03", "tax_rate": "13",
                                  "save_client": "1", "item_desc": ["Ad"], "item_qty": ["1"], "item_price": ["50"],
                                  "item_taxable": ["1"]})
assert r.status_code == 302
with A.app.app_context():
    mira = A.q("SELECT * FROM clients WHERE name='Mira Studio'", one=True)
    assert mira and mira["email"] == "mira@x.ca"
    assert A.q("SELECT client_id FROM invoices WHERE client_name='Mira Studio'", one=True)["client_id"] == mira["id"]
# prefill from client page link
assert 'value="mira@x.ca"' in get(f"/invoices/new?client_id={mira['id']}")
# duplicates refused, Advertising can add but not edit
assert "is already in the client list" in (r_ := post("/clients", {"name": "mira studio", "phone": "416-555-0199"}, code=400).get_data(as_text=True)) and "416-555-0199" in r_   # what was typed stays
with A.app.app_context():
    assert A.q("SELECT COUNT(*) n FROM clients WHERE name LIKE 'mira studio'", one=True)["n"] == 1
t2 = csrf(ac.get("/clients").get_data(as_text=True))
assert ac.post("/clients", data={"_csrf": t2, "name": "Carrie Lead", "email": "lead@x.ca"}).status_code == 302
assert ac.get(f"/clients/{mira['id']}/edit").status_code == 403
assert "Mira Studio" in ac.get("/clients").get_data(as_text=True)          # shared list
post(f"/clients/{mira['id']}/edit", {"name": "Mira Studio", "email": "billing@mira.ca", "phone": "", "address": "", "notes": "VIP"})
with A.app.app_context():
    assert A.q("SELECT email FROM clients WHERE id=?", (mira["id"],), one=True)["email"] == "billing@mira.ca"
    assert A.q("SELECT client_email FROM invoices WHERE client_name='Mira Studio'", one=True)["client_email"] == "mira@x.ca"

# -- saved items: Advertising can add/edit/remove
assert ac.post("/items", data={"_csrf": t2, "name": "Ad package", "description": "Advertising – monthly package",
                               "qty": "1", "price": "300", "taxable": "on"}).status_code == 302
with A.app.app_context():
    item = A.q("SELECT * FROM catalog WHERE name='Ad package'", one=True)
    assert item["unit_cents"] == 30000 and item["taxable"] == 1
ac.post(f"/items/{item['id']}", data={"_csrf": t2, "name": "Ad package", "description": "Advertising – monthly package",
                                      "qty": "1", "price": "350"})
with A.app.app_context():
    item = A.q("SELECT * FROM catalog WHERE id=?", (item["id"],), one=True)
    assert item["unit_cents"] == 35000 and item["taxable"] == 0
assert 'data-desc="Advertising – monthly package"' in ac.get("/invoices/new").get_data(as_text=True)

# -- recurring billing (Carrie = Advertising account "Artie")
sent = []
def fake_send(to, subject, body, reply_to=None, **kw):
    sent.append((to, subject, body))
TODAY = A.today()
start = TODAY.isoformat()
with mock.patch.object(A, "send_email", fake_send), mock.patch.object(A, "smtp_ready", lambda: True):
    r = ac.post("/billing/new", data={"_csrf": t2, "client_id": str(mira["id"]), "start_date": start,
                                      "tax_name": "HST", "tax_rate": "13", "etransfer_email": "artie@flamewiseink.ca",
                                      "item_desc": ["Advertising package"], "item_qty": ["1"], "item_price": ["300"],
                                      "item_taxable": ["1"], "notes": "Thanks!"})
    assert r.status_code == 302, r.get_data(as_text=True)[:600]
    rid = int(r.headers["Location"].rstrip("/").split("/")[-1])
    with A.app.app_context():
        invs = A.q("SELECT * FROM invoices WHERE recurring_id=?", (rid,))
        assert len(invs) == 1, len(invs)
        inv1 = invs[0]
        label = A.B.period_label(A.B.Schedule(TODAY), TODAY)
        it = A.q("SELECT * FROM items WHERE invoice_id=?", (inv1["id"],), one=True)
        assert it["description"] == f"Advertising package ({label})", it["description"]
        assert inv1["status"] == "sent" and inv1["total_cents"] == 33900 and inv1["client_email"] == "billing@mira.ca"
        assert inv1["created_by"] == A.q("SELECT id FROM users WHERE email='artie@x.ca'", one=True)["id"]
        assert inv1["etransfer_email"] == "artie@flamewiseink.ca" and inv1["issue_date"] == start
    assert sent and sent[0][0] == "billing@mira.ca" and inv1["number"] in sent[0][1]
    assert any("Emailed automatically to billing@mira.ca" in e for e in events(inv1["id"]))
    # running again the same day creates nothing (no duplicates, no second email)
    with A.app.test_request_context():
        assert A.run_billing() == []
    assert len(sent) == 1
    # next period: created exactly on its first day, catch-up after downtime creates each missed period once
    nxt = A.B.next_period_start(A.B.Schedule(TODAY), TODAY)
    with A.app.test_request_context():
        assert A.run_billing(nxt - _dt.timedelta(days=1)) == []
        made = A.run_billing(A.B.next_period_start(A.B.Schedule(TODAY), nxt))
    assert len(made) == 2 and len(sent) == 3
    with A.app.app_context():
        periods = [r_["period_start"] for r_ in A.q("SELECT period_start FROM invoices WHERE recurring_id=? ORDER BY period_start", (rid,))]
    assert periods == [TODAY.isoformat(), nxt.isoformat(), A.B.next_period_start(A.B.Schedule(TODAY), nxt).isoformat()], periods

# Advertising owner sees the plan and its invoices; another Advertising account doesn't
assert "Mira Studio" in ac.get("/billing").get_data(as_text=True)
assert ac.get(f"/invoices/{inv1['id']}").status_code == 200
other = A.app.test_client()
post("/users", {"name": "Otto", "email": "otto@x.ca", "role": "advertising", "password": "ottopass123"})
to = csrf(other.get("/login").get_data(as_text=True))
other.post("/login", data={"_csrf": to, "email": "otto@x.ca", "password": "ottopass123"})
assert other.get(f"/billing/{rid}").status_code == 403 and "Mira Studio" not in other.get("/billing").get_data(as_text=True)
# Studio Manager sees all plans
assert "Mira Studio" in mc.get("/billing").get_data(as_text=True)

# client with active recurring billing can't be removed
post(f"/clients/{mira['id']}/delete", {})
with A.app.app_context():
    assert A.q("SELECT 1 FROM clients WHERE id=?", (mira["id"],), one=True)

# pause -> nothing created; stop -> ended
ac.post(f"/billing/{rid}/status", data={"_csrf": t2, "action": "pause"})
with A.app.test_request_context():
    far = TODAY + _dt.timedelta(days=200)
    assert A.run_billing(far) == []
ac.post(f"/billing/{rid}/status", data={"_csrf": t2, "action": "stop"})
with A.app.app_context():
    assert A.q("SELECT status FROM recurring WHERE id=?", (rid,), one=True)["status"] == "ended"

# future start: nothing yet; stop_after ends the plan; no client email -> created, not emailed
lead = None
with A.app.app_context():
    lead = A.q("SELECT id FROM clients WHERE name='Carrie Lead'", one=True)["id"]
    A.x("UPDATE clients SET email='' WHERE id=?", (lead,))
fut = (TODAY + _dt.timedelta(days=10))
r = ac.post("/billing/new", data={"_csrf": t2, "client_id": str(lead), "start_date": fut.isoformat(),
                                  "stop_after": (fut + _dt.timedelta(days=40)).isoformat(), "tax_rate": "0",
                                  "etransfer_email": "pay@flamewiseink.ca", "item_desc": ["Ad"], "item_qty": ["1"],
                                  "item_price": ["100"], "item_taxable": ["1"]})
rid2 = int(r.headers["Location"].rstrip("/").split("/")[-1])
with A.app.app_context():
    assert not A.q("SELECT 1 FROM invoices WHERE recurring_id=?", (rid2,), one=True)
with mock.patch.object(A, "smtp_ready", lambda: True), A.app.test_request_context():
    made = A.run_billing(fut + _dt.timedelta(days=120))
assert len(made) == 2, made            # fut and fut+1 month; third period starts after stop date
with A.app.app_context():
    assert A.q("SELECT status FROM recurring WHERE id=?", (rid2,), one=True)["status"] == "ended"
assert any("client has no email" in e for e in events(made[0]))

# pages render
for path in ["/clients", "/items", "/billing", f"/billing/{rid}", "/billing/new", f"/clients/{lead}/edit"]:
    get(path)
assert "billing has ended" in get(f"/billing/{rid2}")
print("CLIENTS / ITEMS / RECURRING BILLING TESTS PASSED")

# --- Sharing invoices with Advertising ---
TOK = csrf(get("/"))
t3 = csrf(mc.get("/").get_data(as_text=True))
r = mc.post("/invoices/new", data={"_csrf": t3, "client_name": "Shared Co", "issue_date": "2026-11-19",
                                   "due_date": "2026-12-03", "tax_rate": "0", "item_desc": ["Ad"], "item_qty": ["1"],
                                   "item_price": ["120"], "item_taxable": ["1"]})
S = int(r.headers["Location"].split("/")[-1])
with A.app.app_context():
    artie_id = A.q("SELECT id FROM users WHERE email='artie@x.ca'", one=True)["id"]
    otto_id = A.q("SELECT id FROM users WHERE email='otto@x.ca'", one=True)["id"]
t2 = csrf(ac.get("/").get_data(as_text=True))
assert ac.get(f"/invoices/{S}").status_code == 403 and "Shared Co" not in ac.get("/?f=all").get_data(as_text=True)
page = mc.get(f"/invoices/{S}").get_data(as_text=True)
assert "Share with Advertising" in page and f'value="{artie_id}"' in page
mc.post(f"/invoices/{S}/share", data={"_csrf": t3, "user_id": [str(artie_id)]})
assert any("Shared with Artie by Mona" in e for e in events(S)), events(S)
# Artie: sees it, marked shared, works on it like his own
d = ac.get("/?f=all").get_data(as_text=True)
assert "Shared Co" in d and ">shared<" in d
v = ac.get(f"/invoices/{S}").get_data(as_text=True)
assert v.count("shared with you") == 1 and "Share with Advertising" not in v and "Record a payment" in v
assert ac.post(f"/invoices/{S}/status", data={"_csrf": t2, "action": "sent"}).status_code == 302
assert ac.post(f"/invoices/{S}/payments", data={"_csrf": t2, "amount": "20", "method": "e-Transfer"}).status_code == 302
assert row(S)["paid_cents"] == 2000 and row(S)["status"] == "partial"
# Artie can't share it onward, can't remove payments
ac.post(f"/invoices/{S}/share", data={"_csrf": t2, "user_id": [str(otto_id)]})
with A.app.app_context():
    assert A.q("SELECT COUNT(*) n FROM invoice_shares WHERE invoice_id=?", (S,), one=True)["n"] == 1
# Otto still can't see it
assert other.get(f"/invoices/{S}").status_code == 403
# stop sharing
mc.post(f"/invoices/{S}/share", data={"_csrf": t3})
assert ac.get(f"/invoices/{S}").status_code == 403
assert any("Stopped sharing with Artie by Mona" in e for e in events(S))
print("SHARING TESTS PASSED")

# --- Helcim token and email settings saved in the app (survive redeploys) ---
os.environ.pop("HELCIM_API_TOKEN", None)
with A.app.app_context():
    assert A.helcim_token() == ""
    assert not A.smtp_ready()
base = {"business_name": "Flame Wise Tattoo Collective", "accent_color": "#df620c", "invoice_title": "Invoice",
        "invoice_prefix": "FW-", "next_number": "3000", "default_due_days": "14", "tax_name": "HST", "tax_rate": "13",
        "currency": "CAD", "etransfer_enabled": "on", "etransfer_email": "pay@flamewiseink.ca", "helcim_enabled": "on",
        "etransfer_instructions": A.DEFAULTS["etransfer_instructions"], "email_subject": A.DEFAULTS["email_subject"],
        "email_body": A.DEFAULTS["email_body"], "business_email": "team@flamewise.ca",
        "smtp_host": "giowm1301.siteground.biz", "smtp_port": "465", "smtp_security": "ssl",
        "smtp_user": "team@flamewise.ca", "smtp_from": "Flame Wise Tattoo Collective <team@flamewise.ca>"}
post("/settings", dict(base, helcim_token="tok-123", smtp_password="pw-1"))
with A.app.app_context():
    assert A.helcim_token() == "tok-123" and A.helcim_ready()
    cfg = A.smtp_config()
    assert cfg["host"] == "giowm1301.siteground.biz" and cfg["password"] == "pw-1" and cfg["source"] == "app" and A.smtp_ready()
    assert not any(k.startswith("secret_") for k in A.settings())           # secrets never reach templates
sp = get("/settings")
assert "tok-123" not in sp and "pw-1" not in sp and "Saved. Paste a new one" in sp and "Saved. Type a new one" in sp
# saving again with blank secret fields keeps them
post("/settings", base)
with A.app.app_context():
    assert A.helcim_token() == "tok-123" and A.smtp_config()["password"] == "pw-1"
# Helcim script loads on the client page once a token is saved
assert "secure.helcim.app/helcim-pay/services/start.js" in anon.get(f"/i/{Htok}").get_data(as_text=True)
# test email uses saved settings via smtplib
class FakeSMTP:
    sent = []
    def __init__(self, host, port, timeout=None): self.host, self.port = host, port
    def login(self, u, p): FakeSMTP.login_with = (u, p)
    def send_message(self, m): FakeSMTP.sent.append((self.host, self.port, m["To"], m["From"]))
    def quit(self): pass
with mock.patch.object(A.smtplib, "SMTP_SSL", FakeSMTP):
    post("/settings/test-email", {"to": "me@x.ca"})
assert FakeSMTP.sent == [("giowm1301.siteground.biz", 465, "me@x.ca", "Flame Wise Tattoo Collective <team@flamewise.ca>")], FakeSMTP.sent
assert FakeSMTP.login_with == ("team@flamewise.ca", "pw-1")
# Portainer values still override when present
os.environ["HELCIM_API_TOKEN"] = "env-tok"
with A.app.app_context():
    assert A.helcim_token() == "env-tok"
os.environ.pop("HELCIM_API_TOKEN")
# remove saved token
post("/settings", dict(base, remove_helcim_token="on"))
with A.app.app_context():
    assert A.helcim_token() == ""
print("SAVED INTEGRATION SETTINGS TESTS PASSED")

# --- "+ Add a new email…" in the e-Transfer dropdown ---
TOK = csrf(get("/"))
assert '<option value="__new__">+ Add a new email…</option>' in get("/invoices/new")
def inv_with(et, new=""):
    return c.post("/invoices/new", data={"_csrf": TOK, "client_name": "Nina", "issue_date": "2026-11-19",
                                         "due_date": "2026-12-03", "tax_rate": "0", "etransfer_email": et,
                                         "etransfer_email_new": new, "item_desc": ["Ad"], "item_qty": ["1"],
                                         "item_price": ["10"], "item_taxable": ["1"]})
assert inv_with("__new__", "").status_code == 400                        # picked "new" but typed nothing
assert inv_with("__new__", "not-an-email").status_code == 400
r = inv_with("__new__", "nina.pay@flamewiseink.ca")
assert r.status_code == 302
nid = int(r.headers["Location"].split("/")[-1])
assert row(nid)["etransfer_email"] == "nina.pay@flamewiseink.ca"
with A.app.app_context():
    assert A.settings()["etransfer_emails"].splitlines()[-1] == "nina.pay@flamewiseink.ca"
f = get("/invoices/new")
assert 'value="nina.pay@flamewiseink.ca"' in f and "added to the e-Transfer email list" in f
# typing an email that's already listed doesn't add a duplicate
inv_with("__new__", "NINA.PAY@flamewiseink.ca")
with A.app.app_context():
    assert A.settings()["etransfer_emails"].lower().count("nina.pay@flamewiseink.ca") == 1
# recurring billing form does the same
with A.app.app_context():
    any_client = A.q("SELECT id FROM clients LIMIT 1", one=True)["id"]
r = c.post("/billing/new", data={"_csrf": TOK, "client_id": str(any_client), "start_date": "2030-01-10", "tax_rate": "0",
                                 "etransfer_email": "__new__", "etransfer_email_new": "plans@flamewiseink.ca",
                                 "item_desc": ["Ad"], "item_qty": ["1"], "item_price": ["10"], "item_taxable": ["1"]})
assert r.status_code == 302
with A.app.app_context():
    assert "plans@flamewiseink.ca" in A.settings()["etransfer_emails"]
print("NEW E-TRANSFER EMAIL TESTS PASSED")

# --- card payment routes always answer with JSON (never a web page) ---
os.environ["HELCIM_API_TOKEN"] = "t"
r = anon.get(f"/i/{Htok}/helcim/start")
assert r.status_code == 405 and r.is_json, (r.status_code, r.data[:80])
with mock.patch.object(A.L, "client_can_pay_online", side_effect=RuntimeError("boom")):
    r = anon.post(f"/i/{Htok}/helcim/start", json={})
assert r.status_code == 400 and r.is_json and "e-Transfer" in r.get_json()["error"], r.data[:120]
r = anon.post("/i/no-such-token/helcim/start", json={})
assert r.status_code == 404 and r.is_json
# ordinary pages still get the friendly HTML error page
assert "We can't find that invoice" in (nf_ := anon.get("/i/no-such-token").get_data(as_text=True).replace("&#39;", "'")) and "Contact Flame Wise Tattoo Collective" in nf_ and "Back to invoices" not in nf_
assert "Not found" in anon.get("/no-such-page").get_data(as_text=True)
os.environ.pop("HELCIM_API_TOKEN")
print("CARD ROUTE JSON TESTS PASSED")

# --- Helcim refuses the convenience fee: checkout never opens without it (and errors never use 502) ---
os.environ["HELCIM_API_TOKEN"] = "t"
with A.app.app_context():
    A.save_settings({"helcim_fee": "1"})
seen = []
def init_fee(url, json=None, headers=None, timeout=None):
    seen.append(dict(json))
    if json.get("hasConvenienceFee"):
        return R(400, {"errors": "Convenience fee can only be applied when both payment methods exist"})
    return R(200, {"checkoutToken": "ct-fee", "secretToken": "s-fee"})
F = new_invoice(c, csrf(get("/")), "Fiona", price="25")
post(f"/invoices/{F}/status", {"action": "sent"})
Ftok = row(F)["token"]
with mock.patch.object(A.requests, "post", init_fee):
    r = anon.post(f"/i/{Ftok}/helcim/start", json={})
assert r.status_code == 400 and "e-Transfer" in r.get_json()["error"] and "checkoutToken" not in r.get_json(), r.data
assert len(seen) == 1 and seen[0].get("hasConvenienceFee") == 1 and seen[0].get("paymentMethod") == "cc-ach"
assert "digitalWallet" not in seen[0]
assert any("refused the convenience fee" in e for e in events(F))
with A.app.app_context():
    assert A.q("SELECT COUNT(*) n FROM helcim_sessions WHERE invoice_id=?", (F,), one=True)["n"] == 0
assert "Helcim refused the convenience fee" in get("/settings")
def init_down(url, json=None, headers=None, timeout=None):
    return R(500, {"errors": "down"})
with mock.patch.object(A.requests, "post", init_down):
    r = anon.post(f"/i/{Ftok}/helcim/start", json={})
assert r.status_code == 400 and r.is_json
with A.app.app_context():
    A.save_settings({"helcim_fee": "0"})
os.environ.pop("HELCIM_API_TOKEN")
# fee off: an ordinary card checkout
seen.clear()
with mock.patch.object(A.requests, "post", init_fee):
    os.environ["HELCIM_API_TOKEN"] = "t"; r = anon.post(f"/i/{Ftok}/helcim/start", json={}); os.environ.pop("HELCIM_API_TOKEN")
assert r.status_code == 200 and "hasConvenienceFee" not in seen[0] and "paymentMethod" not in seen[0]
print("CONVENIENCE FEE REQUIRED TESTS PASSED")

# --- Fee Saver accepted; bank (ACH) payments ---
os.environ["HELCIM_API_TOKEN"] = "t"
with A.app.app_context():
    A.save_settings({"helcim_fee": "1"})
assert "Pay $" in anon.get(f"/i/{Ftok}").get_data(as_text=True) and "debit card with a Visa or Mastercard logo" in anon.get(f"/i/{Ftok}").get_data(as_text=True) and "Bank payment and e-Transfer have no fee" in anon.get(f"/i/{Ftok}").get_data(as_text=True)
ach_calls = []
import itertools as _it
_ct_counter = _it.count()
def init_ok2(url, json=None, headers=None, timeout=None):
    return R(200, {"checkoutToken": f"ach-{next(_ct_counter)}", "secretToken": "s"})
def ach_get(status_auth, amount="25.00"):
    def g(url, headers=None, timeout=None):
        ach_calls.append(url)
        return R(200, {"transactionId": 8801, "amount": amount, "statusAuth": status_auth, "statusClearing": "OPENED",
                       "bankToken": "bt", "dateCreated": A.now_iso()})
    return g
msg = {"data": {"data": {"transactionId": 8801, "amount": "25.00", "bankToken": "bt", "statusAuth": "PENDING"}, "hash": "x"}}
# pending bank payment: not recorded, flagged for staff, client told it's on its way
with mock.patch.object(A.requests, "post", init_ok2), mock.patch.object(A.requests, "get", ach_get("PENDING")):
    ct = anon.post(f"/i/{Ftok}/helcim/start", json={}).get_json()["checkoutToken"]
    r = anon.post(f"/i/{Ftok}/helcim/confirm", json={"checkoutToken": ct, "eventMessage": msg})
assert r.status_code == 200 and r.get_json().get("pending") is True
assert ach_calls[-1].endswith("/ach/transactions/8801") and row(F)["paid_cents"] == 0
assert any("bank payment" in e and "once it clears" in e for e in events(F))
# it's remembered: opening the emailed link again never asks for the money, and checkout is refused
for qs in ("", "?pending=1"):
    ph = anon.get(f"/i/{Ftok}{qs}").get_data(as_text=True)
    assert "bank payment of $25.00 is on its way" in ph and "no need to pay again" in ph
    assert 'id="pay-card"' not in ph and 'id="et-email"' not in ph and "How to pay" not in ph
with mock.patch.object(A.requests, "post", init_ok2):
    r = anon.post(f"/i/{Ftok}/helcim/start", json={})
assert r.status_code == 400 and "already on its way" in r.get_json()["error"]
vw = get(f"/invoices/{F}")
assert "Bank payment on its way" in vw and "It cleared: record $25.00" in vw and "Helcim #8801" in vw
pid = int(re.search(rf"/invoices/{F}/bank/(\d+)", vw)[1])
# someone without access can't settle it, and nothing works without CSRF or a valid action
assert anon.post(f"/invoices/{F}/bank/{pid}", data={"action": "cleared"}).status_code == 400
post(f"/invoices/{F}/bank/{pid}", {"action": "maybe"}, code=400)
post(f"/invoices/{F}/bank/{pid + 999}", {"action": "cleared"}, code=404)
# staff marks it as not gone through: the client can pay again
post(f"/invoices/{F}/bank/{pid}", {"action": "failed"})
assert 'id="pay-card"' in anon.get(f"/i/{Ftok}?pending=1").get_data(as_text=True) and row(F)["paid_cents"] == 0
post(f"/invoices/{F}/bank/{pid}", {"action": "cleared"})                    # too late: already settled
assert row(F)["paid_cents"] == 0 and "already settled" in get(f"/invoices/{F}")
# approved bank payment: recorded as Helcim (bank), invoice paid, no fee
msg["data"]["data"]["transactionId"] = 8802
with mock.patch.object(A.requests, "post", init_ok2), mock.patch.object(A.requests, "get", lambda url, headers=None, timeout=None: R(200, {"transactionId": 8802, "amount": "25.00", "statusAuth": "APPROVED", "statusClearing": "OPENED", "bankToken": "bt"})):
    ct = anon.post(f"/i/{Ftok}/helcim/start", json={}).get_json()["checkoutToken"]
    r = anon.post(f"/i/{Ftok}/helcim/confirm", json={"checkoutToken": ct, "eventMessage": msg})
assert r.status_code == 200 and not r.get_json().get("pending")
with A.app.app_context():
    p_ = A.q("SELECT * FROM payments WHERE invoice_id=?", (F,), one=True)
assert p_["method"] == "Helcim (bank)" and p_["amount_cents"] == 2500 and "few business days" in p_["note"]
assert row(F)["status"] == "paid"
# declined bank payment
G = new_invoice(c, csrf(get("/")), "Gus", price="30"); post(f"/invoices/{G}/status", {"action": "sent"}); Gtok = row(G)["token"]
msg["data"]["data"]["transactionId"] = 8803
with mock.patch.object(A.requests, "post", init_ok2), mock.patch.object(A.requests, "get", lambda url, headers=None, timeout=None: R(200, {"transactionId": 8803, "amount": "30.00", "statusAuth": "DECLINED", "bankToken": "bt"})):
    ct = anon.post(f"/i/{Gtok}/helcim/start", json={}).get_json()["checkoutToken"]
    r = anon.post(f"/i/{Gtok}/helcim/confirm", json={"checkoutToken": ct, "eventMessage": msg})
assert r.status_code == 400 and row(G)["paid_cents"] == 0
# card payment with fee: fee noted, invoice credited the invoice amount
H2 = new_invoice(c, csrf(get("/")), "Hank", price="100"); post(f"/invoices/{H2}/status", {"action": "sent"}); H2tok = row(H2)["token"]
with mock.patch.object(A.requests, "post", init_ok2), mock.patch.object(A.requests, "get", lambda url, headers=None, timeout=None: R(200, {"transactionId": 9901, "amount": "103.00", "status": "APPROVED", "cardToken": "c"})):
    ct = anon.post(f"/i/{H2tok}/helcim/start", json={}).get_json()["checkoutToken"]
    r = anon.post(f"/i/{H2tok}/helcim/confirm", json={"checkoutToken": ct, "eventMessage": {"data": {"transactionId": 9901, "cardToken": "c"}}})
assert r.status_code == 200
with A.app.app_context():
    p_ = A.q("SELECT * FROM payments WHERE invoice_id=?", (H2,), one=True)
assert p_["amount_cents"] == 10000 and "incl. $3.00 convenience fee" in p_["note"] and row(H2)["status"] == "paid"
# --- bank payments on their way: settled by Helcim, by hand, or both ---
_tid = _it.count(8900)
def start_bank(name, amount="40.00", status="PENDING"):
    i = new_invoice(c, csrf(get("/")), name, price=amount); post(f"/invoices/{i}/status", {"action": "sent"})
    tid = next(_tid); return i, tid, confirm_bank(i, tid, amount, status)
def confirm_bank(i, tid, amount, status, checkout=None):
    tok = row(i)["token"]
    get_ = lambda url, headers=None, timeout=None: R(200, {"transactionId": tid, "amount": amount, "statusAuth": status, "bankToken": "bt"})
    with mock.patch.object(A.requests, "post", init_ok2), mock.patch.object(A.requests, "get", get_):
        ct = checkout or anon.post(f"/i/{tok}/helcim/start", json={}).get_json()["checkoutToken"]
        return anon.post(f"/i/{tok}/helcim/confirm", json={"checkoutToken": ct, "eventMessage": {"data": {"data": {"transactionId": tid, "bankToken": "bt"}}}})
def helcim_says(**txn):
    calls = []
    def g(url, headers=None, timeout=None):
        calls.append(url); return R(200, txn) if txn else R(404, {})
    with A.app.app_context(), mock.patch.object(A.requests, "get", g):
        A.x("UPDATE pending_bank SET created_at='2020-01-01 00:00:00', checked_at=NULL WHERE status='pending'")
        A.check_bank_payments()
    return calls
def pend_status(i):
    with A.app.app_context():
        return [r["status"] for r in A.q("SELECT status FROM pending_bank WHERE invoice_id=? ORDER BY id", (i,))]
def paid_rows(i):
    with A.app.app_context():
        return [(r["method"], r["amount_cents"], r["helcim_transaction_id"]) for r in A.q("SELECT * FROM payments WHERE invoice_id=? ORDER BY id", (i,))]
B1, t1, r = start_bank("Bea"); assert r.get_json() == {"ok": True, "pending": True} and pend_status(B1) == ["pending"]
assert confirm_bank(B1, t1, "40.00", "PENDING", checkout="nope").status_code == 400 and pend_status(B1) == ["pending"]
assert helcim_says() and pend_status(B1) == ["pending"]                     # no answer: unchanged
assert helcim_says(amount="40.00", statusAuth="PENDING") and pend_status(B1) == ["pending"]
assert helcim_says(amount="4.00", statusAuth="APPROVED") and pend_status(B1) == ["pending"]   # wrong amount: left for staff
with A.app.app_context(), mock.patch.object(A.requests, "get") as asked:
    A.check_bank_payments()
assert not asked.called                                                     # at most once an hour
assert helcim_says(amount="40.00", statusAuth="APPROVED")[-1].endswith(f"/ach/transactions/{t1}")
assert row(B1)["status"] == "paid" and paid_rows(B1) == [("Helcim (bank)", 4000, str(t1))] and pend_status(B1) == ["cleared"]
assert not helcim_says(amount="40.00", statusAuth="APPROVED") and len(paid_rows(B1)) == 1    # never twice
B2, t2, _ = start_bank("Bo")
helcim_says(amount="40.00", statusAuth="APPROVED", statusClearing="RETURNED")
assert pend_status(B2) == ["failed"] and row(B2)["paid_cents"] == 0 and any("can pay again" in e for e in events(B2))
# staff recorded the cleared bank payment with the normal form: Helcim can't add it a second time
B3, t3, _ = start_bank("Bri")
post(f"/invoices/{B3}/payments", {"amount": "40", "method": "Helcim (bank)", "paid_on": A.today().isoformat()})
assert pend_status(B3) == ["cleared"] and paid_rows(B3) == [("Helcim (bank)", 4000, str(t3))]
assert not helcim_says(amount="40.00", statusAuth="APPROVED") and len(paid_rows(B3)) == 1
# paid by e-Transfer anyway, then the bank payment clears: kept on record and flagged for a refund
B4, t4, _ = start_bank("Bev")
post(f"/invoices/{B4}/payments", {"amount": "40", "method": "e-Transfer", "paid_on": A.today().isoformat()})
assert pend_status(B4) == ["pending"] and "on its way" not in anon.get(f"/i/{row(B4)['token']}").get_data(as_text=True)
vw = get(f"/invoices/{B4}"); pid = int(re.search(rf"/invoices/{B4}/bank/(\d+)", vw)[1])
post(f"/invoices/{B4}/bank/{pid}", {"action": "cleared"})
assert row(B4)["paid_cents"] == 4000 and any("may need a refund" in e for e in events(B4))
post(f"/invoices/{B4}/bank/{pid}", {"action": "cleared"}); assert len(paid_rows(B4)) == 2     # double click
post(f"/invoices/{B4}/bank/{pid}", {"action": "failed"}); assert pend_status(B4) == ["cleared"]  # and it stays cleared
# the same Helcim transaction can't hold up another invoice
B5 = new_invoice(c, csrf(get("/")), "Bud", price="40"); post(f"/invoices/{B5}/status", {"action": "sent"})
B6, t6, _ = start_bank("Bix"); assert confirm_bank(B5, t6, "40.00", "PENDING").get_json()["pending"] and pend_status(B5) == []
# another account can't settle someone else's invoice
with A.app.app_context():
    A.x("INSERT INTO users(email,name,password_hash,role,created_at) VALUES(?,?,?,?,?)",
        ("bank-ad@x.ca", "Ad", A.generate_password_hash("advertising-1"), "advertising", A.now_iso()))
ad_c = A.app.test_client(); at_ = csrf(ad_c.get("/login").get_data(as_text=True))
assert ad_c.post("/login", data={"_csrf": at_, "email": "bank-ad@x.ca", "password": "advertising-1"}).status_code == 302
at_ = csrf(ad_c.get("/").get_data(as_text=True)); pid = int(re.search(rf"/invoices/{B6}/bank/(\d+)", get(f"/invoices/{B6}"))[1])
assert ad_c.post(f"/invoices/{B6}/bank/{pid}", data={"_csrf": at_, "action": "cleared"}).status_code == 403 and pend_status(B6) == ["pending"]
# an email sent meanwhile doesn't ask for money either
pv = get(f"/invoices/{B6}/email-preview")
assert "on its way" in pv and "View and pay invoice" not in pv and "Pay by Interac" not in pv
# --- Helcim's real bank lookup: wrapped, number codes ---
def wrapped(tid, amount, auth, clearing):
    return lambda url, headers=None, timeout=None: R(200, {"transaction": {"id": tid, "amount": amount, "statusAuth": auth,
                                                                         "statusClearing": clearing, "dateCreated": A.now_iso()}})
def confirm_wrapped(name, auth, clearing, amount=40, tid=None, look=None):
    i = new_invoice(c, csrf(get("/")), name, price="40"); post(f"/invoices/{i}/status", {"action": "sent"}); tid = tid or next(_tid)
    with mock.patch.object(A.requests, "post", init_ok2), mock.patch.object(A.requests, "get", look or wrapped(tid, amount, auth, clearing)):
        ct = anon.post(f"/i/{row(i)['token']}/helcim/start", json={}).get_json()["checkoutToken"]
        return i, tid, anon.post(f"/i/{row(i)['token']}/helcim/confirm", json={"checkoutToken": ct, "eventMessage": {"data": {"data": {"transactionId": tid, "bankToken": "bt"}}}})
X1, x1, r = confirm_wrapped("Xia", 5, 0); assert r.get_json() == {"ok": True, "pending": True} and pend_status(X1) == ["pending"]
X2, _, r = confirm_wrapped("Xan", 1, 0); assert r.get_json() == {"ok": True} and row(X2)["status"] == "paid"
for auth, clearing in ((2, 0), (4, 0), (1, 4)):
    i, _, r = confirm_wrapped("Xo", auth, clearing); assert r.status_code == 400 and row(i)["paid_cents"] == 0 and pend_status(i) == []
for amount in (4000, 41.2, 39):                                                # not this checkout's amount: never recorded
    i, _, r = confirm_wrapped("Xu", 1, 0, amount=amount); assert r.status_code == 400 and "pay again" in r.get_json()["error"] and row(i)["paid_cents"] == 0
i, _, r = confirm_wrapped("Xe", 1, 0, look=wrapped(1, 40, 1, 0)); assert r.status_code == 400 and row(i)["paid_cents"] == 0   # another transaction
X3, _, r = confirm_wrapped("Xy", 3, 0); assert pend_status(X3) == ["pending"]          # a code Helcim doesn't list: wait
def hourly(i, *a):
    with A.app.app_context(), mock.patch.object(A.requests, "get", wrapped(*a)):
        A.x("UPDATE pending_bank SET created_at='2020-01-01 00:00:00', checked_at=NULL WHERE invoice_id=?", (i,))
        A.x("UPDATE pending_bank SET checked_at=? WHERE invoice_id<>?", (A.now_iso(), i)); A.check_bank_payments()
hourly(X1, x1, 40, 5, 0); assert pend_status(X1) == ["pending"]
hourly(X1, x1, 40, 1, 0); assert pend_status(X1) == ["cleared"] and row(X1)["status"] == "paid"
X4, x4, _ = confirm_wrapped("Xim", 5, 0); hourly(X4, x4, 40, 1, 4); assert pend_status(X4) == ["failed"] and row(X4)["paid_cents"] == 0

# --- the card fee: charged, missing, too much, and overpaid at the same time ---
def pay_card(name, charged, price="100", meanwhile=None, fee="1"):
    with A.app.app_context(): A.save_settings({"helcim_fee": fee})
    i = new_invoice(c, csrf(get("/")), name, price=price); post(f"/invoices/{i}/status", {"action": "sent"}); tid = next(_tid)
    look = lambda url, headers=None, timeout=None: R(200, {"transactionId": tid, "amount": charged, "status": "APPROVED", "cardToken": "c"})
    with mock.patch.object(A.requests, "post", init_ok2), mock.patch.object(A.requests, "get", look):
        ct = anon.post(f"/i/{row(i)['token']}/helcim/start", json={}).get_json()["checkoutToken"]
        if meanwhile: meanwhile(i)
        r = anon.post(f"/i/{row(i)['token']}/helcim/confirm", json={"checkoutToken": ct, "eventMessage": {"data": {"transactionId": tid, "cardToken": "c"}}})
    assert r.status_code == 200, r.data
    with A.app.app_context(): note = A.q("SELECT note FROM payments WHERE helcim_transaction_id=?", (str(tid),), one=True)["note"]
    return i, note, " | ".join(events(i))
with A.app.app_context():
    A.save_settings({"smtp_host": "smtp.example.com", "smtp_port": "465", "smtp_security": "ssl", "smtp_from": "team@flamewise.ca", "helcim_fee_problem": "", "helcim_fee_alert_at": "", "helcim_fee_ok_at": ""})
assert "not seen yet" in get("/settings")
class FeeSMTP:
    msgs = []
    def __init__(self, *a, **k): pass
    def login(self, u, p): pass
    def send_message(self, m): FeeSMTP.msgs.append(m)
    def quit(self): pass
with mock.patch.object(A.smtplib, "SMTP_SSL", FeeSMTP):
    i, note, ev = pay_card("Fay", "103.00"); assert "incl. $3.00 convenience fee" in note and "check" not in ev and row(i)["status"] == "paid" and row(i)["paid_cents"] == 10000
    assert "Last charged" in get("/settings") and not FeeSMTP.msgs
    i, note, ev = pay_card("Fen", "105.00"); assert "incl. $5.00 convenience fee" in note and "check" not in ev       # Amex + international
    i, note, ev = pay_card("Fia", "100.00"); assert "No convenience fee was charged" in note and "No convenience fee" in ev and row(i)["status"] == "paid"
    assert "paid by card without the convenience fee" in get("/settings") and len(FeeSMTP.msgs) > 0
    n_ = len(FeeSMTP.msgs); pay_card("Fin", "100.00"); assert len(FeeSMTP.msgs) == n_                                # once a day
    i, note, ev = pay_card("Flo", "130.00"); assert "above the balance" in note and "may need a refund" in ev        # too much for a fee
    pay_30 = lambda i: post(f"/invoices/{i}/payments", {"amount": "30", "method": "Cash", "paid_on": A.today().isoformat()})
    i, note, ev = pay_card("Fox", "103.00", meanwhile=pay_30); assert "$33.00 above the balance" in note and "may need a refund" in ev and row(i)["paid_cents"] == 10000
    def turn_off(i):
        with A.app.app_context(): A.save_settings({"helcim_fee": "0"})
    i, note, ev = pay_card("Fio", "103.00", meanwhile=turn_off); assert "incl. $3.00 convenience fee" in note and "check" not in ev   # the checkout had the fee
    def before_update(i):
        with A.app.app_context(): A.x("UPDATE helcim_sessions SET fee=NULL WHERE invoice_id=?", (i,))
    i, note, ev = pay_card("Fro", "103.00", meanwhile=before_update); assert "incl. $3.00 convenience fee" in note and "check" not in ev
    i, note, ev = pay_card("Fry", "100.00", fee="0"); assert not note and "fee" not in ev                             # fee off: nothing to report
    with mock.patch.object(A, "_fee_problem", side_effect=RuntimeError("boom")):
        i, note, ev = pay_card("Fym", "100.00"); assert row(i)["status"] == "paid"                                  # an alert problem never loses a payment
# Check with Helcim
def check(resp, **kw):
    sent = []
    def p_(url, json=None, headers=None, timeout=None): sent.append(json); return resp
    with mock.patch.object(A.requests, "post", p_): post("/settings/check-fee", {})
    return sent, get("/settings")
with A.app.app_context(): A.save_settings({"helcim_fee": "1", "helcim_fee_problem": "Helcim refused the convenience fee, so ..."})
sent, pg_ = check(R(200, {"checkoutToken": "x", "secretToken": "y"})); assert sent[0]["amount"] == 1.0 and sent[0]["hasConvenienceFee"] == 1 and "Helcim accepts" in pg_ and "so ..." not in pg_
sent, pg_ = check(R(400, {"errors": "Convenience fee <b>off</b>"})); assert "refused a checkout" in pg_ and "&lt;b&gt;off" in pg_
with A.app.app_context(): A.save_settings({"helcim_fee": "0"})
sent, pg_ = check(R(200, {})); assert not sent and "turn on the convenience fee first" in pg_ and "Check with Helcim" not in pg_
assert ad_c.post("/settings/check-fee", data={"_csrf": at_}).status_code == 403
with A.app.app_context():
    A.save_settings({"helcim_fee": "0", "smtp_host": "", "helcim_fee_problem": ""})
os.environ.pop("HELCIM_API_TOKEN")
print("FEE SAVER + BANK PAYMENT TESTS PASSED")

# --- invoice emails carry the full summary (HTML + text), proper headers, embedded logo ---
TOK = csrf(get("/"))
E = new_invoice(c, TOK, "Erin", price="150", tax="13")
post(f"/invoices/{E}/status", {"action": "sent"})
pv = get(f"/invoices/{E}/email-preview")
assert row(E)["number"] in pv and "$169.50" in pv and "View and pay invoice" in pv and "Session" in pv
assert "Pay by Interac e-Transfer" in pv and "<title>Invoice" in pv
vw = get(f"/invoices/{E}")
assert "Preview email" in vw and "Amount%20due%3A%20%24169.50" in vw            # mailto body includes the summary
with A.app.app_context():
    A.save_settings({"logo": "logo-email-test.png", "smtp_host": "smtp.example.com", "smtp_port": "465",
                     "smtp_security": "ssl", "smtp_user": "team@flamewise.ca",
                     "smtp_from": "Flame Wise Tattoo Collective <team@flamewise.ca>"})
open(os.path.join(A.UPLOAD_DIR, "logo-email-test.png"), "wb").write(b"\x89PNG\r\n\x1a\nfake")
class CaptureSMTP:
    msgs = []
    def __init__(self, host, port, timeout=None): pass
    def login(self, u, p): pass
    def send_message(self, m): CaptureSMTP.msgs.append(m)
    def quit(self): pass
with mock.patch.object(A.smtplib, "SMTP_SSL", CaptureSMTP):
    post(f"/invoices/{E}/email", {"to": "erin@x.ca"})
m = CaptureSMTP.msgs[-1]
assert m["Date"] and m["Message-ID"].endswith("@flamewise.ca>"), (m["Date"], m["Message-ID"])
plain = m.get_body(("plain",)).get_content()
html = m.get_body(("html",)).get_content()
assert row(E)["number"] in plain and "Amount due: $169.50" in plain and "/i/" in plain
assert "$169.50" in html and 'src="cid:logo"' in html
assert any(part.get("Content-ID") == "<logo>" for part in m.walk())
with A.app.app_context():
    A.save_settings({"logo": "", "smtp_host": ""})
print("INVOICE EMAIL TESTS PASSED")

# --- backups: Settings page, recording results, alerts, scheduler (backup.py itself: test_backup.py) ---
BK = {"BACKUP_R2_ENDPOINT": "https://abc.r2.cloudflarestorage.com", "BACKUP_R2_BUCKET": "flamewise-backups",
      "BACKUP_R2_ACCESS_KEY_ID": "bk-key-id", "BACKUP_R2_SECRET_ACCESS_KEY": "bk-secret", "BACKUP_PASSPHRASE": "a long enough passphrase"}
for k_ in BK:
    os.environ.pop(k_, None)
TOK = csrf(get("/"))
def bk_state(**vals):
    with A.app.app_context():
        A.save_settings({f"backup_{k}": v for k, v in vals.items()})
def bk_run(**patch):
    with A.app.app_context(), mock.patch.object(A.K, "run", **patch) as run:
        return A.backup_now(), run
ago = lambda **kw: (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(**kw)).strftime("%Y-%m-%d %H:%M:%S")
# not set up: nothing runs
assert "not set up" in get("/settings").split('id="backups"')[1].split("</section>")[0]
with A.app.app_context(), mock.patch.object(A.K, "run") as run:
    assert A.backup_if_due() is False and A.backup_now() is False and not run.called
post("/settings/backup-now", {})
assert "set up yet" in get("/settings")
# half set up: says which value is missing
os.environ.update(BK); os.environ.pop("BACKUP_PASSPHRASE")
assert "Missing in Portainer: BACKUP_PASSPHRASE" in get("/settings")
os.environ.update(BK)
assert "no backup yet" in get("/settings")
# an empty install never backs itself up on its own
with A.app.app_context(), mock.patch.object(A.K, "run") as run, mock.patch.object(A, "_has_invoices", return_value=False):
    assert A.backup_if_due() is False and not run.called
# a good backup is recorded, and isn't due again
with A.app.app_context(), mock.patch.object(A.K, "run", return_value={"key": "nightly/x", "size": 2048, "rows": {}}) as run:
    assert A.backup_if_due() is True and run.call_count == 1
    assert A.backup_if_due() is False and run.call_count == 1
sp = get("/settings")
assert "working" in sp and "2.0 KB" in sp and "flamewise-backups" in sp
assert not any(BK[k_] in sp for k_ in ("BACKUP_R2_ACCESS_KEY_ID", "BACKUP_R2_SECRET_ACCESS_KEY", "BACKUP_PASSPHRASE"))
# saving the Settings form keeps the backup record
post("/settings", base)
assert "2.0 KB" in get("/settings")
# a failure right after a good backup: shown, no email
CaptureSMTP.msgs.clear()
with A.app.app_context():
    A.save_settings({"smtp_host": "smtp.example.com", "smtp_from": "team@flamewise.ca"})
with mock.patch.object(A.smtplib, "SMTP_SSL", CaptureSMTP):
    assert bk_run(side_effect=A.K.BackupError("R2 refused the request: AccessDenied (403)"))[0] is False
sp = get("/settings").split('id="backups"')[1].split("</section>")[0]
assert "AccessDenied (403)" in sp and "trying again" in sp and ">working<" not in sp and not CaptureSMTP.msgs
# no good backup for over a day: admins are emailed once, not every hour
bk_state(ok_at=ago(hours=40))
with mock.patch.object(A.smtplib, "SMTP_SSL", CaptureSMTP):
    for _ in range(3):
        bk_run(side_effect=A.K.BackupError("R2 refused the request: AccessDenied (403)"))
with A.app.app_context():
    admins = [r["email"] for r in A.q("SELECT email FROM users WHERE role='admin' AND active=1")]
assert sorted(m["To"] for m in CaptureSMTP.msgs) == sorted(admins) and admins
assert "AccessDenied" in CaptureSMTP.msgs[0].get_content() and "/settings#backups" in CaptureSMTP.msgs[0].get_content()
assert "overdue" in get("/settings").split('id="backups"')[1].split("</section>")[0]
# broken email can't break the backup run
bk_state(alert_at="")
with mock.patch.object(A.smtplib, "SMTP_SSL", side_effect=OSError("smtp down")):
    assert bk_run(side_effect=A.K.BackupError("x"))[0] is False
# only one backup at a time
import fcntl
with open(os.path.join(A.DATA_DIR, "backup.lock"), "w") as held:
    fcntl.flock(held, fcntl.LOCK_EX)
    ok_, run = bk_run(return_value={"key": "k", "size": 1, "rows": {}})
assert ok_ is False and not run.called
# Back up now: starts in the background; Admin only
with mock.patch("threading.Thread") as thread:
    post("/settings/backup-now", {})
assert thread.call_args.kwargs["target"] is A._backup_in_background and thread.return_value.start.called
with mock.patch.object(A.K, "run", return_value={"key": "nightly/y", "size": 4096, "rows": {}}):
    A._backup_in_background()
assert "4.0 KB" in get("/settings") and "failed:" not in get("/settings").split('id="backups"')[1].split("</section>")[0]
assert A.app.test_client().post("/settings/backup-now", data={}).status_code == 400
anon_c = A.app.test_client()
with anon_c.session_transaction() as s_:
    s_["_csrf"] = "t"
r = anon_c.post("/settings/backup-now", data={"_csrf": "t"})
assert r.status_code == 302 and "/login" in r.headers["Location"]
with A.app.app_context():
    A.x("INSERT INTO users(email,name,password_hash,role,created_at) VALUES(?,?,?,?,?)",
        ("bk-mgr@x.ca", "Mgr", A.generate_password_hash("manager-pass-1"), "manager", A.now_iso()))
mgr_c = A.app.test_client()
mt = csrf(mgr_c.get("/login").get_data(as_text=True))
assert mgr_c.post("/login", data={"_csrf": mt, "email": "bk-mgr@x.ca", "password": "manager-pass-1"}).status_code == 302
mt = csrf(mgr_c.get("/").get_data(as_text=True))
with mock.patch("threading.Thread") as thread:
    assert mgr_c.post("/settings/backup-now", data={"_csrf": mt}).status_code == 403 and not thread.called
# a real backup of this test database, restored
with mock.patch.object(A.K, "upload") as up:
    up.side_effect = lambda cfg, path, key: __import__("shutil").copy(path, os.path.join(tmp, "real.fwbk"))
    with A.app.app_context():
        assert A.backup_now() is True
        n_ = A.q("SELECT COUNT(*) AS n FROM invoices", one=True)["n"]
got = A.K.restore(os.path.join(tmp, "real.fwbk"), os.path.join(tmp, "restored"), BK["BACKUP_PASSPHRASE"])
assert got["rows"]["invoices"] == n_ > 0
# the scheduler runs the backup check after billing, even when billing fails
class Stop(BaseException):
    pass
order = []
def fake_billing():
    order.append("billing")
    raise RuntimeError("billing boom")
started = []
class NowThread:
    def __init__(self, target, **kw): started.append(target)
    def start(self): pass
with mock.patch("threading.Thread", NowThread):
    A.start_scheduler()
with mock.patch.object(A, "run_billing", fake_billing), mock.patch.object(A, "backup_if_due", lambda: order.append("backup")), \
        mock.patch.object(A.time, "sleep", side_effect=Stop):
    try:
        started[0]()
    except Stop:
        pass
assert order == ["billing", "backup"]
for k_ in BK:
    os.environ.pop(k_)
with A.app.app_context():
    A.save_settings({"smtp_host": ""})
print("BACKUP TESTS PASSED")

# --- readable colours, and client wording that can't lead to paying twice ---
import colors as C
for accent in ("#DF620C", "#ffff00", "#ffffff", "#000000", "#1c5bd8", "#7fffd4"):
    out = C.readable_accent(accent)
    assert re.fullmatch(r"#[0-9a-f]{6}", out), (accent, out)
    assert C.contrast(out, "#ffffff") >= 4.5 and C.contrast(out, C.PAGE) >= 4.5, (accent, out)
assert C.readable_accent("#1c5bd8") == "#1c5bd8" and C.readable_accent("nope") == C.readable_accent("#df620c")
h0, h1 = (C.to_oklch(x)[2] for x in ("#df620c", C.readable_accent("#df620c")))
assert abs(h0 - h1) < 0.02                                                                 # same hue
css = open(os.path.join(sys.argv[1], "static", "style.css")).read()
assert f"--accent-strong: {C.readable_accent('#df620c')};" in css
for name, bg, fg in re.findall(r"\.badge\.(\w+) \{ background: (#\w{6}); color: (#\w{6}); \}", css):
    assert C.contrast(fg, bg) >= 4.5, name
assert C.contrast(re.search(r"--ok: (#\w{6})", css)[1], "#ebfbee") >= 4.5
with A.app.app_context():
    A.save_settings({"accent_color": "#df620c", "etransfer_enabled": "1", "helcim_enabled": "1", "helcim_fee": "0"})
os.environ["HELCIM_API_TOKEN"] = "t"
TOK = csrf(get("/"))
W = new_invoice(c, TOK, "Wren", price="90"); post(f"/invoices/{W}/status", {"action": "sent"}); Wtok = row(W)["token"]
pg = lambda qs="": anon.get(f"/i/{Wtok}{qs}").get_data(as_text=True)
assert "--accent-strong: #bb5003" in pg() and 'id="pay-card"' in pg()
with A.app.app_context():
    A.x("INSERT INTO pending_bank(invoice_id,helcim_transaction_id,amount_cents,created_at) VALUES(?,'w1',9000,?)", (W, A.now_iso()))
pend = pg()
with A.app.app_context():
    A.x("DELETE FROM pending_bank WHERE helcim_transaction_id='w1'")
assert "no need to pay again" in pend and 'id="pay-card"' not in pend and 'id="et-email"' not in pend and "How to pay" not in pend
assert "How to pay" in pg()
with A.app.app_context():
    A.x("UPDATE invoices SET due_date=? WHERE id=?", ((A.today() - _dt.timedelta(days=1)).isoformat(), W))
assert "Was due" in pg()
with A.app.app_context():
    A.x("UPDATE invoices SET due_date=? WHERE id=?", (A.today().isoformat(), W))
assert "Was due" not in pg()
# card only: the printed invoice still says how to pay
with A.app.app_context():
    A.save_settings({"etransfer_enabled": "0"})
assert "How to pay" in pg() and "by credit or debit card online" in pg() and "Send an Interac" not in pg()
with A.app.app_context():
    A.save_settings({"etransfer_enabled": "1"})
mailhtml = get(f"/invoices/{W}/email-preview")
assert "$90.00 due" in mailhtml.split("Hi Wren")[0] and "background:#bb5003" in mailhtml
post(f"/invoices/{W}/payments", {"amount": "90", "method": "e-Transfer", "paid_on": A.today().isoformat()})
assert pg("?paid=1").count("Paid in full") == 1 and "Paid in full. Thank you!" in pg()
os.environ.pop("HELCIM_API_TOKEN")
print("COLOUR + CLIENT WORDING TESTS PASSED")

# --- reminders: default in Settings, changed per invoice, sent once, never to someone who shouldn't get one ---
import datetime as _dt
from zoneinfo import ZoneInfo
TZ_ = ZoneInfo("America/Toronto")
os.environ.pop("HELCIM_API_TOKEN", None)
with A.app.app_context():
    A.x("UPDATE invoices SET status='draft' WHERE status IN ('sent','partial')")                # only this section's invoices count
    A.save_settings({"smtp_host": "smtp.example.com", "smtp_port": "465", "smtp_security": "ssl", "smtp_user": "u",
                     "smtp_from": "Flame Wise Tattoo Collective <team@flamewise.ca>", "logo": "", "etransfer_enabled": "1"})
DAY = A.today()
def at(days, hour=10):
    d_ = DAY + _dt.timedelta(days=days); return _dt.datetime(d_.year, d_.month, d_.day, hour, tzinfo=TZ_)
def remind(days, hour=10, smtp=None):
    CaptureSMTP.msgs.clear()
    with A.app.test_request_context(base_url="https://invoices.example.ca"), mock.patch.object(A.smtplib, "SMTP_SSL", smtp or CaptureSMTP):
        return A.run_reminders(at(days, hour))
def rem_invoice(name, due_in=10, sent_ago=1, **form):
    data = {"client_name": name, "client_email": f"{name.lower()}@x.ca", "issue_date": DAY.isoformat(),
            "due_date": (DAY + _dt.timedelta(days=due_in)).isoformat(), "tax_rate": "0", "item_desc": ["Session"],
            "item_qty": ["1"], "item_price": ["80"], "item_taxable": ["1"]}
    data.update(form)
    r_ = post("/invoices/new", data); i = int(r_.headers["Location"].split("/")[-1])
    post(f"/invoices/{i}/status", {"action": "sent"})
    with A.app.app_context():
        A.x("UPDATE invoices SET sent_at=? WHERE id=?",
            ((_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=sent_ago)).strftime("%Y-%m-%d %H:%M:%S"), i))
    return i
TOK = csrf(get("/"))
# off until it's turned on, even with a schedule
with A.app.app_context():
    assert A.settings()["reminders_enabled"] == "0" and A.default_reminders() == ((-3, 0, 7), False)
M1 = rem_invoice("Mia"); assert all(remind(d) == [] for d in (7, 10, 17))
assert "off in Settings" in get("/invoices/new") and "Reminders" in get("/settings")
# Settings: change the default; a form without the Reminders card (or with a mistake) doesn't touch it
on_ = dict(base, reminders_form="1", reminders_enabled="on", rem_days=["5", "", "10"], rem_when=["before", "on", "after"],
           reminder_subject="Due soon: {number}", reminder_body="Hi {client}, {balance} is due {due_date}.", overdue_subject="", overdue_body="")
post("/settings", on_)
with A.app.app_context():
    assert A.default_reminders() == ((-5, 0, 10), True) and A.settings()["overdue_body"] == A.DEFAULTS["overdue_body"]
post("/settings", base)
with A.app.app_context():
    assert A.default_reminders() == ((-5, 0, 10), True) and A.settings()["reminder_subject"] == "Due soon: {number}"
post("/settings", dict(on_, rem_days=["soon"], rem_when=["before"]), code=400)
with A.app.app_context():
    assert A.default_reminders() == ((-5, 0, 10), True)
assert "5 days before, on the due date, 10 days after" in get("/invoices/new")
with A.app.app_context():
    A.save_settings({"smtp_host": "smtp.example.com", "smtp_port": "465", "smtp_security": "ssl", "smtp_from": "Flame Wise Tattoo Collective <team@flamewise.ca>"})
# sent on its day, in hours, once
assert remind(4) == [] and remind(5, 8) == [] and remind(5, 20) == []
assert remind(5) == [(M1, -5)]
m = CaptureSMTP.msgs[0]
assert m["To"] == "mia@x.ca" and m["Subject"] == f"Due soon: {row(M1)['number']}"
assert "Hi Mia, $80.00 is due" in m.get_body(("plain",)).get_content() and f"/i/{row(M1)['token']}" in m.get_body(("plain",)).get_content()
assert remind(5) == [] and remind(6) == [] and any("Reminder (5 days before) emailed to mia@x.ca" in e for e in events(M1))
assert remind(10) == [(M1, 0)] and remind(20) == [(M1, 10)]
assert "was due" in CaptureSMTP.msgs[0]["Subject"] and "still unpaid" in CaptureSMTP.msgs[0].get_body(("plain",)).get_content()
assert remind(60) == []
vw = get(f"/invoices/{M1}"); assert vw.count('badge paid">sent</span>') == 3
# per invoice: removed, added, own list; the default still applies to the rest
M2 = rem_invoice("Max", reminder_mode="none")
M3 = rem_invoice("Moe", reminder_mode="custom", rem_days=["2"], rem_when=["before"])
M4 = rem_invoice("May")
assert row(M2)["reminders"] == "" and row(M3)["reminders"] == "-2" and row(M4)["reminders"] is None
assert remind(5) == [(M4, -5)] and remind(8) == [(M3, -2)]
assert "only this invoice" in get(f"/invoices/{M3}") and "2 days before" in get(f"/invoices/{M3}") and "· default" in get(f"/invoices/{M4}")
def edit(i, **form):
    inv_ = row(i)
    post(f"/invoices/{i}/edit", dict({"client_name": inv_["client_name"], "client_email": inv_["client_email"], "issue_date": inv_["issue_date"],
         "due_date": inv_["due_date"], "tax_rate": "0", "item_desc": ["Session"], "item_qty": ["1"], "item_price": ["80"], "item_taxable": ["1"]}, **form))
edit(M3, reminder_mode="custom", rem_days=["2", "", "4"], rem_when=["before", "on", "after"])             # add
assert row(M3)["reminders"] == "-2,0,4" and any("Reminders changed to 2 days before, on the due date, 4 days after" in e for e in events(M3))
assert remind(8) == [] and (M3, 0) in remind(10)
edit(M3, reminder_mode="custom", rem_days=[], rem_when=[]); assert row(M3)["reminders"] == "" and remind(14) == []   # remove all
edit(M3); assert row(M3)["reminders"] == ""                                                              # an edit without the card keeps it
eh = get(f"/invoices/{M3}/edit"); assert re.search(r'value="none" checked', eh)
edit(M3, reminder_mode="default"); assert row(M3)["reminders"] is None
bad = {"client_name": "Moe", "issue_date": DAY.isoformat(), "due_date": DAY.isoformat(), "item_desc": ["S"], "item_qty": ["1"], "item_price": ["8"],
       "item_taxable": ["1"], "reminder_mode": "custom", "rem_days": ["999"], "rem_when": ["after"]}
post(f"/invoices/{M3}/edit", bad, code=400); assert row(M3)["reminders"] is None
# default off: only the invoice with its own list gets one; Duplicate copies the list
with A.app.app_context():
    A.save_settings({"reminders_enabled": "0"})
M5 = rem_invoice("Meg", reminder_mode="custom", rem_days=["1"], rem_when=["before"]); rem_invoice("Mo")
assert remind(9) == [(M5, -1)]
dup = int(post(f"/invoices/{M5}/duplicate", {}).headers["Location"].split("/")[-2]); assert row(dup)["reminders"] == "-1"
with A.app.app_context():
    A.save_settings({"reminders_enabled": "1"})
    A.x("UPDATE invoices SET status='draft' WHERE status IN ('sent','partial')")
# who never gets one: draft, void, paid, no email, a bank payment on its way, just sent that day
P = {n: rem_invoice(n) for n in ("Ned", "Nan", "Nia", "Nat", "Noa", "Nik", "Nel")}
post(f"/invoices/{P['Ned']}/status", {"action": "reopen"}); post(f"/invoices/{P['Nan']}/status", {"action": "void"})
post(f"/invoices/{P['Nia']}/payments", {"amount": "80", "method": "Cash", "paid_on": DAY.isoformat()})
with A.app.app_context():
    A.x("UPDATE invoices SET client_email='' WHERE id=?", (P["Nat"],))
    A.x("INSERT INTO pending_bank(invoice_id,helcim_transaction_id,amount_cents,created_at) VALUES(?,'n1',8000,?)", (P["Noa"], A.now_iso()))
    A.x("UPDATE invoices SET sent_at=? WHERE id=?", (at(5, 9).astimezone(_dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), P["Nik"]))
post(f"/invoices/{P['Nel']}/payments", {"amount": "30", "method": "Cash", "paid_on": DAY.isoformat()})
assert remind(5) == [(P["Nel"], -5)]                                                                      # partly paid still does
assert "$50.00 is due" in CaptureSMTP.msgs[0].get_body(("plain",)).get_content() and "can't be sent" in get(f"/invoices/{P['Nat']}")
# a late evening in Toronto is already tomorrow in UTC: the studio's day counts
with A.app.app_context():
    assert A._sent_day({"sent_at": "2026-12-12 03:30:00"}) == _dt.date(2026, 12, 11) and A._sent_day({"sent_at": None}) is None
# paid between the list and the email: not reminded
with A.app.app_context():
    A.x("UPDATE invoices SET status='draft' WHERE status IN ('sent','partial')")
Q1, Q2 = rem_invoice("Ola"), rem_invoice("Oli")
class PayDuring(CaptureSMTP):
    def send_message(self, m):
        CaptureSMTP.msgs.append(m)
        A.x("UPDATE invoices SET status='paid', paid_cents=total_cents WHERE id=?", (Q2,))
assert remind(5, smtp=PayDuring) == [(Q1, -5)]
# a changed due date starts over; a failed email is tried again later, three times at most; no email setup: nothing is used up
with A.app.app_context():
    A.x("UPDATE invoices SET due_date=? WHERE id=?", ((DAY + _dt.timedelta(days=30)).isoformat(), Q1))
assert remind(25) == [(Q1, -5)]
Q3 = rem_invoice("Ora")
with A.app.app_context():
    A.save_settings({"smtp_host": ""})
assert remind(5) == []
with A.app.app_context():
    A.save_settings({"smtp_host": "smtp.example.com"})
class Broken(CaptureSMTP):
    tried = 0
    def send_message(self, m):
        Broken.tried += 1; raise OSError("mail server down")
def hour_later():
    with A.app.app_context():
        A.x("UPDATE reminders_sent SET at='2020-01-01 00:00:00' WHERE invoice_id=?", (Q3,))
assert remind(5, smtp=Broken) == [] and remind(5, smtp=Broken) == [] and Broken.tried == 1                # waits an hour
for _ in range(4):
    hour_later(); remind(5, smtp=Broken)
assert Broken.tried == A.R.TRIES and "failed" in get(f"/invoices/{Q3}")
Q4 = rem_invoice("Opal"); assert remind(5, smtp=Broken) == []
with A.app.app_context():
    A.x("UPDATE reminders_sent SET at='2020-01-01 00:00:00' WHERE invoice_id=?", (Q4,))
assert remind(5) == [(Q4, -5)]
# only a failed one with tries left can be claimed again
with A.app.app_context():
    inv_ = A.q("SELECT * FROM invoices WHERE id=?", (Q4,), one=True); later = "2099-01-01 00:00:00"
    for outcome, tries, want in (("sent", 1, False), ("sending", 1, False), ("failed", A.R.TRIES, False), ("failed", 1, True)):
        A.x("UPDATE reminders_sent SET outcome=?, tries=? WHERE invoice_id=?", (outcome, tries, Q4))
        assert A._claim_reminder(inv_, -5, later) is want, outcome
    A.x("UPDATE reminders_sent SET outcome='failed', tries=1 WHERE invoice_id=?", (Q4,))
    assert A._claim_reminder(inv_, -5, "2000-01-01 00:00:00") is False          # too soon
    assert A._claim_reminder(inv_, 3, later) is True and A._claim_reminder(inv_, 3, later) is False
    A.x("DELETE FROM reminders_sent WHERE invoice_id=? AND offset_days=3", (Q4,))
# a crash after claiming never sends it twice
with A.app.app_context():
    A.x("UPDATE reminders_sent SET outcome='sending', at='2020-01-01 00:00:00' WHERE invoice_id=?", (Q4,))
assert remind(5) == [] and remind(6) == []
# recurring billing invoices follow the default; preview; order and errors in the scheduler
with A.app.app_context():
    assert all(r["reminders"] is None for r in A.q("SELECT reminders FROM invoices WHERE recurring_id IS NOT NULL"))
assert "Due soon" not in get(f"/invoices/{Q4}/email-preview") and "$80.00 is due" in get(f"/invoices/{Q4}/email-preview?kind=reminder")
assert "still unpaid" in get(f"/invoices/{Q4}/email-preview?kind=overdue") and get(f"/invoices/{Q4}/email-preview?kind=secret_smtp_password")
order, started = [], []
with mock.patch("threading.Thread", NowThread):
    A.start_scheduler()
def boom_bank():
    order.append("bank"); raise RuntimeError("helcim boom")
boom_bank.__name__ = "check_bank_payments"
with mock.patch.object(A, "run_billing", lambda: order.append("billing")), mock.patch.object(A, "check_bank_payments", boom_bank), \
        mock.patch.object(A, "run_reminders", lambda: order.append("reminders")), mock.patch.object(A, "run_receipts", lambda: order.append("receipts")), \
        mock.patch.object(A, "backup_if_due", lambda: order.append("backup")), mock.patch.object(A.time, "sleep", side_effect=Stop):
    try:
        started[0]()
    except Stop:
        pass
assert order == ["billing", "bank", "receipts", "reminders", "backup"], order
# upgrading a database from before this version
import sqlite3 as _sq
with A.app.app_context():
    A.x("ALTER TABLE invoices DROP COLUMN reminders"); A.x("ALTER TABLE helcim_sessions DROP COLUMN fee"); A.x("DROP TABLE reminders_sent"); A.x("DROP TABLE pending_bank")
    n_ = A.q("SELECT COUNT(*) n FROM invoices", one=True)["n"]
A.bootstrap(); A.bootstrap()
with A.app.app_context():
    assert A.q("SELECT COUNT(*) n FROM invoices WHERE reminders IS NULL", one=True)["n"] == n_
get(f"/invoices/{Q4}"); get("/settings"); get("/")
print("REMINDER TESTS PASSED")

# --- shipping: totals, tax, discount, edits, client page, print, email, CSV ---
TOK = csrf(get("/"))
def ship_invoice(code=302, items=(("Aftercare kit", "2", "20.00", "1"),), **form):
    data = {"client_name": "Shea", "client_email": "shea@x.ca", "client_address": "1 King St\nToronto", "issue_date": DAY.isoformat(),
            "due_date": (DAY + _dt.timedelta(days=14)).isoformat(), "tax_name": "HST", "tax_rate": "13",
            "item_desc": [i[0] for i in items], "item_qty": [i[1] for i in items], "item_price": [i[2] for i in items],
            "item_taxable": [i[3] for i in items], "ship_form": "1"}
    data.update(form); r_ = post("/invoices/new", data, code=code)
    return int(r_.headers["Location"].split("/")[-1]) if code == 302 else r_.get_data(as_text=True)
def money_of(i):
    r_ = row(i); return r_["subtotal_cents"], r_["discount_cents"], r_["ship_cents"], r_["tax_cents"], r_["total_cents"]
on = {"ship": "1", "ship_cost": "15", "ship_taxable": "on", "ship_method": "Canada Post Expedited"}
S1 = ship_invoice(**on); assert money_of(S1) == (4000, 0, 1500, 715, 6215)                       # 13% of 55.00
S2 = ship_invoice(**dict(on, ship_taxable="")); assert money_of(S2) == (4000, 0, 1500, 520, 6020)  # 13% of 40.00
S3 = ship_invoice(**dict(on, discount="10")); assert money_of(S3) == (4000, 1000, 1500, 585, 5085)  # the discount is on items only
S4 = ship_invoice(**dict(on, discount="999")); assert money_of(S4) == (4000, 4000, 1500, 195, 1695)
S5 = ship_invoice(items=(("Gift card", "1", "50", "0"),), **on); assert money_of(S5) == (5000, 0, 1500, 195, 6695)
S6 = ship_invoice(**dict(on, ship="")); assert money_of(S6) == (4000, 0, 0, 520, 4520) and row(S6)["ship"] == 0   # unticked: ignored
S7 = ship_invoice(ship="1", ship_cost="", ship_taxable="on"); assert money_of(S7) == (4000, 0, 0, 520, 4520) and row(S7)["ship"] == 1   # $0 shipping
plain_ = ship_invoice(ship_form=""); assert row(plain_)["ship"] == 0 and money_of(plain_)[4] == 4520
for bad in ("-5", "abc"):
    h_ = ship_invoice(code=400, **dict(on, ship_cost=bad)); assert "Shipping cost" in h_ and f'value="{bad}"' in h_ and "Canada Post Expedited" in h_
# the client sees it everywhere, escaped, with their own address unless another was given
post(f"/invoices/{S1}/status", {"action": "sent"}); stok = row(S1)["token"]; ph = anon.get(f"/i/{stok}").get_data(as_text=True)
assert "$62.15" in ph and "Shipping" in ph and "Canada Post Expedited" in ph and ph.count("1 King St") == 2 and "Tracking" not in ph
S9 = ship_invoice(**dict(on, ship_method="Studio pickup")); assert get(f"/invoices/{S9}").split('class="paper"')[1].count("1 King St") == 1
pv = get(f"/invoices/{S1}/email-preview"); assert "Shipping (Canada Post Expedited)" in pv and "$15.00" in pv and "$62.15" in pv
with A.app.test_request_context(base_url="https://x.ca"):
    plain_txt = A.invoice_email_parts(A.q("SELECT * FROM invoices WHERE id=?", (S1,), one=True))[1]
assert "Shipping (Canada Post Expedited): $15.00\nHST (13%): $7.15\nTotal: $62.15" in plain_txt, plain_txt
S8 = ship_invoice(**dict(on, ship_to="<b>9 Queen</b>\nOttawa", ship_method="<i>x</i>", ship_tracking="<u>1Z</u>")); vw = get(f"/invoices/{S8}")
assert "&lt;b&gt;9 Queen" in vw and "&lt;i&gt;x" in vw and "Tracking: &lt;u&gt;1Z" in vw and "<b>9 Queen" not in vw
assert "(no HST)" in get(f"/invoices/{S2}").split("doc-totals")[1] and "(no HST)" not in get(f"/invoices/{S1}").split("doc-totals")[1]
doc_ = get(f"/invoices/{plain_}").split('class="paper"')[1]; assert "Shipping" not in doc_
# edit: change, add tracking, keep when the form has no Shipping section, remove; never below what was received
def sedit(i, code=302, **form):
    r_ = row(i); data = {"client_name": "Shea", "client_email": "shea@x.ca", "issue_date": r_["issue_date"], "due_date": r_["due_date"], "tax_name": "HST",
        "tax_rate": "13", "item_desc": ["Aftercare kit"], "item_qty": ["2"], "item_price": ["20"], "item_taxable": ["1"], "ship_form": "1"}
    data.update(form); return post(f"/invoices/{i}/edit", data, code=code).get_data(as_text=True)
eh = get(f"/invoices/{S1}/edit"); assert 'value="15.00"' in eh and "Canada Post Expedited" in eh and re.search(r'id="ship" checked', eh)
sedit(S1, **dict(on, ship_tracking="7023210039414604")); assert "Tracking: 7023210039414604" in anon.get(f"/i/{stok}").get_data(as_text=True)
assert any("Tracking number set to 7023210039414604" in e for e in events(S1)) and money_of(S1) == (4000, 0, 1500, 715, 6215)
sedit(S1, ship_form=""); assert money_of(S1) == (4000, 0, 1500, 715, 6215) and row(S1)["ship_tracking"] == "7023210039414604"
post(f"/invoices/{S1}/payments", {"amount": "62.15", "method": "e-Transfer", "paid_on": DAY.isoformat()}); assert row(S1)["status"] == "paid"
assert "already received" in sedit(S1, code=400, ship="") and money_of(S1)[4] == 6215
sedit(S1, **dict(on, ship_cost="20")); assert row(S1)["status"] == "partial" and money_of(S1) == (4000, 0, 2000, 780, 6780)
sedit(S3, ship=""); assert row(S3)["ship"] == 0 and row(S3)["ship_method"] == "" and money_of(S3) == (4000, 0, 0, 520, 4520)
# Duplicate copies it without the tracking number; recurring billing has none
dup = int(post(f"/invoices/{S8}/duplicate", {}).headers["Location"].split("/")[-2])
assert row(dup)["ship_tracking"] == "" and row(dup)["ship_to"] == row(S8)["ship_to"] and money_of(dup) == money_of(S8)
assert 'id="ship"' in get("/invoices/new") and 'id="ship"' not in get("/billing/new")
with A.app.app_context():
    assert all(r["ship"] == 0 and r["ship_cents"] == 0 for r in A.q("SELECT * FROM invoices WHERE recurring_id IS NOT NULL"))
import csv as _csv, io as _io
rows_ = list(_csv.reader(_io.StringIO(get("/export.csv")))); assert rows_[0][-4:] == ["Shipping", "e-Transfer discount", "Refunded", "Credit notes"] and rows_[0][10:14] == ["Total", "Paid", "Balance", "Created by"]
assert {r_[0]: r_[-4] for r_ in rows_}[row(S8)["number"]] == "15.00" and {r_[0]: r_[-4] for r_ in rows_}[row(plain_)["number"]] == "0.00"
# every stored total adds up
with A.app.app_context():
    for r_ in A.q("SELECT * FROM invoices"):
        assert r_["total_cents"] == r_["subtotal_cents"] - r_["discount_cents"] + r_["ship_cents"] + r_["tax_cents"], r_["number"]
# a database from before shipping
with A.app.app_context():
    for k_ in A.SHIP_FIELDS + ("etransfer_discount", "credit_cents", "refunded_cents", "credited_cents"):
        A.x(f"ALTER TABLE invoices DROP COLUMN {k_}")
    for tbl in ("items", "catalog"):
        A.x(f"ALTER TABLE {tbl} DROP COLUMN ship_cents")
    A.x("ALTER TABLE payments DROP COLUMN discount_cents"); A.x("ALTER TABLE payments DROP COLUMN receipt")
    A.x("DROP TABLE refunds"); A.x("DROP TABLE credit_notes")
A.bootstrap(); A.bootstrap()
assert row(plain_)["ship"] == 0 and row(plain_)["ship_taxable"] == 1; get(f"/invoices/{plain_}"); get(f"/invoices/{plain_}/edit")
print("SHIPPING TESTS PASSED")

# --- a shipping cost for each product ---
def lines_of(i):
    with A.app.app_context():
        return [(r_["description"], r_["qty"], r_["ship_cents"]) for r_ in A.q("SELECT * FROM items WHERE invoice_id=? ORDER BY position", (i,))]
two = (("Kit", "2", "20", "1"), ("Print", "1", "45", "1"))
per = dict(on, ship_mode="items", ship_cost="99", item_ship=["5", "12.50"])
Z1 = ship_invoice(items=two, **per); assert money_of(Z1) == (8500, 0, 2250, 1398, 12148)        # 2 x 5 + 12.50; the order cost is ignored
assert lines_of(Z1) == [("Kit", "2", 500), ("Print", "1", 1250)] and row(Z1)["ship_mode"] == "items"
post(f"/invoices/{Z1}/status", {"action": "sent"}); zp = anon.get(f"/i/{row(Z1)['token']}").get_data(as_text=True)
assert "Shipping $5.00 each" in zp and "Shipping $12.50<" in zp and "$22.50" in zp
eh = get(f"/invoices/{Z1}/edit"); assert 'name="item_ship" value="5.00"' in eh and re.search(r'value="items" checked', eh)
assert money_of(ship_invoice(items=(("Cloth", "1.5", "10", "1"),), **dict(per, item_ship=["3.33"]))) == (1500, 0, 500, 260, 2260)   # 1.5 x 3.33
Z2 = ship_invoice(items=two, **dict(per, ship_mode="total")); assert money_of(Z2)[2] == 9900 and lines_of(Z2)[0][2] == 0
Z3 = ship_invoice(items=two, **dict(per, ship="")); assert money_of(Z3)[2] == 0 and lines_of(Z3)[0][2] == 0
for bad in (["-1", "2"], ["x", "2"]):
    assert "Line 1" in ship_invoice(code=400, items=two, **dict(per, item_ship=bad))
assert "Line 1" in ship_invoice(code=400, items=(("Kit", "lots", "20", "1"),), **dict(per, item_ship=["5"]))        # bad quantity: no crash
dup = int(post(f"/invoices/{Z1}/duplicate", {}).headers["Location"].split("/")[-2]); assert money_of(dup) == money_of(Z1) and lines_of(dup) == lines_of(Z1)
sedit(Z1, ship_form=""); assert money_of(Z1)[2] == 2250 and row(Z1)["ship_mode"] == "total"            # its lines' costs weren't sent: the sum is kept
post("/items", {"name": "Boxed print", "description": "Boxed print", "qty": "1", "price": "45", "ship": "12.5", "taxable": "on"})
assert 'data-ship="12.50"' in get("/invoices/new") and "item_ship" not in get("/billing/new")
with A.app.app_context(): cid_ = A.q("SELECT id, ship_cents FROM catalog WHERE name='Boxed print'", one=True); assert cid_["ship_cents"] == 1250
post(f"/items/{cid_['id']}", {"name": "Boxed print", "description": "Boxed print", "qty": "1", "price": "45", "ship": "", "taxable": "on"})
with A.app.app_context(): assert A.q("SELECT ship_cents s FROM catalog WHERE id=?", (cid_["id"],), one=True)["s"] == 0

# --- e-Transfer discount: offered, applied, removed, never counted as money received ---
def owed_stat():
    h_ = get("/"); return re.search(r"Still owed</span><strong>([^<]+)", h_)[1], re.search(r"Received this month</span><strong>([^<]+)", h_)[1]
def disc_invoice(pct="2.4", price="100", **form):
    i = ship_invoice(items=(("Session", "1", price, "1"),), ship_form="", **dict({"etransfer_discount": pct}, **form)); post(f"/invoices/{i}/status", {"action": "sent"}); return i
def payit(i, amount, method="e-Transfer"):
    post(f"/invoices/{i}/payments", {"amount": amount, "method": method, "paid_on": A.today().isoformat()}); return row(i)
def offer_of(i):
    with A.app.app_context(): o_ = A.etransfer_offer(A.q("SELECT * FROM invoices WHERE id=?", (i,), one=True)); return o_["discount"], o_["due"]
os.environ["HELCIM_API_TOKEN"] = "t"
E1 = disc_invoice(); assert money_of(E1) == (10000, 0, 0, 1300, 11300) and offer_of(E1) == (240, 11060)    # off the price before tax; the tax stays
ep = anon.get(f"/i/{row(E1)['token']}").get_data(as_text=True)
assert "Save $2.40" in ep and 'id="et-amount" data-value="110.60">$110.60</span>' in ep and "Pay $113.00 by card" in ep and "Amount due" in ep
assert "Send an Interac e-Transfer for $110.60" in ep and "By e-Transfer (save $2.40)" in ep
pv = get(f"/invoices/{E1}/email-preview"); assert "save $2.40" in pv and "Send $110.60 to" in pv
assert "for $113.00, due" in pv                                                                            # the message itself quotes the full amount
vw = get(f"/invoices/{E1}"); assert 'data-full="113.00" data-etransfer="110.60"' in vw and "Includes the $2.40 e-Transfer discount" in vw
before = owed_stat(); r_ = payit(E1, "110.60"); after = owed_stat()
cents = lambda s_: round(float(s_.replace("$", "").replace(",", "")) * 100)
assert r_["status"] == "paid" and r_["paid_cents"] == 11060 and r_["credit_cents"] == 240 and r_["total_cents"] == 11300
assert cents(before[0]) - cents(after[0]) == 11300 and cents(after[1]) - cents(before[1]) == 11060         # owed drops by all of it, received by the money
assert any("$110.60 e-Transfer payment recorded" in e and "$2.40 e-Transfer discount" in e for e in events(E1))
ep = anon.get(f"/i/{row(E1)['token']}").get_data(as_text=True); assert "Paid in full" in ep and "e-Transfer discount</span><span>-$2.40" in ep and "save $2.40" not in ep
csvrow = {r_[0]: r_ for r_ in _csv.reader(_io.StringIO(get("/export.csv")))}[row(E1)["number"]]; assert csvrow[10:13] == ["113.00", "110.60", "0.00"] and csvrow[-3] == "2.40"
with A.app.app_context(): pid_ = A.q("SELECT id FROM payments WHERE invoice_id=?", (E1,), one=True)["id"]
post(f"/invoices/{E1}/payments/{pid_}/delete", {}); assert (row(E1)["status"], row(E1)["paid_cents"], row(E1)["credit_cents"]) == ("sent", 0, 0) and offer_of(E1) == (240, 11060)
# not for other methods, not when short, proportional after another payment, none when paid in full
assert payit(disc_invoice(), "110.60", "Cash")["status"] == "partial"
i = disc_invoice(); r_ = payit(i, "110.59"); assert r_["status"] == "partial" and r_["credit_cents"] == 0
i = disc_invoice(); payit(i, "56.50", "Cash"); assert offer_of(i) == (120, 5530); r_ = payit(i, "55.30"); assert r_["status"] == "paid" and r_["credit_cents"] == 120
i = disc_invoice(); r_ = payit(i, "113.00"); assert r_["status"] == "paid" and r_["credit_cents"] == 0
i = disc_invoice(); payit(i, "113.01"); assert row(i)["paid_cents"] == 0
# with the invoice's own discount and shipping; no discount shown when there is none, or e-Transfer is off
i = ship_invoice(items=(("Session", "1", "100", "1"),), **dict(on, discount="10", etransfer_discount="2.4")); assert money_of(i)[4] == 11865 and offer_of(i) == (252, 11613)   # 2.4% of 105.00
i = disc_invoice("0"); ph = anon.get(f"/i/{row(i)['token']}").get_data(as_text=True); assert "Save $" not in ph and 'id="et-amount" data-value="113.00">$113.00</span>' in ph and "Preferred" in ph
with A.app.app_context(): A.save_settings({"etransfer_enabled": "0"})
assert offer_of(disc_invoice()) == (0, 11300)
with A.app.app_context(): A.save_settings({"etransfer_enabled": "1"})
# a card payment pays the full amount; a reminder quotes the balance and offers the discount
i = disc_invoice()
with mock.patch.object(A.requests, "post", init_ok2) as _m: r_ = anon.post(f"/i/{row(i)['token']}/helcim/start", json={})
with A.app.app_context(): assert A.q("SELECT amount_cents a FROM helcim_sessions WHERE invoice_id=?", (i,), one=True)["a"] == 11300
assert "$113.00 is due" in get(f"/invoices/{i}/email-preview?kind=reminder") and "Send $110.60 to" in get(f"/invoices/{i}/email-preview?kind=reminder")
# edits never go below what was received or discounted
i = disc_invoice(); payit(i, "110.60"); assert "received or discounted" in sedit(i, code=400, item_desc=["S"], item_qty=["1"], item_price=["90"], item_taxable=["1"], ship_form="", etransfer_discount="2.4")
# raised after a discounted payment: only the new part is owed
i = disc_invoice(); payit(i, "110.60"); b_ = owed_stat()[0]; sedit(i, item_desc=["S"], item_qty=["1"], item_price=["150"], item_taxable=["1"], ship_form="")
assert row(i)["status"] == "partial" and cents(owed_stat()[0]) - cents(b_) == 16950 - 11300
# the default is only for new invoices; an invoice keeps the discount it was made with
post("/settings", dict(base, etransfer_discount="3")); assert 'id="etransfer_discount" value="3"' in get("/invoices/new")
assert offer_of(disc_invoice(pct="2.4")) == (240, 11060); i = ship_invoice(items=(("S", "1", "100", "1"),), ship_form=""); assert row(i)["etransfer_discount"] == "3"
post("/settings", dict(base, etransfer_discount="1")); assert row(i)["etransfer_discount"] == "3"
assert row(int(post(f"/invoices/{i}/duplicate", {}).headers["Location"].split("/")[-2]))["etransfer_discount"] == "3"
sedit(i, ship_form=""); assert row(i)["etransfer_discount"] == "3"                                          # an edit without the field keeps it
for bad in ("-1", "21", "lots"):
    post("/settings", dict(base, etransfer_discount=bad), code=400); ship_invoice(code=400, ship_form="", etransfer_discount=bad)
post("/settings", dict(base, etransfer_discount="2.4", helcim_fee="on")); assert "Use one or the other" in get("/settings")
post("/settings", base)
with A.app.app_context(): assert A.settings()["etransfer_discount"] == "0"
os.environ.pop("HELCIM_API_TOKEN")
print("E-TRANSFER DISCOUNT + PRODUCT SHIPPING TESTS PASSED")

# --- interface: errors, attention list, next step, reminders by hand, labels ---
with A.app.app_context():
    A.save_settings({"smtp_host": "smtp.example.com", "smtp_port": "465", "smtp_security": "ssl", "smtp_from": "team@flamewise.ca"})
h_ = ship_invoice(code=400, client_name="", ship_form="", due_date="x")
assert "<title>Error: " in h_ and 'role="alert"' in h_ and 'href="#client_name"' in h_ and 'href="#due_date"' in h_ and h_.count('class="more" open') >= 1
for msg_, field in (("Client name is required.", "client_name"), ("Line 2: needs a description", "items"), ("e-Transfer discount must be", "etransfer_discount"), ("Something else", "")):
    assert A.error_field(msg_) == field
assert "<title>Error" not in get("/invoices/new") and 'href="#main"' in get("/") and 'id="main"' in get("/")
late_ = disc_invoice("0")
with A.app.app_context():
    A.x("UPDATE invoices SET due_date=? WHERE id=?", ((A.today() - _dt.timedelta(days=400)).isoformat(), late_))
    words = lambda d, st="sent": A.due_words({"status": st, "due_date": (A.today() + _dt.timedelta(days=d)).isoformat()})
    assert [words(d) for d in (-2, -1, 0, 1, 5)] == ["2 days late", "1 day late", "due today", "due tomorrow", "due in 5 days"] and words(-2, "paid") == ""
h_ = get("/"); assert "Needs your attention" in h_ and "400 days late" in h_ and "Needs your attention" not in get("/?f=paid") and "Needs your attention" not in get("/?q=zzz")
assert "No invoices match" in get("/?f=all&q=zzz")
vw = get(f"/invoices/{late_}"); assert "Next: follow up" in vw and "Email a reminder" in vw and 'name="kind" value="overdue"' in vw
CaptureSMTP.msgs.clear()
with mock.patch.object(A.smtplib, "SMTP_SSL", CaptureSMTP):
    post(f"/invoices/{late_}/email", {"to": "shea@x.ca", "kind": "overdue"})
    assert "was due" in CaptureSMTP.msgs[-1]["Subject"] and any("Reminder emailed to shea@x.ca" in e for e in events(late_))
    post(f"/invoices/{late_}/email", {"to": "shea@x.ca"}); assert CaptureSMTP.msgs[-1]["Subject"].startswith("Invoice ") and "from" in CaptureSMTP.msgs[-1]["Subject"]
    post(f"/invoices/{late_}/email", {"to": "shea@x.ca", "kind": "secret"}); n_ = len(CaptureSMTP.msgs); assert n_ == 3 and CaptureSMTP.msgs[-1]["Subject"].startswith("Invoice ")
    payit(late_, "113.00", "Cash"); post(f"/invoices/{late_}/email", {"to": "shea@x.ca", "kind": "overdue"}); assert len(CaptureSMTP.msgs) == n_   # paid: no reminder
dr = ship_invoice(ship_form=""); vw = get(f"/invoices/{dr}"); assert "Next: send it to Shea" in vw and "Email the invoice" in vw and "Mark as sent" in vw
post(f"/invoices/{dr}/status", {"action": "sent"}); assert "Waiting for payment" in get(f"/invoices/{dr}") and "hasn&#39;t opened" in get(f"/invoices/{dr}") or "hasn't opened" in get(f"/invoices/{dr}")
assert "Paid in full" in get(f"/invoices/{late_}") and "Next:" not in get(f"/invoices/{late_}")
# someone who can't see every invoice only gets their own in the attention list
assert "Shea" not in ad_c.get("/").get_data(as_text=True)
with A.app.app_context():
    A.save_settings({"smtp_host": ""})
print("INTERFACE TESTS PASSED")

# --- PDF: content, who can open it, attached to emails ---
import pdf as PDFM
assert PDFM.make(dict(title="Invoice", state="Paid", business=["B & <b>"], logo="/nope.png", accent="#df620c", meta=[("a", "b")], bill_to=["\u0531\u0576\u056b <x>"],
                      lines=[("l" * 400, "n", "1", "$1", "$1")] * 80, totals=[("T", "$1", "grand")], sections=[("H", "a\nb")], footer="f")).startswith(b"%PDF")
with A.app.app_context():
    A.save_settings({"smtp_host": "smtp.example.com", "smtp_port": "465", "smtp_security": "ssl", "smtp_from": "team@flamewise.ca", "tax_number": "12345 6789 RT0001",
                     "attach_pdf": "1", "receipts_enabled": "1", "etransfer_enabled": "1", "etransfer_discount": "0"})
def pdf_of(path, cl=c, code=200):
    got = {}
    with mock.patch.object(A.PDF, "make", side_effect=lambda d: got.update(d) or b"%PDF-x"):
        r_ = cl.get(path); assert r_.status_code == code, (path, r_.status_code)
    return got, r_
D1 = ship_invoice(items=two, **dict(per, client_name="Dia", notes="Thanks", discount="5", etransfer_discount="2.4"))
d_, r_ = pdf_of(f"/invoices/{D1}/pdf"); num = row(D1)["number"]
assert r_.mimetype == "application/pdf" and f'Invoice {num}.pdf' in r_.headers["Content-Disposition"] and r_.headers["Cache-Control"] == "private, no-store"
assert d_["bill_to"][0] == "Dia" and "12345 6789 RT0001" in " ".join(d_["business"]) and ("Invoice #", num) in d_["meta"] and d_["other_title"] == "Shipping"
assert [l[0] for l in d_["lines"]] == ["Kit", "Print"] and d_["lines"][0][1] == "Shipping $5.00 each"
tot = {k: v for k, v, _ in d_["totals"]}; m_ = money_of(D1)
assert tot["Subtotal"] == "$85.00" and tot["Discount"] == "-$5.00" and tot["Shipping"] == "$22.50" and tot["HST (13%)"] == A.money(m_[3]) and tot["Total CAD"] == A.money(m_[4])
assert any(k.startswith("By e-Transfer") for k in tot) and "Send an Interac" in d_["sections"][0][1] and d_["sections"][1][1] == "Thanks"
assert c.get(f"/invoices/{D1}/pdf").data.startswith(b"%PDF")
dtok = row(D1)["token"]; pdf_of(f"/i/{dtok}/pdf", anon, 404)                                              # a draft isn't public
post(f"/invoices/{D1}/status", {"action": "sent"}); d_, _ = pdf_of(f"/i/{dtok}/pdf", anon); assert d_["bill_to"][0] == "Dia"
assert "Download PDF" in anon.get(f"/i/{dtok}").get_data(as_text=True) and anon.get("/i/nope/pdf").status_code == 404
assert anon.get(f"/invoices/{D1}/pdf").status_code == 302 and ad_c.get(f"/invoices/{D1}/pdf").status_code == 403
def mail(fn):
    CaptureSMTP.msgs.clear()
    with mock.patch.object(A.smtplib, "SMTP_SSL", CaptureSMTP): fn()
    return CaptureSMTP.msgs
atts = lambda m: [(a.get_filename(), a.get_content()[:4]) for a in m.iter_attachments() if a.get_content_type() == "application/pdf"]
m = mail(lambda: post(f"/invoices/{D1}/email", {"to": "d@x.ca"}))[0]; assert atts(m) == [(f"Invoice {num}.pdf", b"%PDF")] and "View and pay" in m.get_body(("html",)).get_content()
with mock.patch.object(A.PDF, "make", side_effect=RuntimeError("no font")):
    m = mail(lambda: post(f"/invoices/{D1}/email", {"to": "d@x.ca"})); assert len(m) == 1 and atts(m[0]) == []       # the email still goes
post("/settings", dict(base, mail_form="1", receipts_enabled="on", receipt_subject="", receipt_body=""))
with A.app.app_context():
    assert A.settings()["attach_pdf"] == "0" and A.settings()["receipt_subject"] == A.DEFAULTS["receipt_subject"]
    A.save_settings({"smtp_host": "smtp.example.com", "smtp_port": "465", "smtp_security": "ssl", "smtp_from": "team@flamewise.ca", "tax_number": "12345 6789 RT0001"})
assert atts(mail(lambda: post(f"/invoices/{D1}/email", {"to": "d@x.ca"}))[0]) == []
post("/settings", base)
with A.app.app_context():
    assert A.settings()["attach_pdf"] == "0"                                                               # a form without that section changes nothing
    A.save_settings({"attach_pdf": "1", "smtp_host": "smtp.example.com", "smtp_port": "465", "smtp_security": "ssl", "smtp_from": "team@flamewise.ca", "tax_number": "12345 6789 RT0001"})
assert A.pdf_name("Invoice", 'FW/1"; x') == "Invoice FW-1-x.pdf"
print("PDF TESTS PASSED")

# --- receipts: asked for, sent once, skipped when they should be ---
def receipts():
    with A.app.test_request_context(base_url="https://invoices.example.ca"): return mail(A.run_receipts)
def rcpt(i):
    with A.app.app_context(): return [r_["receipt"] for r_ in A.q("SELECT receipt FROM payments WHERE invoice_id=? ORDER BY id", (i,))]
receipts()
with A.app.app_context(): A.x("UPDATE payments SET receipt=NULL")
K1 = disc_invoice("0"); payit(K1, "50", "Cash"); assert rcpt(K1) == ["due"]
m = receipts(); assert len(m) == 1 and m[0]["To"] == "shea@x.ca" and m[0]["Subject"] == f"Receipt for invoice {row(K1)['number']}" and rcpt(K1) == ["sent"]
body_ = m[0].get_body(("plain",)).get_content(); html_ = m[0].get_body(("html",)).get_content()
assert "your payment of $50.00" in body_ and "Payment received" in html_ and "Balance $63.00" in html_ and atts(m[0]) and any("Receipt for $50.00 emailed" in e for e in events(K1))
assert receipts() == [] and "Receipt emailed" in get(f"/invoices/{K1}")
post(f"/invoices/{K1}/payments", {"amount": "10", "method": "Cash", "receipt_form": "1", "paid_on": A.today().isoformat()}); assert rcpt(K1)[-1] is None     # box unticked
post(f"/invoices/{K1}/payments", {"amount": "10", "method": "Cash", "receipt_form": "1", "send_receipt": "1", "paid_on": A.today().isoformat()}); assert rcpt(K1)[-1] == "due"
with A.app.app_context(): A.x("UPDATE payments SET created_at='2020-01-01 00:00:00' WHERE receipt='due'")
assert receipts() == [] and rcpt(K1)[-1] == "skipped"                                                      # too old to be news
with A.app.app_context(): A.save_settings({"receipts_enabled": "0"})
payit(K1, "5", "Cash"); assert rcpt(K1)[-1] is None
with A.app.app_context(): A.save_settings({"receipts_enabled": "1"})
K2 = disc_invoice("0", client_email=""); payit(K2, "5", "Cash"); assert rcpt(K2) == [None]
with A.app.app_context(): A.save_settings({"smtp_host": ""})
payit(K1, "5", "Cash"); assert rcpt(K1)[-1] is None
with A.app.app_context(): A.save_settings({"smtp_host": "smtp.example.com"})
payit(K1, "5", "Cash")
with A.app.test_request_context(base_url="https://x.ca"), mock.patch.object(A.smtplib, "SMTP_SSL", side_effect=OSError("down")): assert A.run_receipts() == []
assert rcpt(K1)[-1] == "failed" and receipts() == []
with A.app.app_context(): pid_ = A.q("SELECT MAX(id) m FROM payments WHERE invoice_id=?", (K1,), one=True)["m"]
assert len(mail(lambda: post(f"/invoices/{K1}/payments/{pid_}/receipt", {}))) == 1 and rcpt(K1)[-1] == "sent"
post(f"/invoices/{K2}/payments/{pid_}/receipt", {}, code=404); assert ad_c.post(f"/invoices/{K1}/payments/{pid_}/receipt", data={"_csrf": at_}).status_code == 403
os.environ["HELCIM_API_TOKEN"] = "t"; kicks = []
with mock.patch.object(A, "_kick", kicks.append):
    i, note, ev = pay_card("Kay", "100.00", fee="0"); assert rcpt(i) == ["due"] and kicks == [A.run_receipts]
    B9, t9, _ = start_bank("Kim"); helcim_says(amount="40.00", statusAuth="APPROVED"); assert rcpt(B9) == ["due"] and len(kicks) == 2
    B10, _, _ = start_bank("Kip", status="APPROVED"); assert rcpt(B10) == ["due"]
os.environ.pop("HELCIM_API_TOKEN"); assert len(receipts()) == 3
print("RECEIPT TESTS PASSED")

# --- refunds and credit notes ---
def moves(i):
    r_ = row(i); return r_["status"], r_["paid_cents"], r_["refunded_cents"], r_["credited_cents"], r_["credit_cents"]
def bal(i):
    with A.app.app_context(): return A.balance_of(A.q("SELECT * FROM invoices WHERE id=?", (i,), one=True))
def notes_of(i):
    with A.app.app_context(): return [(n["number"], n["amount_cents"], n["tax_cents"], n["reason"]) for n in A.q("SELECT * FROM credit_notes WHERE invoice_id=? ORDER BY id", (i,))]
def refund(i, amount, reason="Cancelled", **kw): post(f"/invoices/{i}/refund", dict({"amount": amount, "method": "e-Transfer", "reason": reason, "on": A.today().isoformat()}, **kw))
def credit(i, amount, reason="Correction", **kw): post(f"/invoices/{i}/credit", dict({"amount": amount, "reason": reason, "on": A.today().isoformat()}, **kw))
def paid_invoice(amount="113.00", method="Cash", pct="0"): i = disc_invoice(pct); payit(i, amount, method); return i
R1 = paid_invoice(); st_ = owed_stat(); refund(R1, "56.50"); assert moves(R1) == ("paid", 11300, 5650, 5650, 0) and bal(R1) == 0
n1 = notes_of(R1)[0]; assert n1[1:] == (5650, 650, "Cancelled") and re.fullmatch(r"CN-\d+", n1[0])
assert cents(st_[1]) - cents(owed_stat()[1]) == 5650 and cents(st_[0]) == cents(owed_stat()[0])            # received drops, nothing is owed again
vw = get(f"/invoices/{R1}"); assert "Partly refunded" in vw and f"Credit note {n1[0]}" in vw and any("$56.50 e-Transfer refund recorded" in e for e in events(R1))
refund(R1, "56.51"); assert moves(R1)[2] == 5650 and "more than the $56.50 received" in get(f"/invoices/{R1}")
refund(R1, "56.50"); assert moves(R1) == ("paid", 11300, 11300, 11300, 0) and [n[2] for n in notes_of(R1)] == [650, 650] and bal(R1) == 0
rp = anon.get(f"/i/{row(R1)['token']}").get_data(as_text=True); assert "This invoice was refunded" in rp and "Paid in full" not in rp and n1[0] in rp
assert "Refunded</span>" in get(f"/invoices/{R1}")
with A.app.app_context(): cid1 = A.q("SELECT id FROM credit_notes WHERE number=?", (n1[0],), one=True)["id"]
d_, r_ = pdf_of(f"/i/{row(R1)['token']}/credit/{cid1}", anon)
assert d_["title"] == "Credit note" and ("For invoice", row(R1)["number"]) in d_["meta"] and any(k == "Invoice date" for k, _ in d_["meta"]) and "12345 6789 RT0001" in " ".join(d_["business"])
assert d_["bill_to"][0] == "Shea" and {k: v for k, v, _ in d_["totals"]} == {"Price credited": "$50.00", "HST credited (13%)": "$6.50", "Total credited CAD": "$56.50"} and "This is a credit note" in d_["sections"][0][1]
pdf_of(f"/i/{row(K1)['token']}/credit/{cid1}", anon, 404); pdf_of(f"/invoices/{K1}/credit/{cid1}", c, 404); assert ad_c.get(f"/invoices/{R1}/credit/{cid1}").status_code == 403
d_, _ = pdf_of(f"/invoices/{R1}/pdf"); assert d_["state"] == "Refunded" and any(k.startswith("Refunded ") for k, _, _ in d_["totals"])
# still owed: the balance is open again, no credit note; they can pay again
R2 = paid_invoice(); refund(R2, "113.00", still_owed="1"); assert moves(R2) == ("sent", 11300, 11300, 0, 0) and bal(R2) == 11300 and notes_of(R2) == []
payit(R2, "113.00", "Cash"); assert row(R2)["status"] == "paid" and bal(R2) == 0
# e-Transfer discount goes back in proportion
R3 = paid_invoice("110.60", "e-Transfer", "2.4"); assert moves(R3) == ("paid", 11060, 0, 0, 240); refund(R3, "110.60"); assert moves(R3) == ("paid", 11060, 11060, 11300, 0) and notes_of(R3)[0][1:3] == (11300, 1300) and bal(R3) == 0
# credit note on what's owed
R4 = disc_invoice("0"); credit(R4, "13.00"); assert moves(R4) == ("sent", 0, 0, 1300, 0) and bal(R4) == 10000 and notes_of(R4)[0][1:3] == (1300, 150)
assert "Amount due" in anon.get(f"/i/{row(R4)['token']}").get_data(as_text=True) and "$100.00" in anon.get(f"/i/{row(R4)['token']}").get_data(as_text=True)
assert "for $100.00" in get(f"/invoices/{R4}/email-preview") and "Credit note CN-" in get(f"/invoices/{R4}/email-preview")
credit(R4, "100.01"); assert moves(R4)[3] == 1300 and "record a refund" in get(f"/invoices/{R4}")
credit(R4, "100.00"); assert moves(R4) == ("paid", 0, 0, 11300, 0) and sum(n[2] for n in notes_of(R4)) == 1300 and "Nothing left to pay" in anon.get(f"/i/{row(R4)['token']}").get_data(as_text=True)
# an overdue credit lowers the overdue figure and the report; a card payment takes the lower amount
# bad input
R5 = paid_invoice()
for kw, msg_ in (({"amount": "x"}, "Refund amount"), ({"amount": "0"}, "more than $0"), ({"amount": "5", "reason": " "}, "Refund reason"), ({"amount": "5", "on": "soon"}, "Refund date")):
    post(f"/invoices/{R5}/refund", dict({"method": "Cash", "reason": "r", "on": A.today().isoformat()}, **kw)); assert msg_ in get(f"/invoices/{R5}"), msg_
credit(R5, "5"); assert moves(R5) == ("paid", 11300, 0, 0, 0)                                              # nothing owed: use a refund
# who may, and undoing a mistake
for cl_, tk_, ok_ in ((mgr_c, mt, True), (ad_c, at_, False)):
    i = paid_invoice(); r_ = cl_.post(f"/invoices/{i}/refund", data={"_csrf": tk_, "amount": "10", "method": "Cash", "reason": "r", "on": A.today().isoformat()})
    assert (moves(i)[2] == 1000) is ok_ and r_.status_code == (302 if ok_ else 403)
    if ok_:
        with A.app.app_context(): rid = A.q("SELECT id FROM refunds WHERE invoice_id=?", (i,), one=True)["id"]
        cl_.post(f"/invoices/{i}/refund/{rid}/delete", data={"_csrf": tk_}); assert moves(i)[2] == 1000         # only Admins undo
        with A.app.app_context(): cid_ = A.q("SELECT id FROM credit_notes WHERE invoice_id=?", (i,), one=True)["id"]
        post(f"/invoices/{i}/credit/{cid_}/delete", {}); assert moves(i)[3] == 1000 and "belongs to a refund" in get(f"/invoices/{i}")
        with A.app.app_context(): pid_ = A.q("SELECT id FROM payments WHERE invoice_id=?", (i,), one=True)["id"]
        post(f"/invoices/{i}/payments/{pid_}/delete", {}); assert moves(i)[1] == 11300 and "Remove the refund first" in get(f"/invoices/{i}")
        post(f"/invoices/{i}/refund/{rid}/delete", {}); assert moves(i) == ("paid", 11300, 0, 0, 0) and notes_of(i) == []
# an Advertising account can't refund or credit even its own invoice, and nobody can on a draft
own = new_invoice(ad_c, at_, "Own"); ad_c.post(f"/invoices/{own}/status", data={"_csrf": at_, "action": "sent"})
ad_c.post(f"/invoices/{own}/payments", data={"_csrf": at_, "amount": "40", "method": "Cash"}); assert moves(own)[1] == 4000
for what in ("refund", "credit"):
    ad_c.post(f"/invoices/{own}/{what}", data={"_csrf": at_, "amount": "5", "method": "Cash", "reason": "r"}); assert moves(own) == ("partial", 4000, 0, 0, 0), what
assert 'id="refund"' not in ad_c.get(f"/invoices/{own}").get_data(as_text=True) and 'id="refund"' in get(f"/invoices/{own}")
dr_ = ship_invoice(ship_form=""); credit(dr_, "5"); assert moves(dr_)[3] == 0
post(f"/invoices/{R5}/refund/99999/delete", {}, code=404); post(f"/invoices/{R5}/credit/99999/delete", {}, code=404)
R6 = disc_invoice("0"); credit(R6, "13.00")
with A.app.app_context(): cid_ = A.q("SELECT id FROM credit_notes WHERE invoice_id=?", (R6,), one=True)["id"]
post(f"/invoices/{R6}/credit/{cid_}/delete", {}); assert moves(R6) == ("sent", 0, 0, 0, 0)
R7 = paid_invoice(); refund(R7, "113.00", still_owed="1"); payit(R7, "113.00", "Cash")
with A.app.app_context(): rid = A.q("SELECT id FROM refunds WHERE invoice_id=?", (R7,), one=True)["id"]
post(f"/invoices/{R7}/refund/{rid}/delete", {}); assert moves(R7)[2] == 11300 and "paid since then" in get(f"/invoices/{R7}")
# two people at once: the second is refused, nothing is half saved
R8 = paid_invoice()
with A.app.test_request_context():
    stale = A.q("SELECT * FROM invoices WHERE id=?", (R8,), one=True)
refund(R8, "10")
with A.app.app_context():
    try:
        with A.db() as con: A._move(con, stale, refunded=1000); raise AssertionError("not refused")
    except A.L.LifecycleError as e: assert "just changed" in str(e)
# emails: only when asked, with the credit note attached; a mail problem keeps the refund
R9 = paid_invoice(); m = mail(lambda: refund(R9, "10", email="1")); assert len(m) == 1 and "Credit note CN-" in m[0]["Subject"] and [a[0] for a in atts(m[0])] == [f"Credit note {notes_of(R9)[0][0]}.pdf"]
assert "We refunded $10.00" in m[0].get_body(("plain",)).get_content() and mail(lambda: refund(R9, "10")) == [] and mail(lambda: refund(R9, "10", email="1", still_owed="1")) == []
with mock.patch.object(A.smtplib, "SMTP_SSL", side_effect=OSError("down")): refund(R9, "10", email="1")
assert moves(R9)[2] == 4000 and "couldn&#39;t be sent" in get(f"/invoices/{R9}")
post(f"/invoices/{R9}/email", {"to": "x@x.ca", "kind": "credit"}) if False else None
assert mail(lambda: post(f"/invoices/{R9}/email", {"to": "x@x.ca", "kind": "credit"}))[0]["Subject"].startswith("Invoice ")     # not a kind people can pick
# Void and Back to draft are gone once there's a credit note; edits keep the credit
R10 = disc_invoice("0"); credit(R10, "13.00"); post(f"/invoices/{R10}/status", {"action": "void"}); post(f"/invoices/{R10}/status", {"action": "reopen"}); assert row(R10)["status"] == "sent"
sedit(R10, item_desc=["S"], item_qty=["1"], item_price=["200"], item_taxable=["1"], ship_form=""); assert bal(R10) == 22600 - 1300
csvrow = {r_[0]: r_ for r_ in _csv.reader(_io.StringIO(get("/export.csv")))}[row(R1)["number"]]; assert csvrow[10:13] == ["113.00", "113.00", "0.00"] and csvrow[-2:] == ["113.00", "113.00"]
print("REFUND + CREDIT NOTE TESTS PASSED")

# --- reports, checked against the database the long way ---
with A.app.app_context():
    A.x("DELETE FROM refunds"); A.x("DELETE FROM credit_notes"); A.x("DELETE FROM payments"); A.x("DELETE FROM pending_bank"); A.x("DELETE FROM reminders_sent")
    A.x("DELETE FROM helcim_sessions"); A.x("DELETE FROM items"); A.x("DELETE FROM events"); A.x("DELETE FROM invoice_shares"); A.x("DELETE FROM invoices")
day_ = A.today(); old_ = (day_.replace(day=1) - _dt.timedelta(days=40))
def at_date(i, issue, due=None):
    with A.app.app_context(): A.x("UPDATE invoices SET issue_date=?, due_date=? WHERE id=?", (issue.isoformat(), (due or issue).isoformat(), i))
V1 = disc_invoice("2.4", client_name="Ann"); at_date(V1, day_); payit(V1, "110.60"); refund(V1, "55.30")       # 113.00: paid with a 2.40 discount, half refunded
V2 = disc_invoice("0", client_name="Bob"); at_date(V2, day_, day_ - _dt.timedelta(days=45)); payit(V2, "13.00", "Cash")
V3 = disc_invoice("0", client_name="Cat"); at_date(V3, old_, day_ - _dt.timedelta(days=100))
V4 = disc_invoice("0", client_name="Dan"); at_date(V4, day_, day_ + _dt.timedelta(days=5)); credit(V4, "13.00")
V5 = ship_invoice(ship_form="", client_name="Eve"); at_date(V5, day_)                                         # draft
V6 = disc_invoice("0", client_name="Fay"); at_date(V6, day_); post(f"/invoices/{V6}/status", {"action": "void"})
with A.app.test_request_context(): rd = A.report_data(*A.RP.period("this_month", day_)); ag = A.aging_data(day_)
assert (rd["received"], rd["refunded"], rd["discounts"]) == (12360, 5530, 120) and dict(rd["got"])["e-Transfer"] == {"n": 1, "in": 11060, "out": 5530} and dict(rd["got"])["Cash"]["in"] == 1300
assert (rd["inv"]["n"], rd["inv"]["total"], rd["inv"]["tax"]) == (3, 33900, 3900) and rd["notes"]["v"] == 5650 + 1300 and rd["notes"]["tax"] == 650 + 150
assert rd["taxes"] == [("HST", "13", 3900, 800)] and rd["months"][-1][1:] == (33900, 12360 - 5530)
assert [v for _, v in ag["groups"]] == [10000, 0, 10000, 0, 11300] and ag["total"] == 31300 and ag["clients"][0][0] == "Cat" and dict(ag["clients"])["Dan"]["late"] == 0
with A.app.test_request_context(): rd2 = A.report_data(old_, old_); assert rd2["inv"]["n"] == 1 and rd2["received"] == 0
h_ = get("/reports"); assert "$339.00" in h_ and "Over 90 days late" in h_ and "31 to 60 days late" in h_ and "HST 13%" in h_ and 'aria-current="page">This month' in h_
for q_ in ("?period=last_year", "?from=2026-01-01&to=2026-01-31", "?period=%3Cx%3E"): assert "<x>" not in get("/reports" + q_)
assert "Choose both days" in get("/reports?from=2026-01-01") and "first day is after" in get("/reports?from=2026-02-01&to=2026-01-01")
assert mgr_c.get("/reports").status_code == 200 and ad_c.get("/reports").status_code == 403 and ad_c.get("/reports/payments.csv").status_code == 403 and ">Reports</a>" not in ad_c.get("/").get_data(as_text=True)
pc = list(_csv.reader(_io.StringIO(get("/reports/payments.csv")))); assert [r_[1] for r_ in pc[1:]].count("Refund") == 1 and sum(round(float(r_[5]) * 100) for r_ in pc[1:]) == 12360 - 5530
for v, want in (("=1+1", "'=1+1"), ("@x", "'@x"), ("+1", "'+1"), ("-5.00", "-5.00"), ("-cmd", "'-cmd"), ("Ann", "Ann"), (None, "")): assert A.csv_safe(v) == want
V7 = disc_invoice("0", client_name="=HYPERLINK(1)"); assert "'=HYPERLINK(1)" in get("/export.csv") and ",=HYPERLINK" not in get("/export.csv")
h_ = get("/"); assert re.search(r"Still owed</span><strong>([^<]+)", h_)[1] == A.money(31300 + 11300)
print("REPORT TESTS PASSED")

# --- HST number, toasts in the page ---
with A.app.app_context(): A.save_settings({"tax_number": "", "tax_rate": "13", "tax_number_label": "HST #"})
W1 = disc_invoice("0"); W2 = disc_invoice("0", price="20"); assert "has no HST #" in get(f"/invoices/{W1}") and "has no HST #" not in get(f"/invoices/{W2}")      # under $100
assert "isn&#39;t on your invoices" in get("/") or "isn't on your invoices" in get("/"); assert "there&#39;s no HST #" in get("/settings") or "there's no HST #" in get("/settings")
assert "Add it in Settings" not in mgr_c.get("/").get_data(as_text=True) and "Ask an Admin" in mgr_c.get(f"/invoices/{W1}").get_data(as_text=True)
with A.app.app_context(): A.save_settings({"tax_number": "12345 6789 RT0001"})
assert "has no HST #" not in get(f"/invoices/{W1}") and "Add it in Settings" not in get("/")
with A.app.app_context(): A.save_settings({"tax_number": "", "tax_rate": "0"})
assert "Add it in Settings" not in get("/")
with A.app.app_context(): A.save_settings({"tax_rate": "13", "tax_number": "12345 6789 RT0001"})
payit(W1, "10", "Cash"); h_ = get(f"/invoices/{W1}"); assert 'data-toast="ok"' in h_ and 'class="error-summary"' not in h_
post(f"/invoices/{W1}/payments", {"amount": "9999", "method": "Cash"}); h_ = get(f"/invoices/{W1}"); assert "data-toast" not in h_ and 'class="error-summary"' in h_   # errors stay put
with A.app.app_context(): A.save_settings({"smtp_host": ""})
print("HST NUMBER + TOAST TESTS PASSED")

# --- brand fonts: bundled, complete, never from a third party ---
css = open(os.path.join(sys.argv[1], "static", "style.css")).read()
for f_ in re.findall(r"url\((fonts/[^)]+)\)", css):
    assert os.path.getsize(os.path.join(sys.argv[1], "static", f_)) > 4000 and c.get("/static/" + f_).data[:4] == b"wOF2", f_
assert '--font-title: Montserrat' in css and '--font-text: "Open Sans"' in css and "font-family: var(--font-text)" in css and len(re.findall("@font-face", css)) == 9
for pg_ in (get("/"), get("/login", 200) if False else anon.get("/login").get_data(as_text=True), anon.get(f"/i/{row(W1)['token']}").get_data(as_text=True)):
    assert "fonts.googleapis" not in pg_ and "gstatic" not in pg_ and "fonts/open-sans-latin.woff2" in pg_ and "fonts/montserrat-latin.woff2" in pg_
PDFM._fonts()
assert PDFM._text("Ann & <b>") == "Ann &amp; &lt;b&gt;" and PDFM._text("Ольга Ż") == "Ольга Ż" and PDFM._text("a\nb") == "a<br/>b"
assert PDFM._text("A \u0531\u0576\u056b B") == 'A <font name="FB">\u0531\u0576\u056b</font> B' and '<font name="FB-Bold">' in PDFM._text("\u0531", "FW-Bold") and PDFM._text(None) == ""
print("FONT TESTS PASSED")

# --- browser tab icon: the regular logo on white, on every page and for tabs that aren't pages ---
icons = os.path.join(sys.argv[1], "static", "icons")
svg_ = open(os.path.join(icons, "favicon.svg")).read()
assert re.search(r'<rect width="840" height="840"[^>]*fill="#fff"', svg_) and svg_.count("<path") == 5 and sorted(re.findall(r'<path[^>]*fill="(#\w+)"', svg_)) == ["#292525"] * 2 + ["#df620c"] * 3
assert open(os.path.join(icons, "favicon.ico"), "rb").read(6)[:4] == b"\x00\x00\x01\x00" and open(os.path.join(icons, "apple-touch-icon.png"), "rb").read(4) == b"\x89PNG"
for pg_, cl_ in (("/", c), ("/reports", c), ("/settings", c), ("/login", anon), (f"/i/{row(W1)['token']}", anon), ("/nope", anon)):
    h_ = cl_.get(pg_).get_data(as_text=True)
    assert all(f"icons/{f_}" in h_ for f_ in ("favicon.ico", "favicon.svg", "apple-touch-icon.png")), pg_
r_ = anon.get("/favicon.ico"); assert r_.status_code == 200 and r_.mimetype == "image/x-icon" and "max-age=86400" in r_.headers["Cache-Control"]
for f_ in ("favicon.ico", "favicon.svg", "apple-touch-icon.png"):
    assert anon.get(f"/static/icons/{f_}").status_code == 200, f_
print("ICON TESTS PASSED")

# --- look: flat, the regular logo, one filled button, and a check mark that plays once ---
sd_ = os.path.join(sys.argv[1], "static"); css = open(os.path.join(sd_, "style.css")).read(); js_ = open(os.path.join(sd_, "app.js")).read()
assert "gradient" not in css and not re.search(r"(text|drop)-shadow", css)
assert all(re.match(r"(0 0 0 \d+px [^,;]+(, )?)+$", v_) for v_ in re.findall(r"box-shadow: ([^;}]+?)\s*[;}]", css))                        # rings around a field or button, never a soft shadow
def colors_of(f): return sorted(set(re.findall(r'fill="(#\w+)"', open(os.path.join(sd_, "logo", f)).read())))
for f_ in ("mark.svg", "flame-wise.svg"):
    t_ = open(os.path.join(sd_, "logo", f_)).read(); assert colors_of(f_) == ["#292525", "#df620c"] and not re.search(r"<(text|script|image|style|linearGradient|radialGradient)|href|font-family|opacity", t_), f_
    assert anon.get(f"/static/logo/{f_}").status_code == 200
assert sorted(re.findall(r' d="([^"]+)"', open(os.path.join(sd_, "logo", "mark.svg")).read())) == sorted(re.findall(r' d="([^"]+)"', svg_))   # the same drawing as the tab icon
png_ = open(os.path.join(sd_, "logo", "share.png"), "rb").read(); assert png_[:4] == b"\x89PNG" and (int.from_bytes(png_[16:20], "big"), int.from_bytes(png_[20:24], "big")) == (1200, 630)
def page_of(i, qs_="", cl_=anon): return cl_.get(f"/i/{row(i)['token']}{qs_}").get_data(as_text=True)
def filled(h_): return len([b for b in re.findall(r'class="(btn(?: [^"]*)?)"', h_.split('<main')[1]) if "ghost" not in b and "outline" not in b])
os.environ["HELCIM_API_TOKEN"] = "t"
L1_ = disc_invoice(); h_ = page_of(L1_)
assert h_.count('class="medal"') == 1 and "logo/mark.svg" in h_ and filled(h_) == 1 and "ghostmark" not in h_
assert [re.sub(r"<[^>]+>", "", x_) for x_ in re.findall(r'class="val"[^>]*>(.*?)</span>', h_)] == ["$110.60", re.search(r'id="et-email" data-value="([^"]+)"', h_)[1], row(L1_)["number"]]
assert 'or $110.60 by <span class="nowrap">e-Transfer</span>' in h_.split('class="pay-options')[0]
assert "Send an Interac e-Transfer for" in h_ and '<details class="inv" open>' in h_ and "Session · $113.00" in h_ and "paid-check" not in h_
with A.app.app_context(): A.save_settings({"etransfer_enabled": "0"})
h_ = page_of(L1_); assert filled(h_) == 1 and "pay-options two" not in h_ and "et-amount" not in h_ and 'class="or"' not in h_                # card only: that button is the filled one
with A.app.app_context(): A.save_settings({"etransfer_enabled": "1"})
assert 'class="or"' not in page_of(disc_invoice("0"))
# the check mark: still on a paid page, drawn only right after paying, never on what isn't paid in full
payit(L1_, "110.60"); h_ = page_of(L1_); assert 'class="paid-check"' in h_ and "play" not in h_.split("paid-check")[1][:20] and filled(h_) == 1
assert "<dd>$110.60</dd>" in h_ and "<dd>e-Transfer</dd>" in h_ and 'class="paid-check play"' in page_of(L1_, "?paid=1") and "searchParams.delete('paid')" in js_
L2_ = disc_invoice(); payit(L2_, "50", "Cash"); h_ = page_of(L2_, "?paid=1"); assert "paid-check" not in h_ and "Payment received. Thank you!" in h_ and "Amount due" in h_
payit(L2_, "63", "Debit/Credit (terminal)"); assert "<dd>Cash, Card</dd>" in page_of(L2_) and "Helcim (" not in page_of(L2_).split('class="paper"')[0]
L3_ = disc_invoice(); payit(L3_, "113", "Other"); h_ = page_of(L3_); assert "<dt>By</dt>" not in h_ and "<dt>On</dt>" in h_
for m_, shown_ in (("Helcim (card)", "Card"), ("Helcim (bank)", "Bank payment")):
    L4_ = disc_invoice(); payit(L4_, "113", m_); assert f"<dd>{shown_}</dd>" in page_of(L4_)
rf_ = paid_invoice(); refund(rf_, "113.00"); cr_ = disc_invoice("0"); credit(cr_, "113.00")
for i_, words_ in ((rf_, "This invoice was refunded"), (cr_, "Nothing left to pay")):
    h_ = page_of(i_, "?paid=1"); assert words_ in h_ and "paid-check" not in h_ and "<dt>By</dt>" not in h_
assert "prefers-reduced-motion: reduce" in css and not re.search(r"(logo|mark|medal|paid-hero)[^{}]*\{[^}]*animation", css)                # the logo never moves
# link preview: the same words for every client, nothing about the invoice
for h_ in (page_of(L1_), page_of(L2_), anon.get("/login").get_data(as_text=True)):
    og_ = " ".join(re.findall(r'<meta (?:property|name)="(?:og|twitter):[^>]+>', h_)); assert "logo/share.png" in og_ and re.search(r'og:image" content="https?://', og_)
    assert not re.search(r"\$\d|FW-|\d{3,}\.\d\d", og_) and row(L1_)["client_name"] not in og_ and row(L1_)["number"] not in og_
assert "og:title" not in get("/")
dr_ = ship_invoice(**on); h_ = page_of(dr_); assert "is being updated" in h_ and "Your invoice is being updated" in h_ and row(dr_)["client_name"] not in h_ and "$" not in re.sub(r"<script.*?</script>", "", h_, flags=re.S)
lg_ = anon.get("/login").get_data(as_text=True); assert "logo/flame-wise.svg" in lg_ and "Welcome back" in lg_ and filled(lg_) == 1
# emails: white header, one line, the e-Transfer price only when there is one
m_ = get(f"/invoices/{disc_invoice()}/email-preview"); assert "$110.60 by e-Transfer" in m_ and "border-bottom:5px solid" in m_ and "gradient" not in m_
assert "by e-Transfer" not in get(f"/invoices/{disc_invoice('0')}/email-preview").split("Pay by Interac")[0].split("Amount due")[1]
os.environ.pop("HELCIM_API_TOKEN")
print("LOOK TESTS PASSED")

# --- staff pages: one filled button, 44px, short phone pages, dates, and who really opened the link ---
with A.app.app_context():
    assert A.shortday(f"{A.today().year}-03-05") == "Mar 5" and A.shortday("2019-03-05") == "Mar 5, 2019" and A.shortday("2019-03-05 16:00:00") == "Mar 5, 2019" and A.shortday("") == "" and A.shortday(None) == ""
PHONE_ = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.5 Mobile/15E148 Safari/604.1"
def opened(method="get", **h):
    i = disc_invoice(); cl_ = A.app.test_client(); getattr(cl_, method)(f"/i/{row(i)['token']}", headers={k.replace("_", "-"): v for k, v in h.items()})
    return bool(row(i)["viewed_at"])
assert opened(User_Agent=PHONE_) and opened(User_Agent=PHONE_, Sec_Fetch_Mode="navigate", Sec_Fetch_Dest="document")
for ua_ in (PHONE_ + " [FBAN/FBIOS;FBAV/500]", PHONE_ + " Instagram 300.0", "Mozilla/5.0 (Linux; Android 13; CUBOT X70) AppleWebKit/537.36 Chrome/120.0 Mobile Safari/537.36", PHONE_ + " GSA/300.0", PHONE_ + " [Pinterest/iOS]",
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36 Edg/140.0"):
    assert opened(User_Agent=ua_), ua_                                                                        # people, including apps' own browsers and a phone brand with "bot" in it
for ua_ in ("facebookexternalhit/1.1 Facebot Twitterbot/1.0", "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)", "WhatsApp/2.23.20.0", "Slackbot-LinkExpanding 1.0 (+https://api.slack.com/robots)", "TelegramBot (like TwitterBot)", "Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)",
            "LinkedInBot/1.0", "Mozilla/5.0 (Windows NT 6.1; WOW64) SkypeUriPreview Preview/0.5", "Mozilla/5.0 (compatible; Google-PageRenderer)", "Mozilla/5.0 (compatible; bingbot/2.0)", "curl/8.7.1", "python-requests/2.32", "Go-http-client/2.0", ""):
    assert not opened(User_Agent=ua_), ua_
assert not opened("head", User_Agent=PHONE_) and not opened(User_Agent=PHONE_, Sec_Purpose="prefetch;prerender") and not opened(User_Agent=PHONE_, Purpose="prefetch") and not opened(User_Agent=PHONE_, Sec_Fetch_Mode="no-cors")
i = disc_invoice(); cl_ = A.app.test_client(); tk_ = row(i)["token"]
r_ = cl_.get(f"/i/{tk_}", headers={"User-Agent": "WhatsApp/2.23"}); assert r_.status_code == 200 and "Amount due" in r_.get_data(as_text=True) and not any("opened" in e for e in events(i))   # it still gets the page
cl_.get(f"/i/{tk_}", headers={"User-Agent": PHONE_}); assert sum("Client opened" in e for e in events(i)) == 1
# the invoice page: next step, the invoice, the rest; the amount once; drafts don't push "Record a payment"
L5_ = disc_invoice(); h_ = get(f"/invoices/{L5_}"); body_ = h_.split("<main")[1]
assert body_.index("card next") < body_.index('<details class="inv" open>') < body_.index("<h2>Share</h2>") < body_.index('id="record"') and body_.count('class="paper"') == 1
assert body_.split("btn-row")[0].count("$113.00") == 1 and '<div class="card" id="record">' in h_ and "Share with Advertising" in h_
payit(L5_, "50", "Cash"); hd_ = get(f"/invoices/{L5_}").split("<main")[1].split("btn-row")[0]; assert "$113.00" in hd_ and "$63.00" in hd_
h_ = get(f"/invoices/{dr_}"); assert '<details class="more" id="record">' in h_ and '<div class="card" id="record">' not in h_ and 'id="pay-amount"' in h_
with A.app.app_context(): ads_ = [r_["id"] for r_ in A.q("SELECT id FROM users WHERE role='advertising' AND active=1")]; [A.x("UPDATE users SET active=0 WHERE id=?", (u_,)) for u_ in ads_]
assert "Share with Advertising" not in get(f"/invoices/{L5_}")
with A.app.app_context(): [A.x("UPDATE users SET active=1 WHERE id=?", (u_,)) for u_ in ads_]
i = disc_invoice()
with A.app.app_context(): A.x("INSERT INTO pending_bank (invoice_id, helcim_transaction_id, amount_cents, created_at) VALUES (?,?,?,?)", (i, "look-1", 11300, A.now_iso()))
body_ = get(f"/invoices/{i}").split("<main")[1]; assert body_.index("<h2>Bank payment on its way</h2>") < body_.index('<details class="inv" open>') and body_.count("Bank payment on its way</h2>") == 1
# one filled button in every page's content; "+ New" steps back when there is one
for pg_ in ("/", "/invoices/new", f"/invoices/{L5_}", f"/invoices/{dr_}", f"/invoices/{L1_}", "/clients", "/items", "/billing", "/billing/new", "/reports", "/settings", "/users", "/account"):
    n_ = [b for b in re.findall(r'class="(btn(?: [^"]*)?)"', get(pg_).split("<main")[1].split("</main>")[0]) if "ghost" not in b and "outline" not in b]; assert len(n_) <= 1, (pg_, n_)
h_ = ad_c.get("/billing").get_data(as_text=True); assert "No recurring billing yet" in h_ and filled(h_) == 1                             # the empty page too
assert "body:has(main .btn:not(.ghost):not(.outline)) .topbar .menu > .btn" in css
css = open(os.path.join(sd_, "style.css")).read()
for sel_ in (r"\.btn\.small", r"\.chip", r"\.back", r"label\.check", r"button\.link", r"\.tabs a", r"\.side-nav a", r"details\.plain-more > summary"):
    m_ = re.search(r"(?m)^" + sel_ + r" \{([^}]*)\}", css); assert m_ and "min-height: 44px" in m_[1], sel_
assert len(set(re.findall(r"font-size: ([\d.]+)rem", css))) <= 9 and set(re.findall(r"border-radius: (\d+)px", css)) <= {"6", "10", "14", "999"}
assert min(float(x_) for x_ in re.findall(r"font-size: ([\d.]+)rem", css)) >= .75 and "inv-list" in get("/")
# the instructions: in the panel on screen, in the invoice when printed
h_ = page_of(L5_); assert h_.count("How to pay") == 1 and re.search(r"@media screen \{ main\.client \.doc \.howto \{ display: none; \} \}", css) and 'class="et-notes"' in h_
assert "-$0.00" not in get("/reports") and "now live" not in get("/settings") and "Ask an Admin" in anon.get("/login").get_data(as_text=True)
print("STAFF PAGE TESTS PASSED")

# --- motion: short, opacity and transform only, nothing from nothing, no stuck hover, gentle when motion is off ---
css = open(os.path.join(sd_, "style.css")).read(); js_ = open(os.path.join(sd_, "app.js")).read()
assert "scale(0)" not in css + js_ and "transition: all" not in css and not re.search(r"ease-in(?!-out)\b", css + js_)
for l_ in css.split("\n"):
    assert ":hover" not in l_ or "@media (hover: hover) and (pointer: fine) {" in l_, l_                          # a tap never leaves the hover color on
assert all(float(x_) <= .3 for x_ in re.findall(r"(?:transition|animation): [^;]*?(\d*\.\d+)s", css))
assert not re.search(r"transition: [^;}]*\b(width|height|margin|padding|top|left|max-height)\b", css)
kf_ = re.findall(r"@keyframes [\w-]+ \{(.*)\}", css); assert len(kf_) == 3 and all(set(re.findall(r"([\w-]+):", k_)) <= {"opacity", "transform", "stroke-dashoffset"} for k_ in kf_)
assert "from { opacity: 0; transform: scale(.9); }" in css and re.search(r":is\(\.btn[^{]*:active \{ transform: scale\(\.97\); \}", css) and "touchstart" in js_
rm_ = css.split("@media (prefers-reduced-motion: reduce)")[1]; assert "::before, ::after { transition: none !important; animation: none !important" in rm_ and "check-fade" in rm_ and ":active { transform: none; }" in rm_
assert js_.count("still.matches ? 'none'") == 2 and "!e.detail" in js_                                           # script motion respects it too, and the keyboard stays instant
cp_ = js_.split("const copied = new WeakMap()")[1].split("announce('Copied')")[0]
assert "was ? was.label : btn.innerHTML" in cp_ and "clearTimeout(was.timer)" in cp_ and ".btn[data-copy] { min-width: 88px; }" in css   # two quick clicks: the label always comes back
assert "dataset.leaving) return" in js_
print("MOTION TESTS PASSED")

# --- card cost: included once in every item, kept on each invoice, never its own line, and off again by e-Transfer, tax and all ---
import sqlite3 as _sq
assert [A.raised(c_, "3") for c_ in (30000, 333, 1, 0, -10000)] == [30900, 343, 1, 0, -10300] and A.raised(50, "1") == 51 and A.raised(100, None) == A.raised(100, "0") == 100 and A.raised(10000, "2.75") == 10275
def lines_of(i):
    with A.app.app_context(): return [(r_["base_cents"], r_["unit_cents"], r_["amount_cents"]) for r_ in A.q("SELECT * FROM items WHERE invoice_id=? ORDER BY position", (i,))]
post("/settings", dict(base, card_cost="3")); st_ = get("/settings")
assert 'id="card_cost" value="3"' in st_ and "shows the item at $103.00" in st_ and "<strong>$113.00</strong> by e-Transfer ($100.00 + HST) or <strong>$116.39</strong> by card. They save $3.39" in st_ and "card rates up to 2.57%" in st_
assert 'id="card_cost" value="3"' in get("/invoices/new") and "new invoices include the 3% card cost" in get("/items") and 'id="etransfer_discount"' not in get("/invoices/new")
P1 = ship_invoice(items=(("Session", "1", "300", "1"),), ship_form=""); assert lines_of(P1) == [(30000, 30900, 30900)] and money_of(P1) == (30900, 0, 0, 4017, 34917) and row(P1)["card_cost"] == "3"
post(f"/invoices/{P1}/status", {"action": "sent"}); assert offer_of(P1) == (1017, 33900)                        # exactly 300.00 + 13%: what staff typed
# what the client gets: the raised price, nothing about an increase
for pg_ in (page_of(P1), get(f"/invoices/{P1}/email-preview")):
    assert "$309.00" in pg_ and "$300.00" not in pg_ and "card cost" not in pg_.lower() and "$339.00" in pg_ and "save $10.17" in pg_.lower()
d_, _ = pdf_of(f"/i/{row(P1)['token']}/pdf", anon); assert "309.00" in str(d_["lines"]) and "card cost" not in str(d_).lower() and ("By e-Transfer (save $10.17, HST incl.)", "$339.00", "save") in d_["totals"]
assert "Prices include the 3% card cost. By e-Transfer: $339.00" in get(f"/invoices/{P1}") and "Prices include" not in get(f"/invoices/{L5_}")
# the form shows what was typed, so saving again and again never adds it twice
P2 = ship_invoice(items=(("Session", "2", "33.33", "1"), ("Aftercare", "1.5", "20", "0"), ("Deposit", "1", "-100", "1")), **dict(on, ship_cost="15"))
assert lines_of(P2) == [(3333, 3433, 6866), (2000, 2060, 3090), (-10000, -10300, -10300)] and (row(P2)["ship_cents"], row(P2)["ship_base_cents"]) == (1545, 1500)    # deposits and shipping too
ed_ = get(f"/invoices/{P2}/edit"); assert 'name="item_price" value="33.33"' in ed_ and 'name="item_price" value="-100.00"' in ed_ and 'name="ship_cost" value="15.00"' in ed_ and "34.33" not in ed_ and "15.45" not in ed_
one_ = dict(item_desc=["Session"], item_qty=["1"], item_price=["300"], item_taxable=["1"], ship_form="")
for _ in range(3): sedit(P1, card_cost="3", **one_); assert lines_of(P1) == [(30000, 30900, 30900)] and money_of(P1)[4] == 34917
sedit(P1, **one_); assert row(P1)["card_cost"] == "3" and money_of(P1)[4] == 34917                         # an edit without the field keeps it
sedit(P1, card_cost="0", **one_); assert lines_of(P1) == [(30000, 30000, 30000)] and money_of(P1)[4] == 33900
sedit(P1, card_cost="", **one_); assert row(P1)["card_cost"] == "0"
sedit(P1, card_cost="5", **one_); assert lines_of(P1) == [(30000, 31500, 31500)]
# Settings are for new ones only; a copy keeps its own
post("/settings", dict(base, card_cost="1")); assert row(P1)["card_cost"] == "5" and lines_of(P1) == [(30000, 31500, 31500)]
cp_ = int(post(f"/invoices/{P1}/duplicate", {}).headers["Location"].split("/")[-2]); assert row(cp_)["card_cost"] == "5" and lines_of(cp_) == lines_of(P1) and 'name="item_price" value="300.00"' in get(f"/invoices/{cp_}/edit")
# by card it's always the e-Transfer amount + 3%, tax included, whatever is on the invoice; the form shows what was typed and saving again changes nothing
post("/settings", dict(base, card_cost="3"))
for lines_, extra_ in (((("A", "1", "100", "1"),), {}), ((("A", "1", "100", "1"),), {"discount": "20"}), ((("A", "1", "100", "1"),), dict(on, ship_cost="20")),
                       ((("A", "1", "100", "1"), ("Deposit", "1", "-50", "1")), {}), ((("A", "1", "100", "0"), ("B", "1", "100", "1")), {}), ((("A", "1", "100", "1"),), {"discount": "999"}),
                       ((("A", "2", "40", "1"), ("B", "1", "60", "0")), dict(on, ship_cost="12.34", ship_taxable="", discount="7.77", tax_rate="5")),
                       ((("A", "2", "40", "1"),), dict(on, ship_mode="items", item_ship=["6.50"], discount="10"))):
    f_ = {"ship_form": "1" if "ship" in extra_ else ""}; f_.update(extra_); i_ = ship_invoice(items=lines_, **f_); post(f"/invoices/{i_}/status", {"action": "sent"})
    off_, due_ = offer_of(i_); assert abs(row(i_)["total_cents"] - due_ * 1.03) <= 2 and row(i_)["total_cents"] == due_ + off_, (lines_, extra_, row(i_)["total_cents"], due_)
    ed_ = get(f"/invoices/{i_}/edit"); typed_ = {k_: re.search(rf'name="{k_}" value="([^"]*)"', ed_)[1] for k_ in ("discount", "ship_cost")}; was_ = money_of(i_)
    if extra_.get("discount") != "999": assert typed_["discount"] == (f'{float(extra_["discount"]):.2f}' if "discount" in extra_ else "")
    if "item_ship" in extra_: assert 'name="item_ship" value="6.50"' in ed_ and row(i_)["ship_cents"] == 1340
    sedit(i_, **dict(f_, item_desc=[l_[0] for l_ in lines_], item_qty=[l_[1] for l_ in lines_], item_price=[l_[2] for l_ in lines_], item_taxable=[l_[3] for l_ in lines_], card_cost="3")); assert money_of(i_) == was_
    cp_ = int(post(f"/invoices/{i_}/duplicate", {}).headers["Location"].split("/")[-2]); assert money_of(cp_) == was_ and offer_of(cp_) == (off_, due_)
post("/settings", dict(base, card_cost="1"))
# a copy of an invoice from before there was a card cost follows Settings; one with its own keeps it
O1_ = ship_invoice(items=(("Session", "1", "100", "1"),), ship_form="", card_cost="0", etransfer_discount="3"); cp_ = int(post(f"/invoices/{O1_}/duplicate", {}).headers["Location"].split("/")[-2])
assert (row(cp_)["card_cost"], row(cp_)["etransfer_discount"], lines_of(cp_)) == ("1", "0", [(10000, 10100, 10100)]) and lines_of(O1_) == [(10000, 10000, 10000)]
# an invoice from before: no base price, nothing changes until someone sets it
with A.app.app_context(): A.x("UPDATE items SET base_cents=NULL WHERE invoice_id=?", (L5_,)); A.x("UPDATE invoices SET card_cost=NULL WHERE id=?", (L5_,)); ol_ = row(L5_)["total_cents"]
assert 'name="item_price" value="100.00"' in get(f"/invoices/{L5_}/edit"); sedit(L5_, item_desc=["Session"], item_qty=["1"], item_price=["100"], item_taxable=["1"], ship_form=""); assert row(L5_)["total_cents"] == ol_
with A.app.app_context(): A.x("UPDATE invoices SET card_cost='3' WHERE id=?", (L5_,)); A.x("UPDATE items SET base_cents=NULL WHERE invoice_id=?", (L5_,))
assert 'id="card_cost" value="0"' in get(f"/invoices/{L5_}/edit")                                            # edited by an older version: never added to a final price
for bad in ("-1", "21", "lots", "2.755", "NaN"):
    assert "Card cost" in post("/settings", dict(base, card_cost=bad), code=400).get_data(as_text=True)
    assert "Card cost" in ship_invoice(code=400, ship_form="", card_cost=bad)
post("/settings", dict(base, card_cost="3", helcim_fee="on")); assert "as well as the card cost" in get("/settings")
# paying by e-Transfer: exactly the typed price, whatever is on the invoice
post("/settings", dict(base, card_cost="3"))
for lines_, extra_ in (((("A", "1", "300", "1"),), {}), ((("A", "2", "33.33", "1"), ("B", "1.5", "20", "0"), ("Deposit", "1", "-50", "1")), {}), ((("A", "3", "19.99", "1"),), {"discount": "5"}),
                       ((("A", "1", "80", "1"),), dict(on, ship_cost="15")), ((("A", "7", "0.33", "1"), ("B", "1", "1234.56", "1")), dict(on, ship_cost="9.99", discount="100", tax_rate="5"))):
    f_ = {"ship_form": "1" if "ship" in extra_ else ""}; f_.update(extra_)
    raised_i = ship_invoice(items=lines_, **f_); plain_i = ship_invoice(items=lines_, **dict(f_, card_cost="0"))
    for i_ in (raised_i, plain_i): post(f"/invoices/{i_}/status", {"action": "sent"})
    assert offer_of(raised_i)[1] == row(plain_i)["total_cents"] < row(raised_i)["total_cents"] and offer_of(plain_i) == (0, row(plain_i)["total_cents"]), lines_
def tax_in(i):
    with A.app.app_context(): o_ = A.etransfer_offer(A.q("SELECT * FROM invoices WHERE id=?", (i,), one=True)); return o_["tax"]
def hst_net():
    with A.app.test_request_context():
        rd_ = A.report_data(A.today() - _dt.timedelta(days=400), A.today() + _dt.timedelta(days=400)); return sum(c_ - k_ for n_, rate_, c_, k_ in rd_["taxes"])
def cc_invoice(**f): i_ = ship_invoice(items=(("Session", "1", "300", "1"),), **dict({"ship_form": ""}, **f)); post(f"/invoices/{i_}/status", {"action": "sent"}); return i_
h0_ = hst_net(); P3 = cc_invoice(); assert hst_net() - h0_ == 4017 and tax_in(P3) == 117
r_ = payit(P3, "339.00"); assert (r_["status"], r_["paid_cents"], r_["credit_cents"]) == ("paid", 33900, 1017) and hst_net() - h0_ == 3900        # HST on 300.00, as collected
assert "e-Transfer discount (HST $1.17 incl.)" in page_of(P3) and ("e-Transfer discount (HST $1.17 incl.)", "-$10.17", "") in pdf_of(f"/i/{row(P3)['token']}/pdf", anon)[0]["totals"]
with A.app.app_context(): pid_ = A.q("SELECT id FROM payments WHERE invoice_id=?", (P3,), one=True)["id"]
post(f"/invoices/{P3}/payments/{pid_}/delete", {}); assert row(P3)["status"] == "sent" and offer_of(P3) == (1017, 33900) and hst_net() - h0_ == 4017          # removed: as if it never came
payit(P3, "339.00"); refund(P3, "169.50"); assert hst_net() - h0_ == 1950; refund(P3, "169.50"); assert hst_net() - h0_ == 0 and bal(P3) == 0                 # half back, then all of it
with A.app.app_context(): rid_ = A.q("SELECT id FROM refunds WHERE invoice_id=? ORDER BY id DESC", (P3,), one=True)["id"]
post(f"/invoices/{P3}/refund/{rid_}/delete", {}); assert hst_net() - h0_ == 1950
post(f"/invoices/{P3}/status", {"action": "void"})
# by card: the full amount; then the rest by e-Transfer in proportion; not when it's short; other methods pay the card price
h0_ = hst_net(); P4 = cc_invoice(); payit(P4, "349.17", "Helcim (card)"); assert row(P4)["status"] == "paid" and row(P4)["credit_cents"] == 0 and hst_net() - h0_ == 4017
P5 = cc_invoice(); payit(P5, "174.59", "Cash"); assert offer_of(P5) == (508, 16950) and tax_in(P5) == 58; r_ = payit(P5, "169.50"); assert r_["status"] == "paid" and r_["credit_cents"] == 508
assert payit(cc_invoice(), "338.99")["status"] == "partial" and payit(cc_invoice(), "339.00", "Cash")["status"] == "partial"
r_ = payit(cc_invoice(), "344.00"); assert (r_["status"], r_["credit_cents"]) == ("paid", 517)                         # sent a bit more than asked
# an extra discount comes on top, off the typed price, and leaves its tax alone
P6 = cc_invoice(etransfer_discount="2"); assert offer_of(P6) == (1617, 33300) and tax_in(P6) == 117
assert 'id="etransfer_discount" value="2"' in get(f"/invoices/{P6}/edit") and "2% extra off by e-Transfer" in get(f"/invoices/{P6}/edit")
with A.app.app_context(): A.save_settings({"etransfer_enabled": "0"})
assert offer_of(P6) == (0, 34917)
with A.app.app_context(): A.save_settings({"etransfer_enabled": "1"})
# recurring billing: new ones start from Settings, each invoice gets it once, the form shows what was typed
post("/settings", dict(base, card_cost="3"))
with A.app.app_context(): cid_ = A.q("SELECT id FROM clients WHERE email<>'' LIMIT 1", one=True)["id"]
day1_ = A.today().replace(day=1)
pf_ = {"client_id": str(cid_), "start_date": day1_.isoformat(), "tax_name": "HST", "tax_rate": "13", "item_desc": ["Advertising"], "item_qty": ["1"], "item_price": ["200"], "item_taxable": ["1"], "card_cost": "3"}
assert 'id="card_cost" value="3"' in get("/billing/new") and 'id="etransfer_discount"' not in get("/billing/new")
B1_ = int(post("/billing/new", pf_).headers["Location"].split("/")[-1])
def plan_inv():
    with A.app.app_context(): return [dict(r_) for r_ in A.q("SELECT * FROM invoices WHERE recurring_id=? ORDER BY period_start", (B1_,))]
def run_month(n_):
    d_m = day1_
    for _ in range(n_): d_m = (d_m + _dt.timedelta(days=32)).replace(day=1)
    with A.app.test_request_context(): A.run_billing(d_m)
assert [v_["total_cents"] for v_ in plan_inv()] == [23278] and plan_inv()[0]["card_cost"] == "3" and plan_inv()[0]["etransfer_discount"] == "0" and offer_of(plan_inv()[0]["id"]) == (678, 22600)   # 206.00 + 13%, and 200.00 + 13% by e-Transfer
run_month(1); run_month(2); assert [v_["total_cents"] for v_ in plan_inv()] == [23278] * 3                          # never compounds
assert 'name="item_price" value="200.00"' in get(f"/billing/{B1_}/edit") and "$206.00" in get(f"/billing/{B1_}") and "$232.78" in get(f"/billing/{B1_}") and "Prices include the 3% card cost" in get(f"/billing/{B1_}")
post(f"/billing/{B1_}/edit", pf_); run_month(3); assert plan_inv()[-1]["total_cents"] == 23278
post("/settings", dict(base, card_cost="10", etransfer_discount="10")); run_month(4); assert plan_inv()[-1]["total_cents"] == 23278 and plan_inv()[-1]["etransfer_discount"] == "0"      # agreed prices stay
post(f"/billing/{B1_}/edit", {k_: v_ for k_, v_ in pf_.items() if k_ not in ("card_cost", "etransfer_discount")}); run_month(5); assert plan_inv()[-1]["total_cents"] == 23278
post(f"/billing/{B1_}/edit", dict(pf_, card_cost="0", etransfer_discount="0")); run_month(6); assert plan_inv()[-1]["total_cents"] == 22600 and plan_inv()[-1]["etransfer_discount"] == "0"
assert "Card cost" in post(f"/billing/{B1_}/edit", dict(pf_, card_cost="50"), code=400).get_data(as_text=True)
# Settings: recurring billing and drafts without it are listed and get it together, once; sent ones never change
post("/settings", dict(base, card_cost="3")); post(f"/billing/{B1_}/edit", dict(pf_, card_cost="0", etransfer_discount="2", discount="10"))
D1_ = ship_invoice(items=(("A", "2", "40", "1"), ("Deposit", "1", "-10", "1")), **dict(on, ship_cost="20", discount="5", card_cost="0")); D2_ = ship_invoice(items=(("A", "1", "100", "1"),), ship_form="", card_cost="0"); post(f"/invoices/{D2_}/status", {"action": "sent"})
D3_ = ship_invoice(items=(("A", "1", "100", "1"),), ship_form="", card_cost="5"); d1_was, d2_was, d3_was = money_of(D1_), money_of(D2_), money_of(D3_)
st_ = get("/settings"); assert 'id="no-card-cost"' in st_ and row(D1_)["number"] + "</a>" in st_ and row(D2_)["number"] + "</a>" not in st_ and row(D3_)["number"] + "</a>" not in st_
t9_ = csrf(mc.get("/").get_data(as_text=True)); assert mc.post("/settings/card-cost", data={"_csrf": t9_}).status_code == 403 and money_of(D1_) == d1_was
post("/settings/card-cost", {}); assert 'id="no-card-cost"' not in get("/settings") and money_of(D2_) == d2_was and money_of(D3_) == d3_was and row(D2_)["card_cost"] == "0"
assert row(D1_)["card_cost"] == "3" and offer_of(D1_)[1] == d1_was[4] and abs(money_of(D1_)[4] - d1_was[4] * 1.03) <= 1.6 and any("3% card cost added by" in e for e in events(D1_)) and any("card cost added" in e for e in events(D1_))
now_ = money_of(D1_); post("/settings/card-cost", {}); assert money_of(D1_) == now_ and 'name="item_price" value="40.00"' in get(f"/invoices/{D1_}/edit")
with A.app.app_context(): b1_ = dict(A.q("SELECT * FROM recurring WHERE id=?", (B1_,), one=True)); assert (b1_["card_cost"], b1_["etransfer_discount"], b1_["discount_cents"]) == ("3", "0", 1000)
run_month(7); l_ = plan_inv()[-1]; assert (l_["discount_cents"], l_["discount_base_cents"]) == (1030, 1000) and offer_of(l_["id"])[1] == 21470 and l_["total_cents"] == 22114 and "$221.14" in get(f"/billing/{B1_}").split("<h2>Invoices created</h2>")[0] and "$214.70" in get(f"/billing/{B1_}")
post("/settings", dict(base, card_cost="3", helcim_fee="on")); D4_ = ship_invoice(items=(("A", "1", "100", "1"),), ship_form="", card_cost="0"); assert 'id="no-card-cost"' not in get("/settings"); post("/settings/card-cost", {}); assert row(D4_)["card_cost"] == "0"      # never with Helcim's fee
post(f"/billing/{B1_}/status", {"action": "stop"}); post("/settings", base)
with A.app.app_context():
    for r_ in A.q("SELECT * FROM invoices"): assert r_["total_cents"] == r_["subtotal_cents"] - r_["discount_cents"] + r_["ship_cents"] + r_["tax_cents"], r_["number"]
# upgrading: recurring billing already agreed keeps its prices and discount; 3% is set once, not on a new database, not with the convenience fee on
with A.app.app_context():
    A.x("ALTER TABLE recurring DROP COLUMN card_cost"); A.x("ALTER TABLE recurring DROP COLUMN etransfer_discount"); A.save_settings({"etransfer_discount": "2"})
def boot(marker=None, **vals):
    with A.app.app_context():
        A.x("DELETE FROM settings WHERE key='prices_2026_12'"); A.save_settings(vals)
    A.bootstrap()
    with A.app.app_context(): g_ = {r_["key"]: r_["value"] for r_ in A.q("SELECT * FROM settings")}; return g_["card_cost"], g_["etransfer_discount"], g_["prices_2026_12"]
assert boot(card_cost="0", etransfer_discount="2", helcim_fee="0") == ("3", "0", "set")
with A.app.app_context(): assert {(r_["card_cost"], r_["etransfer_discount"]) for r_ in A.q("SELECT * FROM recurring")} == {("0", "2")}
with A.app.app_context(): A.save_settings({"card_cost": "1", "etransfer_discount": "0"})
A.bootstrap(); A.bootstrap()
with A.app.app_context(): assert (A.settings()["card_cost"], A.settings()["etransfer_discount"]) == ("1", "0")                     # what Settings says afterwards stays
assert boot(card_cost="0", etransfer_discount="0", helcim_fee="1") == ("0", "0", "skipped")
con_ = _sq.connect(":memory:"); con_.execute("CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT)"); A._set_prices_once(con_, new=True); assert dict(con_.execute("SELECT * FROM settings")) == {"prices_2026_12": "new"}
with A.app.app_context(): A.save_settings({"card_cost": "0", "etransfer_discount": "0", "helcim_fee": "0"})
print("CARD COST TESTS PASSED")

# --- "I've sent it": a client says they sent an e-Transfer; nothing is paid until staff record it ---
with A.app.app_context(): A.save_settings({"card_cost": "3"})
os.environ["HELCIM_API_TOKEN"] = "t"
def said_of(i):
    with A.app.app_context(): return [dict(r_) for r_ in A.q("SELECT * FROM etransfer_sent WHERE invoice_id=? ORDER BY id", (i,))]
def say(i, action="sent", cl_=anon): return cl_.post(f"/i/{row(i)['token']}/etransfer", data={"action": action})
def owes(i):
    with A.app.test_request_context(): return A.L.client_should_pay(A.state(A.q("SELECT * FROM invoices WHERE id=?", (i,), one=True)))
def txt(h_): return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", h_.replace("&#39;", "'")))
E1_ = cc_invoice(); h_ = page_of(E1_); assert "I've sent it" in txt(h_) and filled(h_) == 1 and owes(E1_)
r_ = say(E1_); assert r_.status_code == 302 and [(x_["status"], x_["amount_cents"]) for x_ in said_of(E1_)] == [("open", 33900)] and any("Client says they sent $339.00 by e-Transfer" in e for e in events(E1_))
h_ = page_of(E1_); assert "Thank you. We're watching for it." in txt(h_) and "$339.00" in h_ and "Amount due" not in h_ and 'id="pay-card"' not in h_ and 'class="steps"' not in h_ and "How to pay" not in h_ and not owes(E1_)
assert row(E1_)["status"] == "sent" and row(E1_)["paid_cents"] == 0 and bal(E1_) == 34917                          # it isn't a Payment
say(E1_); assert len(said_of(E1_)) == 1                                                                             # pressing twice changes nothing
assert anon.post(f"/i/{row(E1_)['token']}/helcim/start", json={}).status_code == 400                                # no card payment on top
d_, _ = pdf_of(f"/i/{row(E1_)['token']}/pdf", anon); assert not any("By e-Transfer" in k for k, _, _ in d_["totals"])
pv = get(f"/invoices/{E1_}/email-preview"); assert "no need to pay again" in pv and "View and pay" not in pv
say(E1_, "undo"); assert said_of(E1_)[0]["status"] == "taken back" and owes(E1_) and "Amount due" in page_of(E1_) and 'class="steps"' in page_of(E1_)
say(E1_); assert not owes(E1_)
# staff: first in line, one click records it, or it hasn't arrived
h_ = get("/"); assert txt(h_).index("Says they sent $339.00 by e-Transfer") < txt(h_).index("Not sent yet") and "Check and record" in h_
vw = get(f"/invoices/{E1_}"); assert "Check for an e-Transfer" in vw and "It arrived: record $339.00" in vw and "Waiting for payment" not in vw and len([b for b in re.findall(r'class="(btn(?: [^"]*)?)"', vw.split("<main")[1]) if "ghost" not in b and "outline" not in b]) == 1
post(f"/invoices/{E1_}/etransfer-not-arrived", {}); assert said_of(E1_)[-1]["status"] == "not arrived" and owes(E1_) and "Check for an e-Transfer" not in get(f"/invoices/{E1_}")
say(E1_); r_ = payit(E1_, "339.00"); assert r_["status"] == "paid" and said_of(E1_)[-1]["status"] == "arrived" and "Says they sent" not in get("/").split("inv-list")[0].replace(row(E1_)["number"], "")
# after 3 days they're asked again, and it's still shown to staff
E2_ = cc_invoice(); say(E2_)
with A.app.app_context(): A.x("UPDATE etransfer_sent SET at='2026-01-02 15:00:00' WHERE invoice_id=?", (E2_,))
h_ = page_of(E2_); assert owes(E2_) and "It hasn't arrived yet" in txt(h_) and 'class="steps"' in h_ and "more than 3 days" in get(f"/invoices/{E2_}")
say(E2_); assert [x_["status"] for x_ in said_of(E2_)] == ["said again", "open"] and not owes(E2_)
# other ways it ends: paid otherwise, void, back to draft
for how_ in ("card", "void"):
    E3_ = cc_invoice(); say(E3_)
    if how_ == "card": payit(E3_, "349.17", "Helcim (card)")
    else: post(f"/invoices/{E3_}/status", {"action": "void"})
    assert said_of(E3_)[-1]["status"] == "closed" and "Check for an e-Transfer" not in get(f"/invoices/{E3_}")
# not for staff looking at a preview, drafts, paid ones, with e-Transfer off, unknown links; at most 10 times
E4_ = cc_invoice(); say(E4_, cl_=c); assert said_of(E4_) == [] and "only your client" in txt(get(f"/i/{row(E4_)['token']}")).lower()
say(dr_); say(E1_); assert said_of(dr_) == [] and len(said_of(E1_)) == 3 and anon.post("/i/nope/etransfer", data={"action": "sent"}).status_code == 404
with A.app.app_context(): A.save_settings({"etransfer_enabled": "0"})
say(E4_); assert said_of(E4_) == []
with A.app.app_context(): A.save_settings({"etransfer_enabled": "1"})
for _ in range(12): say(E4_); say(E4_, "undo")
assert len(said_of(E4_)) == 10
# Reminders wait, then continue
E5_ = cc_invoice()
with A.app.app_context(): A.x("UPDATE invoices SET due_date=?, sent_at='2026-01-01 12:00:00', client_email='e5@x.ca', reminders='[1]' WHERE id=?", ((A.today() - _dt.timedelta(days=1)).isoformat(), E5_))
def late_ids():
    with A.app.test_request_context(): return [i_["id"] for i_ in A.to_remind("1=1", [], A.today())]
assert E5_ in late_ids(); say(E5_); assert E5_ not in late_ids(); say(E5_, "undo"); assert E5_ in late_ids()
# staff are told once, by email
sent_ = []
with mock.patch.object(A, "smtp_ready", lambda: True), mock.patch.object(A, "send_email", lambda to, subject, body, **k: sent_.append((to, subject, body))):
    with A.app.app_context(): A.x("UPDATE etransfer_sent SET notified=1")
    say(E5_)
    with A.app.test_request_context(): A.tell_about_etransfers(); A.tell_about_etransfers()
assert sent_ and len({t_ for t_, _, _ in sent_}) == len(sent_) and all("e-Transfer to check" in s_ and "$339.00" in s_ and f"/invoices/{E5_}" in b_ for _, s_, b_ in sent_)
say(E5_, "undo")
os.environ.pop("HELCIM_API_TOKEN"); print("E-TRANSFER SENT TESTS PASSED")

# --- reminding every late client at once: each one once, only those who should get it ---
for n_ in range(3):
    i_ = cc_invoice()
    with A.app.app_context(): A.x("UPDATE invoices SET due_date=?, client_email=? WHERE id=?", ((A.today() - _dt.timedelta(days=5 + n_)).isoformat(), f"late{n_}@x.ca", i_))
ids_ = late_ids(); assert len(ids_) >= 3
with mock.patch.object(A, "smtp_ready", lambda: True):
    assert f"all {len(ids_)} a reminder" in txt(get("/?f=overdue")) and "remind-late" not in get("/?f=open")
    assert "remind-late" not in get("/") and f"Emailing {len(ids_)} reminders" in (post("/invoices/remind-late", {}) and txt(get("/?f=overdue")))
out_ = []
def fake_send(inv, to, kind="invoice", **k):
    if to == "late1@x.ca" and not out_.count("boom"): out_.append("boom"); raise OSError("mailbox full")
    out_.append((inv["id"], to, kind))
with mock.patch.object(A, "send_invoice_email", fake_send):
    with A.app.test_request_context(): first_ = A.send_hand_reminders(ids_, "Vincent", A.today()); again_ = A.send_hand_reminders(ids_, "Vincent", A.today())
assert len(first_) == len(ids_) - 1 and len(again_) == 1 and len({o_[0] for o_ in out_ if o_ != "boom"}) == len(ids_) == len([o_ for o_ in out_ if o_ != "boom"]) and all(o_[2] == "overdue" for o_ in out_ if o_ != "boom")
assert late_ids() == [] and any("Reminder emailed to late0@x.ca by Vincent" in e for e in events(ids_[-1]) + events(ids_[0]) + events(ids_[1]) + [e for i_ in ids_ for e in events(i_)])
with mock.patch.object(A, "smtp_ready", lambda: True): post("/invoices/remind-late", {}); assert "Nobody to remind" in txt(get("/?f=overdue")) and 'action="/invoices/remind-late"' not in get("/?f=overdue")
with A.app.app_context():
    nm_ = A.q("SELECT number FROM invoices WHERE id=?", (ids_[0],), one=True)["number"]
assert ad_c.post("/invoices/remind-late", data={}).status_code == 400                                              # needs the form's own token
# sorting
def order(key):
    h_ = get(f"/?f=all&sort={key}"); return re.findall(r'<tr onclick[^>]*>\s*<td><a href="/invoices/(\d+)"', h_)
assert order("new") == sorted(order("new"), key=int, reverse=True) and order("old") == sorted(order("old"), key=int) and order("nonsense") == order("new")
with A.app.app_context():
    rows_s = {str(r_["id"]): r_ for r_ in A.q("SELECT * FROM invoices")}
    owed_ = {k: (A.L.balance(A.L.Invoice.from_row(v)) if v["status"] != "void" else -1) for k, v in rows_s.items()}
assert [rows_s[k]["client_name"].lower() for k in order("client")] == sorted(rows_s[k]["client_name"].lower() for k in order("client")) and [rows_s[k]["due_date"] for k in order("due")] == sorted(rows_s[k]["due_date"] for k in order("due"))
assert [owed_[k] for k in order("owed")] == sorted((owed_[k] for k in order("owed")), reverse=True) and 'sort=owed" aria-current="true"' in get("/?f=all&sort=owed") and "f=paid&sort=owed" in get("/?f=all&sort=owed")
print("REMIND ALL + SORT TESTS PASSED")

# --- the rest of the review ---
st_ = get("/settings"); secs_ = list(A.SETTINGS_SECTIONS)
assert re.findall(r'<a href="#(\w+)">', st_.split("side-nav")[1].split("</nav>")[0]) == secs_ and all(f'id="{s_}" data-section="{s_}"' in st_ for s_ in secs_)
assert not re.search(r'<section class="card"(?! id="\w+" data-section| data-section)', st_)                          # every card belongs to a section
assert post("/settings", dict(base, section="payments")).headers["Location"].endswith("/settings#payments") and post("/settings", dict(base, section="//evil.example")).headers["Location"].endswith("/settings") and post("/settings", base).headers["Location"].endswith("/settings")
js_ = open(os.path.join(sd_, "app.js")).read(); css = open(os.path.join(sd_, "style.css")).read(); assert js_.index("Settings: one section at a time") < js_.index("// Form errors") and "'invalid'" in js_
assert not re.search(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b(?!-)", css.split("* { box-sizing: border-box; }")[1])     # colors come from the list at the top
assert "font-size: 1rem; line-height" in css and not re.search(r"font-size: (?!12px)\d+px", css)                            # all text follows the reader's size (12px: print)
assert not re.search(r"\((?:max|min)-width: \d+px\)", css) and "border-left" not in re.search(r"\.howto, \.notes \{[^}]*", css)[0] and ".card table.list { border: 0;" in css
used_ = set(re.findall(r"var\((--[\w-]+)", css)) - {"--accent", "--accent-strong"}; assert used_ <= set(re.findall(r"(--[\w-]+):", css.split("* { box-sizing")[0])), used_
assert "Each plan" not in get("/billing") and "or that were shared with them" in get("/users") and "incl." not in get("/users") and 'data-label="In"' not in get("/reports") and "phone-only" in get("/clients")
nb_ = ad_c.get("/billing").get_data(as_text=True); assert nb_.split("<main")[1].count("New recurring billing") == 1 and "Run billing check" not in nb_
for pg_, words_ in ((f"/invoices/{E2_}", "Recording…"), ("/settings", "Saving…")): assert f'data-busy="{words_}"' in get(pg_)
assert "dataset.busy" in js_ and 'class="hint sees"' in get("/invoices/new")
nf_ = anon.get("/i/broken"); assert nf_.status_code == 404 and "We can't find that invoice" in txt(nf_.get_data(as_text=True)) and "mailto:" in nf_.get_data(as_text=True) and "Not found" in c.get("/i/broken").get_data(as_text=True)
with A.app.test_request_context():
    rd_ = A.report_data(A.today() - _dt.timedelta(days=400), A.today() + _dt.timedelta(days=400)); assert rd_["tax_net"] == sum(c_ - k_ for _, _, c_, k_ in rd_["taxes"])
rp_ = get(f"/reports?from={(A.today() - _dt.timedelta(days=400)).isoformat()}&to={(A.today() + _dt.timedelta(days=400)).isoformat()}"); assert f"after credits</span><strong>{A.money(rd_['tax_net'])}</strong>" in rp_
with A.app.app_context(): A.save_settings({"card_cost": "0"})
print("REVIEW FIXES TESTS PASSED")

# --- client addresses: fields that follow the country, and nothing already saved changes by itself ---
def client_row(name):
    with A.app.app_context(): r_ = A.q("SELECT * FROM clients WHERE name=?", (name,), one=True); return dict(r_) if r_ else None
def fields_in(h_):
    """What a browser would send back from the address part of this page, untouched."""
    box_ = h_.split('data-address="addr"')[1].split("address-formats")[0]; out_ = {}
    for m_ in re.finditer(r'<select name="(addr_\w+)".*?</select>', box_, re.S):
        sel_ = re.search(r'<option value="([^"]*)" selected', m_[0]); out_[m_[1]] = _html.unescape(sel_[1]) if sel_ else ""
    for m_ in re.finditer(r'<input name="(addr_\w+)"[^>]*? value="([^"]*)"', box_): out_[m_[1]] = _html.unescape(m_[2])
    return out_
import html as _html
CA_ = {"addr_country": "CA", "addr_line1": "1 King St W", "addr_line2": "Unit 2", "addr_city": "Toronto", "addr_region": "ON", "addr_postal": "m5h1a1"}
h_ = get("/clients"); assert 'name="addr_country"' in h_ and "Province or territory" in h_ and h_.count('<option value="ON"') == 1 and 'name="address"' not in h_
assert re.findall(r'data-f="(\w+)"', h_) == ["line1", "line2", "city", "region", "postal"] and "Canada" in h_.split("addr_country")[2][:200]
post("/clients", dict(CA_, name="Addy Ca", email="addy@x.ca")); r_ = client_row("Addy Ca")
assert r_["address"] == "1 King St W\nUnit 2\nToronto, ON M5H 1A1" and json.loads(r_["address_parts"])["region"] == "ON"
post("/clients", {"name": "Addy De", "addr_country": "DE", "addr_line1": "Invalidenstr. 1", "addr_postal": "10115", "addr_city": "Berlin", "addr_region": "ignored"})
assert client_row("Addy De")["address"] == "Invalidenstr. 1\n10115 Berlin\nGermany"
post("/clients", {"name": "Addy None", "addr_country": "US"}); assert (client_row("Addy None")["address"], client_row("Addy None")["address_parts"]) == ("", None)     # only a country: no address
# a mistake: nothing saved, everything typed stays, the message points at the field
h_ = post("/clients", dict(CA_, name="Addy Bad", email="bad@x.ca", addr_postal="12345"), code=400).get_data(as_text=True)
assert client_row("Addy Bad") is None and "look right for Canada" in h_ and 'href="#addr_postal"' in h_ and 'value="Addy Bad"' in h_ and fields_in(h_)["addr_postal"] == "12345" and fields_in(h_)["addr_city"] == "Toronto" and fields_in(h_)["addr_region"] == "ON"
assert "pick one from the list" in post("/clients", {"name": "Addy X", "addr_country": "ZZ", "addr_city": "Y"}, code=400).get_data(as_text=True)
# editing: the fields come back, another country changes them
cid_ = client_row("Addy Ca")["id"]; h_ = get(f"/clients/{cid_}/edit"); assert fields_in(h_) == dict(CA_, addr_postal="M5H 1A1")
post(f"/clients/{cid_}/edit", dict({"name": "Addy Ca"}, addr_country="GB", addr_line1="10 Downing St", addr_city="London", addr_postal="sw1a2aa")); assert client_row("Addy Ca")["address"] == "10 Downing St\nLondon\nSW1A 2AA\nUnited Kingdom"
h_ = get(f"/clients/{cid_}/edit"); assert "Postcode" in h_ and "Town or city" in h_ and re.findall(r'data-f="(\w+)" +>', h_) == ["line1", "line2", "city", "postal"] and fields_in(h_)["addr_country"] == "GB"
post(f"/clients/{cid_}/edit", dict(CA_, name="Addy Ca"))
# addresses saved as one text: shown in the fields, and never rewritten unless someone changes them
for k_, text_ in enumerate(("219 Dufferin St, Unit 206B\nToronto, ON M6V 0B2", "Some place\nwith  odd,, lines\nand more", "1 King St W, Toronto, ON  m5h 1a1", "c/o Ann\nPO Box 7\n75001 Paris\nFrance", "X" * 250 + "\n" + "Y" * 250, "Tom & \"Jerry's\" <b>\nToronto")):
    with A.app.app_context(): A.x("INSERT INTO clients(name,email,address,created_at,updated_at) VALUES(?,?,?,?,?)", (f"Old {k_}", "o@x.ca", text_, A.now_iso(), A.now_iso()))
    oid_ = client_row(f"Old {k_}")["id"]; f_ = fields_in(get(f"/clients/{oid_}/edit")); assert f_["addr_line1"]
    post(f"/clients/{oid_}/edit", dict(f_, name=f"Old {k_}", email="new@x.ca")); r_ = client_row(f"Old {k_}"); assert (r_["address"], r_["address_parts"], r_["email"]) == (text_, None, "new@x.ca"), text_
    # on a new invoice for them too, and on editing it
    f_ = fields_in(get(f"/invoices/new?client_id={oid_}")); i_ = ship_invoice(items=(("S", "1", "10", "1"),), **dict(f_, ship_form="", client_name=f"Old {k_}", client_address="")); assert row(i_)["client_address"] == text_
    f_ = fields_in(get(f"/invoices/{i_}/edit")); sedit(i_, ship_form="", client_name=f"Old {k_}", **f_); assert row(i_)["client_address"] == text_
    sedit(i_, ship_form="", client_name=f"Old {k_}", **dict(f_, addr_city="Ottawa")); assert "Ottawa" in row(i_)["client_address"] and row(i_)["client_address"] != text_ and ("XXXX" not in text_ or "X" * 250 in row(i_)["client_address"] and "Y" * 250 in row(i_)["client_address"])   # nothing is cut off
# on invoices: typed there, saved with the new client, copied, printed
i_ = ship_invoice(items=(("S", "1", "10", "1"),), **dict(CA_, ship_form="", client_name="Addy New", save_client="1", client_address="")); assert row(i_)["client_address"] == "1 King St W\nUnit 2\nToronto, ON M5H 1A1" == client_row("Addy New")["address"] and client_row("Addy New")["address_parts"]
post(f"/invoices/{i_}/status", {"action": "sent"}); assert "1 King St W" in page_of(i_) and "Canada" not in page_of(i_).split("bill-to")[1][:400] and pdf_of(f"/i/{row(i_)['token']}/pdf", anon)[0]["bill_to"][1] == row(i_)["client_address"]
cp_ = int(post(f"/invoices/{i_}/duplicate", {}).headers["Location"].split("/")[-2]); assert row(cp_)["client_address"] == row(i_)["client_address"] and row(cp_)["client_address_parts"] == row(i_)["client_address_parts"]
h_ = ship_invoice(code=400, items=(("S", "1", "10", "1"),), **dict(CA_, addr_postal="nope", ship_form="", client_name="Addy New")); assert 'href="#addr_postal"' in h_ and re.search(r'class="plain-more address-fold" open', h_) and fields_in(h_)["addr_postal"] == "nope"
cm_ = json.loads(re.search(r'id="clients-data"[^>]*>(.*?)</script>', get("/invoices/new"), re.S)[1]); assert cm_["Addy De"]["parts"] == {"country": "DE", "line1": "Invalidenstr. 1", "city": "Berlin", "postal": "10115"} and cm_["Old 0"]["parts"]["city"] == "Toronto"
i_ = ship_invoice(items=(("S", "1", "10", "1"),), ship_form="", client_address="Plain text\nstill works"); assert row(i_)["client_address"] == "Plain text\nstill works"     # an older form, without the fields
# recurring billing prints the client's text; a database from before gets the columns
B2_ = int(post("/billing/new", {"client_id": str(client_row("Addy De")["id"]), "start_date": A.today().replace(day=1).isoformat(), "tax_name": "HST", "tax_rate": "13", "item_desc": ["Ads"], "item_qty": ["1"], "item_price": ["20"], "item_taxable": ["1"]}).headers["Location"].split("/")[-1])
with A.app.app_context(): assert A.q("SELECT client_address FROM invoices WHERE recurring_id=?", (B2_,), one=True)["client_address"] == "Invalidenstr. 1\n10115 Berlin\nGermany"
post(f"/billing/{B2_}/status", {"action": "stop"})
with A.app.app_context(): before_ = [(r_["name"], r_["address"]) for r_ in A.q("SELECT * FROM clients ORDER BY id")]; A.x("ALTER TABLE clients DROP COLUMN address_parts"); A.x("ALTER TABLE invoices DROP COLUMN client_address_parts")
A.bootstrap(); A.bootstrap()
with A.app.app_context(): assert [(r_["name"], r_["address"]) for r_ in A.q("SELECT * FROM clients ORDER BY id")] == before_ and {r_["address_parts"] for r_ in A.q("SELECT * FROM clients")} == {None}
assert fields_in(get(f"/clients/{client_row('Addy De')['id']}/edit"))["addr_country"] == "DE"
print("ADDRESS TESTS PASSED")

# --- Ship to: the same fields, the client's address or a different one ---
def ship_fields_in(h_):
    box_ = h_.split('class="ship-to-fields"')[1].split("</fieldset>")[0]; out_ = {}
    for m_ in re.finditer(r'<select name="(ship_addr_\w+)".*?</select>', box_, re.S):
        sel_ = re.search(r'<option value="([^"]*)" selected', m_[0]); out_[m_[1]] = _html.unescape(sel_[1]) if sel_ else ""
    for m_ in re.finditer(r'<input name="(ship_addr_\w+)"[^>]*? value="([^"]*)"', box_): out_[m_[1]] = _html.unescape(m_[2])
    return out_
where_ = lambda h_: re.search(r'name="ship_where" value="(\w+)" checked', h_)[1]
h_ = get("/invoices/new"); assert where_(h_) == "client" and 'class="ship-to-fields" hidden' in h_ and h_.count("address-formats") == 1 and 'name="ship_to"' not in h_ and h_.count('id="addr_postal"') == h_.count('id="ship_addr_postal"') == 1
SH_ = {"ship_where": "other", "ship_addr_name": "Ken Ito", "ship_addr_country": "US", "ship_addr_line1": "350 5th Ave", "ship_addr_city": "New York", "ship_addr_region": "NY", "ship_addr_postal": "10118"}
W1_ = ship_invoice(**dict(on, **SH_)); assert row(W1_)["ship_to"] == "Ken Ito\n350 5th Ave\nNew York, NY 10118\nUnited States" and json.loads(row(W1_)["ship_to_parts"])["name"] == "Ken Ito"
assert row(W1_)["client_address"] == "1 King St\nToronto"                                                         # the client's own address is untouched
post(f"/invoices/{W1_}/status", {"action": "sent"}); assert "Ken Ito" in page_of(W1_) and "350 5th Ave" in page_of(W1_) and "Ken Ito\n350 5th Ave" in str(pdf_of(f"/i/{row(W1_)['token']}/pdf", anon)[0]["other"]).replace("\\n", "\n")
h_ = get(f"/invoices/{W1_}/edit"); assert where_(h_) == "other" and 'class="ship-to-fields" >' in h_ and "ZIP code" in h_.split("ship-to-fields")[1] and ship_fields_in(h_) == {k_: v_ for k_, v_ in SH_.items() if k_ != "ship_where"} | {"ship_addr_line2": ""}
same_ = dict(on, ship_where="other", **ship_fields_in(h_)); sedit(W1_, **same_); assert row(W1_)["ship_to"].startswith("Ken Ito\n350 5th Ave")
cp_ = int(post(f"/invoices/{W1_}/duplicate", {}).headers["Location"].split("/")[-2]); assert row(cp_)["ship_to"] == row(W1_)["ship_to"] and row(cp_)["ship_to_parts"] == row(W1_)["ship_to_parts"] and where_(get(f"/invoices/{cp_}/edit")) == "other"
sedit(W1_, **dict(same_, ship_where="client")); assert (row(W1_)["ship_to"], row(W1_)["ship_to_parts"]) == ("", None) and where_(get(f"/invoices/{W1_}/edit")) == "client" and "Ken Ito" not in page_of(W1_)
# mistakes: said next to the field, everything typed stays
for bad_, field_, words_ in (({"ship_addr_postal": "M5H 1A1"}, "ship_addr_postal", "Ship to: Postal code: M5H 1A1 doesn"), ({"ship_addr_region": "Ontario"}, "ship_addr_region", "Ship to: State: pick one"), ({"ship_addr_country": "ZZ"}, "ship_addr_country", "Ship to: Country: pick one"),
                             ({"ship_addr_line1": "", "ship_addr_city": "", "ship_addr_region": "", "ship_addr_postal": ""}, "ship_addr_line1", "Ship to: enter the address")):
    h_ = ship_invoice(code=400, **dict(on, **dict(SH_, **bad_))); assert words_ in h_ and f'href="#{field_}"' in h_ and where_(h_) == "other" and ship_fields_in(h_)["ship_addr_name"] == "Ken Ito", bad_
assert 'href="#ship_cost"' in ship_invoice(code=400, **dict(on, **dict(SH_, ship_cost="lots")))                   # its own errors still point at their field
# the other choice, or no shipping: what's in the hidden fields doesn't matter
i_ = ship_invoice(**dict(on, **dict(SH_, ship_where="client", ship_addr_postal="nonsense"))); assert row(i_)["ship_to"] == ""
i_ = ship_invoice(**dict(SH_, ship_addr_postal="nonsense")); assert row(i_)["ship"] == 0 and row(i_)["ship_to"] == ""
# saved as one text before: shown in the fields, never rewritten by itself
for text_ in ("<b>9 Queen</b>\nOttawa", "Bob Lee\n9 Queen St\nOttawa, ON K1A 0B1", "Odd  text,, here", "Z" * 400):
    i_ = ship_invoice(**dict(on, ship_to=text_)); assert row(i_)["ship_to"] == text_ and row(i_)["ship_to_parts"] is None
    h_ = get(f"/invoices/{i_}/edit"); assert where_(h_) == "other"; f_ = ship_fields_in(h_); sedit(i_, **dict(on, ship_where="other", **f_)); assert row(i_)["ship_to"] == text_
    sedit(i_, **dict(on, ship_where="other", **dict(f_, ship_addr_name="Ann"))); assert row(i_)["ship_to"].startswith("Ann\n") and row(i_)["ship_to_parts"]
sedit(i_, ship_form=""); assert row(i_)["ship_to"].startswith("Ann\n") and row(i_)["ship_to_parts"]                 # an edit without the section keeps it
with A.app.app_context(): A.x("ALTER TABLE invoices DROP COLUMN ship_to_parts")
A.bootstrap(); A.bootstrap(); assert where_(get(f"/invoices/{i_}/edit")) == "other" and "Tax, card cost and e-Transfer" in get("/invoices/new").split('id="shipping"')[1][:120000]
print("SHIP TO TESTS PASSED")

# --- a saved client's name on an invoice: details fill in when you leave the field, never while you type ---
js_ = open(os.path.join(sd_, "app.js")).read(); pk_ = js_.split("function initClientPicker")[1].split("// Read a JSON reply")[0]
assert "addEventListener('change', settle)" in pk_ and "settle()" not in pk_.split("addEventListener('input'")[1].split("\n")[0] and "if (f.empty(f.get())) f.set(f.of(match))" in pk_
assert "data-new" in re.search(r'<input name="client_name"[^>]*>', get("/invoices/new"), re.S)[0] and "data-new" not in re.search(r'<input name="client_name"[^>]*>', get(f"/invoices/{i_}/edit"), re.S)[0]
print("CLIENT NAME TESTS PASSED")

# --- Preview: what the client gets, from the form or a saved invoice; looking never saves, sends or opens anything ---
def whole_db():
    with A.app.app_context(): return {t_: [tuple(r_) for r_ in A.q(f"SELECT * FROM {t_}")] for t_ in ("invoices", "items", "events", "clients", "settings", "recurring", "recurring_items", "payments", "catalog")}
PV_ = {"client_name": "Preview Person", "client_email": "pp@x.ca", "issue_date": A.today().isoformat(), "due_date": (A.today() + _dt.timedelta(days=14)).isoformat(), "tax_name": "HST", "tax_rate": "13", "card_cost": "3",
       "item_desc": ["Sleeve"], "item_qty": ["1"], "item_price": ["100"], "item_taxable": ["1"], "save_client": "1"}
with A.app.app_context(): A.save_settings({"smtp_host": "smtp.example.com", "smtp_from": "team@flamewise.ca", "attach_pdf": "1", "helcim_fee": "0", "etransfer_enabled": "1"})
was_ = whole_db(); j_ = json.loads(post("/invoices/preview", PV_, code=200).get_data()); assert whole_db() == was_
assert j_["total"] == "$116.39" and j_["email"]["to"] == "pp@x.ca" and j_["number"] in j_["email"]["subject"] and j_["email"]["file"] == f"Invoice {j_['number']}.pdf" and "$116.39" in j_["email"]["html"] and "$113.00" in j_["page"]
for h_ in (j_["page"], j_["email"]["html"]): assert h_.count('<base target="_blank">') == 1 and "Preview Person" in h_ and "being updated" not in h_ and "this is what your client sees" not in h_
r_ = post("/invoices/preview?as=pdf", PV_, code=200); assert r_.mimetype == "application/pdf" and r_.data[:4] == b"%PDF" and whole_db() == was_
j2_ = json.loads(post("/invoices/preview", dict(PV_, client_name="", item_price=["abc"]), code=400).get_data()); assert any("Client name" in e for e in j2_["errors"]) and any("Line 1" in e for e in j2_["errors"]) and whole_db() == was_
i_ = int(post("/invoices/new", PV_).headers["Location"].split("/")[-1]); assert row(i_)["number"] == j_["number"] and row(i_)["status"] == "draft" and row(i_)["total_cents"] == 11639      # the number it showed
was_ = whole_db(); j_ = json.loads(get(f"/invoices/{i_}/preview?to=other@x.ca")); assert j_["email"]["to"] == "other@x.ca" and "being updated" not in j_["page"] and whole_db() == was_ and row(i_)["status"] == "draft"
j_ = json.loads(post(f"/invoices/{i_}/preview", dict(PV_, item_price=["200"]), code=200).get_data()); assert j_["total"] == "$232.78" and whole_db() == was_
assert get(f"/invoices/{i_}").count("data-preview=") == 1 and "Email without a preview" in get(f"/invoices/{i_}") and 'form="send-form"' in get(f"/invoices/{i_}")
post(f"/invoices/{i_}/status", {"action": "sent"}); payit(i_, "20", "Cash"); was_ = whole_db()
j_ = json.loads(post(f"/invoices/{i_}/preview", dict(PV_, item_price=["150"]), code=200).get_data()); assert j_["total"] == "$174.59" and "$154.59" in j_["page"] and whole_db() == was_       # a payment counts
with A.app.app_context(): A.x("UPDATE invoices SET due_date=? WHERE id=?", ((A.today() - _dt.timedelta(days=5)).isoformat(), i_))
j_ = json.loads(get(f"/invoices/{i_}/preview?kind=overdue")); assert j_["email"]["subject"] != json.loads(get(f"/invoices/{i_}/preview"))["email"]["subject"] and "kind=overdue" in get(f"/invoices/{i_}")
assert other.get(f"/invoices/{i_}/preview").status_code == 403 and anon.get(f"/invoices/{i_}/preview").status_code == 302 and c.post("/invoices/preview", data=PV_).status_code == 400
i_ = ship_invoice(ship_form=""); post(f"/invoices/{i_}/status", {"action": "void"}); assert "errors" in json.loads(post(f"/invoices/{i_}/preview", PV_, code=400).get_data())
with A.app.app_context(): A.save_settings({"smtp_host": ""})
assert "email" not in json.loads(post("/invoices/preview", PV_, code=200).get_data())
with A.app.test_request_context():                                                  # inside: this connection alone sees it; an error leaves nothing either
    n_ = A.q("SELECT COUNT(*) n FROM invoices", one=True)["n"]
    try:
        with A.never_saved():
            A.x("DELETE FROM invoices"); assert A.q("SELECT COUNT(*) n FROM invoices", one=True)["n"] == 0; raise ValueError
    except ValueError: pass
    assert A.q("SELECT COUNT(*) n FROM invoices", one=True)["n"] == n_
    nn_ = A.settings()["next_number"]
    with A.never_saved(): A.x("UPDATE settings SET value='99999' WHERE key='next_number'"); assert A.settings()["next_number"] == "99999"
    assert A.settings()["next_number"] == nn_
# a draft whose due date went by shows as it would once sent; a number that's taken is refused, in the preview too
i_ = ship_invoice(ship_form="", due_date=(A.today() - _dt.timedelta(days=3)).isoformat()); assert "Was due" in json.loads(get(f"/invoices/{i_}/preview"))["page"]
dup_ = dict(PV_, number=row(S1)["number"]); assert "is already used" in post(f"/invoices/{i_}/edit", dup_, code=400).get_data(as_text=True) and any("is already used" in e for e in json.loads(post(f"/invoices/{i_}/preview", dup_, code=400).get_data())["errors"])
i_ = ship_invoice(ship_form=""); post(f"/invoices/{i_}/delete", {})                                   # and the database isn't left locked
print("PREVIEW TESTS PASSED")

# --- Recurring billing: how often, and billing periods that went by ---
TD_ = _dt.date(2026, 12, 1); real_today_ = A.today; A.today = lambda: TD_
with A.app.app_context():
    A.save_settings({"smtp_host": "smtp.example.com", "smtp_from": "team@flamewise.ca", "card_cost": "3", "etransfer_discount": "0", "default_due_days": "14"})
    cw_ = A.x("INSERT INTO clients(name,email,phone,address,created_at,updated_at) VALUES('Weekly O''Brien','wk@x.ca','','',?,?)", (A.now_iso(), A.now_iso()))
    cn_ = A.x("INSERT INTO clients(name,email,phone,address,created_at,updated_at) VALUES('No Email Nora','','','',?,?)", (A.now_iso(), A.now_iso()))
WK_ = {"client_id": str(cw_), "repeat": "1w", "start_date": "2026-10-01", "tax_name": "HST", "tax_rate": "13", "item_desc": ["Ads"], "item_qty": ["1"], "item_price": ["100"], "item_taxable": ["1"], "card_cost": "3"}
def periods(**kw): return json.loads(get("/billing/periods?" + "&".join(f"{k_}={v_}" for k_, v_ in kw.items())))
p_ = periods(start="2026-10-01", repeat="1w"); assert (p_["started"], p_["over"], len(p_["periods"]), p_["current"], p_["next"], p_["due"]) == (9, 8, 9, "Nov 26 – Dec 2, 2026", "Dec 3, 2026", "Dec 15, 2026") and p_["first"][0] == "Oct 1 – Oct 7, 2026"
p_ = periods(start="2026-10-01", repeat="1w", stop="2026-10-31"); assert (p_["started"], p_["over"], p_["current"], p_["next"]) == (5, 5, "", "")
p_ = periods(start="2026-12-01", repeat="1w"); assert (p_["started"], p_["over"]) == (1, 0)
p_ = periods(start="2026-12-05", repeat="1m"); assert (p_["started"], p_["over"]) == (0, 0)
for bad_ in (dict(start="", repeat="1w"), dict(start="2026-10-01", repeat="9x"), dict(start="1200-10-01", repeat="1w"), dict(start="9999-12-31", repeat="1y"), dict(start="2026-10-01", repeat="1w", stop="2026-09-01")): assert periods(**bad_) == {"ok": False}
def made_by(rid):
    with A.app.app_context(): return [dict(r_) for r_ in A.q("SELECT * FROM invoices WHERE recurring_id=? ORDER BY period_start", (rid,))]
def plan_row(rid):
    with A.app.app_context(): return dict(A.q("SELECT * FROM recurring WHERE id=?", (rid,), one=True))
def new_plan(**kw): return int(post("/billing/new", dict(WK_, **kw)).headers["Location"].split("?")[0].split("/")[-1])
kicked = []; A._kick = kicked.append; mails_ = []
# drafts: nothing is emailed, each has its own period, none is late, and the next one goes out by itself
with mock.patch.object(A, "send_email", lambda to, subject, *a, **k: mails_.append((to, subject))):
    R1_ = new_plan(past="draft"); v_ = made_by(R1_); assert len(v_) == 9 and {x_["status"] for x_ in v_} == {"draft"} and not mails_ and not kicked
    assert [x_["issue_date"] for x_ in v_] == [x_["period_start"] for x_ in v_] == [(_dt.date(2026, 10, 1) + _dt.timedelta(weeks=k_)).isoformat() for k_ in range(9)] and {x_["due_date"] for x_ in v_} == {"2026-12-15"}
    assert {x_["total_cents"] for x_ in v_} == {11639} and offer_of(v_[0]["id"]) == (339, 11300) and (plan_row(R1_)["next_period_start"], plan_row(R1_)["status"], plan_row(R1_)["repeat"]) == ("2026-12-03", "active", "1w")
    with A.app.app_context(): assert A.q("SELECT description FROM items WHERE invoice_id=?", (v_[1]["id"],), one=True)["description"] == "Ads (Oct 8 – Oct 14, 2026)"
    assert "Created as a draft by recurring billing (Oct 1 – Oct 7, 2026)" in events(v_[0]["id"])
    h_ = get(f"/billing/{R1_}"); assert "check and send 9 drafts" in h_ and "Email all 9" in h_ and "$1,047.51" in h_ and "Every week, Thursday to Wednesday" in h_ and "Oct 8 – Oct 14, 2026" in h_ and h_.count("data-preview=") == 9
    assert "O\\u0027Brien" in h_ and "O&#39;Brien? No more" not in h_                                         # the question is asked even with an apostrophe in the name
    with A.app.test_request_context(): assert A.run_billing(TD_) == []
    with A.app.test_request_context(): m_ = A.run_billing(_dt.date(2026, 12, 3)); assert len(m_) == 1 and len(mails_) == 1 and row(m_[0])["status"] == "sent" and row(m_[0])["due_date"] == "2026-12-17"
    assert "Every week, Thursday to Wednesday" in get("/billing")
    # email them together: once each, one that fails is a draft again
    post(f"/billing/{R1_}/email-drafts", {}); post(f"/billing/{R1_}/email-drafts", {}); assert len(kicked) == 2; mails_.clear()
    with A.app.test_request_context(): kicked[0](); kicked[1]()
    assert len(mails_) == 9 and len({s_ for _, s_ in mails_}) == 9 and {t_ for t_, _ in mails_} == {"wk@x.ca"} and {x_["status"] for x_ in made_by(R1_)} == {"sent"} and any(e.startswith("Emailed to wk@x.ca by") for e in events(v_[0]["id"]))
    assert "Email all" not in get(f"/billing/{R1_}"); post(f"/billing/{R1_}/email-drafts", {}); assert len(kicked) == 2
    # someone else sent it meanwhile: not emailed a second time
    i_ = ship_invoice(ship_form=""); real_state_ = A.state; mails_.clear()
    def meanwhile_(inv): r__ = real_state_(inv); A.x("UPDATE invoices SET status='sent' WHERE id=?", (inv["id"],)); return r__
    with A.app.test_request_context(), mock.patch.object(A, "state", meanwhile_): assert A.send_drafts([i_], "V") == [] and not mails_
    # emailed at once
    kicked.clear(); mails_.clear(); r_ = post("/billing/new", dict(WK_, past="email", stop_after="2026-10-31")); assert "sending=5" in r_.headers["Location"]; R2_ = int(r_.headers["Location"].split("?")[0].split("/")[-1])
    assert len(made_by(R2_)) == 5 and plan_row(R2_)["status"] == "ended" and "Emailing 5 invoices" in get(r_.headers["Location"])
    with A.app.test_request_context(): kicked[0]()
    assert len(mails_) == 5 and {x_["status"] for x_ in made_by(R2_)} == {"sent"}
    # marked sent, not emailed; dated today
    mails_.clear(); R3_ = new_plan(past="sent", past_dates="today", stop_after="2026-10-31"); assert {(x_["status"], x_["issue_date"], x_["due_date"]) for x_ in made_by(R3_)} == {("sent", "2026-12-01", "2026-12-15")} and len(made_by(R3_)) == 5 and not mails_
    assert "Created and marked sent, not emailed, by recurring billing (Oct 1 – Oct 7, 2026)" in events(made_by(R3_)[0]["id"])
    # skipped (or a form from before): as always, it starts with the current period
    for kw_ in ({"past": "skip"}, {}, {"past": "odd"}):
        mails_.clear(); R4_ = new_plan(**kw_); assert [x_["period_start"] for x_ in made_by(R4_)] == ["2026-11-26"] and len(mails_) == 1 and plan_row(R4_)["next_period_start"] == "2026-12-03"; post(f"/billing/{R4_}/status", {"action": "stop"})
    mails_.clear(); R5_ = new_plan(past="draft", start_date="2026-11-28"); assert [x_["status"] for x_ in made_by(R5_)] == ["sent"] and len(mails_) == 1                  # nothing went by: the usual way
    post(f"/billing/{R5_}/status", {"action": "stop"})
    # other lengths
    for rep_, n_ in (("2w", 5), ("4w", 3), ("1m", 3), ("3m", 1), ("1y", 1)):
        R6_ = new_plan(repeat=rep_, past="draft"); assert len(made_by(R6_)) == n_, rep_; post(f"/billing/{R6_}/status", {"action": "stop"})
    post(f"/billing/{R6_}/status", {"action": "resume"}); assert plan_row(R6_)["status"] == "ended"
with mock.patch.object(A, "send_email", side_effect=OSError("mailbox full")):
    kicked.clear(); R7_ = new_plan(past="email", stop_after="2026-10-14")
    with A.app.test_request_context(): assert kicked[0]() == []
    assert {x_["status"] for x_ in made_by(R7_)} == {"draft"} and {x_["sent_at"] for x_ in made_by(R7_)} == {None} and any("failed: mailbox full" in e for e in events(made_by(R7_)[0]["id"]))
# mistakes
was_ = whole_db()
for kw_, words_, field_ in (({"past": "skip", "stop_after": "2026-10-31"}, "that date has passed", "stop_after"), ({"past": "draft", "start_date": "2020-01-01"}, "invoices at once", "start_date"), ({"repeat": "2d"}, "How often", "repeat"),
                            ({"past": "email", "client_id": str(cn_)}, "has no email on the client list", "past"), ({"start_date": "0001-01-01"}, "First billing date", "start_date"), ({"stop_after": "2026-09-01"}, "after the first billing date", "stop_after")):
    h_ = post("/billing/new", dict(WK_, **kw_), code=400).get_data(as_text=True); assert words_ in h_ and f'href="#{field_}"' in h_, kw_
with A.app.app_context(): A.save_settings({"smtp_host": ""})
assert "email sending isn" in post("/billing/new", dict(WK_, past="email"), code=400).get_data(as_text=True) and "(email sending isn't set up)" in get("/billing/new")
with A.app.app_context(): A.save_settings({"smtp_host": "smtp.example.com"})
# the preview of the form: its first invoice, nothing saved
was_ = whole_db(); j_ = json.loads(post("/billing/preview", dict(WK_, past="draft"), code=200).get_data()); assert "Ads (Oct 1 – Oct 7, 2026)" in j_["page"] and j_["total"] == "$116.39" and whole_db() == was_
j_ = json.loads(post("/billing/preview", dict(WK_, past="skip"), code=200).get_data()); assert "Nov 26 – Dec 2, 2026" in j_["page"]
assert post("/billing/preview?as=pdf", WK_, code=200).data[:4] == b"%PDF" and "errors" in json.loads(post("/billing/preview", dict(WK_, client_id=""), code=400).get_data()) and whole_db() == was_
j_ = json.loads(post(f"/billing/preview?rid={R1_}", {k_: v_ for k_, v_ in WK_.items() if k_ not in ("start_date", "repeat")}, code=200).get_data()); assert "Dec 10 – Dec 16, 2026" in j_["page"] and whole_db() == was_    # editing: the next one
assert other.post(f"/billing/preview?rid={R1_}", data=dict(WK_, _csrf=csrf(other.get("/").get_data(as_text=True)))).status_code == 403
# editing: fixed once there are invoices; before that the schedule can change, and saving without a change never bills again
post(f"/billing/{R1_}/edit", dict(WK_, repeat="1m", start_date="2026-01-01", past="draft", item_price=["120"])); assert (plan_row(R1_)["repeat"], plan_row(R1_)["start_date"], len(made_by(R1_))) == ("1w", "2026-10-01", 10)
R8_ = new_plan(start_date="2027-02-01"); assert not made_by(R8_); post(f"/billing/{R8_}/edit", dict(WK_, start_date="2026-11-01", repeat="2w", past="draft")); assert len(made_by(R8_)) == 3 and plan_row(R8_)["next_period_start"] == "2026-12-13"
for x_ in made_by(R8_): post(f"/invoices/{x_['id']}/delete", {})
post(f"/billing/{R8_}/edit", dict(WK_, start_date="2026-11-01", repeat="2w", past="draft", notes="Hi")); assert not made_by(R8_) and plan_row(R8_)["next_period_start"] == "2026-12-13"
# pausing skips what goes by, in weeks too; an owner without rights can't email someone else's drafts
post(f"/billing/{R1_}/status", {"action": "pause"}); A.today = lambda: _dt.date(2026, 12, 30)
with mock.patch.object(A, "send_email", lambda *a, **k: None): post(f"/billing/{R1_}/status", {"action": "resume"}); assert [x_["period_start"] for x_ in made_by(R1_)][-2:] == ["2026-12-03", "2026-12-24"] and plan_row(R1_)["next_period_start"] == "2026-12-31"
assert other.post(f"/billing/{R1_}/email-drafts", data={"_csrf": csrf(other.get("/").get_data(as_text=True))}).status_code == 403
# created late (the app was off): due counts from the day it's made
with A.app.test_request_context(), mock.patch.object(A, "send_email", lambda *a, **k: None): m_ = [i_ for i_ in A.run_billing(_dt.date(2027, 1, 20)) if row(i_)["recurring_id"] == R1_]
assert [row(i_)["due_date"] for i_ in m_] == ["2027-02-03"] * 3 and [row(i_)["issue_date"] for i_ in m_] == ["2026-12-31", "2027-01-07", "2027-01-14"]
# a database from before: every month, as it was
A.today = real_today_
with A.app.app_context(): A.x("ALTER TABLE recurring DROP COLUMN repeat"); A.x("ALTER TABLE items DROP COLUMN ship_base_cents"); A.x("ALTER TABLE invoices DROP COLUMN discount_base_cents"); A.x("ALTER TABLE invoices DROP COLUMN ship_base_cents")
A.bootstrap(); A.bootstrap(); assert plan_row(R1_)["repeat"] is None and "Every month, the 1st to the end of the month" in get(f"/billing/{R1_}") and get("/billing") and get(f"/invoices/{v_[0]['id']}/edit")
print("SCHEDULE TESTS PASSED")

# --- Card payments on or off for one invoice or recurring billing: what an e-Transfer costs never changes ---
with A.app.app_context(): A.save_settings({"card_cost": "3", "etransfer_discount": "0", "helcim_enabled": "1", "helcim_fee": "0", "helcim_default": "1", "etransfer_enabled": "1", "smtp_host": ""})
os.environ["HELCIM_API_TOKEN"] = "t"
CP_ = dict(items=(("A", "1", "100", "1"),), ship_form="")
def cp_invoice(sent=True, **f):
    i = ship_invoice(**dict(CP_, **f))
    if sent: post(f"/invoices/{i}/status", {"action": "sent"})
    return i
def switch(i, on, cl_=None): return (cl_ or c).post(f"/invoices/{i}/card", data={"_csrf": csrf((cl_ or c).get("/").get_data(as_text=True)), "on": on})
def start_(i):
    with mock.patch.object(A, "_helcim_initialize", lambda p_: (mock.Mock(status_code=200), {"checkoutToken": "ck" + os.urandom(4).hex(), "secretToken": "s"})): return anon.post(f"/i/{row(i)['token']}/helcim/start", json={})
def offers_card(i): h_ = page_of(i); return 'id="pay-card"' in h_
# on the form: ticked follows Settings, unticked has no card cost, everywhere the client looks
assert re.search(r'id="card_payments"[^>]*checked', get("/invoices/new")) and "how can they pay" in get("/invoices/new")
on_, off_ = cp_invoice(card_form="1", card_payments="1", card_cost="3"), cp_invoice(card_form="1", card_cost="3")
assert (row(on_)["total_cents"], row(on_)["card_payments"], offer_of(on_)) == (11639, 1, (339, 11300)) and (row(off_)["total_cents"], row(off_)["card_payments"], row(off_)["card_cost"], offer_of(off_)) == (11300, 0, "0", (0, 11300))
assert offers_card(on_) and not offers_card(off_) and "helcim-pay/services" in page_of(on_) and "helcim" not in page_of(off_).lower().replace('data-', '') and "initHelcimPay();" not in page_of(off_)
assert start_(on_).status_code == 200 and start_(off_).status_code == 404 and "e-Transfer" in start_(off_).get_json()["error"]
pdf_txt = lambda i: str(pdf_of(f"/i/{row(i)['token']}/pdf", anon)[0])
assert "credit or debit card" in pdf_txt(on_) and "credit or debit card" not in pdf_txt(off_) and "credit or debit card" not in page_of(off_) and "or online" in get(f"/invoices/{on_}/email-preview") and "or online" not in get(f"/invoices/{off_}/email-preview")
assert "Send $113.00 to" in get(f"/invoices/{off_}/email-preview") and 'data-value="113.00"' in page_of(off_) and "Save" not in page_of(off_).split("pay-options")[1].split("</section>")[0]
# a form without the switch (an open tab from before): new ones follow Settings, editing keeps it
assert row(cp_invoice())["card_payments"] == 1
sedit(off_, **{"item_desc": ["A"], "item_qty": ["1"], "item_price": ["100"], "item_taxable": ["1"], "ship_form": "", "card_cost": "3"}); assert (row(off_)["card_payments"], row(off_)["total_cents"]) == (0, 11300)
ed_ = get(f"/invoices/{off_}/edit"); assert not re.search(r'id="card_payments"[^>]*checked', ed_) and 'id="card_cost" value="3"' in ed_ and 'data-off="0"' in ed_
one_ = {"item_desc": ["A"], "item_qty": ["1"], "item_price": ["100"], "item_taxable": ["1"], "ship_form": "", "card_form": "1"}
sedit(off_, **dict(one_, card_payments="1", card_cost="3")); assert (row(off_)["card_payments"], row(off_)["total_cents"]) == (1, 11639) and offers_card(off_) and any("Card payments turned on by" in e for e in events(off_))
sedit(off_, **dict(one_, card_cost="3")); assert (row(off_)["card_payments"], row(off_)["total_cents"]) == (0, 11300)
# the switch on the invoice page
i = cp_invoice(discount="10", **{"ship_form": "1", "ship": "1", "ship_cost": "20", "ship_taxable": "on"}); t_on, due_ = row(i)["total_cents"], offer_of(i)[1]; h_ = get(f"/invoices/{i}")
assert 'id="card-payments"' in h_ and "Turn off card payments" in h_ and f"the total becomes ${due_/100:,.2f}" in h_ and h_.split("<main")[1].split("</main>")[0].count('data-busy="Saving…">Turn') == 1
switch(i, "0"); assert (row(i)["total_cents"], row(i)["card_cost"], row(i)["status"], offer_of(i)) == (due_, "0", "sent", (0, due_)) and not offers_card(i) and any(f"turned off by" in e and "→" in e for e in events(i)) and "Card payments are off for this invoice" in get(f"/invoices/{i}")
was_ = money_of(i); n_ = len(events(i)); switch(i, "0"); assert money_of(i) == was_ and len(events(i)) == n_                          # pressed twice
assert f"Turned on, the total becomes ${t_on/100:,.2f}. By e-Transfer it stays ${due_/100:,.2f}" in get(f"/invoices/{i}")
switch(i, "1"); assert (row(i)["total_cents"], offer_of(i)[1], row(i)["card_cost_was"]) == (t_on, due_, None) and offers_card(i)
# it comes back with the card cost it had: its own, or none if it was made before there was one
i = cp_invoice(card_cost="5"); t_ = row(i)["total_cents"]; switch(i, "0"); assert 'id="card_cost" value="5"' in get(f"/invoices/{i}/edit"); switch(i, "1"); assert (row(i)["card_cost"], row(i)["total_cents"]) == ("5", t_)
i = cp_invoice(card_cost="5"); sedit(i, **dict(one_, card_cost="5")); assert row(i)["total_cents"] == 11300; switch(i, "1"); assert (row(i)["card_cost"], row(i)["total_cents"]) == ("5", t_)          # turned off on the form
i = cp_invoice(card_cost="3", etransfer_discount="2"); due_ = offer_of(i)[1]; switch(i, "0"); assert row(i)["etransfer_discount"] == "2" and offer_of(i)[1] == due_; switch(i, "1"); assert offer_of(i)[1] == due_      # the extra discount stays
i = cp_invoice(card_form="1")
with A.app.app_context(): A.save_settings({"helcim_fee": "1"})
switch(i, "1"); assert row(i)["total_cents"] == 11300 and offers_card(i)                                         # with Helcim's own fee on: never both
with A.app.app_context(): A.save_settings({"helcim_fee": "0"})
i = cp_invoice(card_cost="0", etransfer_discount="3"); switch(i, "0"); assert (row(i)["total_cents"], offer_of(i)) == (11300, (300, 11000)); switch(i, "1"); assert row(i)["total_cents"] == 11300
i = cp_invoice(card_form="1", sent=False); switch(i, "1"); assert (row(i)["total_cents"], row(i)["status"]) == (11639, "draft")                     # made without: Settings' card cost
# something was paid: only the button goes, amounts stay, and editing something else keeps them
i = cp_invoice(); payit(i, "50", "Cash"); was_ = (money_of(i), offer_of(i)); switch(i, "0"); assert (money_of(i), offer_of(i)) == was_ and not offers_card(i) and "the total becomes" not in get(f"/invoices/{i}")
assert 'data-off="3"' in get(f"/invoices/{i}/edit"); sedit(i, **dict(one_, notes="Hi")); assert money_of(i) == was_[0] and row(i)["card_cost"] == "3"; switch(i, "1"); assert money_of(i) == was_[0] and offers_card(i)
# a checkout that was already open still counts when it's paid
i = cp_invoice(); start_(i); ck_ = None
with A.app.app_context(): ck_ = A.q("SELECT * FROM helcim_sessions WHERE invoice_id=? ORDER BY id DESC", (i,), one=True)
switch(i, "0")
with mock.patch.object(A, "card_ready", lambda inv: (_ for _ in ()).throw(AssertionError("asked while confirming"))): r_ = anon.post(f"/i/{row(i)['token']}/helcim/confirm", json={"checkoutToken": ck_["checkout_token"], "eventMessage": "{}"})
assert r_.status_code != 404 and r_.is_json
# who may, and when there's nothing to switch
i = cp_invoice(); assert switch(i, "0", other).status_code == 403 and row(i)["card_payments"] == 1 and c.post(f"/invoices/{i}/card", data={"on": "0"}).status_code == 400
payit(i, "113.00"); assert 'id="card-payments"' not in get(f"/invoices/{i}"); i = cp_invoice(); post(f"/invoices/{i}/status", {"action": "void"}); assert 'id="card-payments"' not in get(f"/invoices/{i}"); switch(i, "0"); assert row(i)["card_payments"] == 1
# copies keep it; Settings' list leaves it out; the preview shows it
i = cp_invoice(card_form="1"); cp_ = int(post(f"/invoices/{i}/duplicate", {}).headers["Location"].split("/")[-2]); assert (row(cp_)["card_payments"], row(cp_)["total_cents"], row(cp_)["card_cost"]) == (0, 11300, "0")
assert row(cp_)["number"] + "</a>" not in get("/settings").split('id="no-card-cost"')[-1].split("</div>")[0] or 'id="no-card-cost"' not in get("/settings")
post("/settings/card-cost", {}); assert row(cp_)["total_cents"] == 11300
j_ = json.loads(post("/invoices/preview", dict(PV_, card_form="1"), code=200).get_data()); assert j_["total"] == "$113.00" and "pay-card" not in j_["page"]
# recurring billing: its invoices follow it
rb_ = dict(WK_, start_date=A.today().isoformat(), repeat="1m", card_form="1"); R9_ = int(post("/billing/new", rb_).headers["Location"].split("?")[0].split("/")[-1]); v_ = made_by(R9_)
assert (plan_row(R9_)["card_payments"], plan_row(R9_)["card_cost"]) == (0, "0") and (v_[0]["total_cents"], v_[0]["card_payments"]) == (11300, 0) and not offers_card(v_[0]["id"]) and "Card payments are off: e-Transfer only" in get(f"/billing/{R9_}") and 'id="card_cost" value="3"' in get(f"/billing/{R9_}/edit")
post(f"/billing/{R9_}/edit", {k_: x_ for k_, x_ in rb_.items() if k_ != "card_form"}); assert plan_row(R9_)["card_payments"] == 0
post("/settings/card-cost", {}); assert plan_row(R9_)["card_cost"] == "0" and f'href="/billing/{R9_}"' not in get("/settings")
post(f"/billing/{R9_}/edit", dict(rb_, card_payments="1")); assert (plan_row(R9_)["card_payments"], plan_row(R9_)["card_cost"]) == (1, "3") and made_by(R9_)[0]["card_payments"] == 0; post(f"/billing/{R9_}/status", {"action": "stop"})
# Settings: off for new ones; a Settings page from before doesn't change it; Helcim off for everyone hides the switch
post("/settings", dict(base, card_cost="3", helcim_default_form="1")); assert not re.search(r'id="card_payments"[^>]*checked', get("/invoices/new")) and not re.search(r'id="card_payments"[^>]*checked', get("/billing/new")) and row(cp_invoice())["card_payments"] == 0 and "On for new invoices" in get("/settings")
post("/settings", dict(base, card_cost="3"));
with A.app.app_context(): assert A.settings()["helcim_default"] == "0"
post("/settings", dict(base, card_cost="3", helcim_default_form="1", helcim_default="on")); assert row(cp_invoice())["card_payments"] == 1
i = cp_invoice(card_form="1", card_payments="1")
with A.app.app_context(): A.save_settings({"helcim_enabled": "0"})
assert 'id="card_payments"' not in get("/invoices/new") and 'id="card-payments"' not in get(f"/invoices/{i}") and not offers_card(i) and start_(i).status_code == 404
# no way left to pay online: the client is told to write
with A.app.app_context(): A.save_settings({"helcim_enabled": "1", "etransfer_enabled": "0"})
i = cp_invoice(card_form="1"); assert "we'll tell you how" in page_of(i) and "e-Transfer is off in Settings too" in get("/invoices/new") and "which is off in Settings too" in get(f"/invoices/{i}")
with A.app.app_context(): A.save_settings({"etransfer_enabled": "1"})
# a database from before: on
i = cp_invoice()
with A.app.app_context():
    for t_, k_ in (("invoices", "card_payments"), ("invoices", "card_cost_was"), ("recurring", "card_payments")): A.x(f"ALTER TABLE {t_} DROP COLUMN {k_}")
A.bootstrap(); A.bootstrap(); assert offers_card(i) and re.search(r'id="card_payments"[^>]*checked', get(f"/invoices/{i}/edit")) and "Card payments are off" not in get(f"/billing/{R9_}")
print("CARD PAYMENTS SWITCH TESTS PASSED")
