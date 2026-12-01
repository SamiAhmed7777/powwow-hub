// Attendee-facing views: schedule, dancer registration and pass, standings,
// campsite, vendor and drum group registration and passes.

import {
  api, getPass, setPass, clearPass, getCamp, setCamp, clearCamp, getVendor, setVendor, clearVendor,
  getDrumGroup, setDrumGroup, clearDrumGroup, store,
} from './api.js';
import {
  esc, field, formValues, validTz, fmtDateRange, fmtDay, fmtTime, fmtStamp, minutesLabel,
  describeRemaining, ordinal, statusChip, CAMP_STATUS, UNITS, VENDOR_STATUS, VENDOR_TYPES, DRUM_GROUP_STATUS,
  alertBox, emptyBox, toast, busy, confirmAction, showFormError, clearFormError, bind, ledgerRows, groupBy,
  paymentName,
} from './ui.js';
import { campsitePayload, dancerPayload, vendorPayload, drumGroupPayload, parseQr, mountQr } from './qr.js';

const COMMON_TZ = [
  'America/Denver', 'America/Edmonton', 'America/Chicago', 'America/New_York', 'America/Toronto',
  'America/Phoenix', 'America/Los_Angeles', 'America/Vancouver', 'America/Winnipeg', 'America/Regina',
  'America/Halifax', 'America/St_Johns', 'America/Anchorage', 'Pacific/Honolulu', 'UTC',
];

// ---------------------------------------------------------------- setup ----

export async function renderSetup(p, ctx) {
  let localTz = 'America/Denver';
  try {
    localTz = Intl.DateTimeFormat().resolvedOptions().timeZone || localTz;
  } catch {
    // Keep the default.
  }
  return `
  <h1>Set up your powwow</h1>
  <p class="lead">One-time setup. Name the event and choose its days; a Grand Entry schedule and the contest categories are created for you and can be edited afterwards.</p>
  <form class="card form" data-form="setup">
    ${p && p.needKey ? field('Setup key', '<input name="setup_key" required autocomplete="off" placeholder="XXXX-XXXX-XXXX">', 'Printed once by the server when it first starts.') : ''}
    ${field('Event name', '<input name="name" required maxlength="80" placeholder="e.g. Eagle Creek Pow Wow">')}
    ${field('Location (optional)', '<input name="location" maxlength="160" placeholder="Fairgrounds, city">')}
    <div class="grid2">
      ${field('First day', '<input name="start_date" type="date" required>')}
      ${field('Last day', '<input name="end_date" type="date" required>')}
    </div>
    ${field('Time zone', `<input name="tz" list="tz-options" required value="${esc(localTz)}"><datalist id="tz-options">${COMMON_TZ.map((z) => `<option value="${z}"></option>`).join('')}</datalist>`, 'Grand Entry times are read in this zone.')}
    ${field('Staff PIN', '<input name="pin" type="password" inputmode="numeric" pattern="[0-9]{4,10}" minlength="4" maxlength="10" autocomplete="new-password" required>', '4 to 10 digits. Staff enter it to check dancers in and record points.')}
    <button class="btn btn-primary btn-block" type="submit">Create event</button>
  </form>`;
}

export function mountSetup(root, p, ctx) {
  bind(root, ctx.signal, {
    submit: {
      setup: async (form) => {
        clearFormError(form);
        const v = formValues(form);
        if (v.end_date < v.start_date) return showFormError(form, { message: 'The last day cannot be before the first day.' });
        if (!validTz(v.tz)) return showFormError(form, { message: 'Choose a time zone from the list.' });
        const body = {
          name: v.name,
          location: v.location,
          start_date: v.start_date,
          end_date: v.end_date,
          tz: v.tz,
          pin: v.pin,
        };
        if (v.setup_key) body.setup_key = v.setup_key;
        try {
          await busy(form.querySelector('[type=submit]'), () => api('POST', '/setup', body));
          ctx.invalidate();
          toast('Event created', 'ok');
          ctx.navigate('schedule');
        } catch (err) {
          showFormError(form, err);
        }
      },
    },
  });
}

// ------------------------------------------------------------- schedule ----

let lastSignature = '';

export async function renderSchedule(p, ctx) {
  const boot = await ctx.bootstrap();
  const tz = boot.event.tz;
  const sessions = boot.sessions.slice().sort((a, b) => a.starts_at.localeCompare(b.starts_at));
  lastSignature = sessions.map((s) => s.status).join(',');
  const next = sessions.find((s) => s.status !== 'closed');
  const days = groupBy(sessions, (s) => s.date);
  const where = boot.event.location ? ` · ${esc(boot.event.location)}` : '';
  return `
  <section class="card hero">
    <p class="eyebrow">${esc(fmtDateRange(boot.event.start_date, boot.event.end_date))}${where}</p>
    <h1>${esc(boot.event.name)}</h1>
    <p class="lead">Grand Entry times, dancer check-in and contest points.</p>
  </section>
  <div class="quick grid2">
    <a class="btn" href="#/register">Register to dance</a>
    <a class="btn" href="#/camp">Register a campsite</a>
  </div>
  ${nextCard(next, boot)}
  <h2>Grand Entry schedule</h2>
  ${
    days.length
      ? days
          .map(
            ([date, list]) => `
    <p class="day">${esc(fmtDay(date + 'T12:00:00Z', tz))}</p>
    <ul class="list card">${list.map((s) => sessionRow(s, tz)).join('')}</ul>`
          )
          .join('')
      : emptyBox('The schedule has not been posted yet. Check back soon.')
  }
  <p class="footnote">Check-in opens ${esc(minutesLabel(boot.rules.checkin_opens_min))} before Grand Entry and closes ${esc(minutesLabel(boot.rules.checkin_closes_min))} after it starts.${
    boot.rules.checkin ? ` Dancers earn ${boot.rules.checkin} point${boot.rules.checkin === 1 ? '' : 's'} for each Grand Entry check-in.` : ''
  }</p>`;
}

function nextCard(next, boot) {
  if (!next) {
    return '<section class="card next"><h2>Grand Entry</h2><p class="lead">Grand Entry sessions have ended for this gathering. Thank you for dancing with us.</p></section>';
  }
  const tz = boot.event.tz;
  const cls = next.status === 'live' ? 'is-live' : next.status === 'checkin_open' ? 'is-open' : '';
  return `
  <section class="card next ${cls}" aria-label="Next Grand Entry">
    <p class="eyebrow">${next.status === 'closed' ? 'Last' : 'Next'} Grand Entry</p>
    <div class="next-when">
      <span class="next-time">${esc(fmtTime(next.starts_at, tz))}</span>
      <span class="time">${esc(fmtDay(next.starts_at, tz))}</span>
      ${statusChip(next.status)}
    </div>
    <p><strong>${esc(next.label)}</strong></p>
    <p class="countdown" data-countdown="${next.starts_at}" data-opens="${next.checkin_opens_at}" data-closes="${next.checkin_closes_at}"></p>
    <p class="muted small" data-role="hint"></p>
    ${next.notes ? `<p>${esc(next.notes)}</p>` : ''}
  </section>`;
}

