// Staff tools: sign-in, the Grand Entry check-in desk, dancer records, points,
// royalty, campsites, vendors, schedule, categories and event settings.

import { api, setStaffToken, store } from './api.js';
import {
  esc, field, formValues, validTz, fmtDay, fmtDayShort, fmtTime, fmtStamp, fmtClock,
  ordinal, statusChip, CAMP_STATUS, UNITS, VENDOR_STATUS, VENDOR_TYPES, DRUM_GROUP_STATUS, AUDIT_LABEL, alertBox, errorHtml,
  emptyBox, toast, busy, confirmAction, showFormError, clearFormError, bind, ledgerRows, debounce,
  PAYMENT_METHODS, paymentName,
} from './ui.js';
import { createScanner, canScan, cameraMessage, dancerPayload, vendorPayload, drumGroupPayload, parseQr } from './qr.js';
import { categorySelect, vendorFields, vendorBody, drumGroupFields, drumGroupBody } from './public.js';

const NAV = [
  ['staffcheckin', 'Check-in'],
  ['staffroster', 'Dancers'],
  ['staffpoints', 'Points'],
  ['staffroyalty', 'Royalty'],
  ['staffcamps', 'Campsites'],
  ['staffvendors', 'Vendors'],
  ['staffdrums', 'Drum groups'],
  ['staffschedule', 'Schedule'],
  ['staffcategories', 'Categories'],
  ['staffpayments', 'Payments'],
  ['staffsettings', 'Settings'],
];

const staffNav = (active) =>
  `<nav class="staffnav" aria-label="Staff tools">${NAV.map(([name, label]) => `<a href="#/${name}"${name === active ? ' aria-current="page"' : ''}>${label}</a>`).join('')}<a href="#/schedule" data-action="signout">Exit staff</a></nav>`;

const sessionOptions = (sessions, selected, tz) =>
  sessions
    .map((s) => `<option value="${s.id}"${s.id === selected ? ' selected' : ''}>${esc(s.label)} · ${esc(fmtDayShort(s.starts_at, tz))} ${esc(fmtTime(s.starts_at, tz))}</option>`)
    .join('');

const windowText = (s, tz) =>
  `Grand Entry ${fmtDay(s.starts_at, tz)} at ${fmtTime(s.starts_at, tz)} · check-in ${fmtTime(s.checkin_opens_at, tz)} – ${fmtTime(s.checkin_closes_at, tz)}`;

// --------------------------------------------------------------- sign-in ----

export async function renderLogin(p, ctx) {
  const boot = await ctx.bootstrap();
  return `
  <h1>Staff sign-in</h1>
  <p class="lead">${esc(boot.event.name)}. Enter the staff PIN to open the check-in desk, registration and points tools.</p>
  <form class="card form" data-form="login">
    ${field('Staff PIN', '<input name="pin" type="password" inputmode="numeric" pattern="[0-9]{4,10}" minlength="4" maxlength="10" autocomplete="off" required>', 'Stays signed in on this device for 12 hours.')}
    <button class="btn btn-primary btn-block" type="submit">Sign in</button>
  </form>`;
}

export function mountLogin(root, p, ctx) {
  bind(root, ctx.signal, {
    submit: {
      login: async (form) => {
        clearFormError(form);
        const v = formValues(form);
        try {
          const data = await busy(form.querySelector('[type=submit]'), () => api('POST', '/staff/session', { pin: v.pin }));
          setStaffToken(data.token);
          const next = ctx.pending || { name: 'staffcheckin' };
          ctx.navigate(next.name, next.param, next.scan || null);
        } catch (err) {
          showFormError(form, err);
        }
      },
    },
  });
}

export async function signOut(ctx) {
  try {
    await api('DELETE', '/staff/session', undefined, { staff: true });
  } catch {
    // The token is dropped locally either way.
  }
  setStaffToken(null);
  toast('Signed out of staff tools');
  ctx.navigate('schedule');
}

// --------------------------------------------------------- check-in desk ----

// State line for one dancer in one session, with the button that fits.
function checkinStateHtml(dancer, session, checkin, tz, notice = '') {
  if (dancer.status !== 'active') {
    return alertBox('danger', `This registration was withdrawn. <a href="#/staffdancer/${dancer.id}">Open the dancer record</a> to restore it.`);
  }
  if (checkin) {
    return `${alertBox(
      'ok',
      `<strong>Checked in</strong> at ${esc(fmtStamp(checkin.checked_at, tz))}${checkin.forced ? ' (outside the check-in window)' : ''}.`
    )}<button class="btn btn-block" data-action="undo" data-id="${dancer.id}">Undo check-in</button>`;
  }
  const outside = session.status === 'upcoming' || session.status === 'closed';
  const reason = notice || (outside ? (session.status === 'upcoming' ? 'Check-in has not opened for this session yet.' : 'Check-in has closed for this session.') : '');
  return `${reason ? alertBox('warn', esc(reason)) : ''}<button class="btn ${outside ? '' : 'btn-ok'} btn-block" data-action="do-checkin" data-id="${dancer.id}" data-force="${outside ? '1' : '0'}">${outside ? 'Check in anyway' : 'Check in'}</button>`;
}

// Handlers shared by the desk and the dancer record. `sessionId()` reads the
// selected session; `onDone(data, err)` refreshes the surrounding view.
function checkinHandlers(sessionId, onDone) {
  return {
    'do-checkin': async (btn) => {
      const force = btn.dataset.force === '1';
      if (force && !confirmAction('Check-in is outside the window for this session. Check this dancer in anyway?')) return;
      try {
        const data = await busy(btn, () =>
          api('POST', '/staff/checkins', { dancer_id: Number(btn.dataset.id), session_id: sessionId(), force }, { staff: true })
        );
        toast(`Checked in #${data.dancer.number} ${data.dancer.name}${data.points_awarded ? ` · +${data.points_awarded} points` : ''}`, 'ok');
        await onDone(data);
      } catch (err) {
        toast(err.message, 'danger');
        await onDone(null, err);
      }
    },
    undo: async (btn) => {
      if (!confirmAction('Undo this check-in? Any points it earned are reversed.')) return;
      try {
        await api('DELETE', `/staff/checkins/${btn.dataset.id}/${sessionId()}`, undefined, { staff: true });
        toast('Check-in undone');
        await onDone();
      } catch (err) {
        toast(err.message, 'danger');
      }
    },
  };
}

function recentHtml(checkins, tz) {
  if (!checkins.length) return '<li class="muted">Nobody is checked in for this session yet.</li>';
  return checkins
    .map(
      (c) => `<li><div class="row"><div><strong>#${c.number}</strong> ${esc(c.name)}<div class="muted small">${esc(c.category)} · ${esc(fmtTime(c.checked_at, tz))}${c.forced ? ' · forced' : ''}</div></div><button class="btn btn-sm" data-action="undo" data-id="${c.dancer_id}">Undo</button></div></li>`
    )
    .join('');
}

export async function renderCheckin(p, ctx) {
  const boot = await ctx.bootstrap();
  const tz = boot.event.tz;
  const sessions = boot.sessions;
  if (!sessions.length) {
    return `${staffNav('staffcheckin')}<h1>Grand Entry check-in</h1>${emptyBox('No Grand Entry sessions yet. Add one under Schedule.')}`;
  }
  const stored = Number(store.get('session', 0));
  const session = sessions.find((s) => s.id === stored) || sessions.find((s) => s.id === boot.active_session_id) || sessions[0];
  const recent = await api('GET', `/staff/checkins?session_id=${session.id}`, undefined, { staff: true });
  return `
  ${staffNav('staffcheckin')}
  <h1>Grand Entry check-in</h1>
  <form class="card form" data-form="find" autocomplete="off">
    ${field('Session', `<select name="session_id" data-change="session">${sessionOptions(sessions, session.id, tz)}</select>`, `<span data-role="session-hint">${windowText(session, tz)} · ${statusChip(session.status)}</span>`)}
    <div class="scan-row">
      <button type="button" class="btn" data-action="scan"${canScan() ? '' : ' hidden'}>Scan</button>
      <input name="q" inputmode="numeric" maxlength="64" placeholder="Contestant number" aria-label="Contestant number">
      <button class="btn btn-primary" type="submit">Find</button>
    </div>
  </form>
  <div class="scanner" data-role="scanner" hidden>
    <video playsinline muted aria-label="Camera preview"></video>
    <button type="button" class="btn btn-block" data-action="scan-stop">Stop camera</button>
  </div>
  <div data-role="result"></div>
  <section class="card">
    <h2>Recent check-ins</h2>
    <p class="muted small under-heading">${esc(session.label)} · ${esc(fmtDay(session.starts_at, tz))}</p>
    <ul class="list" data-role="recent">${recentHtml(recent.checkins, tz)}</ul>
  </section>`;
}

export function mountCheckin(root, p, ctx) {
  const result = root.querySelector('[data-role=result]');
  const input = root.querySelector('input[name=q]');
  const select = root.querySelector('select[name=session_id]');
  const scanner = createScanner();
  ctx.onLeave(() => scanner.stop());
  let current = null;

  const sessionId = () => Number(select.value);
  const currentSession = () => ctx.boot.sessions.find((s) => s.id === sessionId());
  const focusInput = () => input.focus();

  const refreshRecent = async () => {
    try {
      const data = await api('GET', `/staff/checkins?session_id=${sessionId()}`, undefined, { staff: true });
      root.querySelector('[data-role=recent]').innerHTML = recentHtml(data.checkins, ctx.tz());
    } catch (err) {
      toast(err.message, 'danger');
    }
  };

  const showDancer = async (dancer, notice = '') => {
    const data = await api('GET', `/staff/dancers/${dancer.id}`, undefined, { staff: true });
    const session = currentSession();
    const checkin = data.dancer.checkins.find((c) => c.session_id === session.id);
    result.innerHTML = `
      <div class="card dancer-card">
        <div class="row">
          <div><p class="eyebrow">Contestant</p><div class="big-number">#${data.dancer.number}</div><h2>${esc(data.dancer.name)}</h2>
          <p class="muted">${esc(data.dancer.category.name)}${data.dancer.affiliation ? ' · ' + esc(data.dancer.affiliation) : ''} · <span class="pts">${data.dancer.points} pts</span></p></div>
          <a class="btn btn-sm" href="#/staffdancer/${data.dancer.id}">Record</a>
        </div>
        <div data-role="state">${checkinStateHtml(data.dancer, session, checkin, ctx.tz(), notice)}</div>
      </div>`;
  };

  // Accepts a contestant number, a pass code (PWH1-D-12) or the link a phone
  // camera reads off a pass. A campsite or vendor code is turned away with a pointer.
  const lookup = async (raw) => {
    const text = String(raw || '').trim();
    const hit = parseQr(text);
    if (hit && hit.kind !== 'dancer') {
      const [what, tools, page] = {
        campsite: ['campsite', 'Campsites', 'staffcamps'],
        vendor: ['vendor', 'Vendors', 'staffvendors'],
        drum_group: ['drum group', 'Drum groups', 'staffdrums'],
      }[hit.kind];
      result.innerHTML = alertBox('warn', `That code is a ${what} pass. ${tools} are checked in under <a href="#/${page}">${tools}</a>.`);
      input.value = '';
      focusInput();
      return;
    }
    const number = hit ? String(hit.number) : text;
    if (!/^\d{1,6}$/.test(number)) {
      result.innerHTML = alertBox('warn', 'Enter a contestant number.');
      return;
    }
    try {
      const data = await api('GET', `/staff/dancers?q=${encodeURIComponent(number)}`, undefined, { staff: true });
      const dancer = data.dancers.find((d) => d.number === Number(number));
      if (!dancer) {
        result.innerHTML = alertBox('warn', `<strong>No dancer has number ${esc(number)}.</strong> <a href="#/staffroster/${encodeURIComponent(number)}">Register this dancer</a>`);
        return;
      }
      current = dancer;
      await showDancer(dancer);
    } catch (err) {
      result.innerHTML = errorHtml(err);
    }
  };

  bind(root, ctx.signal, {
    submit: {
      find: (form) => lookup(form.querySelector('input[name=q]').value),
    },
    click: {
      ...checkinHandlers(sessionId, async (data, err) => {
        if (data) {
          result.innerHTML = `<div class="result result-ok" role="status"><div class="result-icon" aria-hidden="true">✓</div><h2>Checked in</h2><p>#${data.dancer.number} ${esc(data.dancer.name)}${data.points_awarded ? ` · +${data.points_awarded} points` : ''}</p>${data.checkin.forced ? '<p class="small">Outside the check-in window</p>' : ''}</div>`;
          input.value = '';
          focusInput();
          ctx.after(8000, () => {
            const box = result.firstElementChild;
            if (box && box.classList.contains('result-ok')) result.innerHTML = '';
          });
        } else if (err && current) {
          await showDancer(current, err.code === 'already_checked_in' ? '' : err.message);
        }
        await refreshRecent();
      }),
      scan: async () => {
        const panel = root.querySelector('[data-role=scanner]');
        panel.hidden = false;
        await scanner.start(
          panel.querySelector('video'),
          (hit) => {
            panel.hidden = true;
            if (hit.kind === 'dancer') lookup(String(hit.number));
            else toast(`That code is a ${hit.kind.replace('_', ' ')} pass, not a dancer pass.`);
          },
          (err) => {
            panel.hidden = true;
            toast(cameraMessage(err), 'danger');
          }
        );
      },
      'scan-stop': () => {
        scanner.stop();
        root.querySelector('[data-role=scanner]').hidden = true;
      },
    },
    change: {
      session: () => {
        store.set('session', sessionId());
        ctx.refresh();
      },
    },
  });
  // The desk stays open for hours. Every half minute, and whenever the staff
  // member comes back from another app, the session status and the recent list
  // are brought up to date. The dancer on screen is kept: only a dancer whose
  // check-in state changed with the session is redrawn.
  let shownStatus = currentSession() ? currentSession().status : null;
  const refreshLive = async () => {
    try {
      await ctx.bootstrap(true);
    } catch {
      return; // the next tick, or the next action, reports the problem
    }
    const session = currentSession();
    if (!session) return;
    const hint = root.querySelector('[data-role=session-hint]');
    if (hint) hint.innerHTML = `${windowText(session, ctx.tz())} · ${statusChip(session.status)}`;
    if (current && shownStatus !== session.status) await showDancer(current);
    shownStatus = session.status;
    await refreshRecent();
  };
  ctx.onVisible(refreshLive);
  ctx.every(30000, refreshLive);
  // A pass scanned with the phone's own camera opens this page with the code.
  if (ctx.scan) {
    const hit = parseQr(ctx.scan);
    input.value = hit ? (hit.kind === 'dancer' ? String(hit.number) : hit.code) : ctx.scan.slice(0, 64);
    lookup(ctx.scan);
  } else if (!window.matchMedia('(pointer: coarse)').matches) focusInput();
}

