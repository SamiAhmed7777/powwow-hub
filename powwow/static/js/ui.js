// Small presentation helpers shared by every view.

export const esc = (value) =>
  String(value ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

export function formValues(form) {
  const out = {};
  for (const [key, value] of new FormData(form).entries()) {
    out[key] = typeof value === 'string' ? value.trim() : value;
  }
  return out;
}

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

function fmt(iso, tz, options) {
  try {
    return new Intl.DateTimeFormat(undefined, { timeZone: tz, ...options }).format(new Date(iso));
  } catch {
    return iso;
  }
}

export function validTz(tz) {
  try {
    new Intl.DateTimeFormat(undefined, { timeZone: tz });
    return true;
  } catch {
    return false;
  }
}

export const fmtDay = (iso, tz) => fmt(iso, tz, { weekday: 'short', month: 'short', day: 'numeric' });
// Weekday alone, for compact controls such as the session select on a phone.
export const fmtDayShort = (iso, tz) => fmt(iso, tz, { weekday: 'short' });
// The meridiem must not be separated from its time by a line break.
export const fmtTime = (iso, tz) => fmt(iso, tz, { hour: 'numeric', minute: '2-digit' }).replace(/\s+(AM|PM)$/i, '\u00a0$1');
export const fmtStamp = (iso, tz) => fmt(iso, tz, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' }).replace(/\s+(AM|PM)$/i, '\u00a0$1');

function utcParts(iso) {
  const d = new Date(iso + 'T12:00:00Z');
  return { year: d.getUTCFullYear(), month: d.getUTCMonth(), day: d.getUTCDate() };
}

// "Aug 14–16, 2026" — computed at UTC midday so the zone never shifts the day.
export function fmtDateRange(start, end) {
  if (!start) return '';
  const a = utcParts(start);
  if (!end || end === start) return `${MONTHS[a.month]} ${a.day}, ${a.year}`;
  const b = utcParts(end);
  if (a.year !== b.year) return `${MONTHS[a.month]} ${a.day}, ${a.year} – ${MONTHS[b.month]} ${b.day}, ${b.year}`;
  if (a.month === b.month) return `${MONTHS[a.month]} ${a.day}–${b.day}, ${a.year}`;
  return `${MONTHS[a.month]} ${a.day} – ${MONTHS[b.month]} ${b.day}, ${a.year}`;
}

// A wall-clock "HH:MM" shown as 1:00 PM (device zone is irrelevant: it is a time of day).
export function fmtClock(hhmm) {
  const [h, m] = String(hhmm || '').split(':').map(Number);
  if (!Number.isInteger(h) || !Number.isInteger(m)) return hhmm || '';
  const period = h < 12 ? 'AM' : 'PM';
  const hour = h % 12 === 0 ? 12 : h % 12;
  return `${hour}:${String(m).padStart(2, '0')} ${period}`;
}

export function minutesLabel(minutes) {
  const n = Number(minutes) || 0;
  if (n < 60) return `${n} minute${n === 1 ? '' : 's'}`;
  const hours = Math.floor(n / 60);
  const rest = n % 60;
  if (!rest) return `${hours} hour${hours === 1 ? '' : 's'}`;
  return `${hours} hr ${rest} min`;
}

export function describeRemaining(ms) {
  if (ms <= 0) return '';
  const minutes = Math.round(ms / 60000);
  if (minutes < 1) return 'under a minute';
  if (minutes < 60) return minutes === 1 ? '1 minute' : `${minutes} minutes`;
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  const days = Math.floor(hours / 24);
  const restHours = hours % 24;
  if (days >= 2) return `${days} days`;
  if (days === 1) return `1 day${restHours ? ` ${restHours} hr` : ''}`;
  return rest ? `${hours} hr ${rest} min` : `${hours} hr`;
}

export function remaining(fromIso, toIso) {
  return describeRemaining(new Date(toIso).getTime() - new Date(fromIso).getTime());
}

export function ordinal(n) {
  const value = Number(n);
  if (!Number.isInteger(value)) return String(n);
  if (value % 100 >= 11 && value % 100 <= 13) return `${value}th`;
  return `${value}${{ 1: 'st', 2: 'nd', 3: 'rd' }[value % 10] || 'th'}`;
}

export const STATUS = {
  upcoming: { label: 'Upcoming', cls: '' },
  checkin_open: { label: 'Check-in open', cls: 'chip-ok' },
  live: { label: 'Grand Entry started', cls: 'chip-brand' },
  closed: { label: 'Ended', cls: '' },
};

export const statusChip = (status) => {
  const s = STATUS[status] || STATUS.upcoming;
  return `<span class="chip ${s.cls}">${s.label}</span>`;
};

export const CAMP_STATUS = {
  registered: ['Registered', 'chip-info'],
  checked_in: ['Checked in', 'chip-ok'],
  departed: ['Checked out', ''],
  cancelled: ['Cancelled', 'chip-danger'],
};

export const REASON = {
  checkin: 'Grand Entry check-in',
  place: 'Placement',
  manual: 'Manual adjustment',
  attendance: 'Attendance',
  participation: 'Participation',
  platform: 'Platform contest',
};

export const UNITS = { tent: 'Tent', rv: 'RV / camper', tipi: 'Tipi', van: 'Van / truck camper', other: 'Other' };

// The ways to pay, in the order the server lists them (payments.PAYMENT_METHODS),
// with the name a person reads. The key is what the API carries; the server
// decides which ones the event offers and builds the exact string each code
// encodes, so a page never writes a payment address of its own.
export const PAYMENT_METHODS = [
  ['mazacoin', 'MazaCoin'],
  ['maza_s', 'MAZA-S'],
  ['usdc', 'USDC'],
  ['bitcoin', 'Bitcoin'],
  ['paypal', 'PayPal'],
  ['cashapp', 'Cash App'],
  ['venmo', 'Venmo'],
];

export const paymentName = (method) => {
  const found = PAYMENT_METHODS.find(([key]) => key === method);
  return found ? found[1] : String(method);
};


// Vendor types are what core.VENDOR_TYPES lists on the server.
export const VENDOR_TYPES = {
  food: 'Food',
  jewelry: 'Jewelry',
  art: 'Art',
  clothing: 'Clothing',
  music: 'Music',
  info: 'Information',
  other: 'Other',
};

// A vendor moves through the same four states as a campsite.
export const VENDOR_STATUS = {
  registered: ['Registered', 'chip-info'],
  checked_in: ['Checked in', 'chip-ok'],
  departed: ['Checked out', ''],
  cancelled: ['Cancelled', 'chip-danger'],
};

// A drum group arrives and leaves like a vendor, but is checked in whole.
export const DRUM_GROUP_STATUS = {
  registered: ['Registered', 'chip-info'],
  checked_in: ['Checked in', 'chip-ok'],
  departed: ['Checked out', ''],
  cancelled: ['Cancelled', 'chip-danger'],
};

export const alertBox = (kind, html) =>
  `<div class="alert alert-${kind}" role="${kind === 'danger' ? 'alert' : 'status'}">${html}</div>`;

export const errorHtml = (err, extra = '') =>
  alertBox(
    'danger',
    `<strong>${esc(err.message || 'Something went wrong.')}</strong>${err.code === 'offline' ? ' Reload once you have a connection.' : ''}${extra}`
  );

export const emptyBox = (html) => `<div class="empty">${html}</div>`;

let toastTimer = 0;
export function toast(message, kind = '') {
  const node = document.getElementById('toast');
  if (!node) return;
  node.textContent = message;
  node.className = 'toast show' + (kind ? ` kind-${kind}` : '');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    node.className = 'toast';
  }, 3600);
}