const sessionRow = (s, tz) => `
  <li class="row">
    <div><strong>${esc(s.label)}</strong>${s.notes ? `<div class="muted small">${esc(s.notes)}</div>` : ''}</div>
    <span class="col right"><span class="time">${esc(fmtTime(s.starts_at, tz))}</span>${statusChip(s.status)}</span>
  </li>`;

export function mountSchedule(root, p, ctx) {
  const tick = () => {
    const now = ctx.now().getTime();
    const tz = ctx.tz();
    for (const node of root.querySelectorAll('[data-countdown]')) {
      const start = Date.parse(node.dataset.countdown);
      const opens = Date.parse(node.dataset.opens);
      const closes = Date.parse(node.dataset.closes);
      let text;
      let hint;
      if (now < start) {
        text = `Grand Entry in ${describeRemaining(start - now)}`;
        hint = now < opens ? `Check-in opens in ${describeRemaining(opens - now)}` : 'Check-in is open now';
      } else if (now < closes) {
        text = now - start < 60000 ? 'Grand Entry is starting' : `Started ${describeRemaining(now - start)} ago`;
        hint = `Check-in closes at ${fmtTime(node.dataset.closes, tz)}`;
      } else {
        text = 'This session has ended';
        hint = '';
      }
      node.textContent = text;
      const hintNode = node.parentElement.querySelector('[data-role=hint]');
      if (hintNode) hintNode.textContent = hint;
    }
  };
  tick();
  ctx.every(1000, tick);
  // Session statuses change on their own; re-render only when they do.
  const poll = async () => {
    try {
      const boot = await ctx.bootstrap(true);
      const signature = boot.sessions.map((s) => s.status).join(',');
      if (signature !== lastSignature) ctx.refresh();
    } catch {
      // Offline: the countdown keeps running on the last known schedule.
    }
  };
  ctx.every(30000, poll);
  // Coming back after the phone slept or another app was in front: re-read the clock.
  ctx.onVisible(poll);
}

// ------------------------------------------------------------ categories ----

export function categorySelect(categories, selected) {
  const groups = groupBy(
    categories.filter((c) => !c.archived),
    (c) => c.age_group
  );
  const options = groups
    .map(
      ([age, list]) => `<optgroup label="${esc(age)}">${list.map((c) => `<option value="${c.id}"${String(c.id) === String(selected ?? '') ? ' selected' : ''}>${esc(c.division)} · ${esc(c.style)}</option>`).join('')}</optgroup>`
    )
    .join('');
  return field(
    'Contest category',
    `<select name="category_id" required><option value="">Choose a category</option>${options}</select>`,
    'The group you will dance in. Staff can change it later.'
  );
}

// --------------------------------------------------------------- paying ---- //

// The ways to pay at this powwow: a picker of the methods the event offers and
// one code at a time. The server decides which methods exist and builds the
// exact string each code encodes, so this page never writes a payment address
// of its own; the box carries that string in data-qr, as every code here does,
// and the app's own QR encoder draws it. Nothing at all when the event offers
// no way to pay (or the read fails): never an empty box.
export async function paySection(ctx) {
  let methods = [];
  try {
    methods = await api('GET', '/payment-methods');
  } catch (err) {
    return '';
  }
  if (!Array.isArray(methods) || !methods.length) return '';
  const first = methods[0];
  return `
  <section class="card" aria-label="Ways to pay">
    <h2>Pay</h2>
    <p class="muted">Choose a way to pay, then scan the code with your wallet or payment app.</p>
    <div class="row" role="group" aria-label="Ways to pay">
      ${methods
        .map(
          (m, index) => `<button class="btn" type="button" data-pay-method="${esc(m.method)}" data-pay-payload="${esc(m.payload)}" data-pay-handle="${esc(m.handle)}" data-pay-label="${esc(m.label)}" aria-pressed="${index === 0 ? 'true' : 'false'}">${esc(paymentName(m.method))}</button>`
        )
        .join('')}
    </div>
    <p class="mono" data-pay-current-handle>${esc(first.handle)}</p>
    <p class="muted small" data-pay-current-label>${esc(first.label)}</p>
    <div class="qr" data-qr="${esc(first.payload)}" data-qr-size="200" data-pay-qr></div>
    <p class="hint">The code carries the address and amount to send.</p>
  </section>`;
}

// Wire a picker paySection() drew: the chosen method's payload goes into the
// box's data-qr and the encoder draws it again. `signal` ends the listeners
// when the route changes, as every other handler here does.
export function mountPay(root, signal) {
  const buttons = Array.from(root.querySelectorAll('[data-pay-method]'));
  const box = root.querySelector('[data-pay-qr]');
  if (!buttons.length || !box) return;
  const handleLine = root.querySelector('[data-pay-current-handle]');
  const labelLine = root.querySelector('[data-pay-current-label]');
  const show = (chosen) => {
    handleLine.textContent = chosen.dataset.payHandle;
    labelLine.textContent = chosen.dataset.payLabel || '';
    box.setAttribute('data-qr', chosen.dataset.payPayload);
    box.textContent = '';
    mountQr(box);
    for (const other of buttons) other.setAttribute('aria-pressed', other === chosen ? 'true' : 'false');
  };
  for (const button of buttons) button.addEventListener('click', () => show(button), { signal });
  show(buttons[0]);
}

// ------------------------------------------------------------ register ----

export async function renderRegister(p, ctx) {
  const boot = await ctx.bootstrap();
  const v = store.get('regDraft', {}) || {};
  return `
  <h1>Register to dance</h1>
  <p class="lead">Choose your contest category and get your contestant number. Your pass lives on this phone; show it at Grand Entry check-in.</p>
  <form class="card form" data-form="register">
    <div class="grid2">
      ${field('First name', `<input name="first_name" required maxlength="60" autocomplete="given-name" value="${esc(v.first_name || '')}">`)}
      ${field('Last name', `<input name="last_name" required maxlength="60" autocomplete="family-name" value="${esc(v.last_name || '')}">`)}
    </div>
    ${categorySelect(boot.categories, v.category_id)}
    ${field('Nation, organization or drum (optional)', `<input name="affiliation" maxlength="80" value="${esc(v.affiliation || '')}">`)}
    ${field('Mobile phone', `<input name="phone" type="tel" inputmode="tel" required minlength="7" maxlength="20" autocomplete="tel" value="${esc(v.phone || '')}">`, 'Used to find your pass again on another phone. Only staff can see it.')}
    <button class="btn btn-primary btn-block" type="submit">Register and get my number</button>
  </form>
  ${await paySection(ctx)}`;
}