// ---------------------------------------------------------------- roster ----

function rosterRow(d, showCheckin) {
  return `<li><a class="row" href="#/staffdancer/${d.id}"><div><strong>#${d.number}</strong> ${esc(d.name)}<div class="muted small">${esc(d.category)}${d.affiliation ? ' · ' + esc(d.affiliation) : ''}</div></div><span class="col right">${d.status !== 'active' ? '<span class="chip chip-danger">Withdrawn</span>' : ''}${showCheckin && d.checked_in ? '<span class="chip chip-ok">Checked in</span>' : ''}</span></a></li>`;
}

async function fetchRoster(f) {
  const params = new URLSearchParams();
  if (f.q) params.set('q', f.q);
  if (f.session_id) params.set('session_id', f.session_id);
  params.set('status', f.status || 'active');
  const data = await api('GET', `/staff/dancers?${params}`, undefined, { staff: true });
  return data.dancers;
}

function addDancerForm(boot, number) {
  return `
  <form id="add-form" class="card form" data-form="add"${number ? '' : ' hidden'}>
    <h2>Register a dancer</h2>
    <div class="grid2">
      ${field('Contestant number (optional)', `<input name="number" inputmode="numeric" pattern="[0-9]*" maxlength="6" value="${number ? esc(number) : ''}" placeholder="Next free">`)}
      ${field('Mobile phone', '<input name="phone" type="tel" inputmode="tel" minlength="7" maxlength="20">')}
    </div>
    <div class="grid2">
      ${field('First name', '<input name="first_name" required maxlength="60">')}
      ${field('Last name', '<input name="last_name" required maxlength="60">')}
    </div>
    ${categorySelect(boot.categories, '')}
    ${field('Nation, organization or drum (optional)', '<input name="affiliation" maxlength="80">')}
    <button class="btn btn-primary" type="submit">Register dancer</button>
  </form>`;
}

export async function renderRoster(p, ctx) {
  const boot = await ctx.bootstrap();
  const tz = boot.event.tz;
  const f = store.get('rosterFilter', null) || { q: '', session_id: '', status: 'active' };
  const list = await fetchRoster(f);
  return `
  ${staffNav('staffroster')}
  <h1>Dancers</h1>
  <form class="filters" data-form="filter" role="search" autocomplete="off">
    <input name="q" data-input="filter" placeholder="Name, number or category" aria-label="Search dancers" value="${esc(f.q)}">
    <select name="session_id" data-change="filter" aria-label="Filter by session"><option value="">All sessions</option>${boot.sessions.map((s) => `<option value="${s.id}"${String(s.id) === String(f.session_id) ? ' selected' : ''}>${esc(s.label)} · ${esc(fmtDay(s.starts_at, tz))}</option>`).join('')}</select>
    <select name="status" data-change="filter" aria-label="Filter by status"><option value="active"${f.status === 'active' ? ' selected' : ''}>Active</option><option value="withdrawn"${f.status === 'withdrawn' ? ' selected' : ''}>Withdrawn</option><option value="all"${f.status === 'all' ? ' selected' : ''}>All</option></select>
  </form>
  <p class="muted small" data-role="count">${list.length} dancer${list.length === 1 ? '' : 's'}</p>
  <ul class="list card" data-role="list">${list.length ? list.map((d) => rosterRow(d, !!f.session_id)).join('') : '<li class="muted">No dancers match.</li>'}</ul>
  <button class="btn btn-block" data-action="add" aria-expanded="${p ? 'true' : 'false'}" aria-controls="add-form">${p ? 'Hide the registration form' : 'Register a dancer'}</button>
  ${addDancerForm(boot, p)}`;
}

export function mountRoster(root, p, ctx) {
  const f = store.get('rosterFilter', null) || { q: '', session_id: '', status: 'active' };
  const listNode = root.querySelector('[data-role=list]');
  const countNode = root.querySelector('[data-role=count]');
  const reload = async () => {
    try {
      const list = await fetchRoster(f);
      listNode.innerHTML = list.length ? list.map((d) => rosterRow(d, !!f.session_id)).join('') : '<li class="muted">No dancers match.</li>';
      countNode.textContent = `${list.length} dancer${list.length === 1 ? '' : 's'}`;
    } catch (err) {
      toast(err.message, 'danger');
    }
  };
  const onFilter = debounce(reload, 250);
  bind(root, ctx.signal, {
    input: {
      filter: (el) => {
        f.q = el.value.trim();
        store.set('rosterFilter', f);
        onFilter();
      },
    },
    change: {
      filter: () => {
        const form = root.querySelector('[data-form=filter]');
        f.q = form.q.value.trim();
        f.session_id = form.session_id.value;
        f.status = form.status.value === 'all' ? '' : form.status.value;
        store.set('rosterFilter', f);
        reload();
      },
    },
    click: {
      add: (btn) => {
        const form = root.querySelector('#add-form');
        form.hidden = !form.hidden;
        btn.setAttribute('aria-expanded', String(!form.hidden));
        btn.textContent = form.hidden ? 'Register a dancer' : 'Hide the registration form';
        if (!form.hidden) form.querySelector('input[name=number]')?.focus();
      },
    },
    submit: {
      add: async (form) => {
        clearFormError(form);
        const v = formValues(form);
        const body = {
          first_name: v.first_name,
          last_name: v.last_name,
          category_id: Number(v.category_id),
          affiliation: v.affiliation,
          phone: v.phone,
        };
        if (v.number) body.number = Number(v.number);
        try {
          const data = await busy(form.querySelector('[type=submit]'), () => api('POST', '/staff/dancers', body, { staff: true }));
          toast(`Registered #${data.dancer.number} ${data.dancer.name}`, 'ok');
          ctx.invalidate();
          ctx.navigate('staffdancer', data.dancer.id);
        } catch (err) {
          showFormError(form, err);
        }
      },
    },
  });
}

// --------------------------------------------------------- dancer record ----

function placeOptions(rules) {
  return Object.entries(rules.places)
    .filter(([, pts]) => pts > 0)
    .map(([place, pts]) => `<option value="${place}">${ordinal(place)} place (+${pts})</option>`)
    .join('');
}

export async function renderDancer(id, ctx) {
  const boot = await ctx.bootstrap();
  const tz = boot.event.tz;
  const data = await api('GET', `/staff/dancers/${Number(id)}`, undefined, { staff: true });
  const d = data.dancer;
  const stored = Number(store.get('session', 0));
  const session = boot.sessions.find((s) => s.id === stored) || boot.sessions.find((s) => s.id === boot.active_session_id) || boot.sessions[0];
  const checkin = session ? d.checkins.find((c) => c.session_id === session.id) : null;
  const statusLabel = d.status === 'active' ? 'Active' : 'Withdrawn';
  return `
  ${staffNav('staffroster')}
  <p><a href="#/staffroster">&larr; All dancers</a></p>
  <section class="card dancer-card">
    <div class="row">
      <div><p class="eyebrow">Contestant</p><div class="big-number">#${d.number}</div><h1>${esc(d.name)}</h1>
      <p class="muted">${esc(d.category.name)}${d.affiliation ? ' · ' + esc(d.affiliation) : ''}</p>
      <p><span class="chip">${d.points} pts</span> <span class="chip${d.status === 'active' ? ' chip-ok' : ' chip-danger'}">${statusLabel}</span></p></div>
      <div class="qr" data-qr="${dancerPayload(d.number)}" data-qr-size="140"></div>
    </div>
    ${session ? '' : alertBox('warn', 'No Grand Entry sessions exist yet. Add one under Schedule before checking anyone in.')}
    ${
      session
        ? `<h2>Check-in</h2>
          <form class="form" data-form="session-pick">${field('Session', `<select name="session_id" data-change="session">${sessionOptions(boot.sessions, session.id, tz)}</select>`, windowText(session, tz))}</form>
          <div data-role="state">${checkinStateHtml(d, session, checkin, tz)}</div>
          <ul class="list">${d.checkins.map((c) => `<li><strong>${esc(c.label)}</strong> <span class="muted">· ${esc(fmtStamp(c.checked_at, tz))}${c.forced ? ' · forced' : ''}</span></li>`).join('')}</ul>`
        : ''
    }
  </section>
  <section class="card">
    <h2>Record points</h2>
    <form class="form" data-form="points">
      <div class="grid2">
        ${field('Session', `<select name="session_id">${boot.sessions.map((s) => `<option value="${s.id}"${s.id === (session ? session.id : '') ? ' selected' : ''}>${esc(s.label)} · ${esc(fmtDay(s.starts_at, tz))}</option>`).join('')}</select>`, 'Placements need the session they were danced in.')}
        ${field('Placement', `<select name="place"><option value="">None</option>${placeOptions(boot.rules)}</select>`, 'Points come from the event rules.')}
      </div>
      <div class="grid2">
        ${field('Or manual points', '<input name="points" type="number" step="1" min="-1000" max="1000" placeholder="e.g. 2 or -1">', 'Leave the placement empty to use this.')}
        ${field('Note (optional)', '<input name="note" maxlength="120" placeholder="e.g. blanket special, judge correction">')}
      </div>
      <button class="btn btn-primary" type="submit">Record points</button>
    </form>
  </section>
  <details class="card" open>
    <summary><span>Points ledger</span><span class="muted small">${d.points} total</span></summary>
    <ul class="list ledger">${ledgerRows(data.points, tz, { staff: true })}</ul>
  </details>
  <section class="card">
    <h2>Registration details</h2>
    <dl class="facts">
      <div><dt>Phone</dt><dd>${esc(d.phone || 'Not given')}</dd></div>
      <div><dt>Contestant number</dt><dd>#${d.number}</dd></div>
      <div><dt>Status</dt><dd>${statusLabel}</dd></div>
    </dl>
    <div class="row actions">
      <button class="btn" data-action="edit" aria-expanded="false" aria-controls="dancer-edit">Edit registration</button>
      ${d.status === 'active' ? `<button class="btn btn-danger" data-action="withdraw" data-id="${d.id}">Withdraw</button>` : `<button class="btn btn-ok" data-action="restore" data-id="${d.id}">Restore to active</button>`}
    </div>
    <form id="dancer-edit" class="form" data-form="dancer-edit" hidden>
      <div class="grid2">
        ${field('First name', `<input name="first_name" required maxlength="60" value="${esc(d.first_name)}">`)}
        ${field('Last name', `<input name="last_name" required maxlength="60" value="${esc(d.last_name)}">`)}
      </div>
      ${categorySelect(boot.categories, d.category.id)}
      ${field('Nation, organization or drum', `<input name="affiliation" maxlength="80" value="${esc(d.affiliation || '')}">`)}
      ${field('Mobile phone', `<input name="phone" type="tel" inputmode="tel" minlength="7" maxlength="20" value="${esc(d.phone || '')}">`)}
      <div class="row actions"><button class="btn btn-primary" type="submit">Save changes</button><button class="btn btn-ghost" type="button" data-action="edit-close">Cancel</button></div>
    </form>
  </section>`;
}

