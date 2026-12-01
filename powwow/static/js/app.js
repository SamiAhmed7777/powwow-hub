// Shell and router. Views are modules exposing render() and optionally mount().

import { followSystem, refreshThemeToggle, themeToggleHtml, toggleTheme } from './theme.js';
import { api, ApiError, staffSignedIn } from './api.js';
import { esc, errorHtml, toast } from './ui.js';
import { mountQr } from './qr.js';
import * as pub from './public.js';
import * as staff from './staff.js';

followSystem();
const ROUTES = {
  schedule: { title: 'Grand Entry times', tab: 'schedule', render: pub.renderSchedule, mount: pub.mountSchedule },
  register: { title: 'Register to dance', tab: 'pass', render: pub.renderRegister, mount: pub.mountRegister },
  pass: { title: 'My dancer pass', tab: 'pass', render: pub.renderPass, mount: pub.mountPass },
  standings: { title: 'Points and standings', tab: 'standings', render: pub.renderStandings },
  camp: { title: 'Campsite', tab: 'camp', render: pub.renderCamp, mount: pub.mountCamp },
  vendors: { title: 'Vendors', tab: 'vendors', render: pub.renderVendors, mount: pub.mountVendors },
  drums: { title: 'Drum groups', tab: 'drums', render: pub.renderDrums, mount: pub.mountDrums },
  stafflogin: { title: 'Staff sign-in', tab: 'staffcheckin', render: staff.renderLogin, mount: staff.mountLogin },
  staffcheckin: { title: 'Check-in desk', tab: 'staffcheckin', staff: true, render: staff.renderCheckin, mount: staff.mountCheckin },
  staffroster: { title: 'Dancers', tab: 'staffcheckin', staff: true, render: staff.renderRoster, mount: staff.mountRoster },
  staffdancer: { title: 'Dancer record', tab: 'staffcheckin', staff: true, render: staff.renderDancer, mount: staff.mountDancer },
  staffpoints: { title: 'Points', tab: 'staffcheckin', staff: true, render: staff.renderPoints, mount: staff.mountPoints },
  staffroyalty: { title: 'Royalty', tab: 'staffcheckin', staff: true, render: staff.renderRoyalty, mount: staff.mountRoyalty },
  staffcamps: { title: 'Campsites', tab: 'staffcheckin', staff: true, render: staff.renderCamps, mount: staff.mountCamps },
  staffvendors: { title: 'Vendors', tab: 'staffcheckin', staff: true, render: staff.renderVendors, mount: staff.mountVendors },
  staffvendor: { title: 'Vendor record', tab: 'staffcheckin', staff: true, render: staff.renderVendor, mount: staff.mountVendor },
  staffdrums: { title: 'Drum groups', tab: 'staffcheckin', staff: true, render: staff.renderDrums, mount: staff.mountDrums },
  staffdrum: { title: 'Drum group record', tab: 'staffcheckin', staff: true, render: staff.renderDrum, mount: staff.mountDrum },
  staffschedule: { title: 'Schedule', tab: 'staffcheckin', staff: true, render: staff.renderScheduleAdmin, mount: staff.mountScheduleAdmin },
  staffcategories: { title: 'Categories', tab: 'staffcheckin', staff: true, render: staff.renderCategories, mount: staff.mountCategories },
  staffpayments: { title: 'Payment methods', tab: 'staffcheckin', staff: true, render: staff.renderPayments, mount: staff.mountPayments },
  staffsettings: { title: 'Settings', tab: 'staffcheckin', staff: true, render: staff.renderSettings, mount: staff.mountSettings },
};

const TABS = [
  ['schedule', 'Times'],
  ['pass', 'Pass'],
  ['standings', 'Points'],
  ['camp', 'Camp'],
  ['vendors', 'Vendors'],
  ['drums', 'Drums'],
  ['staffcheckin', 'Staff'],
];

const app = document.getElementById('app');
const topbar = document.getElementById('topbar');
const tabbar = document.getElementById('tabbar');

// ------------------------------------------------------------ bootstrap ----