export function mountRegister(root, p, ctx) {
  mountPay(root, ctx.signal);
  bind(root, ctx.signal, {
    submit: {
      register: async (form) => {
        clearFormError(form);
        const v = formValues(form);
        store.set('regDraft', { first_name: v.first_name, last_name: v.last_name, category_id: v.category_id, affiliation: v.affiliation, phone: v.phone });
        try {
          const data = await busy(form.querySelector('[type=submit]'), () =>
            api('POST', '/dancers', {
              first_name: v.first_name,
              last_name: v.last_name,
              category_id: Number(v.category_id),
              affiliation: v.affiliation,
              phone: v.phone,
            })
          );
          store.del('regDraft');
          setPass({ id: data.dancer.id, token: data.dancer.token, number: data.dancer.number });
          store.set('pass-fresh', true);
          ctx.invalidate();
          ctx.navigate('pass');
        } catch (err) {
          showFormError(form, err);
        }
      },
    },
  });
}

// ---------------------------------------------------------------- pass ----

function lookupHtml(message) {
  return `
  <h1>Your dancer pass</h1>
  <p class="lead">Show your pass at Grand Entry check-in and follow your contest points.</p>
  ${message ? alertBox('warn', esc(message)) : ''}
  <form class="card form" data-form="lookup">
    <h2>Find my pass</h2>
    <div class="grid2">
      ${field('Contestant number', '<input name="number" inputmode="numeric" pattern="[0-9]*" required autocomplete="off">')}
      ${field('Last 4 digits of phone', '<input name="phone_last4" inputmode="numeric" pattern="[0-9]*" maxlength="4" required autocomplete="off">')}
    </div>
    <button class="btn btn-primary btn-block" type="submit">Find my pass</button>
    <p class="hint">Uses the phone number given at registration. No phone on file? Ask at the registration desk.</p>
  </form>
  <a class="btn btn-block" href="#/register">Register to dance</a>`;
}

export async function renderPass(p, ctx) {
  const saved = getPass();
  if (!saved || !saved.id || !saved.token) return lookupHtml('');
  let data;
  try {
    data = await api('GET', `/dancers/${saved.id}/pass`, undefined, { token: saved.token });
  } catch (err) {
    if (err.status === 401 || err.status === 403 || err.status === 404) {
      clearPass();
      return lookupHtml('That pass is no longer valid on this phone. Find it again below.');
    }
    throw err;
  }
  const boot = await ctx.bootstrap();
  const fresh = store.get('pass-fresh', false);
  store.del('pass-fresh');
  return passHtml(data.dancer, data.points, boot, fresh) + (await paySection(ctx));
}

function passHtml(d, points, boot, fresh) {
  const tz = boot.event.tz;
  const active = d.status === 'active';
  return `
  ${fresh ? alertBox('ok', '<strong>You are registered.</strong> Keep this pass on your phone — a screenshot works too. Staff scan the code at Grand Entry check-in.') : ''}
  <section class="card pass" aria-label="Your dancer pass">
    <div class="pass-head">
      <div class="pass-top">
        <p class="eyebrow">Contestant number</p>
        <div class="big-number">#${d.number}</div>
      </div>
      <div class="qr" data-qr="${dancerPayload(d.number)}" data-qr-size="164"></div>
      <div class="pass-id">
        <h1>${esc(d.name)}</h1>
        <p>${esc(d.category.name)}</p>
        ${d.affiliation ? `<p class="muted">${esc(d.affiliation)}</p>` : ''}
      </div>
    </div>
    ${active ? '' : alertBox('danger', 'This registration was withdrawn. Staff at the registration desk can restore it.')}
    <div class="grid3 stats">
      <div class="stat"><b>${d.points}</b><span>Points</span></div>
      <div class="stat"><b>${d.rank ? '#' + d.rank : '–'}</b><span>Rank</span></div>
      <div class="stat"><b>${d.checkins.length}</b><span>Grand Entries</span></div>
    </div>
  </section>
  <details class="card" open>
    <summary><span>Check-in history</span><span class="muted small">${d.checkins.length}</span></summary>
    ${
      d.checkins.length
        ? `<ul class="list">${d.checkins
            .map(
              (c) => `<li><strong>${esc(c.label)}</strong> <span class="muted">· ${esc(fmtStamp(c.checked_at, tz))}</span>${c.forced ? ' <span class="chip">Late</span>' : ''}</li>`
            )
            .join('')}</ul>`
        : `<p class="muted">Not checked in yet. Check-in opens ${esc(minutesLabel(boot.rules.checkin_opens_min))} before Grand Entry.</p>`
    }
  </details>
  <details class="card">
    <summary><span>Points</span><span class="muted small">${d.points} total</span></summary>
    <ul class="list ledger">${ledgerRows(points, tz)}</ul>
  </details>
  <section class="card">
    <h2>Registration details</h2>
    <dl class="facts">
      <div><dt>Phone</dt><dd>${esc(d.phone || 'Not given')}</dd></div>
      <div><dt>Status</dt><dd>${active ? 'Active' : 'Withdrawn'}</dd></div>
    </dl>
    <div class="row actions">
      ${active ? '<button class="btn" data-action="edit" aria-expanded="false" aria-controls="pass-edit">Edit details</button>' : ''}
      ${active ? '<button class="btn btn-danger" data-action="withdraw">Withdraw</button>' : ''}
      <button class="btn btn-ghost" data-action="forget">Remove from this phone</button>
    </div>
    <form id="pass-edit" class="form" data-form="pass-edit" hidden>
      ${categorySelect(boot.categories, d.category.id)}
      ${field('Nation, organization or drum', `<input name="affiliation" maxlength="80" value="${esc(d.affiliation || '')}">`)}
      ${field('Mobile phone', `<input name="phone" type="tel" inputmode="tel" minlength="7" maxlength="20" value="${esc(d.phone || '')}">`)}
      <div class="row actions"><button class="btn btn-primary" type="submit">Save changes</button><button class="btn btn-ghost" type="button" data-action="edit-close">Cancel</button></div>
    </form>
  </section>`;
}