export function mountDancer(root, id, ctx) {
  const dancerId = Number(id);
  const state = root.querySelector('[data-role=state]');
  const select = root.querySelector('select[name=session_id]');
  const sessionNow = () => ctx.boot.sessions.find((s) => s.id === Number(select.value));
  const refreshState = async () => {
    const data = await api('GET', `/staff/dancers/${dancerId}`, undefined, { staff: true });
    const session = sessionNow();
    const checkin = data.dancer.checkins.find((c) => c.session_id === session.id);
    state.innerHTML = checkinStateHtml(data.dancer, session, checkin, ctx.tz());
  };
  bind(root, ctx.signal, {
    click: {
      ...checkinHandlers(
        () => Number(select.value),
        async () => ctx.refresh()
      ),
      edit: (btn) => {
        const form = root.querySelector('#dancer-edit');
        form.hidden = !form.hidden;
        btn.setAttribute('aria-expanded', String(!form.hidden));
      },
      'edit-close': () => {
        root.querySelector('#dancer-edit').hidden = true;
        root.querySelector('[data-action=edit]')?.setAttribute('aria-expanded', 'false');
      },
      withdraw: async (btn) => {
        if (!confirmAction('Withdraw this dancer? They drop out of the standings until restored.')) return;
        try {
          await busy(btn, () => api('PATCH', `/staff/dancers/${dancerId}`, { status: 'withdrawn' }, { staff: true }));
          toast('Dancer withdrawn');
          ctx.refresh();
        } catch (err) {
          toast(err.message, 'danger');
        }
      },
      restore: async (btn) => {
        try {
          await busy(btn, () => api('PATCH', `/staff/dancers/${dancerId}`, { status: 'active' }, { staff: true }));
          toast('Dancer restored', 'ok');
          ctx.refresh();
        } catch (err) {
          toast(err.message, 'danger');
        }
      },
      reverse: async (btn) => {
        if (!confirmAction('Reverse this points entry? An opposite entry is added; nothing is deleted.')) return;
        try {
          await busy(btn, () => api('DELETE', `/staff/points/${btn.dataset.id}`, undefined, { staff: true }));
          toast('Points reversed');
          ctx.refresh();
        } catch (err) {
          toast(err.message, 'danger');
        }
      },
    },
    change: {
      session: async (el) => {
        store.set('session', Number(el.value));
        const hint = el.closest('.field').querySelector('.hint');
        if (hint) hint.textContent = windowText(sessionNow(), ctx.tz());
        await refreshState();
      },
    },
    submit: {
      points: async (form) => {
        clearFormError(form);
        const v = formValues(form);
        const body = { subject_type: 'dancer', subject_id: dancerId };
        if (v.place) {
          body.place = Number(v.place);
          body.session_id = Number(v.session_id);
        } else if (v.points) {
          body.reason = 'manual';
          body.points = Number(v.points);
        } else {
          return showFormError(form, { message: 'Choose a placement or enter manual points.' });
        }
        if (v.note) body.note = v.note;
        try {
          const data = await busy(form.querySelector('[type=submit]'), () => api('POST', '/staff/points', body, { staff: true }));
          toast(`Recorded ${data.entry.points > 0 ? '+' : ''}${data.entry.points} points`, 'ok');
          ctx.refresh();
        } catch (err) {
          showFormError(form, err);
        }
      },
      'dancer-edit': async (form) => {
        clearFormError(form);
        const v = formValues(form);
        try {
          await busy(form.querySelector('[type=submit]'), () =>
            api(
              'PATCH',
              `/staff/dancers/${dancerId}`,
              { first_name: v.first_name, last_name: v.last_name, category_id: Number(v.category_id), affiliation: v.affiliation, phone: v.phone },
              { staff: true }
            )
          );
          toast('Registration updated', 'ok');
          ctx.refresh();
        } catch (err) {
          showFormError(form, err);
        }
      },
    },
  });
}

// ---------------------------------------------------------------- points ----

let placementDancers = [];

// Drum groups earn in the same ledger as dancers, so they are listed beside
// the contest standings rather than in a table of their own.
function drumStandings(rows) {
  if (!rows.length) return emptyBox('No drum groups registered yet. <a href="#/staffdrums">Register a drum group</a>.');
  const ordered = rows.slice().sort((a, b) => b.points - a.points || a.name.localeCompare(b.name));
  return `<div class="table-wrap"><table class="table">
    <thead><tr><th scope="col">Drum group</th><th scope="col" class="num">Check-ins</th><th scope="col" class="num">Points</th></tr></thead>
    <tbody>${ordered
      .map(
        (g) => `<tr><td><a href="#/staffdrum/${g.id}">${esc(g.name)}</a> <span class="muted small">${esc(g.code)}</span></td><td class="num">${g.checkins}</td><td class="num"><strong>${g.points}</strong></td></tr>`
      )
      .join('')}</tbody>
  </table></div>`;
}

export async function renderPoints(p, ctx) {
  const [boot, standings, drums] = await Promise.all([
    ctx.bootstrap(),
    api('GET', '/standings'),
    api('GET', '/staff/drum-groups', undefined, { staff: true }),
  ]);
  const tz = boot.event.tz;
  const first = boot.categories.find((c) => !c.archived);
  const sections = standings.categories.filter((s) => s.rows.length > 0);
  // Standings rows carry the category each active dancer competes in.
  placementDancers = standings.categories.flatMap((s) => s.rows.map((r) => ({ ...r, category_id: s.category.id })));
  return `
  ${staffNav('staffpoints')}
  <h1>Points &amp; standings</h1>
  <section class="card">
    <h2>Record a placement</h2>
    <form class="form" data-form="place">
      <div class="grid2">
        ${field('Session', `<select name="session_id">${sessionOptions(boot.sessions, boot.active_session_id, tz)}</select>`)}
        ${field('Category', `<select name="category_id" data-change="cat">${boot.categories.filter((c) => !c.archived).map((c) => `<option value="${c.id}"${c.id === first?.id ? ' selected' : ''}>${esc(c.name)}</option>`).join('')}</select>`)}
      </div>
      ${field('Dancer', `<select name="dancer_id" data-role="dancers"></select>`)}
      <div class="grid2">
        ${field('Placement', `<select name="place">${placeOptions(boot.rules)}</select>`, 'Points follow the event rules.')}
        ${field('Note (optional)', '<input name="note" maxlength="120">')}
      </div>
      <button class="btn btn-primary" type="submit">Record placement</button>
    </form>
  </section>
  <h2>Standings</h2>
  ${sections.map((s, i) => `<details class="card"${i === 0 ? ' open' : ''}><summary><span>${esc(s.category.name)}</span><span class="muted small">${s.rows.length} dancer${s.rows.length === 1 ? '' : 's'}</span></summary><div class="table-wrap"><table class="table"><thead><tr><th scope="col">Rank</th><th scope="col">Dancer</th><th scope="col" class="num">Check-ins</th><th scope="col" class="num">Points</th></tr></thead><tbody>${s.rows.map((r) => `<tr><td>${r.rank ?? ''}</td><td><a href="#/staffdancer/${r.id}">#${r.number} ${esc(r.name)}</a></td><td class="num">${r.checkins}</td><td class="num"><strong>${r.points}</strong></td></tr>`).join('')}</tbody></table></div></details>`).join('') || emptyBox('No contest points recorded yet.')}
  <h2>Drum groups</h2>
  ${drumStandings(drums.drum_groups)}
  <p class="footnote">Open a dancer's or a drum group's record to reverse an entry.</p>`;
}

export function mountPoints(root, p, ctx) {
  const fill = () => {
    const categoryId = Number(root.querySelector('select[name=category_id]').value);
    const rows = placementDancers
      .filter((d) => d.category_id === categoryId)
      .sort((a, b) => a.number - b.number);
    root.querySelector('[data-role=dancers]').innerHTML = rows.length
      ? rows.map((d) => `<option value="${d.id}">#${d.number} ${esc(d.name)}</option>`).join('')
      : '<option value="">No active dancers in this category</option>';
  };
  fill();
  bind(root, ctx.signal, {
    change: { cat: fill },
    submit: {
      place: async (form) => {
        clearFormError(form);
        const v = formValues(form);
        if (!v.dancer_id) return showFormError(form, { message: 'This category has no active dancers yet.' });
        const dancer = placementDancers.find((d) => d.id === Number(v.dancer_id));
        try {
          const data = await busy(form.querySelector('[type=submit]'), () =>
            api(
              'POST',
              '/staff/points',
              { subject_type: 'dancer', subject_id: Number(v.dancer_id), place: Number(v.place), session_id: Number(v.session_id), note: v.note },
              { staff: true }
            )
          );
          toast(`${ordinal(v.place)} place for #${dancer ? dancer.number : ''} ${dancer ? dancer.name : ''} · +${data.entry.points} points`, 'ok');
          ctx.refresh();
        } catch (err) {
          showFormError(form, err);
        }
      },
    },
  });
};

// --------------------------------------------------------------- royalty ----

const ROYALTY_REASONS = [
  ['attendance', 'Attendance'],
  ['participation', 'Participation'],
  ['platform', 'Platform contest'],
  ['manual', 'Manual adjustment'],
];

export async function renderRoyalty(p, ctx) {
  const [boot, data] = await Promise.all([ctx.bootstrap(), api('GET', '/staff/royalty', undefined, { staff: true })]);
  const tz = boot.event.tz;
  return `
  ${staffNav('staffroyalty')}
  <h1>Royalty</h1>
  <p class="lead">Candidates for Princess, Queen, Brave or King. Points follow the same ledger as dancers; the public standings page shows the running order.</p>
  <section class="card">
    <h2>Add a candidate</h2>
    <form class="form" data-form="royalty-add">
      ${field('Name', '<input name="name" required maxlength="60">')}
      <div class="grid2">
        ${field('Title (optional)', '<input name="title" maxlength="60" placeholder="e.g. Princess, Queen, Brave">')}
        ${field('Division (optional)', '<input name="division" maxlength="40" placeholder="e.g. Jr. Princess, Women\'s">')}
      </div>
      ${field('Contestant number (optional)', '<input name="number" inputmode="numeric" pattern="[0-9]*" maxlength="5">')}
      <button class="btn btn-primary" type="submit">Add candidate</button>
    </form>
  </section>
  <ul class="list card">
    ${
      data.royalty.length
        ? data.royalty
            .map(
              (r) => `
      <li>
        <div class="row">
          <div><strong>${r.number ? '#' + r.number + ' ' : ''}${esc(r.name)}</strong>${r.status !== 'active' ? ' <span class="chip chip-danger">Withdrawn</span>' : ` <span class="chip${r.rank ? ' chip-ok' : ''}">${r.rank ? 'Rank #' + r.rank : 'No rank yet'}</span>`}<div class="muted small">${esc(r.title || '')}${r.division ? ' · ' + esc(r.division) : ''} · ${r.points} pts</div></div>
          <button class="btn btn-sm" data-action="royalty-toggle" data-id="${r.id}">${r.status === 'active' ? 'Withdraw' : 'Restore'}</button>
        </div>
        <form class="form" data-form="royalty-points" data-id="${r.id}">
          <div class="grid2">
            <select name="reason" aria-label="Reason">${ROYALTY_REASONS.map(([k, label]) => `<option value="${k}">${label}</option>`).join('')}</select>
            <input name="points" type="number" step="1" min="-1000" max="1000" value="1" required aria-label="Points">
          </div>
          ${field('Session (optional)', `<select name="session_id"><option value="">None</option>${sessionOptions(boot.sessions, null, tz)}</select>`)}
          ${field('Note (optional)', '<input name="note" maxlength="120">')}
          <button class="btn btn-primary" type="submit">Record points</button>
        </form>
      </li>`
            )
            .join('')
        : '<li class="muted">No candidates yet. Add the first one above.</li>'
    }
  </ul>`;
}

