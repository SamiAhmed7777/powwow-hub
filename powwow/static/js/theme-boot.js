// The reader's theme choice, applied before the first paint so the page never flashes the
// other scheme. The toggle in the top bar changes it afterwards; the key here is the same
// one js/theme.js uses, and a test holds them together.
//
// This is a file rather than an inline script because the app sends a Content-Security-
// Policy of script-src 'self', which refuses inline code.
(function () {
  try {
    var saved = localStorage.getItem('powwow-theme');
    var dark = saved ? saved === 'dark' : window.matchMedia('(prefers-color-scheme: dark)').matches;
    document.documentElement.setAttribute('data-theme', dark ? 'dark' : 'light');
    var bg = window.getComputedStyle(document.documentElement).getPropertyValue('--bg').trim();
    var meta = document.querySelector('meta[name=theme-color]');
    if (meta && bg) meta.setAttribute('content', bg);
  } catch (e) {
    document.documentElement.setAttribute('data-theme', 'light');
  }
})();
