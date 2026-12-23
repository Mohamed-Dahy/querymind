// Set the theme before the first paint, so a light-mode visitor never sees a dark flash.
// Same rules as src/lib/theme.ts (readThemeChoice + resolveTheme); keep the two in sync.
// A file, not an inline <script> (6.2 / U7.6): the Content-Security-Policy allows scripts from our
// own origin only (script-src 'self'), so an injected inline script can't run. index.html loads
// this one without `defer`, so it still runs before the body is painted.
;(function () {
  var choice = 'system'
  try {
    choice = localStorage.getItem('querymind-theme') || 'system'
  } catch {
    // Storage blocked (private mode, a sandboxed frame): follow the system theme.
  }
  var light =
    choice === 'light' ||
    (choice !== 'dark' && window.matchMedia('(prefers-color-scheme: light)').matches)
  document.documentElement.dataset.theme = light ? 'light' : 'dark'
})()