export function mountRoyalty(root, p, ctx) {
  bind(root, ctx.signal, {
    submit: {
      'royalty-add': async (form) => {
        clearFormError(form);
        const v = formValues(form);
        const body = { name: v.name, title: v.title, division: v.division };
        if (v.number) body.number = Number(v.number);
        try {
          await busy(form.querySelector('[type=submit]'), () => api('POST', '/staff/royalty', body, { staff: true }));
          toast('Candidate added', 'ok');
          ctx.invalidate();
          ctx.refresh();
        } catch (err) {
          showFormError(form, err);
        }
      },
      'royalty-points': async (form) => {
        clearFormError(form);
        const v = formValues(form);
        const body = { subject_type: 'royalty', subject_id: Number(form.dataset.id), reason: v.reason, points: Number(v.points) };
        if (v.session_id) body.session_id = Number(v.session_id);
        if (v.note) body.note = v.note;
        try {
          const data = await busy(form.querySelector('[type=submit]'), () => api('POST', '/staff/points', body, { staff: true }));
          toast(`Recorded ${data.entry.points > 0 ? '+' : ''}${data.entry.points} points`, 'ok');
          ctx.refresh();
        } catch (err) {
          showFormError(form, err);
        }
      },
    },
    click: {
      'royalty-toggle': async (btn) => {
        const current = btn.textContent.trim() === 'Withdraw';
        try {
          await busy(btn, () => api('PATCH', `/staff/royalty/${btn.dataset.id}`, { status: current ? 'withdrawn' : 'active' }, { staff: true }));
          toast(current ? 'Candidate withdrawn' : 'Candidate restored', 'ok');
          ctx.refresh();
        } catch (err) {
          toast(err.message, 'danger');
        }
      },
    },
  });
}

// -------------------------------------------------------------- campsites ----

// Campsites and vendors are listed in the same four states, waiting first.
const STATUS_TABS = [
  ['registered', 'Waiting'],
  ['checked_in', 'Checked in'],
  ['departed', 'Checked out'],
  ['cancelled', 'Cancelled'],
];

function campRow(c, tz) {
  const status = CAMP_STATUS[c.status] || ['Registered', 'chip-info'];
  let actions = '';
  if (c.status === 'registered') {
    actions = `<button class="btn btn-sm btn-ok" data-action="camp-checkin" data-id="${c.id}">Check in</button><button class="btn btn-sm" data-action="camp-cancel" data-id="${c.id}">Cancel</button>`;
  } else if (c.status === 'checked_in') {
    actions = `<button class="btn btn-sm" data-action="camp-checkout" data-id="${c.id}">Check out</button>`;
  } else {
    actions = `<button class="btn btn-sm" data-action="camp-reopen" data-id="${c.id}">Reopen</button>`;
  }
  return `<li>
    <div class="row">
      <div>
        <strong class="mono">${esc(c.code)}</strong> ${esc(c.lead_name)} <span class="chip ${status[1]}">${status[0]}</span>
        <div class="muted small">${c.party_size} ${c.party_size === 1 ? 'person' : 'people'} · ${esc(UNITS[c.unit_type] || c.unit_type)}${c.unit_detail ? ' · ' + esc(c.unit_detail) : ''}${c.power ? ' · needs power' : ''} · arrives ${esc(fmtDay(c.arrival_date + 'T12:00:00Z', tz))}</div>
        ${c.spot ? `<div class="small">Spot <strong>${esc(c.spot)}</strong></div>` : ''}
        ${c.notes ? `<div class="small">${esc(c.notes)}</div>` : ''}
      </div>
      <span class="col right">${actions}</span>
    </div>
  </li>`;
}

export async function renderCamps(p, ctx) {
  const boot = await ctx.bootstrap();
  const data = await api('GET', '/staff/campsites', undefined, { staff: true });
  campList = data.campsites;
  const counts = {};
  for (const c of campList) counts[c.status] = (counts[c.status] || 0) + 1;
  campScan = null;
  let notice = '';
  if (ctx.scan) {
    const hit = parseQr(ctx.scan);
    campScan = hit ? (hit.kind === 'campsite' ? hit.code : '') : ctx.scan.slice(0, 64);
    if (hit && hit.kind !== 'campsite') notice = alertBox('warn', `That code is a ${hit.kind} pass, not a campsite pass.`);
  }
  let tab = campTab();
  const q = campScan || store.get('campQ', '');
  return `
  ${staffNav('staffcamps')}
  <h1>Campsites</h1>
  <form class="filters" data-form="camp-filter" role="search" autocomplete="off">
    <input name="q" data-input="camp-filter" placeholder="Code, name or spot" aria-label="Search campsites" value="${esc(q)}">
  </form>
  ${notice}
  <div class="tabs" role="tablist" aria-label="Campsite status">${STATUS_TABS.map(([key, label]) => `<button type="button" role="tab" data-action="camp-tab" data-tab="${key}" aria-selected="${tab === key}">${label} <span class="muted">${counts[key] || 0}</span></button>`).join('')}</div>
  <ul class="list card" data-role="camp-list"></ul>
  <p class="footnote">Check-in asks for a spot number or name; leave it blank to fill in later with Edit.</p>`;
}

let campList = [];
let campTabTouched = false;
// A campsite pass scanned with the phone camera narrows the list to that one
// campsite until staff type in the search or pick a tab.
let campScan = null;

// The tab in use: the scanned campsite's, else the remembered one. A
// remembered tab with no rows would open on an empty list, so until staff pick
// a tab on this page, fall back to the first one that has campsites.
function campTab() {
  const target = campScan ? campList.find((c) => c.code === campScan) : null;
  if (target) return target.status;
  const remembered = store.get('campTab', 'registered');
  if (campTabTouched || campList.some((c) => c.status === remembered)) return remembered;
  const first = STATUS_TABS.find(([key]) => campList.some((c) => c.status === key));
  return first ? first[0] : remembered;
}

function paintCampTabs(root) {
  const counts = {};
  for (const c of campList) counts[c.status] = (counts[c.status] || 0) + 1;
  for (const b of root.querySelectorAll('[data-action=camp-tab]')) {
    const n = b.querySelector('span');
    if (n) n.textContent = counts[b.dataset.tab] || 0;
  }
}

function paintCamps(root, ctx) {
  paintCampTabs(root);
  const tab = campTab();
  const q = (campScan || store.get('campQ', '') || '').toLowerCase();
  const rows = campList.filter((c) => c.status === tab && (!q || `${c.code} ${c.lead_name} ${c.spot || ''}`.toLowerCase().includes(q)));
  const empty = campScan && !campList.some((c) => c.code === campScan) ? `<li class="muted">No campsite has code ${esc(campScan)}.</li>` : '<li class="muted">No campsites here.</li>';
  root.querySelector('[data-role=camp-list]').innerHTML = rows.length ? rows.map((c) => campRow(c, ctx.tz())).join('') : empty;
  for (const b of root.querySelectorAll('[data-action=camp-tab]')) b.setAttribute('aria-selected', String(b.dataset.tab === tab));
}

export function mountCamps(root, p, ctx) {
  paintCamps(root, ctx);
  const act = async (id, action, body) => {
    try {
      await api('POST', `/staff/campsites/${id}/${action}`, body || {}, { staff: true });
      return true;
    } catch (err) {
      toast(err.message, 'danger');
      return false;
    }
  };
  bind(root, ctx.signal, {
    input: {
      'camp-filter': (el) => {
        campScan = null;
        store.set('campQ', el.value.trim());
        paintCamps(root, ctx);
      },
    },
    click: {
      'camp-tab': (btn) => {
        campScan = null;
        campTabTouched = true;
        store.set('campTab', btn.dataset.tab);
        for (const b of root.querySelectorAll('[data-action=camp-tab]')) b.setAttribute('aria-selected', String(b === btn));
        paintCamps(root, ctx);
      },
      'camp-checkin': async (btn) => {
        const c = campList.find((x) => x.id === Number(btn.dataset.id));
        const spot = window.prompt(`Spot for ${c.code} (${c.lead_name}). Leave blank if unknown.`, c.spot || '');
        if (spot === null) return;
        if (await act(c.id, 'checkin', { spot: spot.trim() })) {
          Object.assign(c, { status: 'checked_in', spot: spot.trim() });
          toast(`${c.code} checked in${spot.trim() ? ' at ' + spot.trim() : ''}`, 'ok');
          paintCamps(root, ctx);
        }
      },
      'camp-checkout': async (btn) => {
        const c = campList.find((x) => x.id === Number(btn.dataset.id));
        if (!confirmAction(`Check ${c.code} (${c.lead_name}) out of the campground?`)) return;
        if (await act(c.id, 'checkout')) {
          c.status = 'departed';
          toast(`${c.code} checked out`);
          paintCamps(root, ctx);
        }
      },
      'camp-cancel': async (btn) => {
        const c = campList.find((x) => x.id === Number(btn.dataset.id));
        if (!confirmAction(`Cancel the campsite registration for ${c.lead_name} (${c.code})?`)) return;
        if (await act(c.id, 'cancel')) {
          c.status = 'cancelled';
          toast('Campsite registration cancelled');
          paintCamps(root, ctx);
        }
      },
      'camp-reopen': async (btn) => {
        const c = campList.find((x) => x.id === Number(btn.dataset.id));
        if (await act(c.id, 'reopen')) {
          c.status = 'registered';
          toast(`${c.code} is waiting again`, 'ok');
          paintCamps(root, ctx);
        }
      },
    },
  });
}

// ---------------------------------------------------------------- vendors ----

let vendorList = [];
let vendorTabTouched = false;
// A vendor pass scanned with the phone camera narrows the list to that one
// vendor until staff type in the search or pick a tab.
let vendorScan = null;

// The tab in use, chosen as on the campsite list: the scanned vendor's, else
// the remembered one, else the first that has vendors.
function vendorTab() {
  const target = vendorScan ? vendorList.find((v) => v.code === vendorScan) : null;
  if (target) return target.status;
  const remembered = store.get('vendorTab', 'registered');
  if (vendorTabTouched || vendorList.some((v) => v.status === remembered)) return remembered;
  const first = STATUS_TABS.find(([key]) => vendorList.some((v) => v.status === key));
  return first ? first[0] : remembered;
}

// What staff can do to a vendor in each state. The buttons carry what the
// actions need, so they work on the list and on the record page alike.
function vendorActions(v) {
  const attrs = `data-id="${v.id}" data-code="${esc(v.code)}" data-name="${esc(v.name)}"`;
  if (v.status === 'registered') {
    return `<button class="btn btn-sm btn-ok" data-action="vendor-checkin" ${attrs}>Check in</button><button class="btn btn-sm" data-action="vendor-cancel" ${attrs}>Cancel</button>`;
  }
  if (v.status === 'checked_in') {
    return `<button class="btn btn-sm" data-action="vendor-checkout" ${attrs}>Check out</button>`;
  }
  return `<button class="btn btn-sm" data-action="vendor-reopen" ${attrs}>Reopen</button>`;
}

function vendorRow(v, tz) {
  const status = VENDOR_STATUS[v.status] || ['Registered', 'chip-info'];
  return `<li>
    <div class="row">
      <div>
        <a href="#/staffvendor/${v.id}"><strong class="mono">${esc(v.code)}</strong> ${esc(v.name)}</a> <span class="chip ${status[1]}">${status[0]}</span>
        <div class="muted small">${esc(VENDOR_TYPES[v.vendor_type] || v.vendor_type)} · ${v.spaces} ${v.spaces === 1 ? 'space' : 'spaces'}${v.power ? ' · needs power' : ''}</div>
        <div class="muted small">Arrives ${esc(fmtDay(v.arrival_date + 'T12:00:00Z', tz))}</div>
        ${v.booth ? `<div class="small">Booth <strong>${esc(v.booth)}</strong></div>` : ''}
        ${v.notes ? `<div class="small">${esc(v.notes)}</div>` : ''}
      </div>
      <span class="col right">${vendorActions(v)}</span>
    </div>
  </li>`;
}