let bootCache = null;
let bootAt = 0;
let bootPerf = 0;

async function bootstrap(force = false) {
  if (!force && bootCache && Date.now() - bootAt < 15000) return bootCache;
  const data = await api('GET', '/bootstrap');
  if (data.setup_required) {
    const err = new ApiError({ code: 'setup_required', message: 'This powwow has not been set up yet.' }, 0);
    err.setup = true;
    err.keyRequired = !!data.setup_key_required;
    throw err;
  }
  bootCache = data;
  bootAt = Date.now();
  bootPerf = performance.now();
  return data;
}

// ---------------------------------------------------------------- context ----

function createContext() {
  const controller = new AbortController();
  const timers = [];
  const leavers = [];
  const visible = [];
  return {
    signal: controller.signal,
    pending: null,
    every(ms, fn) {
      const id = setInterval(fn, ms);
      timers.push(id);
      return id;
    },
    after(ms, fn) {
      const id = setTimeout(fn, ms);
      timers.push(id);
      return id;
    },
    onLeave(fn) {
      leavers.push(fn);
    },
    onVisible(fn) {
      visible.push(fn);
    },
    runVisible() {
      visible.forEach((fn) => {
        Promise.resolve()
          .then(fn)
          .catch(() => {
            // A failing refresh must not block the next one.
          });
      });
    },
    dispose() {
      controller.abort();
      timers.forEach((id) => {
        clearInterval(id);
        clearTimeout(id);
      });
      visible.splice(0);
      leavers.splice(0).forEach((fn) => {
        try {
          fn();
        } catch {
          // A failing cleanup must not block the next view.
        }
      });
    },
    navigate(name, param = null, scan = null) {
      const hash = '#/' + name + (param ? '/' + param : '') + (scan ? '?s=' + encodeURIComponent(scan) : '');
      if (location.hash === hash) show(name, param, scan);
      else location.hash = hash;
    },
    refresh() {
      show(current.name, current.param);
    },
    invalidate() {
      bootCache = null;
      bootAt = 0;
    },
    bootstrap: (force = false) => bootstrap(force),
    now: () => new Date(Date.parse(bootCache.now) + (performance.now() - bootPerf)),
    tz: () => bootCache.event.tz,
    get boot() {
      return bootCache;
    },
  };
}

// ---------------------------------------------------------------- routing ----

let current = { name: 'schedule', param: null };
let active = null;

function readRoute() {
  let raw = '';
  if (location.hash.startsWith('#/')) raw = location.hash.slice(2);
  else if (!location.hash) raw = location.pathname.replace(/^\/+/, '');
  const [path, query = ''] = raw.split('?');
  const parts = path
    .split('/')
    .filter(Boolean)
    .map((part) => {
      try {
        return decodeURIComponent(part);
      } catch {
        return part;
      }
    });
  const name = (parts[0] || 'schedule').toLowerCase();
  // A scanned pass opens the page as ?s=<code>. It is read once (see show()).
  let scan = null;
  if (query) {
    const s = new URLSearchParams(query).get('s');
    if (s && s.length <= 200) scan = s.trim() || null;
  }
  return { name, param: parts.slice(1).join('/') || null, scan };
}

function renderChrome(boot, view) {
  const name = boot ? boot.event.name : 'Powwow Hub';
  document.title = view && view.title ? `${view.title} · ${name}` : name;
  topbar.innerHTML = `<div class="topbar-inner"><a class="brandname" href="#/schedule">${esc(name)}</a>${
    navigator.onLine ? '' : '<span class="offline">Offline</span>'
  }${themeToggleHtml()}</div>`;
  const themeButton = topbar.querySelector('[data-action=theme]');
  if (themeButton) {
    themeButton.addEventListener('click', () => {
      toggleTheme();
      refreshThemeToggle(themeButton);
    });
  }
  tabbar.innerHTML = TABS.map(([key, label]) => `<a href="#/${key}"${view && view.tab === key ? ' aria-current="page"' : ''}>${label}</a>`).join('');
}

