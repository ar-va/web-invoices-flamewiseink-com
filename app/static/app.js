// Motion. Opacity and transform only, and no movement for people who turn it off. Phones need a touch listener for :active.
const still = matchMedia('(prefers-reduced-motion: reduce)');
function move(el, from, ms) {
  el.animate([{ opacity: 0, transform: still.matches ? 'none' : from }, { opacity: 1, transform: 'none' }],
    { duration: ms, easing: 'cubic-bezier(.23, 1, .32, 1)' });
}
document.addEventListener('touchstart', () => {}, { passive: true });
// Menus and sections ease in when opened with a pointer, never from the keyboard (a key press has detail 0)
document.addEventListener('click', e => {
  const s = e.target.closest('summary'), d = s && s.parentElement;
  if (!d || !e.detail || d.open) return;
  requestAnimationFrame(() => {
    const el = d.open && s.nextElementSibling;
    if (el) move(el, d.matches('.menu') ? 'scale(.96) translateY(-4px)' : 'translateY(-4px)', d.matches('.menu') ? 150 : 180);
  });
});

// Copy buttons: <button data-copy="#inputId">
const copied = new WeakMap();   // button -> its own label and the timer that puts it back
document.addEventListener('click', async (e) => {
  const btn = e.target.closest('[data-copy]');
  if (!btn) return;
  const el = document.querySelector(btn.dataset.copy);
  if (!el) return;
  const text = el.dataset.value || el.value || el.textContent;
  try { await navigator.clipboard.writeText(text); } catch (_) {
    const t = document.createElement('textarea'); t.value = text; t.readOnly = true; t.className = 'sr-only';
    document.body.appendChild(t); t.select(); document.execCommand('copy'); t.remove(); btn.focus();
  }
  const was = copied.get(btn), label = was ? was.label : btn.innerHTML;
  const show = html => {
    if (btn.innerHTML === html) return;
    btn.innerHTML = html;
    btn.animate([{ color: 'transparent' }, { color: getComputedStyle(btn).color }], { duration: 140, easing: 'ease' });
  };
  if (was) clearTimeout(was.timer);
  show('Copied');
  copied.set(btn, { label, timer: setTimeout(() => { copied.delete(btn); show(label); }, 1500) });
  if (!btn.closest('.pay-panel')) Toasts.show('Copied'); else announce('Copied');
});

// Client page: phones start with the invoice folded (a small script next to it). Wide screens and printing always show it.
(function () {
  const inv = document.querySelector('details.inv');
  if (!inv) return;
  const phone = matchMedia('(max-width: 45em)');
  phone.addEventListener('change', () => { if (!phone.matches) inv.open = true; });
  let folded = false;
  addEventListener('beforeprint', () => { folded = !inv.open; inv.open = true; });
  addEventListener('afterprint', () => { if (folded && phone.matches) inv.open = false; });
  // the check mark draws itself once, right after paying: reloading or sharing this address doesn't repeat it
  const url = new URL(location.href);
  if (url.searchParams.has('paid')) { url.searchParams.delete('paid'); history.replaceState(null, '', url.pathname + url.search); }
})();

function announce(text) { const el = document.getElementById('announce'); if (el) { el.textContent = ''; setTimeout(() => (el.textContent = text), 50); } }