function vendorCounts() {
  const counts = {};
  for (const v of vendorList) counts[v.status] = (counts[v.status] || 0) + 1;
  return counts;
}

function paintVendorTabs(root) {
  const counts = vendorCounts();
  for (const b of root.querySelectorAll('[data-action=vendor-tab]')) {
    const n = b.querySelector('span');
    if (n) n.textContent = counts[b.dataset.tab] || 0;
  }
}

function paintVendors(root, ctx) {
  paintVendorTabs(root);
  const tab = vendorTab();
  const q = (vendorScan || store.get('vendorQ', '') || '').toLowerCase();
  const rows = vendorList.filter((v) => v.status === tab && (!q || `${v.code} ${v.name} ${v.contact_name} ${v.booth || ''}`.toLowerCase().includes(q)));
  const empty = vendorScan && !vendorList.some((v) => v.code === vendorScan) ? `<li class="muted">No vendor has code ${esc(vendorScan)}.</li>` : '<li class="muted">No vendors here.</li>';
  root.querySelector('[data-role=vendor-list]').innerHTML = rows.length ? rows.map((v) => vendorRow(v, ctx.tz())).join('') : empty;
  for (const b of root.querySelectorAll('[data-action=vendor-tab]')) b.setAttribute('aria-selected', String(b.dataset.tab === tab));
}

const DONE = { checkin: 'checked in', checkout: 'checked out', cancel: 'cancelled', reopen: 'is waiting again' };

async function vendorAct(v, action, body) {
  try {
    const data = await api('POST', `/staff/vendors/${v.id}/${action}`, body || {}, { staff: true });
    return data.vendor;
  } catch (err) {
    toast(err.message, 'danger');
    return null;
  }
}

// Click handlers shared by the list and the record page. `find` gives the
// vendor a button acts on; `after` runs once a transition has succeeded.
function vendorHandlers(find, after) {
  const go = async (btn, action, body) => {
    const v = find(btn);
    if (!v) return;
    const updated = await vendorAct(v, action, body);
    if (!updated) return;
    const where = action === 'checkin' && updated.booth ? ` at ${updated.booth}` : '';
    toast(`${v.code} ${DONE[action]}${where}`, action === 'cancel' ? '' : 'ok');
    await after(Object.assign(v, updated));
  };
  return {
    'vendor-checkin': (btn) => {
      const v = find(btn);
      if (!v) return;
      const booth = window.prompt(`Booth for ${v.code} (${v.name}). Leave blank if not assigned yet.`, v.booth || '');
      if (booth !== null) go(btn, 'checkin', { booth: booth.trim() });
    },
    'vendor-checkout': (btn) => {
      const v = find(btn);
      if (v && confirmAction(`Check ${v.code} (${v.name}) out?`)) go(btn, 'checkout');
    },
    'vendor-cancel': (btn) => {
      const v = find(btn);
      if (v && confirmAction(`Cancel the vendor registration for ${v.name} (${v.code})?`)) go(btn, 'cancel');
    },
    'vendor-reopen': (btn) => {
      const v = find(btn);
      if (v && confirmAction(`Reopen the registration for ${v.name} (${v.code})?`)) go(btn, 'reopen');
    },
  };
}

export async function renderVendors(p, ctx) {
  const boot = await ctx.bootstrap();
  const data = await api('GET', '/staff/vendors', undefined, { staff: true });
  vendorList = data.vendors;
  vendorScan = null;
  let notice = '';
  if (ctx.scan) {
    const hit = parseQr(ctx.scan);
    if (hit && hit.kind === 'vendor') vendorScan = hit.code;
    else if (hit) notice = alertBox('warn', `That code is a ${hit.kind} pass, not a vendor pass.`);
    else vendorScan = ctx.scan.slice(0, 64);
  }
  const q = vendorScan || store.get('vendorQ', '');
  return `
  ${staffNav('staffvendors')}
  <h1>Vendors</h1>
  <form class="filters" data-form="vendor-filter" role="search" autocomplete="off">
    <input name="q" data-input="vendor-filter" placeholder="Code, name, contact, booth or goods" aria-label="Search vendors" value="${esc(q)}">
  </form>
  ${notice}
  <div class="tabs four" role="tablist" aria-label="Vendor status">${STATUS_TABS.map(([key, label]) => `<button type="button" role="tab" data-action="vendor-tab" data-tab="${key}" aria-selected="${vendorTab() === key}">${label} <span class="muted">${vendorCounts()[key] || 0}</span></button>`).join('')}</div>
  <ul class="list card" data-role="vendor-list"></ul>
  <button class="btn btn-block" data-action="vendor-add" aria-expanded="false" aria-controls="vendor-add-form">Register a vendor</button>
  <form id="vendor-add-form" class="card form" data-form="vendor-add-form" hidden>
    <h2>Register a vendor</h2>
    ${vendorFields(boot)}
    <button class="btn btn-primary" type="submit">Register vendor</button>
  </form>
  <p class="footnote">Check-in asks for a booth number or name; leave it blank to fill in later from the vendor's record.</p>`;
}

export function mountVendors(root, p, ctx) {
  paintVendors(root, ctx);
  bind(root, ctx.signal, {
    input: {
      'vendor-filter': (el) => {
        vendorScan = null;
        store.set('vendorQ', el.value.trim());
        paintVendors(root, ctx);
      },
    },
    click: {
      'vendor-tab': (btn) => {
        vendorScan = null;
        vendorTabTouched = true;
        store.set('vendorTab', btn.dataset.tab);
        paintVendors(root, ctx);
      },
      'vendor-add': (btn) => {
        const form = root.querySelector('#vendor-add-form');
        form.hidden = !form.hidden;
        btn.setAttribute('aria-expanded', String(!form.hidden));
        btn.textContent = form.hidden ? 'Register a vendor' : 'Hide the registration form';
        if (!form.hidden) form.querySelector('input[name=name]')?.focus();
      },
      ...vendorHandlers(
        (btn) => vendorList.find((x) => x.id === Number(btn.dataset.id)),
        async () => paintVendors(root, ctx)
      ),
    },
    submit: {
      'vendor-add-form': async (form) => {
        clearFormError(form);
        const v = formValues(form);
        try {
          const data = await busy(form.querySelector('[type=submit]'), () => api('POST', '/staff/vendors', vendorBody(v), { staff: true }));
          toast(`Registered ${data.vendor.code} ${data.vendor.name}`, 'ok');
          ctx.navigate('staffvendor', data.vendor.id);
        } catch (err) {
          showFormError(form, err);
        }
      },
    },
  });
}

// When a vendor was checked in and out, in the event's own time.
function vendorTrail(v, tz) {
  const trail = [];
  if (v.checked_in_at) trail.push(`Checked in ${fmtStamp(v.checked_in_at, tz)}`);
  if (v.checked_out_at) trail.push(`Checked out ${fmtStamp(v.checked_out_at, tz)}`);
  return trail.length ? `<p class="muted small">${trail.map(esc).join(' · ')}</p>` : '';
}

export async function renderVendor(id, ctx) {
  const boot = await ctx.bootstrap();
  const tz = boot.event.tz;
  let v = null;
  try {
    v = (await api('GET', `/staff/vendors/${Number(id)}`, undefined, { staff: true })).vendor;
  } catch (err) {
    if (err.status !== 404) throw err;
  }
  if (!v) {
    return `${staffNav('staffvendors')}<h1>Vendor record</h1>${emptyBox('No vendor has that record. <a href="#/staffvendors">Back to vendors</a>')}`;
  }
  const [label, cls] = VENDOR_STATUS[v.status] || ['Registered', 'chip-info'];
  const cancelled = v.status === 'cancelled';
  return `
  ${staffNav('staffvendors')}
  <p><a href="#/staffvendors">&larr; All vendors</a></p>
  <section class="card">
    <div class="row">
      <div><p class="eyebrow">Vendor code</p><div class="big-number mono">${esc(v.code)}</div><h1>${esc(v.name)}</h1>
      <p><span class="chip ${cls}">${label}</span> <span class="chip">${esc(VENDOR_TYPES[v.vendor_type] || v.vendor_type)}</span></p>
      <p class="muted">${v.spaces} ${v.spaces === 1 ? 'booth space' : 'booth spaces'}${v.power ? ' · needs an electrical hook-up' : ''} · arrives ${esc(fmtDay(v.arrival_date + 'T12:00:00Z', tz))}</p>
      ${v.booth ? `<p>Booth <strong>${esc(v.booth)}</strong></p>` : ''}</div>
      <div class="qr" data-qr="${vendorPayload(v.code)}" data-qr-size="140"></div>
    </div>
    ${vendorTrail(v, tz)}
    <div class="row actions">${vendorActions(v)}</div>
  </section>
  <section class="card">
    <h2>Registration details</h2>
    <dl class="facts">
      <div><dt>Contact person</dt><dd>${esc(v.contact_name)}</dd></div>
      <div><dt>Phone</dt><dd>${esc(v.phone)}</dd></div>
      ${v.goods ? `<div><dt>Brings</dt><dd>${esc(v.goods)}</dd></div>` : ''}
      ${v.booth_detail ? `<div><dt>Booth details</dt><dd>${esc(v.booth_detail)}</dd></div>` : ''}
      <div><dt>Registered</dt><dd>${esc(fmtStamp(v.created_at, tz))}${v.created_by === 'staff' ? ' at the desk' : ' by the vendor'}</dd></div>
      ${v.notes ? `<div><dt>Notes</dt><dd>${esc(v.notes)}</dd></div>` : ''}
    </dl>
    ${cancelled ? alertBox('info', 'Reopen this registration before editing it.') : ''}
    <div class="row actions">
      <button class="btn" data-action="edit" aria-expanded="false" aria-controls="vendor-edit"${cancelled ? ' disabled' : ''}>Edit registration</button>
    </div>
    <form id="vendor-edit" class="form" data-form="vendor-edit" hidden>
      ${vendorFields(boot, v)}
      ${field('Booth number or name', `<input name="booth" maxlength="24" value="${esc(v.booth || '')}" placeholder="e.g. A12, near the arbor">`, 'Where the vendor sets up. Staff only.')}
      <div class="row actions"><button class="btn btn-primary" type="submit">Save changes</button><button class="btn btn-ghost" type="button" data-action="edit-close">Cancel</button></div>
    </form>
  </section>`;
}

export function mountVendor(root, id, ctx) {
  bind(root, ctx.signal, {
    click: {
      ...vendorHandlers(
        // The record page keeps nothing in memory: a button says which vendor it acts on.
        (btn) => ({ id: Number(btn.dataset.id), code: btn.dataset.code, name: btn.dataset.name, booth: null }),
        async () => ctx.refresh()
      ),
      edit: (btn) => {
        const form = root.querySelector('#vendor-edit');
        form.hidden = !form.hidden;
        btn.setAttribute('aria-expanded', String(!form.hidden));
      },
      'edit-close': () => {
        root.querySelector('#vendor-edit').hidden = true;
        root.querySelector('[data-action=edit]')?.setAttribute('aria-expanded', 'false');
      },
    },
    submit: {
      'vendor-edit': async (form) => {
        clearFormError(form);
        const v = formValues(form);
        const body = vendorBody(v);
        body.booth = v.booth;
        try {
          await busy(form.querySelector('[type=submit]'), () => api('PATCH', `/staff/vendors/${Number(id)}`, body, { staff: true }));
          toast('Vendor registration updated', 'ok');
          ctx.refresh();
        } catch (err) {
          showFormError(form, err);
        }
      },
    },
  });
}

// ----------------------------------------------------------- drum groups ----

let drumList = [];
let drumTabTouched = false;
// A drum group pass scanned with the phone camera narrows the list to that one
// group until staff type in the search or pick a tab.
let drumScan = null;

// The tab in use, chosen as on the vendor list: the scanned group's, else the
// remembered one, else the first that has groups.
function drumTab() {
  const target = drumScan ? drumList.find((g) => g.code === drumScan) : null;
  if (target) return target.status;
  const remembered = store.get('drumTab', 'registered');
  if (drumTabTouched || drumList.some((g) => g.status === remembered)) return remembered;
  const first = STATUS_TABS.find(([key]) => drumList.some((g) => g.status === key));
  return first ? first[0] : remembered;
}

// The Grand Entry a check-in from the list is for: the desk's remembered
// session, else the one the app would pick now.
function drumSession(ctx) {
  const boot = ctx.boot;
  if (!boot.sessions.length) return null;
  const stored = Number(store.get('session', 0));
  return boot.sessions.find((s) => s.id === stored) || boot.sessions.find((s) => s.id === boot.active_session_id) || boot.sessions[0];
}