export function confirmAction(message) {
  return window.confirm(message);
}

// Disable a control while an async action runs, then restore it.
export async function busy(control, fn, label = 'Working…') {
  const isButton = control instanceof HTMLButtonElement;
  const text = isButton ? control.textContent : null;
  if (isButton) {
    control.disabled = true;
    control.setAttribute('aria-busy', 'true');
    control.textContent = label;
  } else {
    control.setAttribute('aria-busy', 'true');
  }
  try {
    return await fn();
  } finally {
    if (isButton) {
      control.disabled = false;
      control.removeAttribute('aria-busy');
      control.textContent = text;
    } else {
      control.removeAttribute('aria-busy');
    }
  }
}

export function showFormError(form, err) {
  let box = form.querySelector('.form-error');
  if (!box) {
    box = document.createElement('div');
    box.className = 'form-error';
    form.prepend(box);
  }
  box.innerHTML = alertBox('danger', esc(err.message || 'Something went wrong.'));
  box.scrollIntoView({ block: 'nearest' });
}

export function clearFormError(form) {
  const box = form.querySelector('.form-error');
  if (box) box.remove();
}

export const field = (label, control, hint = '') =>
  `<label class="field"><span class="field-label">${label}</span>${control}${hint ? `<span class="hint">${hint}</span>` : ''}</label>`;