export function mountPass(root, p, ctx) {
  const saved = getPass();
  if (!saved) {
    bind(root, ctx.signal, {
      submit: {
        lookup: async (form) => {
          clearFormError(form);
          const v = formValues(form);
          try {
            const data = await busy(form.querySelector('[type=submit]'), () =>
              api('POST', '/dancers/lookup', { number: Number(v.number), phone_last4: v.phone_last4 })
            );
            setPass({ id: data.dancer.id, token: data.dancer.token, number: data.dancer.number });
            toast('Pass found and saved on this phone', 'ok');
            ctx.refresh();
          } catch (err) {
            showFormError(form, err);
          }
        },
      },
    });
    return;
  }
  const auth = { token: saved.token };
  mountPay(root, ctx.signal);
  bind(root, ctx.signal, {
    click: {
      edit: (btn) => {
        const form = document.getElementById('pass-edit');
        form.hidden = !form.hidden;
        btn.setAttribute('aria-expanded', String(!form.hidden));
        if (!form.hidden) form.querySelector('select, input')?.focus();
      },
      'edit-close': () => {
        const form = document.getElementById('pass-edit');
        form.hidden = true;
        root.querySelector('[data-action=edit]')?.setAttribute('aria-expanded', 'false');
      },
      withdraw: async (btn) => {
        if (!confirmAction('Withdraw this registration? Staff can restore it later.')) return;
        try {
          await busy(btn, () => api('DELETE', `/dancers/${saved.id}`, undefined, auth));
          toast('Registration withdrawn');
          ctx.refresh();
        } catch (err) {
          toast(err.message, 'danger');
        }
      },
      forget: () => {
        if (!confirmAction('Remove this pass from this phone? The registration stays; find it again with your number and phone.')) return;
        clearPass();
        ctx.refresh();
      },
    },
    submit: {
      'pass-edit': async (form) => {
        clearFormError(form);
        const v = formValues(form);
        try {
          await busy(form.querySelector('[type=submit]'), () =>
            api('PATCH', `/dancers/${saved.id}`, { category_id: Number(v.category_id), affiliation: v.affiliation, phone: v.phone }, auth)
          );
          toast('Details saved', 'ok');
          ctx.refresh();
        } catch (err) {
          showFormError(form, err);
        }
      },
    },
  });
}

// ------------------------------------------------------------ standings ----