// What staff can do to a group in each state. Check-in stays available while a
// group is on site: it sings at more than one Grand Entry.
function drumActions(g) {
  const attrs = `data-id="${g.id}" data-code="${esc(g.code)}" data-name="${esc(g.name)}"`;
  if (g.status === 'registered') {
    return `<button class="btn btn-sm btn-ok" data-action="drum-checkin" ${attrs}>Check in</button><button class="btn btn-sm" data-action="drum-cancel" ${attrs}>Cancel</button>`;
  }
  if (g.status === 'checked_in') {
    return `<button class="btn btn-sm btn-ok" data-action="drum-checkin" ${attrs}>Check in</button><button class="btn btn-sm" data-action="drum-checkout" ${attrs}>Check out</button>`;
  }
  return `<button class="btn btn-sm" data-action="drum-reopen" ${attrs}>Reopen</button>`;
}

function drumRow(g, tz) {
  const status = DRUM_GROUP_STATUS[g.status] || ['Registered', 'chip-info'];
  return `<li>
    <div class="row">
      <div>
        <a href="#/staffdrum/${g.id}"><strong class="mono">${esc(g.code)}</strong> ${esc(g.name)}</a> <span class="chip ${status[1]}">${status[0]}</span>
        <div class="muted small">${g.group_size} ${g.group_size === 1 ? 'singer' : 'singers'} · ${g.drums} ${g.drums === 1 ? 'drum' : 'drums'} · <span class="pts">${g.points} pts</span></div>
        <div class="muted small">${g.checkins} Grand Entr${g.checkins === 1 ? 'y' : 'ies'} · led by ${esc(g.contact_name)}</div>
        ${g.drum ? `<div class="small">Drum <strong>${esc(g.drum)}</strong></div>` : ''}
        ${g.notes ? `<div class="small">${esc(g.notes)}</div>` : ''}
      </div>
      <span class="col right">${drumActions(g)}</span>
    </div>
  </li>`;
}

function drumCounts() {
  const counts = {};
  for (const g of drumList) counts[g.status] = (counts[g.status] || 0) + 1;
  return counts;
}

function paintDrumTabs(root) {
  const counts = drumCounts();
  for (const b of root.querySelectorAll('[data-action=drum-tab]')) {
    const n = b.querySelector('span');
    if (n) n.textContent = counts[b.dataset.tab] || 0;
  }
}

function paintDrums(root, ctx) {
  paintDrumTabs(root);
  const tab = drumTab();
  const q = (drumScan || store.get('drumQ', '') || '').toLowerCase();
  const rows = drumList.filter((g) => g.status === tab && (!q || `${g.code} ${g.name} ${g.contact_name} ${g.drum || ''}`.toLowerCase().includes(q)));
  const empty = drumScan && !drumList.some((g) => g.code === drumScan) ? `<li class="muted">No drum group has code ${esc(drumScan)}.</li>` : '<li class="muted">No drum groups here.</li>';
  root.querySelector('[data-role=drum-list]').innerHTML = rows.length ? rows.map((g) => drumRow(g, ctx.tz())).join('') : empty;
  for (const b of root.querySelectorAll('[data-action=drum-tab]')) b.setAttribute('aria-selected', String(b.dataset.tab === tab));
}

async function drumAct(g, action, body) {
  try {
    const data = await api('POST', `/staff/drum-groups/${g.id}/${action}`, body || {}, { staff: true });
    return data.drum_group;
  } catch (err) {
    toast(err.message, 'danger');
    return null;
  }
}

const DRUM_DONE = { checkout: 'checked out', cancel: 'cancelled', reopen: 'is waiting again' };

// Click handlers shared by the list and the record page.
function drumHandlers(find, after, ctx) {
  return {
    'drum-checkin': async (btn) => {
      const g = find(btn);
      if (!g) return;
      const session = drumSession(ctx);
      if (!session) return toast('Add a Grand Entry session first.', 'danger');
      const drum = window.prompt(`Drum or arbor for ${g.code} (${g.name}). Leave blank if not assigned yet.`, g.drum || '');
      if (drum === null) return;
      try {
        const data = await api('POST', `/staff/drum-groups/${g.id}/checkin`, { session_id: session.id, drum: drum.trim() }, { staff: true });
        toast(`${g.code} checked in for ${session.label}${data.points_awarded ? ` · +${data.points_awarded} points` : ''}`, 'ok');
        await after(Object.assign(g, data.drum_group));
      } catch (err) {
        toast(err.message, 'danger');
      }
    },
    'drum-checkout': async (btn) => {
      const g = find(btn);
      if (g && confirmAction(`Check ${g.code} (${g.name}) out?`)) {
        const updated = await drumAct(g, 'checkout');
        if (updated) {
          toast(`${g.code} checked out`);
          await after(Object.assign(g, updated));
        }
      }
    },
    'drum-cancel': async (btn) => {
      const g = find(btn);
      if (g && confirmAction(`Cancel the drum group registration for ${g.name} (${g.code})?`)) {
        const updated = await drumAct(g, 'cancel');
        if (updated) {
          toast('Drum group registration cancelled');
          await after(Object.assign(g, updated));
        }
      }
    },
    'drum-reopen': async (btn) => {
      const g = find(btn);
      if (g && confirmAction(`Reopen the registration for ${g.name} (${g.code})?`)) {
        const updated = await drumAct(g, 'reopen');
        if (updated) {
          toast(`${g.code} ${DRUM_DONE.reopen}`, 'ok');
          await after(Object.assign(g, updated));
        }
      }
    },
  };
}

export async function renderDrums(p, ctx) {
  const boot = await ctx.bootstrap();
  const data = await api('GET', '/staff/drum-groups', undefined, { staff: true });
  drumList = data.drum_groups;
  drumScan = null;
  let notice = '';
  if (ctx.scan) {
    const hit = parseQr(ctx.scan);
    if (hit && hit.kind === 'drum_group') drumScan = hit.code;
    else if (hit) notice = alertBox('warn', `That code is a ${hit.kind.replace('_', ' ')} pass, not a drum group pass.`);
    else drumScan = ctx.scan.slice(0, 64);
  }
  const q = drumScan || store.get('drumQ', '');
  return `
  ${staffNav('staffdrums')}
  <h1>Drum groups</h1>
  <form class="filters" data-form="drum-filter" role="search" autocomplete="off">
    <input name="q" data-input="drum-filter" placeholder="Code, name, contact or drum" aria-label="Search drum groups" value="${esc(q)}">
  </form>
  ${notice}
  <div class="tabs four" role="tablist" aria-label="Drum group status">${STATUS_TABS.map(([key, label]) => `<button type="button" role="tab" data-action="drum-tab" data-tab="${key}" aria-selected="${drumTab() === key}">${label} <span class="muted">${drumCounts()[key] || 0}</span></button>`).join('')}</div>
  <ul class="list card" data-role="drum-list"></ul>
  <button class="btn btn-block" data-action="drum-add" aria-expanded="false" aria-controls="drum-add-form">Register a drum group</button>
  <form id="drum-add-form" class="card form" data-form="drum-add-form" hidden>
    <h2>Register a drum group</h2>
    ${drumGroupFields()}
    <button class="btn btn-primary" type="submit">Register drum group</button>
  </form>
  <p class="footnote">Check-in asks for a drum or arbor; leave it blank to fill in later from the group's record. A group is checked in whole, once per Grand Entry, and earns the event's check-in points.</p>`;
}

export function mountDrums(root, p, ctx) {
  paintDrums(root, ctx);
  bind(root, ctx.signal, {
    input: {
      'drum-filter': (el) => {
        drumScan = null;
        store.set('drumQ', el.value.trim());
        paintDrums(root, ctx);
      },
    },
    click: {
      'drum-tab': (btn) => {
        drumScan = null;
        drumTabTouched = true;
        store.set('drumTab', btn.dataset.tab);
        paintDrums(root, ctx);
      },
      'drum-add': (btn) => {
        const form = root.querySelector('#drum-add-form');
        form.hidden = !form.hidden;
        btn.setAttribute('aria-expanded', String(!form.hidden));
        btn.textContent = form.hidden ? 'Register a drum group' : 'Hide the registration form';
        if (!form.hidden) form.querySelector('input[name=name]')?.focus();
      },
      ...drumHandlers(
        (btn) => drumList.find((x) => x.id === Number(btn.dataset.id)),
        async () => paintDrums(root, ctx),
        ctx
      ),
    },
    submit: {
      'drum-add-form': async (form) => {
        clearFormError(form);
        const v = formValues(form);
        try {
          const data = await busy(form.querySelector('[type=submit]'), () => api('POST', '/staff/drum-groups', drumGroupBody(v), { staff: true }));
          toast(`Registered ${data.drum_group.code} ${data.drum_group.name}`, 'ok');
          ctx.navigate('staffdrum', data.drum_group.id);
        } catch (err) {
          showFormError(form, err);
        }
      },
    },
  });
}

// When a group was checked in and out, in the event's own time.
function drumTrail(g, tz) {
  const trail = [];
  if (g.checked_in_at) trail.push(`Checked in ${fmtStamp(g.checked_in_at, tz)}`);
  if (g.checked_out_at) trail.push(`Checked out ${fmtStamp(g.checked_out_at, tz)}`);
  return trail.length ? `<p class="muted small">${trail.map(esc).join(' · ')}</p>` : '';
}

export async function renderDrum(id, ctx) {
  const boot = await ctx.bootstrap();
  const tz = boot.event.tz;
  let data = null;
  try {
    data = await api('GET', `/staff/drum-groups/${Number(id)}`, undefined, { staff: true });
  } catch (err) {
    if (err.status !== 404) throw err;
  }
  if (!data) {
    return `${staffNav('staffdrums')}<h1>Drum group record</h1>${emptyBox('No drum group has that record. <a href="#/staffdrums">Back to drum groups</a>')}`;
  }
  const g = data.drum_group;
  const [label, cls] = DRUM_GROUP_STATUS[g.status] || ['Registered', 'chip-info'];
  const cancelled = g.status === 'cancelled';
  const session = drumSession(ctx) || boot.sessions[0];
  const onSite = g.status === 'registered' || g.status === 'checked_in';
  return `
  ${staffNav('staffdrums')}
  <p><a href="#/staffdrums">&larr; All drum groups</a></p>
  <section class="card">
    <div class="row">
      <div><p class="eyebrow">Drum group code</p><div class="big-number mono">${esc(g.code)}</div><h1>${esc(g.name)}</h1>
      <p><span class="chip ${cls}">${label}</span> <span class="chip">${g.points} pts</span> <span class="chip">${g.checkins.length} Grand Entr${g.checkins.length === 1 ? 'y' : 'ies'}</span></p>
      <p class="muted">${g.group_size} ${g.group_size === 1 ? 'singer' : 'singers'} · ${g.drums} ${g.drums === 1 ? 'drum' : 'drums'} · led by ${esc(g.contact_name)}</p>
      ${g.drum ? `<p>Drum <strong>${esc(g.drum)}</strong></p>` : ''}</div>
      <div class="qr" data-qr="${drumGroupPayload(g.code)}" data-qr-size="140"></div>
    </div>
    ${drumTrail(g, tz)}
    <div class="row actions">${drumActions(g)}</div>
  </section>
  ${
    onSite
      ? `<section class="card">
          <h2>Check in for a Grand Entry</h2>
          <form class="form" data-form="drum-checkin-form">
            <div class="grid2">
              ${field('Session', `<select name="session_id">${sessionOptions(boot.sessions, session ? session.id : null, tz)}</select>`)}
              ${field('Drum or arbor (optional)', `<input name="drum" maxlength="24" value="${esc(g.drum || '')}" placeholder="e.g. Arbor 2, north drum">`)}
            </div>
            <button class="btn btn-primary" type="submit">Check in and award points</button>
          </form>
        </section>`
      : ''
  }
  <details class="card" open>
    <summary><span>Grand Entry check-ins</span><span class="muted small">${g.checkins.length}</span></summary>
    ${
      g.checkins.length
        ? `<ul class="list">${g.checkins
            .map(
              (c) => `<li><div class="row"><div><strong>${esc(c.label)}</strong> <span class="muted">· ${esc(fmtDay(c.date + 'T12:00:00Z', tz))} ${esc(fmtClock(c.grand_entry))}</span><div class="muted small">Checked in ${esc(fmtStamp(c.checked_at, tz))}</div></div><button class="btn btn-sm" data-action="drum-undo" data-session="${c.session_id}">Undo</button></div></li>`
            )
            .join('')}</ul>`
        : '<p class="muted">Not checked in for a Grand Entry yet.</p>'
    }
  </details>
  <section class="card">
    <h2>Record points</h2>
    <form class="form" data-form="drum-points">
      <div class="grid2">
        ${field('Session', `<select name="session_id">${boot.sessions.map((s) => `<option value="${s.id}"${session && s.id === session.id ? ' selected' : ''}>${esc(s.label)} · ${esc(fmtDay(s.starts_at, tz))}</option>`).join('')}</select>`, 'Placements need the session they were sung in.')}
        ${field('Placement', `<select name="place"><option value="">None</option>${placeOptions(boot.rules)}</select>`, 'Points come from the event rules.')}
      </div>
      <div class="grid2">
        ${field('Or manual points', '<input name="points" type="number" step="1" min="-1000" max="1000" placeholder="e.g. 2 or -1">', 'Leave the placement empty to use this.')}
        ${field('Note (optional)', '<input name="note" maxlength="120" placeholder="e.g. drum contest, judge correction">')}
      </div>
      <button class="btn btn-primary" type="submit">Record points</button>
    </form>
  </section>
  <details class="card" open>
    <summary><span>Points ledger</span><span class="muted small">${g.points} total</span></summary>
    <ul class="list ledger">${ledgerRows(data.points, tz, { staff: true })}</ul>
  </details>
  <section class="card">
    <h2>Registration details</h2>
    <dl class="facts">
      <div><dt>Contact person</dt><dd>${esc(g.contact_name)}</dd></div>
      <div><dt>Phone</dt><dd>${esc(g.phone)}</dd></div>
      <div><dt>Registered</dt><dd>${esc(fmtStamp(g.created_at, tz))}${g.created_by === 'staff' ? ' at the desk' : ' by the group'}</dd></div>
      ${g.notes ? `<div><dt>Notes</dt><dd>${esc(g.notes)}</dd></div>` : ''}
    </dl>
    ${cancelled ? alertBox('info', 'Reopen this registration before editing it.') : ''}
    <div class="row actions">
      <button class="btn" data-action="edit" aria-expanded="false" aria-controls="drum-edit"${cancelled ? ' disabled' : ''}>Edit registration</button>
    </div>
    <form id="drum-edit" class="form" data-form="drum-edit" hidden>
      ${drumGroupFields(g)}
      ${field('Drum or arbor', `<input name="drum" maxlength="24" value="${esc(g.drum || '')}" placeholder="e.g. Arbor 2, north drum">`, 'Where the group sits. Staff only.')}
      <div class="row actions"><button class="btn btn-primary" type="submit">Save changes</button><button class="btn btn-ghost" type="button" data-action="edit-close">Cancel</button></div>
    </form>
  </section>`;
}