function errorPage(err, ctx) {
  app.innerHTML = `
  <h1>Something went wrong</h1>
  ${errorHtml(err)}
  <button class="btn" data-action="retry">Try again</button>`;
  app.querySelector('[data-action=retry]').addEventListener('click', () => ctx.refresh(), { signal: ctx.signal });
}

// A scanned pass code that is waiting for the staff member to sign in. It is
// kept here rather than on one render's context, so nothing that redraws the
// sign-in page (the browser tab coming back to the foreground) loses it.
let heldScan = null;

async function show(name, param, scan = null) {
  if (active) active.dispose();
  const ctx = createContext();
  active = ctx;
  const known = ROUTES[name];
  const route = known || ROUTES.schedule;
  current = { name: known ? name : 'schedule', param: param ?? null };
  const wantsStaff = !!route.staff;
  const signedIn = staffSignedIn();
  if (!wantsStaff) heldScan = null;
  if (wantsStaff && scan) heldScan = scan;
  ctx.scan = (wantsStaff && heldScan) || null;
  const view = wantsStaff && !signedIn ? ROUTES.stafflogin : route;
  ctx.pending = wantsStaff ? { name: current.name, param: current.param, scan: ctx.scan } : null;
  app.innerHTML = '<div class="page-loading">Loading&hellip;</div>';
  try {
    await bootstrap();
  } catch (err) {
    if (active !== ctx) return;
    if (!err.setup) {
      renderChrome(null, view);
      app.innerHTML = `<h1>Powwow Hub</h1>${errorHtml(err)}<button class="btn" data-action="retry">Try again</button>`;
      app.querySelector('[data-action=retry]').addEventListener('click', () => ctx.refresh(), { signal: ctx.signal });
      return;
    }
    renderChrome(null, { title: 'Set up', tab: null });
    try {
      app.innerHTML = await pub.renderSetup({ needKey: err.keyRequired }, ctx);
      await pub.mountSetup(app, null, ctx);
      window.scrollTo(0, 0);
    } catch (setupErr) {
      if (active === ctx) errorPage(setupErr, ctx);
    }
    return;
  }
  renderChrome(bootCache, view);
  try {
    const html = await view.render(param ?? null, ctx);
    if (active !== ctx) return;
    app.innerHTML = html;
    mountQr(app);
    if (view.mount) await view.mount(app, param ?? null, ctx);
    // The scanned code has been used: a reload must not act on it twice. The
    // sign-in page leaves it in the address, so a reload there still finds it.
    if (ctx.scan && known && view === route) history.replaceState(null, '', '#/' + current.name + (current.param ? '/' + current.param : ''));
    if (wantsStaff && view === route) heldScan = null;
    window.scrollTo(0, 0);
  } catch (err) {
    if (active !== ctx) return;
    if (wantsStaff && err.status === 401) {
      toast(err.message || 'Staff sign-in needed.', 'danger');
      return show('stafflogin', null);
    }
    errorPage(err, ctx);
  }
}

// "Exit staff" signs out for real: the token is revoked on the server and forgotten here.
document.addEventListener('click', (e) => {
  if (!e.target.closest('[data-action="signout"]')) return;
  e.preventDefault();
  staff.signOut(active || createContext());
});

window.addEventListener('hashchange', () => {
  if (!location.hash.startsWith('#/')) return; // the skip link targets #app
  const { name, param, scan } = readRoute();
  show(name, param, scan);
});

window.addEventListener('online', () => {
  renderChrome(bootCache, ROUTES[current.name] || ROUTES.schedule);
  toast('Back online', 'ok');
});
window.addEventListener('offline', () => {
  renderChrome(bootCache, ROUTES[current.name] || ROUTES.schedule);
  toast('You are offline. Nothing is saved until you are back on a connection.', 'danger');
});

// Coming back to the app: views that show live state bring their own parts up to
// date. They are not re-rendered, so a half-typed form or a dancer found at the
// check-in desk survives the round trip to another app.
document.addEventListener('visibilitychange', () => {
  if (document.hidden) return;
  if (active) active.runVisible();
});

const initial = readRoute();
show(initial.name, initial.param, initial.scan);