// Delegate events on a view root. Handlers are addressed by data attributes:
// data-action (click), data-form (submit), data-change (change), data-input
// (input). `signal` ends them all when the route changes.
export function bind(root, signal, { click = {}, submit = {}, change = {}, input = {} } = {}) {
  const on = (type, map, attr, prevent = false) => {
    if (!Object.keys(map).length) return;
    root.addEventListener(
      type,
      (event) => {
        const target = event.target.closest(`[${attr}]`);
        if (!target || !root.contains(target)) return;
        const fn = map[target.getAttribute(attr)];
        if (!fn) return;
        if (prevent) event.preventDefault();
        fn(target, event);
      },
      { signal }
    );
  };
  on('click', click, 'data-action');
  on('submit', submit, 'data-form', true);
  on('change', change, 'data-change');
  on('input', input, 'data-input');
}

export function debounce(fn, ms) {
  let timer = 0;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), ms);
  };
}

export function groupBy(items, keyFn) {
  const map = new Map();
  for (const item of items) {
    const key = keyFn(item);
    if (!map.has(key)) map.set(key, []);
    map.get(key).push(item);
  }
  return [...map.entries()];
}

// Points ledger. With `staff`, live entries get a Reverse button.
export function ledgerRows(entries, tz, { staff = false } = {}) {
  if (!entries.length) return '<li class="muted">No points recorded yet.</li>';
  return entries
    .map((e) => {
      const live = !e.reversed && !e.reverses_id;
      const reversal = e.reverses_id ? ' <span class="chip">Reversal</span>' : '';
      const gone = e.reversed ? ' <span class="chip chip-danger">Reversed</span>' : '';
      const action = staff && live ? ` <button class="btn btn-sm" data-action="reverse" data-id="${e.id}">Reverse</button>` : '';
      const when = e.created_at ? fmtStamp(e.created_at, tz) : '';
      return `<li class="${e.reversed ? 'struck' : ''}"><div><strong>${esc(REASON[e.reason] || e.reason)}</strong>${reversal}${gone}${
        e.session ? ` <span class="muted">· ${esc(e.session.label)}</span>` : ''
      }${e.note ? `<div class="muted small">${esc(e.note)}</div>` : ''}<div class="muted small">${when}</div></div><span class="pts ${
        e.points < 0 ? 'neg' : 'pos'
      }">${e.points > 0 ? '+' : ''}${e.points}</span>${action}</li>`;
    })
    .join('');
}

export const AUDIT_LABEL = {
  'event.create': 'Set up the event',
  'event.update': 'Changed event settings',
  'event.pin_change': 'Changed the staff PIN',
  'dancer.create': 'Registered a dancer',
  'dancer.update': 'Edited a dancer',
  'dancer.withdraw': 'Withdrew a dancer',
  checkin: 'Checked a dancer in',
  'checkin.undo': 'Undid a check-in',
  points: 'Recorded points',
  'points.reverse': 'Reversed points',
  'campsite.create': 'Registered a campsite',
  'campsite.update': 'Edited a campsite',
  'campsite.checkin': 'Checked a campsite in',
  'campsite.checkout': 'Checked a campsite out',
  'campsite.cancel': 'Cancelled a campsite',
  'campsite.reopen': 'Reopened a campsite',
  'vendor.create': 'Registered a vendor',
  'vendor.update': 'Edited a vendor',
  'vendor.checkin': 'Checked a vendor in',
  'vendor.checkout': 'Checked a vendor out',
  'vendor.cancel': 'Cancelled a vendor',
  'vendor.reopen': 'Reopened a vendor',
  'drum_group.create': 'Registered a drum group',
  'drum_group.update': 'Edited a drum group',
  'drum_group.checkin': 'Checked a drum group in',
  'drum_group.checkin_undo': 'Undid a drum group check-in',
  'drum_group.checkout': 'Checked a drum group out',
  'drum_group.cancel': 'Cancelled a drum group',
  'drum_group.reopen': 'Reopened a drum group',
  'royalty.create': 'Added royalty',
  'royalty.update': 'Edited royalty',
  'session.create': 'Added a session',
  'session.update': 'Edited a session',
  'session.archive': 'Archived a session',
  'session.delete': 'Deleted a session',
  'category.create': 'Added a category',
  'category.update': 'Edited a category',
  'category.archive': 'Archived a category',
  'category.delete': 'Deleted a category',
  'payment_method.add': 'Added a way to pay',
  'payment_method.update': 'Changed a way to pay',
  'payment_method.delete': 'Removed a way to pay',
};