function fmtMoney(cents) {
  const neg = cents < 0; cents = Math.abs(Math.round(cents));
  return (neg ? '-' : '') + '$' + (cents / 100).toLocaleString('en-CA', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}
function num(v) { const n = parseFloat(String(v || '').replace(/[$,\s]/g, '')); return isNaN(n) ? 0 : n; }

function initInvoiceForm() {
  const tbody = document.getElementById('items');
  const tpl = document.getElementById('row-template');
  const clientsEl = document.getElementById('clients-data');
  const clients = clientsEl ? JSON.parse(clientsEl.textContent || '{}') : {};

  function wireRow(tr) {
    const box = tr.querySelector('.tax-box'), hidden = tr.querySelector('input[name=item_taxable]');
    box.addEventListener('change', () => { hidden.value = box.checked ? '1' : '0'; recalc(); });
    tr.querySelector('.remove').addEventListener('click', () => {
      if (tbody.querySelectorAll('.item-row').length > 1) tr.remove();
      else tr.querySelectorAll('textarea,input[name=item_price]').forEach(i => (i.value = ''));
      recalc();
    });
    tr.querySelectorAll('input,textarea').forEach(i => i.addEventListener('input', recalc));
    const ta = tr.querySelector('textarea');
    const grow = () => { ta.style.height = 'auto'; ta.style.height = ta.scrollHeight + 'px'; };
    ta.addEventListener('input', grow); grow();
  }
  function addRow(item) {
    const tr = tpl.content.firstElementChild.cloneNode(true);
    tbody.appendChild(tr); wireRow(tr);
    if (item) {
      // reuse an empty row if there is one
      const empty = [...tbody.querySelectorAll('.item-row')].find(r => r !== tr &&
        !r.querySelector('textarea').value && !r.querySelector('input[name=item_price]').value);
      const target = empty || tr;
      if (empty) tr.remove();
      target.querySelector('textarea').value = item.desc;
      target.querySelector('input[name=item_qty]').value = item.qty || '1';
      target.querySelector('input[name=item_price]').value = item.price || '';
      const shipIn = target.querySelector('input[name=item_ship]');
      if (shipIn) {
        shipIn.value = item.ship || '';
        // a product with its own shipping cost turns shipping on, unless a cost for the whole order was typed
        if (item.ship && !document.getElementById('ship_cost').value) {
          document.getElementById('ship').checked = true;
          document.querySelector('input[name=ship_mode][value=items]').checked = true;
        }
      }
      const box = target.querySelector('.tax-box');
      box.checked = item.taxable !== '0';
      target.querySelector('input[name=item_taxable]').value = box.checked ? '1' : '0';
      target.querySelector('textarea').dispatchEvent(new Event('input'));
    } else {
      tr.querySelector('textarea').focus();
    }
    recalc();
  }
  function recalc() {
    let sub = 0, taxable = 0, baseSub = 0, baseTaxable = 0, below = false;      // with the Card cost, and as typed
    // the same sum as raised() in app.py: whole numbers, so halves round the same way
    const incEl = document.getElementById('card_cost'), cardOn = document.getElementById('card_payments');
    const inc = Math.max(0, Math.round(num(cardOn && !cardOn.checked ? cardOn.dataset.off : incEl && incEl.value) * 100));
    if (cardOn) document.querySelectorAll('.with-card, .without-card').forEach(el => { el.hidden = cardOn.checked !== el.classList.contains('with-card'); });
    const raise = cents => Math.sign(cents) * Math.round(Math.abs(cents) * (10000 + inc) / 10000);
    const see = (el, base) => { if (el) { el.hidden = raise(base) === base; el.textContent = 'Client sees ' + fmtMoney(raise(base)); } };
    tbody.querySelectorAll('.item-row').forEach(tr => {
      const q = tr.querySelector('input[name=item_qty]').value.trim() === '' ? 1 : num(tr.querySelector('input[name=item_qty]').value);
      const base = Math.round(num(tr.querySelector('input[name=item_price]').value) * 100), unit = raise(base);
      const amt = Math.round(q * unit), own = Math.round(q * base);
      const sees = tr.querySelector('.sees');
      see(sees, base);
      if (base < 0) below = true;
      tr.querySelector('.amt').textContent = fmtMoney(amt);
      sub += amt; baseSub += own;
      if (tr.querySelector('.tax-box').checked) { taxable += amt; baseTaxable += own; }
    });
    const typed = Math.max(0, Math.round(num(document.getElementById('discount').value) * 100)), disc = Math.max(0, Math.min(raise(typed), sub));
    const rate = num(document.getElementById('tax_rate').value);
    const shipOn = document.getElementById('ship');            // not on the recurring billing form
    const perItem = shipOn && document.querySelector('input[name=ship_mode][value=items]').checked;
    let ship = 0, baseShip = 0;
    if (shipOn && shipOn.checked && !perItem) { baseShip = Math.max(0, Math.round(num(document.getElementById('ship_cost').value) * 100)); ship = raise(baseShip); }
    else if (shipOn && shipOn.checked) tbody.querySelectorAll('.item-row').forEach(tr => {
      const qv = tr.querySelector('input[name=item_qty]').value.trim(), q = qv === '' ? 1 : num(qv);
      const own = Math.max(0, Math.round(num(tr.querySelector('input[name=item_ship]').value) * 100));
      baseShip += Math.round(q * own); ship += Math.round(q * raise(own));
    });
    const shipTaxed = shipOn && document.getElementById('ship_taxable').checked;
    const taxFor = (s, t, d, sh) => Math.round(((s ? t - d * t / s : 0) + (shipTaxed ? sh : 0)) * rate / 100);
    const tax = taxFor(sub, taxable, disc, ship), baseDisc = Math.max(0, Math.min(typed, baseSub));
    const byTransfer = baseSub - baseDisc + baseShip + taxFor(baseSub, baseTaxable, baseDisc, baseShip);
    see(document.getElementById('disc-sees'), typed);
    see(document.getElementById('ship-sees'), perItem ? 0 : baseShip);
    document.getElementById('t-sub').textContent = fmtMoney(sub);
    const pct = inc / 100;
    ['t-raise-row', 't-raise-hint', 't-et-row'].forEach(id => { document.getElementById(id).hidden = !inc; });
    document.getElementById('t-raise-label').textContent = 'Saved by e-Transfer (' + pct + '%, tax included)';
    document.getElementById('t-et').textContent = fmtMoney(byTransfer);
    document.getElementById('t-total-label').textContent = inc ? 'Total by card' : 'Total';
    document.getElementById('t-raise-hint').textContent = 'Type your own prices. By e-Transfer clients pay exactly that plus tax. By card they pay ' + pct + '% more, already included in what they see ($' + (raise(10000) / 100).toFixed(2) + ' for $100.00).' +
      (below && shipOn ? ' Already got a deposit? Record it as a payment instead of a line below $0, so the client sees the amount they paid.' : '');
    document.getElementById('t-tax').textContent = fmtMoney(tax);
    document.getElementById('t-tax-label').textContent = (document.getElementById('tax_name').value || 'Tax') + ' (' + rate + '%)';
    if (shipOn) {
      document.querySelector('.ship-fields').hidden = document.getElementById('t-ship-row').hidden = !shipOn.checked;
      document.getElementById('t-ship').textContent = fmtMoney(ship);
      document.querySelectorAll('.ship-cell').forEach(el => (el.hidden = !(shipOn.checked && perItem)));
      document.querySelector('.ship-total').hidden = !!perItem;
    }
    const total = fmtMoney(sub - disc + ship + tax), bar = document.getElementById('bar-total'), barEt = document.getElementById('bar-et');
    document.getElementById('t-raise').textContent = fmtMoney(sub - disc + ship + tax - byTransfer);
    if (barEt) { barEt.hidden = !inc; barEt.textContent = fmtMoney(byTransfer) + ' by e-Transfer'; }
    document.getElementById('t-total').textContent = total;
    if (bar) bar.textContent = total;
  }

  tbody.querySelectorAll('.item-row').forEach(wireRow);
  document.getElementById('add-item').addEventListener('click', () => addRow());
  const saved = document.getElementById('add-saved');
  if (saved) saved.addEventListener('change', () => {
    const o = saved.selectedOptions[0];
    if (o && o.dataset.desc !== undefined) addRow({ desc: o.dataset.desc, qty: o.dataset.qty, price: o.dataset.price, taxable: o.dataset.taxable, ship: o.dataset.ship });
    saved.value = '';
  });
  ['discount', 'tax_rate', 'tax_name', 'card_cost', 'card_payments'].forEach(id => { const el = document.getElementById(id); if (el) el.addEventListener('input', recalc); });
  document.querySelectorAll('input[name=ship_mode]').forEach(el => el.addEventListener('input', recalc));
  ['ship', 'ship_cost', 'ship_taxable'].forEach(id => { const el = document.getElementById(id); if (el) el.addEventListener('input', recalc); });

  const name = document.getElementById('client_name');
  if (name) initClientPicker(name, clients);
  recalc();
}

function initHelcimPay() {
  const btn = document.getElementById('pay-card');
  if (!btn) return;
  const status = document.getElementById('pay-status');
  const label = btn.textContent;
  const say = (msg, cls) => { status.textContent = msg; status.className = 'small ' + (cls || ''); };
  const reset = () => { btn.disabled = false; btn.textContent = label; };

  btn.addEventListener('click', async () => {
    if (typeof appendHelcimPayIframe !== 'function') { say('Card checkout failed to load. Disable ad blockers or use e-Transfer.', 'danger'); return; }
    btn.disabled = true; btn.textContent = 'Opening secure checkout…'; say('');
    let checkoutToken;
    try {
      const r = await fetch(btn.dataset.start, {
        method: 'POST', headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' }, body: '{}',
      });
      const j = await readJson(r);
      if (!r.ok) throw new Error(j.error || 'Could not start card payment.');
      checkoutToken = j.checkoutToken;
    } catch (err) { say(err.message, 'danger'); reset(); return; }

    const key = 'helcim-pay-js-' + checkoutToken;
    const onMessage = async (event) => {
      if (!event.data || event.data.eventName !== key) return;
      const st = event.data.eventStatus;
      if (st === 'ABORTED') {
        say('The card payment was declined. You can try another card or use e-Transfer.', 'danger');
      } else if (st === 'HIDE') {
        window.removeEventListener('message', onMessage); reset();
      } else if (st === 'SUCCESS') {
        window.removeEventListener('message', onMessage);
        try { removeHelcimPayIframe(); } catch (_) {}
        btn.textContent = 'Confirming payment…'; say('Please keep this page open.');
        try {
          const r = await fetch(btn.dataset.confirm, {
            method: 'POST', headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
            body: JSON.stringify({ checkoutToken, eventMessage: event.data.eventMessage }),
          });
          const j = await readJson(r);
          if (!r.ok) throw new Error(j.error || 'Could not confirm payment.');
          location.href = location.pathname + (j.pending ? '?pending=1' : '?paid=1');
        } catch (err) { say(err.message, 'danger'); btn.textContent = 'Payment sent'; }
      }
    };
    window.addEventListener('message', onMessage);
    appendHelcimPayIframe(checkoutToken, true);
  });
}

// Reminder rows (Settings and the invoice form): add, remove, and no day count for "on the due date"
function initReminders() {
  document.querySelectorAll('.rem-editor').forEach(box => {
    const rows = box.querySelector('.rem-rows'), tpl = box.querySelector('template');
    const wire = row => {
      const days = row.querySelector('input'), when = row.querySelector('select');
      when.addEventListener('change', () => { days.hidden = when.value === 'on'; if (!days.hidden) days.focus(); });
      row.querySelector('.rem-remove').addEventListener('click', () => row.remove());
    };
    rows.querySelectorAll('.rem-row').forEach(wire);
    box.querySelector('.rem-add').addEventListener('click', () => {
      const row = tpl.content.firstElementChild.cloneNode(true);
      rows.appendChild(row); wire(row); row.querySelector('input').focus();
    });
  });
  const custom = document.querySelector('.rem-custom');
  if (custom) document.querySelectorAll('input[name=reminder_mode]').forEach(r =>
    r.addEventListener('change', () => { custom.hidden = r.value !== 'custom'; }));
}

// Due date chips: "14 days" and so on, counted from the issue date
function initDueChips() {
  const issue = document.getElementById('issue_date'), due = document.getElementById('due_date');
  const chips = [...document.querySelectorAll('[data-due]')];
  const days = () => Math.round((Date.parse(due.value + 'T00:00Z') - Date.parse(issue.value + 'T00:00Z')) / 864e5);
  const sync = () => chips.forEach(c => c.setAttribute('aria-pressed', String(days() === +c.dataset.due)));
  chips.forEach(c => c.addEventListener('click', () => {
    if (!issue.value) return;
    due.value = new Date(Date.parse(issue.value + 'T00:00Z') + c.dataset.due * 864e5).toISOString().slice(0, 10);
    sync(); announce('Due ' + due.value);
  }));
  [issue, due].forEach(el => el.addEventListener('input', sync)); sync();
}

// Record a payment: the e-Transfer amount includes the discount, other methods take the full balance
function initPayMethod() {
  const m = document.getElementById('pay-method'), a = document.getElementById('pay-amount'), hint = document.getElementById('pay-hint');
  if (!m || !a) return;
  let typed = false;
  a.addEventListener('input', () => { typed = true; });
  const sync = () => {
    const et = m.value === 'e-Transfer';
    if (!typed) a.value = et ? a.dataset.etransfer : a.dataset.full;
    if (hint) hint.hidden = !et;
  };
  m.addEventListener('change', sync); sync();
}

// Recurring billing form: what the schedule means, and what to do with billing periods that went by (the server works it out)
function initSchedule() {
  const $ = id => document.getElementById(id);
  const repeat = $('repeat'), start = $('start_date'), stop = $('stop_after'), hint = $('schedule-hint'), past = $('past');
  if (!repeat || !past) return;
  const was = repeat.value + start.value, editing = location.pathname.endsWith('/edit');
  let last = 0, count = 0, timer;
  const n = (k, one) => k + ' ' + one + (k === 1 ? '' : 's');
  const sum = () => {
    const how = past.querySelector('[name=past]:checked'), skip = !how || how.value === 'skip';
    $('past-more').hidden = skip;
    const each = num($('t-total').textContent) * 100;
    $('past-sum').textContent = (each ? n(count, 'invoice') + ' × ' + fmtMoney(each) + ' = ' + fmtMoney(count * each) + '. ' : '') + 'Each one is due ' + past.dataset.due + '.';
  };
  const show = async () => {
    const mine = ++last;
    let j;
    try {
      const r = await fetch(repeat.dataset.periods + '?' + new URLSearchParams({ start: start.value, repeat: repeat.value, stop: stop.value }), { headers: { Accept: 'application/json' } });
      j = await r.json();
    } catch (_) { j = { ok: false }; }
    if (mine !== last) return;                       // a newer choice is on its way
    const went = j.ok && j.over > 0 && !(editing && was === repeat.value + start.value);
    past.hidden = past.disabled = !went;
    if (!j.ok) { hint.textContent = ''; return; }
    hint.textContent = j.repeat + ': ' + j.first.join(', ') + (j.more ? ' and so on' : '') + '. ' +
      (went ? 'After the ones below, each invoice is created and emailed on the first day of its billing period' + (j.next ? ', next on ' + j.next : '') + '.'
        : 'Each invoice is created and emailed on the first day of its billing period.');
    if (went && !j.next) hint.textContent = j.repeat + ': ' + j.first.join(', ') + (j.more ? ' and so on' : '') + '. All of them have started, so no more are created after these.';
    if (!went) return;
    count = j.started;
    past.dataset.due = j.due;
    $('past-legend').textContent = n(j.started, 'billing period') + ' already started';
    past.querySelectorAll('.past-n').forEach(el => { el.textContent = j.started; });
    $('past-skip').textContent = j.current ? ': start with the current one, ' + j.current : '';
    past.querySelector('[value=skip]').disabled = !j.current && !j.next;
    $('past-list').replaceChildren(...j.periods.map(t => Object.assign(document.createElement('li'), { textContent: t })));
    sum();
  };
  const later = () => { clearTimeout(timer); timer = setTimeout(show, 250); };
  [repeat, start, stop].forEach(el => el.addEventListener('input', later));
  past.addEventListener('input', sum);
  new MutationObserver(sum).observe($('t-total'), { childList: true, characterData: true, subtree: true });
  show();
}

// The Preview: what the client gets, from the form as it is now or from a saved invoice. Nothing is saved or sent by looking
function initPreview() {
  const box = document.getElementById('preview');
  if (!box || !box.showModal) return;
  const $ = s => box.querySelector(s), frame = $('.pv-frame'), tabs = $('.pv-bar'), mail = $('.pv-mail'), status = $('.pv-status'), pdf = $('.pv-pdf');
  const ok = [...box.querySelectorAll('.pv-foot .btn:not([data-preview-close])')];
  let got = null, opener = null, last = 0;
  const view = which => {
    tabs.querySelectorAll('[data-view]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.view === which)));
    mail.hidden = which !== 'email';
    frame.title = which === 'email' ? 'Email' : 'Client page';
    frame.srcdoc = which === 'email' ? got.email.html : got.page;
  };
  const fail = errors => {
    status.hidden = false; status.replaceChildren();
    const p = document.createElement('p'), ul = document.createElement('ul');
    p.textContent = errors.length > 1 ? 'Fix these first:' : 'Fix this first:';
    errors.forEach(t => ul.append(Object.assign(document.createElement('li'), { textContent: t })));
    status.append(p, ul); status.classList.add('bad');
  };
  const load = async btn => {
    const mine = ++last, form = btn.dataset.previewForm && document.getElementById(btn.dataset.previewForm);
    let url = btn.dataset.preview;
    const to = btn.dataset.previewTo && document.getElementById(btn.dataset.previewTo).elements.to.value.trim();
    if (to) url += (url.includes('?') ? '&' : '?') + 'to=' + encodeURIComponent(to);
    got = null; frame.hidden = tabs.hidden = mail.hidden = true; frame.removeAttribute('srcdoc');
    status.hidden = false; status.classList.remove('bad'); status.textContent = 'Preparing the preview…';
    ok.forEach(b => { b.hidden = !!form; });
    try {
      const r = await fetch(url, form ? { method: 'POST', body: new FormData(form), headers: { Accept: 'application/json' } } : { headers: { Accept: 'application/json' } });
      const j = await r.json();
      if (mine !== last || !box.open) return;
      if (j.errors) { fail(j.errors); return; }
      got = j;
    } catch (_) {
      if (mine === last) fail(['The preview could not be loaded. Check your connection, or log in again.']);
      return;
    }
    status.hidden = true; frame.hidden = tabs.hidden = false;
    ok.forEach(b => { b.hidden = false; });
    $('[data-view=email]').hidden = !got.email;
    if (got.email) {
      $('#pv-to').textContent = got.email.to || 'No email yet';
      $('#pv-subject').textContent = got.email.subject;
      $('#pv-file').textContent = got.email.file; $('#pv-file-row').hidden = !got.email.file;
    }
    const link = document.createElement(form ? 'button' : 'a');
    link.className = 'btn small ghost';
    link.innerHTML = 'PDF<span class="sr-only"> (opens in a new tab)</span>';
    if (form) Object.assign(link, { type: 'submit' }) && Object.entries({ form: form.id, formaction: url + (url.includes('?') ? '&' : '?') + 'as=pdf', formtarget: '_blank', formmethod: 'post' }).forEach(([k, v]) => link.setAttribute(k, v));
    else Object.assign(link, { href: btn.dataset.previewPdf, target: '_blank', rel: 'noopener' });
    pdf.replaceChildren(link);
    view(got.email ? 'email' : 'page');
    announce('Preview ready');
  };
  document.querySelectorAll('[data-preview]').forEach(btn => {
    btn.hidden = false;
    btn.addEventListener('click', e => {
      const form = btn.dataset.previewForm && document.getElementById(btn.dataset.previewForm);
      if (form && !form.reportValidity()) return;
      opener = btn;
      box.showModal();
      document.body.classList.add('no-scroll');
      $('#preview-h').focus();
      if (e.detail) move(box, 'translateY(8px)', 200);
      load(btn);
    });
  });
  tabs.addEventListener('click', e => { const b = e.target.closest('[data-view]'); if (b && got) view(b.dataset.view); });
  box.addEventListener('click', e => { if (e.target === box || e.target.closest('[data-preview-close]')) box.close(); });
  box.addEventListener('close', () => { last++; document.body.classList.remove('no-scroll'); frame.removeAttribute('srcdoc'); if (opener) opener.focus(); });
  ok.forEach(b => b.addEventListener('click', () => {            // a field the browser refuses has to be seen
    const f = b.form; if (f && !f.checkValidity()) { box.close(); setTimeout(() => f.reportValidity(), 0); }
  }));
}

// Header: phone menu toggle; dropdowns close on outside click, Escape, or when another opens
(function () {
  const toggle = document.querySelector('.nav-toggle'), nav = document.getElementById('main-nav');
  if (toggle && nav) toggle.addEventListener('click', () => {
    const open = nav.classList.toggle('open');
    toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
  });
  const menus = [...document.querySelectorAll('details.menu')];
  menus.forEach(m => m.addEventListener('toggle', () => {
    if (m.open) menus.forEach(o => { if (o !== m) o.open = false; });
  }));
  document.addEventListener('click', e => menus.forEach(m => { if (m.open && !m.contains(e.target)) m.open = false; }));
  document.addEventListener('keydown', e => {
    if (e.key !== 'Escape') return;
    menus.forEach(m => { if (m.open) { m.open = false; m.querySelector('summary').focus(); } });
  });
  // "+ New → Client / Saved item" jump to the add form and focus its first field
  if (location.hash === '#add') {
    const first = document.querySelector('#add input:not([type=hidden])');
    if (first) first.focus();
  }
})();

// e-Transfer dropdown: "+ Add a new email…" reveals a box to type it
document.querySelectorAll('.et-picker').forEach(p => {
  const sel = p.querySelector('.et-select'), box = p.querySelector('.et-new'), hint = p.querySelector('.et-new-hint');
  const input = box.querySelector('input');
  const sync = (focus) => {
    const adding = sel.value === '__new__';
    box.hidden = hint.hidden = !adding;
    input.required = adding;
    if (adding && focus) input.focus();
  };
  sel.addEventListener('change', () => sync(true));
  sync(false);
});

// Address fields follow the country: which ones there are, their names, their order, and a list of provinces or states
function initAddress(box, formats) {
  const pre = box.dataset.address, wrap = box.querySelector('.address-fields');
  const country = box.querySelector('[name=' + pre + '_country]'), fold = box.closest('details');
  const label = f => wrap.querySelector('[data-f=' + f + ']'), field = f => wrap.querySelector('[name=' + pre + '_' + f + ']');
  function regionField(list, value) {
    const old = field('region'), el = document.createElement(list.length ? 'select' : 'input');
    el.name = el.id = pre + '_region';
    if (list.length) {
      el.add(new Option('Choose…', ''));
      list.forEach(([v, n]) => el.add(new Option(n, v)));
      const low = String(value || '').toLowerCase(), hit = list.find(([v, n]) => v.toLowerCase() === low || n.toLowerCase() === low);
      el.value = hit ? hit[0] : '';
    } else { el.value = value || ''; el.maxLength = 300; el.autocomplete = 'off'; }
    old.replaceWith(el);
  }
  function apply(value) {
    const f = formats[country.value] || formats[''];
    regionField(f.regions, value === undefined ? field('region').value : value);
    ['line1', 'line2', 'city', 'region', 'postal'].forEach(k => { label(k).hidden = !f.order.includes(k); });
    f.order.forEach(k => { label(k).querySelector('.what').textContent = f.labels[k]; wrap.append(label(k)); });
    field('postal').placeholder = f.example;
  }
  function summary() {
    if (!fold || !fold.matches('.address-fold')) return;
    const f = formats[country.value] || formats[''];
    const tidy = line => line.replace(/\{(\w+)\}/g, (_, k) => field(k).value.trim()).replace(/(,\s*)+/g, ', ').replace(/\s+/g, ' ').replace(/^[ ,-]+|[ ,-]+$/g, '');
    const text = f.lines.map(tidy).filter(Boolean).join(', ');      // as compose() in addresses.py writes it
    const home = country.options[0].value === country.value ? '' : ', ' + country.selectedOptions[0].text;
    fold.querySelector('.has').hidden = !text; fold.querySelector('.none').hidden = !!text;
    if (text) fold.querySelector('.text').textContent = text + home;
  }
  box.setAddress = parts => {
    country.value = parts.country || country.options[0].value;
    ['line1', 'line2', 'city', 'postal'].forEach(k => { field(k).value = parts[k] || ''; });
    apply(parts.region || ''); summary();
  };
  box.getAddress = () => {
    const out = { country: country.value };
    (formats[country.value] || formats['']).order.forEach(k => { out[k] = field(k).value.trim(); });
    return out;
  };
  country.addEventListener('change', () => { apply(); summary(); announce(country.selectedOptions[0].text + ': address fields updated'); });
  box.addEventListener('input', summary);
}
(function () {
  const formats = document.querySelector('.address-formats');
  if (formats) { const all = JSON.parse(formats.textContent); document.querySelectorAll('[data-address]').forEach(box => initAddress(box, all)); }
  // Ship to: the fields show for a different address only
  const where = [...document.querySelectorAll('input[name=ship_where]')], fields = document.querySelector('.ship-to-fields');
  where.forEach(r => r.addEventListener('change', () => { fields.hidden = r.value !== 'other'; }));
})();

// Client picker: searchable list of saved clients (name, email, phone); fills the contact fields
function initClientPicker(input, clients) {
  const list = document.getElementById('client-options');
  const status = document.getElementById('client-status');
  const saveRow = document.getElementById('save-client-row');
  const all = Object.entries(clients).map(([n, c]) => ({ name: n, ...c }))
    .sort((a, b) => a.name.localeCompare(b.name));
  let shown = [], active = -1;
  const esc = t => String(t).replace(/[&<>"]/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[ch]));
  const exact = () => all.find(c => c.name.toLowerCase() === input.value.trim().toLowerCase());

  // What's filled in from the client list: only that is ever replaced or cleared, never what someone typed.
  const box = document.querySelector('[data-address=addr]');
  const PARTS = ['line1', 'line2', 'city', 'region', 'postal'];
  const blank = a => !PARTS.some(k => a[k]);
  const sameAddress = (a, b) => (blank(a) && blank(b)) || (a.country === b.country && PARTS.every(k => (a[k] || '') === (b[k] || '')));
  const FIELDS = [['email', 'client_email'], ['phone', 'client_phone']].map(([key, id]) => {
    const el = document.getElementById(id);
    return { of: c => c[key] || '', get: () => el.value.trim(), set: v => { el.value = v; }, empty: v => !v, same: (a, b) => a === b, none: '' };
  });
  if (box && box.setAddress) FIELDS.push({ of: c => c.parts || {}, get: () => box.getAddress(), set: v => box.setAddress(v), empty: blank, same: sameAddress, none: {} });
  let from = null;                                                // the client the details were filled in from
  const fromList = f => from && !f.empty(f.get()) && f.same(f.get(), f.of(from));

  function updateStatus(left) {                                   // left: the name is finished, not being typed
    const typed = input.value.trim(), match = exact();
    if (saveRow) saveRow.style.display = match || !typed ? 'none' : '';
    status.className = 'small combo-status' + (match ? ' saved' : '');
    status.textContent = !match ? (typed ? 'New client' : '')
      : !left ? '✓ Saved client'
      : FIELDS.every(f => f.empty(f.of(match))) ? '✓ Saved client, with no contact details yet'
      : FIELDS.every(f => f.same(f.get(), f.of(match))) ? '✓ Saved client: details filled in from the client list'
      : '✓ Saved client. Some details here differ from the client list';
  }
  function fill(c) {
    input.value = c.name;
    FIELDS.forEach(f => f.set(f.of(c)));
    from = c;
    close(); updateStatus(true);
  }
  // Leaving the name field: another client's details go, a saved client's fill what's empty
  function settle() {
    const match = exact(), was = from;
    if (was && was !== match) {
      const gone = FIELDS.filter(fromList);
      gone.forEach(f => f.set(f.none));
      from = null;
      if (gone.length && !match && input.value.trim()) { updateStatus(true); status.textContent += `. ${was.name}'s details were cleared`; return; }
    }
    if (match) { FIELDS.forEach(f => { if (f.empty(f.get())) f.set(f.of(match)); }); from = match; }
    updateStatus(true);
  }
  function render() {
    const q = input.value.trim().toLowerCase();
    const digits = q.replace(/\D/g, '');
    shown = all.filter(c => !q || [c.name, c.email].some(v => (v || '').toLowerCase().includes(q))
      || (digits.length >= 3 && (c.phone || '').replace(/\D/g, '').includes(digits))).slice(0, 8);
    const rows = shown.map((c, i) => `<li role="option" id="client-opt-${i}" data-i="${i}" aria-selected="${i === active}">
        <span class="name">${esc(c.name)}</span><span class="meta">${esc([c.email, c.phone].filter(Boolean).join(' · ') || 'No contact details yet')}</span></li>`);
    if (q && /\p{L}/u.test(q) && !exact()) rows.push(`<li role="option" class="new" data-new="1" id="client-opt-new" aria-selected="${active === shown.length}">+ Add “${esc(input.value.trim())}” as a new client</li>`);
    if (!rows.length) rows.push('<li class="empty">No saved clients yet. Type a name to add one.</li>');
    list.innerHTML = rows.join('');
    list.hidden = false; input.setAttribute('aria-expanded', 'true');
    const cur = list.querySelector('[aria-selected="true"]');
    input.setAttribute('aria-activedescendant', cur ? cur.id : '');
    if (cur) cur.scrollIntoView({ block: 'nearest' });
  }
  function close() { list.hidden = true; active = -1; input.setAttribute('aria-expanded', 'false'); }
  function choose(li) {
    if (!li) return;
    if (li.dataset.new) { close(); document.getElementById('client_email').focus(); return; }
    if (li.dataset.i !== undefined) fill(shown[+li.dataset.i]);
  }

  input.addEventListener('focus', () => { active = -1; render(); });
  input.addEventListener('input', () => { active = -1; render(); updateStatus(); });
  input.addEventListener('keydown', e => {
    const count = list.querySelectorAll('li[role=option]').length;
    if (e.key === 'ArrowDown') { e.preventDefault(); if (list.hidden) render(); active = Math.min(active + 1, count - 1); render(); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); active = Math.max(active - 1, 0); render(); }
    else if (e.key === 'Enter' && !list.hidden && active >= 0) { e.preventDefault(); choose(list.querySelectorAll('li[role=option]')[active]); }
    else if (e.key === 'Escape') close();
    else if (e.key === 'Tab') close();
  });
  list.addEventListener('mousedown', e => { e.preventDefault(); choose(e.target.closest('li')); });
  input.addEventListener('change', settle);
  input.addEventListener('blur', () => setTimeout(close, 100));
  if (input.dataset.new !== undefined) from = exact() || null;      // a new invoice opened from the client list
  updateStatus(true);
}

// Read a JSON reply; if something in between (e.g. Cloudflare) answered with a web page, explain that instead
async function readJson(r) {
  const text = await r.text();
  try { return JSON.parse(text); } catch (_) {}
  const title = (text.match(/<title>([^<]*)<\/title>/i) || [])[1] || '';
  const viaCloudflare = /cloudflare|cf-ray|challenge-platform/i.test(text);
  console.error('Card payment: non-JSON reply', r.status, title, text.slice(0, 500));
  throw new Error(viaCloudflare
    ? `Cloudflare stopped the card payment request (HTTP ${r.status}${title ? ': ' + title.trim() : ''}). Please use e-Transfer for now.`
    : `The server answered with a web page instead of the payment details (HTTP ${r.status}${title ? ': ' + title.trim() : ''}). Please use e-Transfer for now.`);
}

// Settings: one section at a time. Without JavaScript they're all on the page. Saving always saves every section.
(function () {
  const root = document.querySelector('.settings-pages');
  if (!root) return;
  const parts = [...root.querySelectorAll('[data-section]')], links = [...document.querySelectorAll('.side-nav a')];
  const names = links.map(a => a.hash.slice(1)), field = root.querySelector('input[name=section]');
  const show = (name, focus) => {
    parts.forEach(el => { el.hidden = el.dataset.section !== name; });
    links.forEach(a => (a.hash === '#' + name ? a.setAttribute('aria-current', 'true') : a.removeAttribute('aria-current')));
    root.querySelector('.savebar').hidden = !root.querySelector('form.settings [data-section="' + name + '"]');
    field.value = name;
    if (focus) { const h = parts.find(el => el.dataset.section === name).querySelector('h2'); h.tabIndex = -1; h.focus({ preventScroll: true }); scrollTo(0, 0); }
  };
  root.classList.add('on');
  root.showFor = el => { const p = el && el.closest('[data-section]'); if (p && p.hidden) show(p.dataset.section); };
  const fromHash = focus => {
    const id = location.hash.slice(1), el = id && document.getElementById(id);
    if (names.includes(id)) show(id, focus); else if (el && el.closest('[data-section]')) root.showFor(el);
    else show(names[0], false);
  };
  links.forEach(a => a.addEventListener('click', e => { e.preventDefault(); history.pushState(null, '', a.hash); show(a.hash.slice(1), true); }));
  addEventListener('popstate', () => fromHash(false)); addEventListener('hashchange', () => fromHash(true));
  root.addEventListener('invalid', e => root.showFor(e.target), true);      // a required field in another section
  fromHash(false);
})();

// Form errors: focus the summary, put each message next to its field, open the section it's in
(function () {
  const box = document.querySelector('.error-summary');
  if (!box) return;
  box.querySelectorAll('a[data-field]').forEach((a, n) => {
    const field = document.getElementById(a.dataset.field);
    if (!field) return;
    const open = () => {
      const d = field.closest('details'), pages = field.closest('.settings-pages');
      if (d) d.open = true;
      if (pages && (n === 0 || a === document.activeElement)) pages.showFor(field);      // the first problem's section, then the one you pick
    };
    open();
    a.addEventListener('click', e => {
      e.preventDefault(); a.focus(); open();
      const target = field.matches('input,select,textarea') ? field : (field.querySelector('input:not([type=hidden]),textarea,select') || field);
      target.focus(); target.scrollIntoView({ block: 'center' });
    });
    if (!field.matches('input,select,textarea')) return;
    const msg = document.createElement('span');
    msg.className = 'field-error'; msg.id = 'err-' + n; msg.textContent = a.textContent;
    field.setAttribute('aria-invalid', 'true'); field.setAttribute('aria-describedby', msg.id);
    field.insertAdjacentElement('afterend', msg);
  });
  box.focus();
})();

// A link to a closed section opens it
(function () {
  const open = () => { const el = location.hash.length > 1 && document.getElementById(location.hash.slice(1)); if (el && el.matches('details')) el.open = true; };
  window.addEventListener('hashchange', open); open();
})();

// A button that opens in a new tab (the Preview's PDF) leaves this page as it is
const newTab = e => !!e.submitter && e.submitter.getAttribute('formtarget') === '_blank';
// Unsaved changes: warn before leaving. Saving twice: the button is off while the first one is on its way
document.querySelectorAll('form[data-guard]').forEach(f => {
  let dirty = false;
  f.addEventListener('input', () => { dirty = true; });
  f.addEventListener('submit', e => { if (!newTab(e)) dirty = false; });
  window.addEventListener('beforeunload', e => { if (dirty) e.preventDefault(); });
});
document.addEventListener('submit', e => {
  const btn = e.submitter;
  if (e.defaultPrevented || !btn || newTab(e) || e.target.getAttribute('method') !== 'post') return;   // (a field may be named "method")
  setTimeout(() => {
    btn.disabled = true; btn.setAttribute('aria-busy', 'true');
    if (btn.dataset.busy) { btn.dataset.label = btn.innerHTML; btn.style.minWidth = btn.offsetWidth + 'px'; btn.textContent = btn.dataset.busy; announce(btn.dataset.busy); }
  }, 0);
});
window.addEventListener('pageshow', () => document.querySelectorAll('button[aria-busy]').forEach(b => {
  b.disabled = false; b.removeAttribute('aria-busy');
  if (b.dataset.label) { b.innerHTML = b.dataset.label; delete b.dataset.label; b.style.minWidth = ''; }
}));

/* Toasts confirm what just happened. They never cover the next step: each spot on screen is measured against
   everything in NEXT and the focused field, again after scrolling or moving focus. If every spot would cover
   something, it goes into the page above the content, or (scrolled down) hides until a spot is free.
   Errors are never toasts (they stay in the error summary). They wait while the pointer or focus is on them. */
const Toasts = (function () {
  const NEXT = '[data-next], main .btn:not(.ghost):not(.outline), .savebar, .card.next, .pay-panel, .error-summary, .todo, .combo-list:not([hidden]), .menu[open] .menu-panel, .main-nav.open';
  const SPOTS = ['tr', 'br', 'tl', 'bl', 'tc', 'bc'];
  let host, settled = false;
  const rects = list => [...list].map(e => e.getBoundingClientRect())
    .filter(r => r.width && r.height && r.bottom > 0 && r.top < innerHeight && r.right > 0 && r.left < innerWidth);
  const area = (a, b, pad) => Math.max(0, Math.min(a.right, b.right + pad) - Math.max(a.left, b.left - pad))
    * Math.max(0, Math.min(a.bottom, b.bottom + pad) - Math.max(a.top, b.top - pad));
  function place() {
    if (!host || !host.childElementCount) return;
    if (host.dataset.at === 'flow') return;                       // moving it back would make the page jump
    const keep = rects(document.querySelectorAll(NEXT));
    const f = document.activeElement;
    if (f && f !== document.body && f.id !== 'main' && !host.contains(f)) keep.push(...rects([f]));
    const other = rects([...document.querySelectorAll('a, button, input, select, textarea, summary')].filter(e => !host.contains(e)));
    if (settled && SPOTS.includes(host.dataset.at)) {             // stay put unless it would cover something
      const box = host.getBoundingClientRect();
      if (!keep.some(r => area(box, r, 8) > 0)) return;
    }
    let best = null;
    for (const at of SPOTS) {
      host.dataset.at = at;
      const box = host.getBoundingClientRect();
      if (keep.some(r => area(box, r, 8) > 0)) continue;
      const cost = other.reduce((s, r) => s + area(box, r, 0), 0);
      if (!best || cost < best.cost) best = { at, cost };
      if (!cost) break;
    }
    settled = true;
    if (best) { host.dataset.at = best.at; return; }
    if (scrollY > 60) { host.dataset.at = 'none'; return; }
    const main = document.getElementById('main');
    host.dataset.at = 'flow';
    main.insertBefore(host, main.firstChild);
  }
  // it comes from the edge it sits at (in the page: just fades), and fades away towards it
  const edge = () => (/^b/.test(host.dataset.at) ? 12 : /^t/.test(host.dataset.at) ? -12 : 0);
  function drop(el) {
    if (el.dataset.leaving) return;
    el.dataset.leaving = '1'; el.style.pointerEvents = 'none';
    el.animate([{ opacity: 1 }, { opacity: 0, transform: still.matches ? 'none' : `translateY(${edge() * .6}px)` }],
      { duration: 150, easing: 'cubic-bezier(.23, 1, .32, 1)', fill: 'forwards' });
    setTimeout(() => gone(el), 150);
  }
  function gone(el) {
    el.remove();
    if (host.childElementCount) { place(); return; }
    host.dataset.at = 'tr'; settled = false;
    document.body.appendChild(host);
  }
  function show(text, kind) {
    if (!host) {
      host = document.createElement('div');
      host.id = 'toasts'; host.dataset.at = 'tr'; host.setAttribute('role', 'region'); host.setAttribute('aria-label', 'Messages');
      document.body.appendChild(host);
      let due = 0;
      const soon = () => { if (!due) due = setTimeout(() => { due = 0; place(); }, 40); };
      addEventListener('scroll', soon, { passive: true }); addEventListener('resize', soon); addEventListener('load', soon);
      if (document.fonts) document.fonts.ready.then(soon);          // text can move when the fonts arrive
      document.addEventListener('focusin', soon); document.addEventListener('toggle', soon, true);
    }
    const el = document.createElement('div'), p = document.createElement('p'), x = document.createElement('button');
    el.className = 'toast ' + (kind || 'ok'); p.textContent = text;
    x.type = 'button'; x.textContent = '✕'; x.setAttribute('aria-label', 'Dismiss: ' + text);
    el.append(p, x); host.appendChild(el);
    while (host.childElementCount > 3) host.firstElementChild.remove();
    announce(text); place(); move(el, `translateY(${edge()}px)`, 250);
    let left = Math.max(6000, 3000 + text.length * 60), started = 0, timer = 0;
    const run = () => { started = Date.now(); timer = setTimeout(() => drop(el), left); };
    const hold = () => { if (timer) { clearTimeout(timer); timer = 0; left = Math.max(2500, left - (Date.now() - started)); } };
    const go = () => { if (!timer && !el.matches(':hover') && !el.contains(document.activeElement)) run(); };
    el.addEventListener('mouseenter', hold); el.addEventListener('mouseleave', go);
    el.addEventListener('focusin', hold); el.addEventListener('focusout', () => setTimeout(go, 0));
    x.addEventListener('click', () => { hold(); drop(el); });
    el.addEventListener('keydown', e => { if (e.key === 'Escape') { hold(); drop(el); } });
    document.addEventListener('visibilitychange', () => (document.hidden ? hold() : go()));
    run();
    return el;
  }
  // what the server has to say: in the page without JavaScript, as toasts with it
  document.querySelectorAll('[data-toast]').forEach(f => { show(f.textContent.trim(), f.dataset.toast); f.remove(); });
  document.querySelectorAll('.flashes').forEach(f => { if (!f.childElementCount) f.remove(); });
  return { show, place };
})();