export function mountDrum(root, id, ctx) {
  const groupId = Number(id);
  bind(root, ctx.signal, {
    click: {
      ...drumHandlers(
        // The record page keeps nothing in memory: a button says which group it acts on.
        (btn) => ({ id: Number(btn.dataset.id), code: btn.dataset.code, name: btn.dataset.name, drum: null }),
        async () => ctx.refresh(),
        ctx
      ),
      'drum-undo': async (btn) => {
        if (!confirmAction('Undo this Grand Entry check-in? Any points it earned are reversed.')) return;
        try {
          await api('DELETE', `/staff/drum-groups/${groupId}/checkins/${btn.dataset.session}`, undefined, { staff: true });
          toast('Check-in undone');
          ctx.refresh();
        } catch (err) {
          toast(err.message, 'danger');
        }
      },
      edit: (btn) => {
        const form = root.querySelector('#drum-edit');
        form.hidden = !form.hidden;
        btn.setAttribute('aria-expanded', String(!form.hidden));
      },
      'edit-close': () => {
        root.querySelector('#drum-edit').hidden = true;
        root.querySelector('[data-action=edit]')?.setAttribute('aria-expanded', 'false');
      },
      reverse: async (btn) => {
        if (!confirmAction('Reverse this points entry? An opposite entry is added; nothing is deleted.')) return;
        try {
          await busy(btn, () => api('DELETE', `/staff/points/${btn.dataset.id}`, undefined, { staff: true }));
          toast('Points reversed');
          ctx.refresh();
        } catch (err) {
          toast(err.message, 'danger');
        }
      },
    },
    submit: {
      'drum-checkin-form': async (form) => {
        clearFormError(form);
        const v = formValues(form);
        try {
          const data = await busy(form.querySelector('[type=submit]'), () =>
            api('POST', `/staff/drum-groups/${groupId}/checkin`, { session_id: Number(v.session_id), drum: v.drum }, { staff: true })
          );
          toast(`Checked in · +${data.points_awarded} points`, 'ok');
          ctx.refresh();
        } catch (err) {
          showFormError(form, err);
        }
      },
      'drum-points': async (form) => {
        clearFormError(form);
        const v = formValues(form);
        const body = { subject_type: 'drum_group', subject_id: groupId };
        if (v.place) {
          body.place = Number(v.place);
          body.session_id = Number(v.session_id);
        } else if (v.points) {
          body.reason = 'manual';
          body.points = Number(v.points);
        } else {
          return showFormError(form, { message: 'Choose a placement or enter manual points.' });
        }
        if (v.note) body.note = v.note;
        try {
          const data = await busy(form.querySelector('[type=submit]'), () => api('POST', '/staff/points', body, { staff: true }));
          toast(`Recorded ${data.entry.points > 0 ? '+' : ''}${data.entry.points} points`, 'ok');
          ctx.refresh();
        } catch (err) {
          showFormError(form, err);
        }
      },
      'drum-edit': async (form) => {
        clearFormError(form);
        const v = formValues(form);
        const body = drumGroupBody(v);
        body.drum = v.drum;
        try {
          await busy(form.querySelector('[type=submit]'), () => api('PATCH', `/staff/drum-groups/${groupId}`, body, { staff: true }));
          toast('Drum group registration updated', 'ok');
          ctx.refresh();
        } catch (err) {
          showFormError(form, err);
        }
      },
    },
  });
}

// --------------------------------------------------------------- schedule ----

function sessionRow(s, tz) {
  return `<li>
    <div class="row">
      <div><strong>${esc(s.label)}</strong>${s.archived ? ' <span class="chip">Archived</span>' : ''}<div class="muted small">${esc(fmtDay(s.date + 'T12:00:00Z', tz))} · Grand Entry ${esc(fmtClock(s.grand_entry))}${s.notes ? ' · ' + esc(s.notes) : ''}</div></div>
      <span class="col right"><button class="btn btn-sm" data-action="session-edit" data-id="${s.id}" aria-expanded="false">Edit</button>${
        s.archived
          ? `<button class="btn btn-sm btn-ok" data-action="session-restore" data-id="${s.id}">Restore</button>`
          : `<button class="btn btn-sm" data-action="session-remove" data-id="${s.id}">Remove</button>`
      }</span>
    </div>
    <form class="form" data-form="session-form" data-id="${s.id}" hidden>
      <div class="grid2">
        ${field('Label', `<input name="label" required maxlength="60" value="${esc(s.label)}">`)}
        ${field('Notes (optional)', `<input name="notes" maxlength="200" value="${esc(s.notes || '')}">`)}
      </div>
      <div class="grid2">
        ${field('Day', `<input name="date" type="date" required value="${s.date}">`)}
        ${field('Grand Entry time', `<input name="grand_entry" type="time" required value="${s.grand_entry}">`, 'In the event time zone.')}
      </div>
      <button class="btn btn-primary" type="submit">Save session</button>
    </form>
  </li>`;
}

export async function renderScheduleAdmin(p, ctx) {
  const data = await api('GET', '/staff/event', undefined, { staff: true });
  const tz = data.event.tz;
  return `
  ${staffNav('staffschedule')}
  <h1>Schedule</h1>
  <p class="lead">Grand Entry sessions. Check-in opens and closes around each start time (see Settings).</p>
  <section class="card">
    <h2>Add a session</h2>
    <form class="form" data-form="session-add">
      ${field('Label', '<input name="label" required maxlength="60" placeholder="e.g. Afternoon Session, Saturday Evening">')}
      <div class="grid2">
        ${field('Day', `<input name="date" type="date" required value="${data.event.start_date}">`)}
        ${field('Grand Entry time', '<input name="grand_entry" type="time" required value="13:00">', 'In the event time zone.')}
      </div>
      ${field('Notes (optional)', '<input name="notes" maxlength="200">')}
      <button class="btn btn-primary" type="submit">Add session</button>
    </form>
  </section>
  <ul class="list card">${data.sessions.map((s) => sessionRow(s, tz)).join('') || '<li class="muted">No sessions yet.</li>'}</ul>`;
}

export function mountScheduleAdmin(root, p, ctx) {
  const toggle = (btn) => {
    const form = btn.closest('li').querySelector('[data-form=session-form]');
    form.hidden = !form.hidden;
    btn.setAttribute('aria-expanded', String(!form.hidden));
  };
  bind(root, ctx.signal, {
    click: {
      'session-edit': toggle,
      'session-remove': async (btn) => {
        if (!confirmAction('Remove this session? If it has check-ins or points it is archived instead of deleted.')) return;
        try {
          const data = await api('DELETE', `/staff/sessions/${btn.dataset.id}`, undefined, { staff: true });
          toast(data.archived ? 'Session archived (it has history)' : 'Session deleted');
          ctx.invalidate();
          ctx.refresh();
        } catch (err) {
          toast(err.message, 'danger');
        }
      },
      'session-restore': async (btn) => {
        try {
          await api('PATCH', `/staff/sessions/${btn.dataset.id}`, { archived: false }, { staff: true });
          toast('Session restored', 'ok');
          ctx.invalidate();
          ctx.refresh();
        } catch (err) {
          toast(err.message, 'danger');
        }
      },
    },
    submit: {
      'session-add': async (form) => {
        clearFormError(form);
        const v = formValues(form);
        try {
          await busy(form.querySelector('[type=submit]'), () => api('POST', '/staff/sessions', { label: v.label, date: v.date, grand_entry: v.grand_entry, notes: v.notes }, { staff: true }));
          toast('Session added', 'ok');
          ctx.invalidate();
          ctx.refresh();
        } catch (err) {
          showFormError(form, err);
        }
      },
      'session-form': async (form) => {
        clearFormError(form);
        const v = formValues(form);
        try {
          await busy(form.querySelector('[type=submit]'), () =>
            api('PATCH', `/staff/sessions/${form.dataset.id}`, { label: v.label, date: v.date, grand_entry: v.grand_entry, notes: v.notes }, { staff: true })
          );
          toast('Session saved', 'ok');
          ctx.invalidate();
          ctx.refresh();
        } catch (err) {
          showFormError(form, err);
        }
      },
    },
  });
}

// -------------------------------------------------------------- categories ----

export async function renderCategories(p, ctx) {
  const data = await api('GET', '/staff/event', undefined, { staff: true });
  return `
  ${staffNav('staffcategories')}
  <h1>Categories</h1>
  <p class="lead">Contest categories dancers register into. A category that already has dancers is archived, never deleted.</p>
  <section class="card">
    <h2>Add a category</h2>
    <form class="form" data-form="category-add">
      <div class="grid2">
        ${field('Age group', '<input name="age_group" required minlength="2" maxlength="40" placeholder="e.g. Adult (18-54)">')}
        ${field('Division', '<input name="division" required minlength="2" maxlength="40" placeholder="e.g. Women\'s">')}
      </div>
      ${field('Style', '<input name="style" required minlength="2" maxlength="40" placeholder="e.g. Jingle Dress">')}
      ${field('Name (optional)', '<input name="name" maxlength="40" placeholder="Defaults to age group, division and style">', 'Shown on the pass and in standings.')}
      <button class="btn btn-primary" type="submit">Add category</button>
    </form>
  </section>
  <ul class="list card">
    ${data.categories.map((c) => `<li>
      <div class="row">
        <div><strong>${esc(c.name)}</strong>${c.archived ? ' <span class="chip">Archived</span>' : ''}<div class="muted small">${esc(c.age_group)} · ${esc(c.division)} · ${esc(c.style)}</div></div>
        <span class="col right"><button class="btn btn-sm" data-action="cat-edit" data-id="${c.id}" aria-expanded="false">Edit</button>${
          c.archived
            ? `<button class="btn btn-sm btn-ok" data-action="cat-restore" data-id="${c.id}">Restore</button>`
            : `<button class="btn btn-sm" data-action="cat-remove" data-id="${c.id}">Archive</button>`
        }</span>
      </div>
      <form class="form" data-form="category-form" data-id="${c.id}" hidden>
        <div class="grid2">
          ${field('Age group', `<input name="age_group" required minlength="2" maxlength="40" value="${esc(c.age_group)}">`)}
          ${field('Division', `<input name="division" required minlength="2" maxlength="40" value="${esc(c.division)}">`)}
        </div>
        ${field('Style', `<input name="style" required minlength="2" maxlength="40" value="${esc(c.style)}">`)}
        ${field('Name (optional)', `<input name="name" maxlength="40" value="${esc(c.name)}">`, 'Blank resets it to age group, division and style.')}
        <button class="btn btn-primary" type="submit">Save category</button>
      </form>
    </li>`).join('')}
  </ul>`;
}

