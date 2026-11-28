// The reader's theme choice.
//
// The page head carries a small boot script that sets data-theme before the first
// paint, so the page never flashes the other scheme. This module owns it
// afterwards: the toggle in the top bar changes it and the choice is kept.

export const THEME_KEY = 'powwow-theme';

const SUN = '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="4.5"/><path d="M12 2.5v2M12 19.5v2M2.5 12h2M19.5 12h2M5.2 5.2l1.4 1.4M17.4 17.4l1.4 1.4M18.8 5.2l-1.4 1.4M6.6 17.4l-1.4 1.4"/></svg>';
const MOON = '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20.5 14.2A8.5 8.5 0 0 1 9.8 3.5a8.5 8.5 0 1 0 10.7 10.7z"/></svg>';

export function currentTheme() {
  return document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
}

export function applyTheme(theme, save = true) {
  const next = theme === 'dark' ? 'dark' : 'light';
  document.documentElement.setAttribute('data-theme', next);
  if (save) {
    try { localStorage.setItem(THEME_KEY, next); } catch (e) { /* private mode: the choice lasts this page */ }
  }
  const bg = getComputedStyle(document.documentElement).getPropertyValue('--bg').trim();
  const meta = document.querySelector('meta[name=theme-color]');
  if (meta && bg) meta.setAttribute('content', bg);
  return next;
}

export function toggleTheme() {
  return applyTheme(currentTheme() === 'dark' ? 'light' : 'dark');
}

export function themeLabel(dark) {
  return dark ? 'Switch to light theme' : 'Switch to dark theme';
}

export function themeToggleHtml() {
  const dark = currentTheme() === 'dark';
  const label = themeLabel(dark);
  return `<button class="theme-toggle" type="button" data-action="theme" aria-label="${label}" title="${label}">${dark ? SUN : MOON}</button>`;
}

export function refreshThemeToggle(button) {
  if (!button) return;
  const dark = currentTheme() === 'dark';
  const label = themeLabel(dark);
  button.innerHTML = dark ? SUN : MOON;
  button.setAttribute('aria-label', label);
  button.setAttribute('title', label);
}

// A reader who has not chosen keeps following the system: when the system changes its
// scheme, so does the page. Once the reader has chosen, the choice stands.
export function followSystem() {
  if (localStorage.getItem(THEME_KEY)) return;
  const query = window.matchMedia('(prefers-color-scheme: dark)');
  const listener = () => applyTheme(query.matches ? 'dark' : 'light', false);
  if (query.addEventListener) query.addEventListener('change', listener);
  else if (query.addListener) query.addListener(listener);
}