function standingsTable(rows, mine) {
  return `<div class="table-wrap"><table class="table">
    <thead><tr><th scope="col">Rank</th><th scope="col">Dancer</th><th scope="col" class="num">Check-ins</th><th scope="col" class="num">Points</th></tr></thead>
    <tbody>${rows
      .map(
        (r) => `<tr${r.id === mine ? ' class="me"' : ''}><td>${r.rank ?? ''}</td><td>#${r.number} ${esc(r.name)}</td><td class="num">${r.checkins}</td><td class="num"><strong>${r.points}</strong></td></tr>`
      )
      .join('')}</tbody>
  </table></div>`;
}

export async function renderStandings(p, ctx) {
  const [boot, data] = await Promise.all([ctx.bootstrap(), api('GET', '/standings')]);
  const mine = getPass()?.id ?? null;
  const sections = data.categories.filter((s) => s.rows.length > 0);
  const royals = data.royalty;
  return `
  <h1>Points &amp; standings</h1>
  <p class="lead">Contest points by category${
    boot.rules.checkin ? ` — ${boot.rules.checkin} point${boot.rules.checkin === 1 ? '' : 's'} for each Grand Entry check-in` : ''
  }, plus placement points${
    sections.length ? '' : '. Standings appear after the first Grand Entry check-in.'
  }.</p>
  ${
    royals.length
      ? `<section class="card"><h2>Royalty</h2><div class="table-wrap"><table class="table">
          <thead><tr><th scope="col">Rank</th><th scope="col">Candidate</th><th scope="col">Title</th><th scope="col" class="num">Points</th></tr></thead>
          <tbody>${royals
            .map(
              (r) => `<tr><td>${r.rank ?? ''}</td><td>${r.number ? '#' + r.number + ' ' : ''}${esc(r.name)}</td><td>${esc(r.title || '')}${r.division ? ` <span class="muted">· ${esc(r.division)}</span>` : ''}</td><td class="num"><strong>${r.points}</strong></td></tr>`
            )
            .join('')}</tbody></table></div></section>`
      : ''
  }
  <h2>Contest categories</h2>
  ${
    sections.length
      ? sections
          .map(
            (s, i) => `<details class="card"${i === 0 ? ' open' : ''}><summary><span>${esc(s.category.name)}</span><span class="muted small">${s.rows.length} dancer${s.rows.length === 1 ? '' : 's'}</span></summary>${standingsTable(s.rows, mine)}</details>`
          )
          .join('')
      : emptyBox('No contest points recorded yet.')
  }
  <p class="footnote">Ties share a rank.</p>`;
}

// ---------------------------------------------------------------- camp ----

const dayBefore = (iso) => new Date(Date.parse(iso + 'T12:00:00Z') - 86400000).toISOString().slice(0, 10);

function arrivalDays(ev, tz) {
  const days = [];
  const first = dayBefore(ev.start_date);
  for (let d = first; d <= ev.end_date; d = dayAfter(d)) {
    const early = d === dayBefore(ev.start_date) ? ' (early arrival)' : '';
    days.push({ value: d, label: `${fmtDay(d + 'T12:00:00Z', tz)}${early}` });
  }
  return days;
}

const dayAfter = (iso) => new Date(Date.parse(iso + 'T12:00:00Z') + 86400000).toISOString().slice(0, 10);

function campFormHtml(boot, message) {
  const v = store.get('campDraft', {}) || {};
  const tz = boot.event.tz;
  const days = arrivalDays(boot.event, tz);
  const arrival = days.some((d) => d.value === v.arrival_date) ? v.arrival_date : boot.event.start_date;
  return `
  <h1>Campsite registration</h1>
  <p class="lead">Register your campsite before you arrive, then show your campsite code at the campground gate to check in.</p>
  ${message ? alertBox('warn', esc(message)) : ''}
  <form class="card form" data-form="camp">
    <h2>Register a campsite</h2>
    ${field('Lead camper name', `<input name="lead_name" required maxlength="60" autocomplete="name" value="${esc(v.lead_name || '')}">`)}
    ${field('Mobile phone', `<input name="phone" type="tel" inputmode="tel" required minlength="7" maxlength="20" autocomplete="tel" value="${esc(v.phone || '')}">`)}
    <div class="grid2">
      ${field('People in camp', `<input name="party_size" type="number" min="1" max="40" required inputmode="numeric" value="${Number(v.party_size) || 2}">`)}
      ${field('Arrival day', `<select name="arrival_date">${days.map((d) => `<option value="${d.value}"${d.value === arrival ? ' selected' : ''}>${esc(d.label)}</option>`).join('')}</select>`)}
    </div>
    ${field('What are you camping in?', `<select name="unit_type">${Object.entries(UNITS).map(([k, label]) => `<option value="${k}"${k === (v.unit_type || 'tent') ? ' selected' : ''}>${label}</option>`).join('')}</select>`)}
    ${field('Size or details (optional)', `<input name="unit_detail" maxlength="40" placeholder="e.g. 30 ft RV, 18 ft tipi" value="${esc(v.unit_detail || '')}">`)}
    <label class="check"><input type="checkbox" name="power" value="1"${v.power ? ' checked' : ''}> Need an electrical hook-up</label>
    ${field('Anything the campground crew should know? (optional)', `<textarea name="notes" maxlength="300">${esc(v.notes || '')}</textarea>`)}
    <button class="btn btn-primary btn-block" type="submit">Register campsite</button>
  </form>
  <form class="card form" data-form="camp-lookup">
    <h2>Already registered?</h2>
    ${field('Campsite code', '<input name="code" required maxlength="6" autocomplete="off" class="mono" placeholder="e.g. K7PW2X">')}
    <button class="btn btn-block" type="submit">Show my campsite</button>
  </form>`;
}

export async function renderCamp(p, ctx) {
  const boot = await ctx.bootstrap();
  const pay = await paySection(ctx);
  const code = getCamp();
  if (!code) return campFormHtml(boot, '') + pay;
  try {
    const data = await api('GET', `/campsites/${encodeURIComponent(code)}`);
    return campCardHtml(data.campsite, boot) + pay;
  } catch (err) {
    if (err.status === 404) {
      clearCamp();
      return campFormHtml(boot, 'That campsite code is not recognised. Register below.') + pay;
    }
    throw err;
  }
}

function campCardHtml(c, boot) {
  const tz = boot.event.tz;
  const [label, cls] = CAMP_STATUS[c.status] || ['Registered', 'chip-info'];
  let note;
  if (c.status === 'registered') note = alertBox('info', '<strong>Registered.</strong> Show this code at the campground gate to check in.');
  else if (c.status === 'checked_in') note = alertBox('ok', `<strong>Checked in.</strong> Welcome!${c.checked_in_at ? ` Arrived ${esc(fmtStamp(c.checked_in_at, tz))}.` : ''}`);
  else if (c.status === 'departed') note = alertBox('info', 'Checked out. Safe travels.');
  else note = alertBox('danger', 'This registration was cancelled. Ask at the gate if that was a mistake.');
  const editable = c.status === 'registered';
  const v = { lead_name: c.lead_name, phone: c.phone, party_size: c.party_size, unit_type: c.unit_type, unit_detail: c.unit_detail, power: c.power, arrival_date: c.arrival_date, notes: c.notes };
  return `
  <h1>Campsite pass</h1>
  <section class="card pass" aria-label="Campsite pass">
    <div class="pass-head">
      <div class="pass-top">
        <p class="eyebrow">Campsite code</p>
        <div class="big-number mono">${esc(c.code)}</div>
      </div>
      <div class="qr" data-qr="${campsitePayload(c.code)}" data-qr-size="164"></div>
      <div class="pass-id">
        <h2>${esc(c.lead_name)}</h2>
        <p>${c.party_size} ${c.party_size === 1 ? 'person' : 'people'} · ${esc(UNITS[c.unit_type] || c.unit_type)}${c.unit_detail ? ` · ${esc(c.unit_detail)}` : ''}</p>
        ${c.power ? '<p>Needs an electrical hook-up</p>' : ''}
        <p class="muted">Arriving ${esc(fmtDay(c.arrival_date + 'T12:00:00Z', tz))}</p>
        ${c.spot ? `<p>Spot <strong>${esc(c.spot)}</strong></p>` : ''}
      </div>
    </div>
    <p class="pass-status"><span class="chip ${cls}">${label}</span></p>
    ${note}
  </section>
  ${
    editable
      ? `<section class="card">
          <h2>Registration details</h2>
          <dl class="facts"><div><dt>Phone</dt><dd>${esc(c.phone)}</dd></div>${c.notes ? `<div><dt>Notes</dt><dd>${esc(c.notes)}</dd></div>` : ''}</dl>
          <div class="row actions">
            <button class="btn" data-action="edit" aria-expanded="false" aria-controls="camp-edit">Edit details</button>
            <button class="btn btn-danger" data-action="cancel">Cancel registration</button>
          </div>
          <form id="camp-edit" class="form" data-form="camp-edit" hidden>
            ${field('Lead camper name', `<input name="lead_name" required maxlength="60" value="${esc(c.lead_name)}">`)}
            ${field('Mobile phone', `<input name="phone" type="tel" inputmode="tel" required minlength="7" maxlength="20" value="${esc(c.phone)}">`)}
            <div class="grid2">
              ${field('People in camp', `<input name="party_size" type="number" min="1" max="40" required inputmode="numeric" value="${c.party_size}">`)}
              ${field('Arrival day', `<select name="arrival_date">${arrivalDays(boot.event, tz).map((d) => `<option value="${d.value}"${d.value === c.arrival_date ? ' selected' : ''}>${esc(d.label)}</option>`).join('')}</select>`)}
            </div>
            ${field('What are you camping in?', `<select name="unit_type">${Object.entries(UNITS).map(([k, label]) => `<option value="${k}"${k === c.unit_type ? ' selected' : ''}>${label}</option>`).join('')}</select>`)}
            ${field('Size or details (optional)', `<input name="unit_detail" maxlength="40" value="${esc(c.unit_detail || '')}">`)}
            <label class="check"><input type="checkbox" name="power" value="1"${c.power ? ' checked' : ''}> Need an electrical hook-up</label>
            ${field('Anything the campground crew should know? (optional)', `<textarea name="notes" maxlength="300">${esc(c.notes || '')}</textarea>`)}
            <div class="row actions"><button class="btn btn-primary" type="submit">Save changes</button><button class="btn btn-ghost" type="button" data-action="edit-close">Cancel</button></div>
          </form>
        </section>`
      : ''
  }
  <button class="btn btn-ghost btn-block" data-action="forget">Remove this campsite from this phone</button>`;
}

const campBody = (v) => ({
  lead_name: v.lead_name,
  phone: v.phone,
  party_size: Number(v.party_size),
  unit_type: v.unit_type,
  unit_detail: v.unit_detail,
  power: v.power === '1' || v.power === true,
  arrival_date: v.arrival_date,
  notes: v.notes,
});

export function mountCamp(root, p, ctx) {
  const code = getCamp();
  mountPay(root, ctx.signal);
  bind(root, ctx.signal, {
    submit: {
      camp: async (form) => {
        clearFormError(form);
        const v = formValues(form);
        store.set('campDraft', v);
        try {
          const data = await busy(form.querySelector('[type=submit]'), () => api('POST', '/campsites', campBody(v)));
          store.del('campDraft');
          setCamp(data.campsite.code);
          toast('Campsite registered', 'ok');
          ctx.refresh();
        } catch (err) {
          showFormError(form, err);
        }
      },
      'camp-lookup': async (form) => {
        clearFormError(form);
        const v = formValues(form);
        const normalized = v.code.toUpperCase().replace(/[^A-Z0-9]/g, '');
        try {
          await busy(form.querySelector('[type=submit]'), () => api('GET', `/campsites/${encodeURIComponent(normalized)}`));
          setCamp(normalized);
          toast('Campsite pass saved on this phone', 'ok');
          ctx.refresh();
        } catch (err) {
          showFormError(form, err);
        }
      },
      'camp-edit': async (form) => {
        clearFormError(form);
        const v = formValues(form);
        try {
          await busy(form.querySelector('[type=submit]'), () => api('PATCH', `/campsites/${encodeURIComponent(code)}`, campBody(v)));
          toast('Campsite details saved', 'ok');
          ctx.refresh();
        } catch (err) {
          showFormError(form, err);
        }
      },
    },
    click: {
      edit: (btn) => {
        const form = document.getElementById('camp-edit');
        form.hidden = !form.hidden;
        btn.setAttribute('aria-expanded', String(!form.hidden));
      },
      'edit-close': () => {
        document.getElementById('camp-edit').hidden = true;
        root.querySelector('[data-action=edit]')?.setAttribute('aria-expanded', 'false');
      },
      cancel: async (btn) => {
        if (!confirmAction('Cancel this campsite registration?')) return;
        try {
          await busy(btn, () => api('POST', `/campsites/${encodeURIComponent(code)}/cancel`));
          toast('Campsite registration cancelled');
          ctx.refresh();
        } catch (err) {
          toast(err.message, 'danger');
        }
      },
      forget: () => {
        clearCamp();
        ctx.refresh();
      },
    },
  });
}

// -------------------------------------------------------------- vendors ----

// The questions every vendor answers, prefilled from `v` when editing. With
// `autofill` the browser may fill them in for the vendor on their own phone.
export function vendorFields(boot, v = {}, { autofill = false } = {}) {
  const days = arrivalDays(boot.event, boot.event.tz);
  const type = v.vendor_type || '';
  const ac = (kind) => (autofill ? ` autocomplete="${kind}"` : '');
  return `
    <div class="grid2">
      ${field('Business or vendor name', `<input name="name" required maxlength="60"${ac('organization')} value="${esc(v.name || '')}">`)}
      ${field('Contact person', `<input name="contact_name" required maxlength="60"${ac('name')} value="${esc(v.contact_name || '')}">`)}
    </div>
    ${field('Mobile phone', `<input name="phone" type="tel" inputmode="tel" required minlength="7" maxlength="20"${ac('tel')} value="${esc(v.phone || '')}">`)}
    <div class="grid2">
      ${field('Kind of vendor', `<select name="vendor_type" required><option value=""${type ? '' : ' selected'}>Choose one</option>${Object.entries(VENDOR_TYPES).map(([k, label]) => `<option value="${k}"${k === type ? ' selected' : ''}>${label}</option>`).join('')}</select>`)}
      ${field('Booth spaces', `<input name="spaces" type="number" min="1" max="10" required inputmode="numeric" value="${Number(v.spaces) || 1}">`, 'One space per booth or table.')}
    </div>
    ${field('What you bring (optional)', `<input name="goods" maxlength="200" placeholder="e.g. beadwork, silver, fry bread" value="${esc(v.goods || '')}">`)}
    ${field('Booth details (optional)', `<input name="booth_detail" maxlength="40" placeholder="e.g. 10x10 canopy, two tables" value="${esc(v.booth_detail || '')}">`)}
    ${field('Arrival day', `<select name="arrival_date">${days.map((d) => `<option value="${d.value}"${d.value === v.arrival_date ? ' selected' : ''}>${esc(d.label)}</option>`).join('')}</select>`)}
    <label class="check"><input type="checkbox" name="power" value="1"${v.power ? ' checked' : ''}> Need an electrical hook-up</label>
    ${field('Anything the vendor crew should know? (optional)', `<textarea name="notes" maxlength="300">${esc(v.notes || '')}</textarea>`)}`;
}

// What the registration and edit forms send.
export const vendorBody = (v) => ({
  name: v.name,
  contact_name: v.contact_name,
  phone: v.phone,
  vendor_type: v.vendor_type,
  goods: v.goods,
  spaces: Number(v.spaces),
  booth_detail: v.booth_detail,
  power: v.power === '1' || v.power === true,
  arrival_date: v.arrival_date,
  notes: v.notes,
});

function vendorFormHtml(boot, message) {
  const v = store.get('vendorDraft', {}) || {};
  const days = arrivalDays(boot.event, boot.event.tz);
  const arrival = days.some((d) => d.value === v.arrival_date) ? v.arrival_date : boot.event.start_date;
  return `
  <h1>Vendor registration</h1>
  <p class="lead">Register your booth before you arrive, then show your vendor code at vendor check-in.</p>
  ${message ? alertBox('warn', esc(message)) : ''}
  <form class="card form" data-form="vendor">
    <h2>Register as a vendor</h2>
    ${vendorFields(boot, { ...v, arrival_date: arrival }, { autofill: true })}
    <button class="btn btn-primary btn-block" type="submit">Register as a vendor</button>
  </form>
  <form class="card form" data-form="vendor-lookup">
    <h2>Already registered?</h2>
    ${field('Vendor code', '<input name="code" required maxlength="30" autocomplete="off" class="mono" placeholder="e.g. K7PW2X">')}
    <button class="btn btn-block" type="submit">Show my vendor pass</button>
  </form>`;
}

export async function renderVendors(p, ctx) {
  const boot = await ctx.bootstrap();
  const pay = await paySection(ctx);
  const code = getVendor();
  if (!code) return vendorFormHtml(boot, '') + pay;
  try {
    const data = await api('GET', `/vendors/${encodeURIComponent(code)}`);
    return vendorCardHtml(data.vendor, boot) + pay;
  } catch (err) {
    if (err.status === 404) {
      clearVendor();
      return vendorFormHtml(boot, 'That vendor code is not recognised. Register below.') + pay;
    }
    throw err;
  }
}

function vendorCardHtml(v, boot) {
  const tz = boot.event.tz;
  const [label, cls] = VENDOR_STATUS[v.status] || ['Registered', 'chip-info'];
  let note;
  if (v.status === 'registered') note = alertBox('info', '<strong>Registered.</strong> Show this code at vendor check-in when you arrive.');
  else if (v.status === 'checked_in') note = alertBox('ok', `<strong>Checked in.</strong> Welcome!${v.checked_in_at ? ` Arrived ${esc(fmtStamp(v.checked_in_at, tz))}.` : ''}`);
  else if (v.status === 'departed') note = alertBox('info', 'Checked out. Thank you for being with us.');
  else note = alertBox('danger', 'This registration was cancelled. Ask at vendor check-in if that was a mistake.');
  const editable = v.status === 'registered';
  return `
  <h1>Vendor pass</h1>
  <section class="card pass" aria-label="Vendor pass">
    <div class="pass-head">
      <div class="pass-top">
        <p class="eyebrow">Vendor code</p>
        <div class="big-number mono">${esc(v.code)}</div>
      </div>
      <div class="qr" data-qr="${vendorPayload(v.code)}" data-qr-size="164"></div>
      <div class="pass-id">
        <h2>${esc(v.name)}</h2>
        <p>${esc(VENDOR_TYPES[v.vendor_type] || v.vendor_type)} · ${v.spaces} ${v.spaces === 1 ? 'booth space' : 'booth spaces'}</p>
        ${v.goods ? `<p>${esc(v.goods)}</p>` : ''}
        ${v.booth_detail ? `<p class="muted">${esc(v.booth_detail)}</p>` : ''}
        ${v.power ? '<p>Needs an electrical hook-up</p>' : ''}
        <p class="muted">Arriving ${esc(fmtDay(v.arrival_date + 'T12:00:00Z', tz))}</p>
        ${v.booth ? `<p>Booth <strong>${esc(v.booth)}</strong></p>` : ''}
      </div>
    </div>
    <p class="pass-status"><span class="chip ${cls}">${label}</span></p>
    ${note}
  </section>
  ${
    editable
      ? `<section class="card">
          <h2>Registration details</h2>
          <dl class="facts"><div><dt>Contact</dt><dd>${esc(v.contact_name)}</dd></div><div><dt>Phone</dt><dd>${esc(v.phone)}</dd></div>${v.notes ? `<div><dt>Notes</dt><dd>${esc(v.notes)}</dd></div>` : ''}</dl>
          <div class="row actions">
            <button class="btn" data-action="edit" aria-expanded="false" aria-controls="vendor-edit">Edit details</button>
            <button class="btn btn-danger" data-action="cancel">Cancel registration</button>
          </div>
          <form id="vendor-edit" class="form" data-form="vendor-edit" hidden>
            ${vendorFields(boot, v)}
            <div class="row actions"><button class="btn btn-primary" type="submit">Save changes</button><button class="btn btn-ghost" type="button" data-action="edit-close">Cancel</button></div>
          </form>
        </section>`
      : ''
  }
  <button class="btn btn-ghost btn-block" data-action="forget">Remove this vendor from this phone</button>`;
}

export function mountVendors(root, p, ctx) {
  const code = getVendor();
  mountPay(root, ctx.signal);
  bind(root, ctx.signal, {
    submit: {
      vendor: async (form) => {
        clearFormError(form);
        const v = formValues(form);
        store.set('vendorDraft', v);
        try {
          const data = await busy(form.querySelector('[type=submit]'), () => api('POST', '/vendors', vendorBody(v)));
          store.del('vendorDraft');
          setVendor(data.vendor.code);
          toast('Vendor registered', 'ok');
          ctx.refresh();
        } catch (err) {
          showFormError(form, err);
        }
      },
      'vendor-lookup': async (form) => {
        clearFormError(form);
        const v = formValues(form);
        // A pass read with the phone camera arrives as a code or as its link.
        const hit = parseQr(v.code);
        if (hit && hit.kind !== 'vendor') return showFormError(form, { message: `That code is a ${hit.kind.replace('_', ' ')} pass, not a vendor code.` });
        const normalized = hit ? hit.code : v.code.toUpperCase().replace(/[^A-Z0-9]/g, '');
        try {
          await busy(form.querySelector('[type=submit]'), () => api('GET', `/vendors/${encodeURIComponent(normalized)}`));
          setVendor(normalized);
          toast('Vendor pass saved on this phone', 'ok');
          ctx.refresh();
        } catch (err) {
          showFormError(form, err);
        }
      },
      'vendor-edit': async (form) => {
        clearFormError(form);
        const v = formValues(form);
        try {
          await busy(form.querySelector('[type=submit]'), () => api('PATCH', `/vendors/${encodeURIComponent(code)}`, vendorBody(v)));
          toast('Vendor details saved', 'ok');
          ctx.refresh();
        } catch (err) {
          showFormError(form, err);
        }
      },
    },
    click: {
      edit: (btn) => {
        const form = document.getElementById('vendor-edit');
        form.hidden = !form.hidden;
        btn.setAttribute('aria-expanded', String(!form.hidden));
      },
      'edit-close': () => {
        document.getElementById('vendor-edit').hidden = true;
        root.querySelector('[data-action=edit]')?.setAttribute('aria-expanded', 'false');
      },
      cancel: async (btn) => {
        if (!confirmAction('Cancel this vendor registration?')) return;
        try {
          await busy(btn, () => api('POST', `/vendors/${encodeURIComponent(code)}/cancel`));
          toast('Vendor registration cancelled');
          ctx.refresh();
        } catch (err) {
          toast(err.message, 'danger');
        }
      },
      forget: () => {
        clearVendor();
        ctx.refresh();
      },
    },
  });
}

// ---------------------------------------------------------- drum groups ----

// The questions a drum group's leader answers, prefilled from `v` when editing.
// A group is one registration: its members are not listed here on purpose.
export function drumGroupFields(v = {}, { autofill = false } = {}) {
  const ac = (kind) => (autofill ? ` autocomplete="${kind}"` : '');
  return `
    <div class="grid2">
      ${field('Drum group name', `<input name="name" required maxlength="60"${ac('organization')} value="${esc(v.name || '')}">`)}
      ${field('Lead singer or contact', `<input name="contact_name" required maxlength="60"${ac('name')} value="${esc(v.contact_name || '')}">`)}
    </div>
    ${field('Mobile phone', `<input name="phone" type="tel" inputmode="tel" required minlength="7" maxlength="20"${ac('tel')} value="${esc(v.phone || '')}">`, 'Used to reach the group during the gathering. Only staff can see it.')}
    <div class="grid2">
      ${field('Singers in the group', `<input name="group_size" type="number" min="1" max="40" required inputmode="numeric" value="${Number(v.group_size) || 1}">`)}
      ${field('Drums you bring', `<input name="drums" type="number" min="1" max="10" required inputmode="numeric" value="${Number(v.drums) || 1}">`, 'One big drum, plus any hand drums.')}
    </div>
    ${field('Anything the drum crew should know? (optional)', `<textarea name="notes" maxlength="300">${esc(v.notes || '')}</textarea>`)}`;
}

// What the registration and edit forms send.
export const drumGroupBody = (v) => ({
  name: v.name,
  contact_name: v.contact_name,
  phone: v.phone,
  group_size: Number(v.group_size),
  drums: Number(v.drums),
  notes: v.notes,
});

function drumGroupFormHtml(message) {
  const v = store.get('drumGroupDraft', {}) || {};
  return `
  <h1>Drum group registration</h1>
  <p class="lead">Register the group once and show its code at drum check-in. The group is checked in as a whole and earns points for each Grand Entry it sings at.</p>
  ${message ? alertBox('warn', esc(message)) : ''}
  <form class="card form" data-form="drum-group">
    <h2>Register a drum group</h2>
    ${drumGroupFields(v, { autofill: true })}
    <button class="btn btn-primary btn-block" type="submit">Register the drum group</button>
  </form>
  <form class="card form" data-form="drum-lookup">
    <h2>Already registered?</h2>
    ${field('Drum group code', '<input name="code" required maxlength="30" autocomplete="off" class="mono" placeholder="e.g. K7PW2X">')}
    <button class="btn btn-block" type="submit">Show my drum group pass</button>
  </form>`;
}

export async function renderDrums(p, ctx) {
  const boot = await ctx.bootstrap();
  const code = getDrumGroup();
  if (!code) return drumGroupFormHtml('');
  try {
    const data = await api('GET', `/drum-groups/${encodeURIComponent(code)}`);
    return drumGroupCardHtml(data.drum_group, boot);
  } catch (err) {
    if (err.status === 404) {
      clearDrumGroup();
      return drumGroupFormHtml('That drum group code is not recognised. Register below.');
    }
    throw err;
  }
}

function drumGroupCardHtml(g, boot) {
  const tz = boot.event.tz;
  const [label, cls] = DRUM_GROUP_STATUS[g.status] || ['Registered', 'chip-info'];
  let note;
  if (g.status === 'registered') note = alertBox('info', '<strong>Registered.</strong> Show this code at drum check-in when you arrive.');
  else if (g.status === 'checked_in') note = alertBox('ok', `<strong>Checked in.</strong> Welcome!${g.checked_in_at ? ` Arrived ${esc(fmtStamp(g.checked_in_at, tz))}.` : ''}`);
  else if (g.status === 'departed') note = alertBox('info', 'Checked out. Thank you for singing with us.');
  else note = alertBox('danger', 'This registration was cancelled. Ask at drum check-in if that was a mistake.');
  const editable = g.status === 'registered';
  return `
  <h1>Drum group pass</h1>
  <section class="card pass" aria-label="Drum group pass">
    <div class="pass-head">
      <div class="pass-top">
        <p class="eyebrow">Drum group code</p>
        <div class="big-number mono">${esc(g.code)}</div>
      </div>
      <div class="qr" data-qr="${drumGroupPayload(g.code)}" data-qr-size="164"></div>
      <div class="pass-id">
        <h2>${esc(g.name)}</h2>
        <p>${g.group_size} ${g.group_size === 1 ? 'singer' : 'singers'} · ${g.drums} ${g.drums === 1 ? 'drum' : 'drums'}</p>
        ${g.drum ? `<p>Drum <strong>${esc(g.drum)}</strong></p>` : ''}
        <p class="muted">Led by ${esc(g.contact_name)}</p>
      </div>
    </div>
    <p class="pass-status"><span class="chip ${cls}">${label}</span> <span class="chip">${g.points} pts</span></p>
    ${note}
  </section>
  ${
    editable
      ? `<section class="card">
          <h2>Registration details</h2>
          <dl class="facts"><div><dt>Contact</dt><dd>${esc(g.contact_name)}</dd></div><div><dt>Phone</dt><dd>${esc(g.phone)}</dd></div>${g.notes ? `<div><dt>Notes</dt><dd>${esc(g.notes)}</dd></div>` : ''}</dl>
          <div class="row actions">
            <button class="btn" data-action="edit" aria-expanded="false" aria-controls="drum-edit">Edit details</button>
            <button class="btn btn-danger" data-action="cancel">Cancel registration</button>
          </div>
          <form id="drum-edit" class="form" data-form="drum-edit" hidden>
            ${drumGroupFields(g)}
            <div class="row actions"><button class="btn btn-primary" type="submit">Save changes</button><button class="btn btn-ghost" type="button" data-action="edit-close">Cancel</button></div>
          </form>
        </section>`
      : ''
  }
  <button class="btn btn-ghost btn-block" data-action="forget">Remove this drum group from this phone</button>`;
}

export function mountDrums(root, p, ctx) {
  const code = getDrumGroup();
  bind(root, ctx.signal, {
    submit: {
      'drum-group': async (form) => {
        clearFormError(form);
        const v = formValues(form);
        store.set('drumGroupDraft', v);
        try {
          const data = await busy(form.querySelector('[type=submit]'), () => api('POST', '/drum-groups', drumGroupBody(v)));
          store.del('drumGroupDraft');
          setDrumGroup(data.drum_group.code);
          toast('Drum group registered', 'ok');
          ctx.refresh();
        } catch (err) {
          showFormError(form, err);
        }
      },
      'drum-lookup': async (form) => {
        clearFormError(form);
        const v = formValues(form);
        // A pass read with the phone camera arrives as a code or as its link.
        const hit = parseQr(v.code);
        if (hit && hit.kind !== 'drum_group') return showFormError(form, { message: `That code is a ${hit.kind.replace('_', ' ')} pass, not a drum group code.` });
        const normalized = hit ? hit.code : v.code.toUpperCase().replace(/[^A-Z0-9]/g, '');
        try {
          await busy(form.querySelector('[type=submit]'), () => api('GET', `/drum-groups/${encodeURIComponent(normalized)}`));
          setDrumGroup(normalized);
          toast('Drum group pass saved on this phone', 'ok');
          ctx.refresh();
        } catch (err) {
          showFormError(form, err);
        }
      },
      'drum-edit': async (form) => {
        clearFormError(form);
        const v = formValues(form);
        try {
          await busy(form.querySelector('[type=submit]'), () => api('PATCH', `/drum-groups/${encodeURIComponent(code)}`, drumGroupBody(v)));
          toast('Drum group details saved', 'ok');
          ctx.refresh();
        } catch (err) {
          showFormError(form, err);
        }
      },
    },
    click: {
      edit: (btn) => {
        const form = document.getElementById('drum-edit');
        form.hidden = !form.hidden;
        btn.setAttribute('aria-expanded', String(!form.hidden));
      },
      'edit-close': () => {
        document.getElementById('drum-edit').hidden = true;
        root.querySelector('[data-action=edit]')?.setAttribute('aria-expanded', 'false');
      },
      cancel: async (btn) => {
        if (!confirmAction('Cancel this drum group registration?')) return;
        try {
          await busy(btn, () => api('POST', `/drum-groups/${encodeURIComponent(code)}/cancel`));
          toast('Drum group registration cancelled');
          ctx.refresh();
        } catch (err) {
          toast(err.message, 'danger');
        }
      },
      forget: () => {
        clearDrumGroup();
        ctx.refresh();
      },
    },
  });
}