export function mountCategories(root, p, ctx) {
  const save = async (path, method, body, form) => {
    clearFormError(form);
    try {
      await busy(form.querySelector('[type=submit]'), () => api(method, path, body, { staff: true }));
      toast('Saved', 'ok');
      ctx.invalidate();
      ctx.refresh();
    } catch (err) {
      showFormError(form, err);
    }
  };
  const categoryBody = (v) => {
    const name = v.name || `${v.age_group.split(' (')[0]} ${v.division} ${v.style}`;
    return { age_group: v.age_group, division: v.division, style: v.style, name };
  };
  bind(root, ctx.signal, {
    click: {
      'cat-edit': (btn) => {
        const form = btn.closest('li').querySelector('[data-form=category-form]');
        form.hidden = !form.hidden;
        btn.setAttribute('aria-expanded', String(!form.hidden));
      },
      'cat-remove': async (btn) => {
        if (!confirmAction('Archive this category? Dancers already in it keep their records.')) return;
        try {
          const data = await api('DELETE', `/staff/categories/${btn.dataset.id}`, undefined, { staff: true });
          toast(data.archived ? 'Category archived' : 'Category deleted');
          ctx.invalidate();
          ctx.refresh();
        } catch (err) {
          toast(err.message, 'danger');
        }
      },
      'cat-restore': async (btn) => {
        try {
          await api('PATCH', `/staff/categories/${btn.dataset.id}`, { archived: false }, { staff: true });
          toast('Category restored', 'ok');
          ctx.invalidate();
          ctx.refresh();
        } catch (err) {
          toast(err.message, 'danger');
        }
      },
    },
    submit: {
      'category-add': (form) => save('/staff/categories', 'POST', categoryBody(formValues(form)), form),
      'category-form': (form) => save(`/staff/categories/${form.dataset.id}`, 'PATCH', categoryBody(formValues(form)), form),
    },
  });
}

// -------------------------------------------------------------- payments ---- //

// What this powwow accepts, and where it goes. A handle is checked by the
// server the way its network checks it (Base58Check, Bech32/Bech32m, an EVM
// address), so a mistyped address is refused here rather than encoded into a
// code a payer would scan. Nothing on this page writes an address of its own:
// every value comes from the form and is stored on the event.
function paymentRows(rows) {
  if (!rows.length) return '<li class="muted">No ways to pay yet.</li>';
  return rows
    .map(
      (m) => `<li>
      <div class="row">
        <div><strong>${esc(paymentName(m.method))}</strong>${m.enabled ? '' : ' <span class="chip">Hidden</span>'}<div class="muted small mono">${esc(m.handle)}${m.amount ? ' · ' + esc(m.amount) : ''}${m.label ? ' · ' + esc(m.label) : ''}</div></div>
        <span class="col right"><button class="btn btn-sm btn-danger" type="button" data-action="payment-remove" data-method="${esc(m.method)}">Remove</button></span>
      </div>
    </li>`
    )
    .join('');
}

export async function renderPayments(p, ctx) {
  const rows = await api('GET', '/staff/payment-methods', undefined, { staff: true });
  return `
  ${staffNav('staffpayments')}
  <h1>Payment methods</h1>
  <p class="lead">What dancers, campers and vendors can pay with. Each method shows as a QR code on the registration pages.</p>
  <section class="card">
    <h2>Add or replace a method</h2>
    <form class="form" data-form="payment">
      ${field('Method', `<select name="method">${PAYMENT_METHODS.map(([key, label]) => `<option value="${key}">${label}</option>`).join('')}</select>`)}
      ${field('Handle or address', '<input name="handle" required maxlength="120" autocomplete="off" spellcheck="false" class="mono" placeholder="Address, cashtag or username">', 'Where a payer sends. It is checked the way its network checks it.')}
      ${field('Label (optional)', '<input name="label" maxlength="80" placeholder="e.g. Vendor fees 2026">', 'A note the payer reads beside the code.')}
      ${field('Amount (optional)', '<input name="amount" inputmode="decimal" maxlength="24" placeholder="e.g. 25 or 12.50">', 'Blank lets the payer type the amount in their own wallet.')}
      <label class="check"><input type="checkbox" name="enabled" value="1" checked> Show this method to payers</label>
      <button class="btn btn-primary" type="submit">Save payment method</button>
    </form>
  </section>
  <section class="card">
    <h2>Accepted now</h2>
    <ul class="list">${paymentRows(rows)}</ul>
  </section>`;
}

export function mountPayments(root, p, ctx) {
  bind(root, ctx.signal, {
    submit: {
      payment: async (form) => {
        clearFormError(form);
        const v = formValues(form);
        const body = { method: v.method, handle: v.handle, label: v.label || '', amount: v.amount || '', enabled: v.enabled === '1' };
        try {
          await busy(form.querySelector('[type=submit]'), () => api('POST', '/staff/payment-methods', body, { staff: true }));
          toast('Saved ' + paymentName(body.method) + '.', 'ok');
          ctx.refresh();
        } catch (err) {
          showFormError(form, err);
        }
      },
    },
    click: {
      'payment-remove': async (btn) => {
        const method = btn.dataset.method;
        if (!confirmAction('Remove ' + paymentName(method) + '?')) return;
        try {
          await busy(btn, () => api('DELETE', '/staff/payment-methods/' + encodeURIComponent(method), undefined, { staff: true }));
          toast('Removed ' + paymentName(method) + '.', 'ok');
          ctx.refresh();
        } catch (err) {
          toast(err.message, 'danger');
        }
      },
    },
  });
}

// --------------------------------------------------------------- settings ----

export async function renderSettings(p, ctx) {
  const [data, audit] = await Promise.all([api('GET', '/staff/event', undefined, { staff: true }), api('GET', '/staff/audit?limit=40', undefined, { staff: true })]);
  const ev = data.event;
  const rules = ev.rules;
  const places = Object.keys(rules.places);
  const maxPlace = Math.max(5, ...places.map(Number));
  return `
  ${staffNav('staffsettings')}
  <h1>Settings</h1>
  <section class="card">
    <h2>Event</h2>
    <form class="form" data-form="event">
      ${field('Event name', `<input name="name" required maxlength="80" value="${esc(ev.name)}">`)}
      ${field('Location', `<input name="location" maxlength="160" value="${esc(ev.location)}">`)}
      <div class="grid2">
        ${field('First day', `<input name="start_date" type="date" required value="${ev.start_date}">`)}
        ${field('Last day', `<input name="end_date" type="date" required value="${ev.end_date}">`)}
      </div>
      ${field('Time zone', `<input name="tz" list="tz-options" required value="${esc(ev.tz)}"><datalist id="tz-options">${['America/Denver', 'America/Edmonton', 'America/Chicago', 'America/New_York', 'America/Toronto', 'America/Phoenix', 'America/Los_Angeles', 'America/Vancouver', 'America/Winnipeg', 'America/Regina', 'America/Halifax', 'America/Anchorage', 'Pacific/Honolulu', 'UTC'].map((z) => `<option value="${z}"></option>`).join('')}</datalist>`)}
      <button class="btn btn-primary" type="submit">Save event</button>
    </form>
  </section>
  <section class="card">
    <h2>Points &amp; check-in rules</h2>
    <form class="form" data-form="rules">
      ${field('Points per Grand Entry check-in', `<input name="checkin" type="number" min="0" max="1000" required value="${rules.checkin}">`)}
      <div class="grid2">
        ${field('Check-in opens (minutes before Grand Entry)', `<input name="checkin_opens_min" type="number" min="0" max="720" required value="${rules.checkin_opens_min}">`)}
        ${field('Check-in closes (minutes after)', `<input name="checkin_closes_min" type="number" min="0" max="720" required value="${rules.checkin_closes_min}">`)}
      </div>
      <p class="field-label">Placement points (leave a place blank for none)</p>
      <div class="grid3">${Array.from({ length: maxPlace }, (_, i) => i + 1).map((n) => field(ordinal(n), `<input name="place_${n}" type="number" min="0" max="1000" value="${rules.places[String(n)] ?? ''}" placeholder="–">`)).join('')}</div>
      <button class="btn btn-primary" type="submit">Save rules</button>
    </form>
  </section>
  <section class="card">
    <h2>Staff PIN</h2>
    <form class="form" data-form="pin">
      ${field('New PIN', '<input name="pin" type="password" inputmode="numeric" pattern="[0-9]{4,10}" minlength="4" maxlength="10" autocomplete="new-password" required>')}
      ${field('Repeat new PIN', '<input name="pin2" type="password" inputmode="numeric" pattern="[0-9]{4,10}" minlength="4" maxlength="10" autocomplete="new-password" required>')}
      <button class="btn btn-primary" type="submit">Change PIN</button>
    </form>
    <button class="btn btn-block" data-action="signout">Sign out of staff tools</button>
  </section>
  <details class="card">
    <summary><span>Activity log</span><span class="muted small">Latest ${audit.audit.length}</span></summary>
    <ol class="audit">${audit.audit.map((a) => `<li><span class="muted small">${esc(fmtStamp(a.at, ev.tz))}</span> ${esc(AUDIT_LABEL[a.action] || a.action)}${a.detail ? ` <span class="muted small">${esc(a.detail)}</span>` : ''}</li>`).join('')}</ol>
  </details>`;
}

export function mountSettings(root, p, ctx) {
  bind(root, ctx.signal, {
    submit: {
      event: async (form) => {
        clearFormError(form);
        const v = formValues(form);
        if (v.end_date < v.start_date) return showFormError(form, { message: 'The last day cannot be before the first day.' });
        if (!validTz(v.tz)) return showFormError(form, { message: 'Choose a time zone from the list.' });
        try {
          await busy(form.querySelector('[type=submit]'), () => api('PATCH', '/staff/event', { name: v.name, location: v.location, start_date: v.start_date, end_date: v.end_date, tz: v.tz }, { staff: true }));
          toast('Event saved', 'ok');
          ctx.invalidate();
          ctx.refresh();
        } catch (err) {
          showFormError(form, err);
        }
      },
      rules: async (form) => {
        clearFormError(form);
        const v = formValues(form);
        const places = {};
        for (const [key, value] of Object.entries(v)) {
          if (key.startsWith('place_') && value !== '') places[key.slice(6)] = Number(value);
        }
        if (!Object.keys(places).length) return showFormError(form, { message: 'Give at least one placement some points.' });
        try {
          await busy(form.querySelector('[type=submit]'), () =>
            api(
              'PATCH',
              '/staff/event',
              { rules: { checkin: Number(v.checkin), checkin_opens_min: Number(v.checkin_opens_min), checkin_closes_min: Number(v.checkin_closes_min), places } },
              { staff: true }
            )
          );
          toast('Rules saved', 'ok');
          ctx.invalidate();
          ctx.refresh();
        } catch (err) {
          showFormError(form, err);
        }
      },
      pin: async (form) => {
        clearFormError(form);
        const v = formValues(form);
        if (v.pin !== v.pin2) return showFormError(form, { message: 'The two PINs do not match.' });
        try {
          await busy(form.querySelector('[type=submit]'), () => api('POST', '/staff/event/pin', { pin: v.pin }, { staff: true }));
          form.reset();
          toast('PIN changed. Use it the next time you sign in.', 'ok');
        } catch (err) {
          showFormError(form, err);
        }
      },
    },
    click: {
      signout: () => signOut(ctx),
    },
  });
}
