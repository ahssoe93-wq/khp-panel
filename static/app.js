/* KHP Panel v1 — frontend helpers (no framework, plain fetch). */
let toastTimer = null;
function toast(msg, kind) {
  const t = document.getElementById('toast');
  t.textContent = msg;
  t.style.whiteSpace = String(msg).indexOf('\n') >= 0
    ? 'pre-line' : '';
  /* v6.3.08: copy-success toast is Gold (stands out among the
     greens); v6.3.09: last-online toast is Cyan; every other
     toast keeps the emerald. */
  t.classList.toggle('copy', kind === 'copy');
  t.classList.toggle('lastonline', kind === 'lastonline');
  t.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove('show'),
    String(msg).indexOf('\n') >= 0 ? 4500 : 2200);
}
function debounce(fn, ms) {
  let t;
  return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); };
}
/* v6.2.97 (item 11): SBH dashboard view — www93 only. VIEW_AS is
   'sbh04' while WWW is viewing SBH's dashboard (read-only), null
   on his own. It lives ABOVE api() so the wrapper can scope the
   dashboard GETs with ?as=sbh04; it is only ever set by
   toggleSbhView(), which gates on BODY_USER === 'www93', so no
   other session (SBH's own, the admin's, any reseller's) can
   ever send it. Declared here, not with the dashboard state,
   because api() runs before that block on some paths. */
let VIEW_AS = null;
const DASH_AS_PATHS = ['/api/servers', '/api/health',
  '/api/key-overview', '/api/key-overview/lists', '/api/today-sales',
  '/api/credits', '/api/moves', '/api/moved-keys', '/api/check-keys',
  '/api/search'];
function dashAsPath(path, opts) {
  // The scoped URL for a dashboard GET while viewing SBH, else the
  // path untouched. Writes are NEVER scoped (the view is
  // read-only; a write from it must fail as WWW, not act as SBH),
  // and neither are messages / me / version / server-page calls.
  if (!VIEW_AS) return path;
  const method = ((opts && opts.method) || 'GET').toUpperCase();
  if (method !== 'GET') return path;
  const base = String(path).split('?')[0];
  if (DASH_AS_PATHS.indexOf(base) < 0) return path;
  if (/[?&]as=/.test(path)) return path;
  return path + (path.indexOf('?') >= 0 ? '&' : '?') +
    'as=' + encodeURIComponent(VIEW_AS);
}
async function api(path, opts) {
  // v6.2.48: auto-lock is removed — no X-KHP-Active activity
  // signal any more. Every fetch is a plain fetch; a 401 still
  // means the session died (revoked token / server restart) and
  // shows the re-login bar via onSessionExpired().
  const viewAtStart = VIEW_AS;
  let r;
  try {
    r = await fetch(dashAsPath(path, opts), opts || {});
  } catch (e) { throw e; }
  /* v6.2.97 (item 11): the view switched (WWW <-> SBH) while this
     dashboard GET was in flight — its payload belongs to the OLD
     view and must never paint over the new one. Re-issue the
     same call under the new view instead of returning stale
     data (the 60s tick / a slow overview can straddle the tap). */
  if (VIEW_AS !== viewAtStart &&
      DASH_AS_PATHS.indexOf(String(path).split('?')[0]) >= 0 &&
      (((opts && opts.method) || 'GET').toUpperCase() === 'GET')) {
    return api(path, opts);
  }
  const j = await r.json().catch(() => ({}));
  if (!r.ok) {
    if (r.status === 401) { try { onSessionExpired(); } catch (e) {} }
    throw new Error(j.error || ('HTTP ' + r.status));
  }
  return j;
}
/* v6.2.25 (item n) Quick Sell: copyText returns whether the copy
   worked. The Clipboard API needs the tap's gesture — after the
   create round-trip that gesture may be spent, so the old
   execCommand fallback runs next; when both fail the caller shows
   the on-screen Copy button instead of claiming success. */
async function copyText(text, msg, card) {
  /* v6.3.41: execCommand FIRST, synchronously inside the tap /
     slide gesture — it never pops a clipboard-permission prompt
     (the slide-copy "Google allow" the user saw came from
     navigator.clipboard.writeText after the link fetch had spent
     the gesture). Clipboard API is only the fallback. */
  let ok = false;
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed'; ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    ta.setSelectionRange(0, ta.value.length);
    ok = document.execCommand('copy');
    ta.remove();
  } catch (e) { ok = false; }
  if (!ok) {
    try {
      await navigator.clipboard.writeText(text);
      ok = true;
    } catch (e) { ok = false; }
  }
  if (ok && card) copiedInCard(card, msg || 'Copied');
  else toast(msg || (ok ? 'Copied' : 'Copy failed — tap Copy to try again'),
        ok ? 'copy' : undefined);
  return ok;
}
/* v6.3.41: copy a link that still has to be fetched (slide copy /
   Outline tap) WITHOUT a permission prompt: the clipboard write
   starts synchronously inside the gesture with a ClipboardItem
   whose text resolves when the fetch lands, so Chrome never asks
   "allow". Browsers without ClipboardItem fall back to copyText
   after the fetch. A fetch failure rethrows for the caller's
   "Failed:" toast. */
async function copyTextPromise(textPromise, msg, card) {
  if (navigator.clipboard && navigator.clipboard.write &&
      window.ClipboardItem) {
    try {
      const item = new ClipboardItem({'text/plain':
        textPromise.then(t => new Blob([t],
          {type: 'text/plain'}))});
      await navigator.clipboard.write([item]);
      if (card) copiedInCard(card, msg || 'Copied');
      else toast(msg || 'Copied', 'copy');
      return true;
    } catch (e) {
      if (e && /Failed|not found|HTTP/i.test(e.message || ''))
        throw e;
      /* clipboard refused — fall through to the plain path */
    }
  }
  const text = await textPromise;
  return copyText(text, msg, card);
}
function esc(s) {
  return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

/* v6.3.15 item 16: pagination — 20 per page, EVERY list, exactly
   the approved sample (Showing 1-20 of 106 keys, < 1 2 3 > with
   the current page lime). One helper for all lists; page state
   per list key, kept across re-renders. */
const PAGER_SIZE = 20;
let PAGER = {};
function pagerPage(key, total) {
  const pages = Math.max(1, Math.ceil((total || 0) / PAGER_SIZE));
  let p = PAGER[key] || 1;
  if (p > pages) p = pages;
  if (p < 1) p = 1;
  PAGER[key] = p;
  return p;
}
function pagerSlice(key, rows) {
  const total = rows.length;
  const page = pagerPage(key, total);
  const start = (page - 1) * PAGER_SIZE;
  return {rows: rows.slice(start, start + PAGER_SIZE),
          page: page, start: start, total: total};
}
function pagerHtml(key, total) {
  if (!total || total <= PAGER_SIZE) return '';
  const page = pagerPage(key, total);
  const pages = Math.ceil(total / PAGER_SIZE);
  const start = (page - 1) * PAGER_SIZE + 1;
  const end = Math.min(total, page * PAGER_SIZE);
  const k = esc(key).replace(/'/g, "\\'");
  let nums = '';
  // window of page numbers around the current page (sample shows
  // every number when they fit; long lists keep first/last + window)
  const show = new Set([1, pages, page - 1, page, page + 1]);
  let prev = 0;
  for (let i = 1; i <= pages; i++) {
    if (pages > 7 && !show.has(i)) continue;
    if (prev && i - prev > 1) nums += '<span class="pager-gap">…</span>';
    nums += '<button type="button" class="pager-btn' +
      (i === page ? ' sel' : '') + '" onclick="setPager(\'' + k +
      '\', ' + i + ', event)">' + i + '</button>';
    prev = i;
  }
  return '<div class="pager-wrap" data-pager-key="' + esc(key) + '"><div class="pager-info">Showing ' +
    start + '-' + end + ' of ' + total + ' keys</div>' +
    '<div class="pager-row">' +
    '<button type="button" class="pager-btn pager-arrow" ' +
    (page <= 1 ? 'disabled ' : '') + 'onclick="setPager(\'' + k +
    '\', ' + (page - 1) + ', event)">&lt;</button>' + nums +
    '<button type="button" class="pager-btn pager-arrow" ' +
    (page >= pages ? 'disabled ' : '') + 'onclick="setPager(\'' + k +
    '\', ' + (page + 1) + ', event)">&gt;</button>' +
    '</div></div>';
}
function setPager(key, page, ev) {
  if (ev) ev.stopPropagation();
  PAGER[key] = Math.max(1, page || 1);
  if (key === 'clients') renderClients();
  else if (key === 'search') renderSearchResults();
  else renderServers();
  // v6.3.18 item 5: page change shows that page from its START
  // at once — scroll to the first row of the new page (the pager
  // sits at the list bottom, so without this the new page
  // renders above the viewport and looks vanished).
  requestAnimationFrame(() => {
    let t = null;
    if (key === 'clients') t = document.getElementById('client-list');
    else if (key === 'search') t = document.getElementById('search-results');
    else {
      const wrap = document.querySelector(
        '.pager-wrap[data-pager-key="' + key.replace(/"/g, '\\"') + '"]');
      if (wrap) {
        // first of the contiguous row siblings above the pager
        let el = wrap.previousElementSibling;
        const rowSel = '.card.client,.sold-row,.rem-row,.check-row';
        while (el && el.matches && el.matches(rowSel)) {
          t = el; el = el.previousElementSibling;
        }
        if (!t) t = wrap.parentElement;
      }
    }
    if (t) {
      const y = t.getBoundingClientRect().top + window.scrollY - 76;
      window.scrollTo({top: Math.max(0, y), behavior: 'auto'});
    }
  });
}

/* v6.1.18: Dark/Light mode — dark is the default (no data-theme
   attribute on <html>); light sets html[data-theme="light"]. The
   choice persists per device in localStorage ('khp_theme'). An
   inline script in base.html <head> applies the stored theme before
   first paint (no dark flash); this re-applies it at script load
   and keeps the header pill label + PWA theme-color meta in sync. */
function currentTheme() {
  try { return localStorage.getItem('khp_theme') === 'light' ? 'light' : 'dark'; }
  catch (e) { return 'dark'; }
}
function applyTheme(theme) {
  const root = document.documentElement;
  if (theme === 'light') root.setAttribute('data-theme', 'light');
  else root.removeAttribute('data-theme');
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute('content', theme === 'light' ? '#eef2f7' : '#040b1a');
  const label = document.getElementById('theme-label');
  if (label) label.textContent = theme === 'light' ? 'Light' : 'Dark';
}
function toggleTheme() {
  const next = currentTheme() === 'light' ? 'dark' : 'light';
  try { localStorage.setItem('khp_theme', next); } catch (e) {}
  applyTheme(next);
}
applyTheme(currentTheme());

/* v6.1.19: header title fit — the channel name must stay on ONE line
   (the v6.1.18 side-by-side pills squeezed "Dolly VPN KEY" to 2
   lines). The h1 is nowrap + overflow hidden (see style.css); this
   steps its size down from 21px until it fits its box (floor 15px —
   v6.2.12 lowered it from 17px so "STH - PREMIUM - KEY" fits whole
   now that the version no longer sits beside it).
   Pure measurement, no timers; re-run on resize (rotation). */
function fitHeaderTitle() {
  var h = document.querySelector('header h1');
  if (!h) return;
  var size = 21;
  h.style.fontSize = size + 'px';
  while (size > 15 && h.scrollWidth > h.clientWidth) {
    size -= 1;
    h.style.fontSize = size + 'px';
  }
}
fitHeaderTitle();

/* v6.3.29: standard 13px key-name font; ONLY a long name
   shrinks slightly (0.25px steps, floor 10px) so it fits
   one line inside its pill — pill never widens into the
   badges, never wraps, never truncates (ThuKhaAung /
   HtetAungKyaw). Short names stay exactly 13px. */
function fitKeyNames(root) {
  if (!root && !fitKeyNames._second) {
    fitKeyNames._second = true;
    requestAnimationFrame(function () {
      fitKeyNames._second = false; fitKeyNames();
    });
  }
  if (!fitKeyNames._fontHook && document.fonts &&
      document.fonts.ready) {
    fitKeyNames._fontHook = true;
    document.fonts.ready.then(function () { fitKeyNames(); });
  }
  var els = (root || document).querySelectorAll('.name-text');
  for (var i = 0; i < els.length; i++) {
    var el = els[i], pill = el.parentElement;
    if (!pill) continue;
    el.style.fontSize = '13px';
    pill.style.maxWidth = '';
    var avail = pill.parentElement ? pill.parentElement.clientWidth : 0;
    /* v6.3.33: expired/expiring rows put the pill inside .grow
       whose other child is the muted line BELOW it — subtracting
       siblings shrank avail and truncated names. Only subtract
       siblings on the same flex row (cc-name). */
    if (pill.parentElement &&
        pill.parentElement.classList.contains('cc-name')) {
      var sibs = pill.parentElement.children;
      for (var j = 0; j < sibs.length; j++)
        if (sibs[j] !== pill) avail -= sibs[j].offsetWidth + 8;
    }
    if (!avail) continue;
    /* v6.3.32: safety margin — grid gap + pill padding made
       avail a few px optimistic and 2027 truncated. */
    avail = Math.max(60, avail - 2); /* v6.3.38 pill stretches; guard below still prevents truncation */
    pill.style.maxWidth = avail + 'px';
    var size = 13;
    var probe = fitKeyNames._probe;
    if (!probe) {
      probe = fitKeyNames._probe = document.createElement('span');
      probe.style.cssText = 'position:absolute;visibility:hidden;' +
        'white-space:nowrap;font-weight:700;left:-9999px;top:0';
      document.body.appendChild(probe);
    }
    probe.style.font = getComputedStyle(el).font;
    probe.style.letterSpacing = getComputedStyle(el).letterSpacing;
    probe.textContent = el.textContent;
    while (size > 7) { /* v6.3.40 extreme names never truncate */
      probe.style.fontSize = size + 'px';
      if (probe.offsetWidth <= avail - 17) break; /* v6.3.40 pill padding 8+8 */
      size -= 0.25;
      el.style.fontSize = size + 'px';
    }
    /* v6.3.32: verify against the REAL pill — if it still
       overflows (late badge/font layout), shrink a touch
       more. Pill never widens, name never truncates. */
    var guard = 0;
    while (size > 7 && guard++ < 32 &&
           pill.scrollWidth > pill.clientWidth + 1) {
      size -= 0.25;
      el.style.fontSize = size + 'px';
    }
  }
}
/* v6.3.29: green dots TWINKLE IN SYNC, red down dots PULSE (his order) — MY
   SERVERS rows + entered server header dot only. JS-driven
   (MIUI Remove animations kills CSS), one shared rAF loop,
   visible dots only, pauses when tab hidden. Offline/red
   dots never move. Resting state fully visible. */
(function twinkleDots() {
  var raf = null;
  function frame(t) {
    raf = requestAnimationFrame(frame);
    if (document.hidden) return;
    var dots = document.querySelectorAll(
      '.servers-row .dot.on, #srv-dot.on, ' +
      '.servers-row .dot.off, #srv-dot.off, .online-strip .dot.on');
    var vh = window.innerHeight || 800;
    for (var i = 0; i < dots.length; i++) {
      var r = dots[i].getBoundingClientRect();
      if (r.bottom < 0 || r.top > vh) {
        if (dots[i].style.opacity) {
          dots[i].style.opacity = '';
          dots[i].style.transform = '';
          dots[i].style.boxShadow = '';
        }
        continue;
      }
      var ph = (t / 900) % 1; /* v6.3.29: ALL green in sync */
      var k = 0.5 - 0.5 * Math.cos(ph * Math.PI * 2);
      if (dots[i].classList.contains('off')) {
        /* v6.3.29: down = red pulse + glow, unmistakable */
        dots[i].style.opacity = '1';
        dots[i].style.transform =
          'scale(' + (1 + 0.5 * k).toFixed(3) + ')';
        dots[i].style.boxShadow =
          '0 0 ' + (6 + 14 * k).toFixed(1) + 'px #EF4444, ' +
          '0 0 0 ' + (2 + 5 * k).toFixed(1) +
          'px rgba(239,68,68,.35)';
      } else {
        dots[i].style.opacity = (0.45 + 0.55 * k).toFixed(3);
        dots[i].style.transform =
          'scale(' + (0.82 + 0.38 * k).toFixed(3) + ')';
        dots[i].style.boxShadow =
          '0 0 ' + (4 + 10 * k).toFixed(1) + 'px #22C55E';
      }
    }
  }
  raf = requestAnimationFrame(frame);
})();

window.addEventListener('resize', debounce(function () {
  fitHeaderTitle();
  fitKeyNames();
  fitSummaryTotalChips(); // v6.2.47 (item 6): TOTAL chips re-fit
  alignResellerSoldChange(); // v6.2.44: re-align change to title edge
}, 150));

/* ---------------- dashboard ---------------- */
let SERVERS = [], HEALTH = {};
// v6.1.1 (DEFECT 1 root fix): the role + username are baked into the
// page by the server (base.html data-role / data-user) and read HERE,
// at script load — before any render. The old code set IS_ADMIN only
// inside loadDashboard() from /api/servers, but the snapshot-restore
// path (initDashboardSmart -> initDashboardQuiet) never fetches
// /api/servers, so after a fresh login IS_ADMIN stayed false whenever
// a sessionStorage snapshot existed and the admin got country grouping.
// loadDashboard() still refreshes IS_ADMIN from the API (authoritative).
const BODY_ROLE = (document.body && document.body.dataset.role) || '';
const BODY_USER = (document.body && document.body.dataset.user) || '';
let IS_ADMIN = BODY_ROLE === 'admin';
/* v6.2.97 (item 11): whose dashboard is on screen — SBH ('sbh04')
   while www93 views it, else the logged-in user. Owner-scoped
   rendering (summary rows, expired tile, drill-in) reads THIS,
   never BODY_USER directly; device prefs / storage keys keep
   BODY_USER (they are this device's, whoever is being viewed). */
function effectiveOwner() { return VIEW_AS || BODY_USER; }
/* v6.2.18 (item 6): Android SYSTEM back button — the history guard.
   LOGGED_IN is true on every page the session serves (the login
   page has no role, so it never arms the guard and back there
   behaves normally). armBackGuard() pushes one guard entry on top
   of the stack; every popstate consumes it and onSystemBack()
   re-pushes it, so rapid repeated presses can never drain the
   stack past the dashboard to the login page. Only Logout (a full
   navigation to /login) leaves the app. */
const LOGGED_IN = !!BODY_ROLE;
let BACK_GUARD = false;
function armBackGuard() {
  if (!LOGGED_IN) return;
  try {
    // v6.2.19 (item 3): the FLAG alone lied on the real phone — it
    // could say "guarded" while the guard entry was already gone
    // (a view step threw before re-arming, or replaceState wiped
    // the entry's state). The top entry's own STATE is the truth:
    // if it already carries khpGuard there is nothing to push; if
    // it carries anything else (or nothing — the plain dashboard
    // entry), a guard goes on top whatever the flag says. The flag
    // is trusted only where history.state does not exist at all
    // (old test harness), where it is the only signal.
    var st = null;
    try { st = history.state; } catch (e) { st = undefined; }
    if (st && st.khpGuard) { BACK_GUARD = true; return; }
    if (st === undefined && BACK_GUARD) return;
    history.pushState({khpGuard: 1}, '', location.href);
    BACK_GUARD = true;
  } catch (e) { /* history unavailable: back just works normally */ }
}
function settingsSectionOpen() {
  if (typeof SET_SECTIONS === 'undefined') return false;
  return SET_SECTIONS.some(function (n) {
    const s = document.getElementById('set-sec-' + n);
    return s && s.style.display !== 'none';
  });
}
function onSystemBack() {
  // One logical back step, then the guard goes back on top.
  if (!LOGGED_IN) return; // login page: never hijack the back button
  try {
  const view = document.getElementById('msg-view');
  const down = document.getElementById('down-view');
  const online = document.getElementById('online-view');
  if (typeof MSG_STATE !== 'undefined' && MSG_STATE && MSG_STATE.key) {
    backToMsgList(); // thread -> Messages list
    armBackGuard();
    return;
  }
  if (view && !view.hidden) { closeMessages(); armBackGuard(); return; }
  if (down && !down.hidden) { closeDownView(); armBackGuard(); return; }
  if (online && !online.hidden) {
    closeOnlineView(); armBackGuard(); return;
  }
  const path = location.pathname;
  if (path.indexOf('/server/') === 0) {
    // v6.2.26 (item 10): the phone system back is a back step too —
    // the expanded key cards reset, like both on-screen back
    // buttons. v6.3.04: C -> B exactly (armBackBReturn), the
    // same landing as both on-screen back buttons.
    if (typeof clearExpandedCards === 'function') clearExpandedCards();
    if (typeof armBackBReturn === 'function') armBackBReturn();
    goTab('/dashboard'); // swapMain re-arms the guard on arrival
    return;
  }
  if (path === '/settings') {
    if (settingsSectionOpen()) {
      showSettingsMenu(); // C (section) -> B (settings menu)
      armBackGuard();
    } else {
      // B (settings menu) -> back: the server it was opened
      // from, else the exact dashboard place.
      let _ret = null;
      try {
        _ret = sessionStorage.getItem('khp_settings_return');
        if (_ret) sessionStorage.removeItem('khp_settings_return');
      } catch (e) {}
      if (_ret) { location.href = _ret; return; }
      if (typeof armBackBReturn === 'function') armBackBReturn();
      goTab('/dashboard'); // swapMain re-arms the guard on arrival
    }
    return;
  }
  if (location.hash === '#search') {
    closeFindBox('key');
    // v6.2.19 (item 3): preserve the entry's state — a null here
    // used to wipe the guard marker off the top entry.
    history.replaceState((typeof history.state !== 'undefined' && history.state) || null, '', '/dashboard');
    armBackGuard();
    return;
  }
  // v6.3.04: landed on B (a dashboard list) — this press is
  // the B -> A step: all sections closed, dashboard top.
  if (typeof BACK_B_AT !== 'undefined' && BACK_B_AT) {
    backBToA();
    armBackGuard();
    return;
  }
  // Dashboard root (or '/'): stay put — the guard re-arms below,
  // so no number of presses ever walks back to the login page.
  armBackGuard();
  } finally {
    // v6.2.19 (item 3): the re-arm is in a finally — a throw in the
    // view step used to skip the re-arm entirely, and the next press
    // walked straight to the login page. (The login entry itself is
    // gone too now — fetch login + location.replace — so even a dead
    // guard cannot reach it; this is the second layer.)
    armBackGuard();
  }
}
// v6.1.1: the key-overview scan (one pass) feeds the 4 stat cards +
// the per-owner key sections. OV_BY_OWNER[owner] = {totals, expiring,
// low_gb, expired} — one bucket per owner, lists capped at 100, totals
// are the TRUE counts. EXP_COUNTS feeds the "N expiring" note on
// server cards (expiring within 3 days now, not 7).
let OV_BY_OWNER = {};
// v6.1.2: the "total" aggregate from /api/key-overview — the same
// three lists merged across ALL visible servers (admin: 54; reseller:
// own servers only). Renders as the TOTAL sections below MY SERVERS /
// OTHERS' on the admin dashboard.
let OV_TOTAL = null;
let OV_STATS = null, OVERVIEW_LOADED = false;
let EXP_COUNTS = {};
// v6.2.34 (fix): the server's per-server expiring-count map from
// /api/key-overview — the TRUE counts from the full lists, counted
// before the 5-row slimming. Null when the payload predates the map
// (or a snapshot written before it); the row-count fallback below
// still applies then, exactly as v6.2.33 counted.
let OV_EXP_BY_SERVER = null;
function expCountsFromRows() {
  // the old row count: exact only while the lists are whole, and
  // the fallback when no map arrived (old payload / old snapshot).
  const m = {};
  Object.values(OV_BY_OWNER).forEach(o => {
    (o.expiring || []).forEach(c => { m[c.server_id] = (m[c.server_id] || 0) + 1; });
  });
  return m;
}
// v6.2.25 (W4, k): the caller's own per-user labels, loaded once
// per dashboard load. MY_LABELS = {channel, servers: {id: label}}.
// Admin dashboards never apply these (canonical names stay); a
// reseller's own dashboard applies their own labels only.
// (v6.2.26 item 5: the per-user server notes (w) are gone — the
// note card was removed from the server page and the note UI with
// it; the /api/me/server-notes endpoint stays in app.py, dormant.)
let MY_LABELS = {channel: null, servers: {}};
// v6.2.25 (W4, q/m): the admin-dashboard payload from
// /api/key-overview — over-90% keys, resellers online,
// today-vs-yesterday, Today's Money. Null until the first
// overview lands (and null for resellers on the admin-only ones).
let OV_OVER90 = null, OV_RESELLERS_ONLINE = null, OV_TVY = null;
let OV_TODAY_MONEY = null;
// v6.2.49 (item 5): CHECK KEYS warnings from /api/key-overview —
// the caller's own {count, keys} and, for the admin, one bucket
// per owner. Null until the first overview lands.
// v6.2.62 (W4, item 5): the bar ALSO reads its own fast feed
// (/api/check-keys — the same rows off the warm overview cache,
// no scan), so it no longer waits on the slow full scan.
// CHECK_KEYS_LOADED gates the loading state: while false the bar
// shows '…' / 'loading…', never '' and never a fake 0.
/* v6.2.75: UNASSIGNED SALES — uncertain native keys the panel
   must not guess into anyone's list ("if unsure whose list, ask
   me"). Admin only; the card sits under the summary bar and
   only appears when something is waiting. One tap on an owner
   button assigns the sale to that owner on its first-seen
   date; until then it counts in nobody's totals. */
let OV_UNASSIGNED = null;
function renderUnassigned() {
  const el = document.getElementById('unassigned-box');
  if (!el) return;
  const rows = (OV_UNASSIGNED && OV_UNASSIGNED.rows) || [];
  if (!rows.length) { el.innerHTML = ''; return; }
  let html = '<div class="card unassigned-card">' +
    '<h2>⚠ Unassigned sales (' + rows.length + ')</h2>' +
    '<div class="muted small">Whose key is this? Tap the owner — ' +
    'it counts in nobody\'s list until you choose.</div>';
  rows.forEach(r => {
    html += '<div class="unassigned-row">' +
      '<div class="unassigned-main"><b>' + esc(r.name) + '</b>' +
      '<span class="muted small"> ' + esc(r.months) + 'M · ' +
      esc(r.server) + ' · ' + esc(r.sale_date) + '</span></div>' +
      '<div class="unassigned-btns">' +
      (r.owners || []).map(o =>
        '<button type="button" class="btn sm ghost" ' +
        'onclick="assignUnassigned(' + r.id + ',\'' +
        esc(o.username) + '\', this)">' + esc(o.display) +
        '</button>').join('') +
      '</div></div>';
  });
  html += '</div>';
  el.innerHTML = html;
}
async function assignUnassigned(id, owner, btn) {
  if (btn) btn.disabled = true;
  try {
    const j = await api('/api/sales/unassigned/assign', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({id: id, owner: owner})});
    toast('Assigned to ' + (j.owner || owner));
    if (OV_UNASSIGNED) {
      OV_UNASSIGNED.rows = OV_UNASSIGNED.rows.filter(r => r.id !== id);
      OV_UNASSIGNED.count = OV_UNASSIGNED.rows.length;
    }
    renderUnassigned();
    try { loadDashboard(true); } catch (e) {}
  } catch (e) {
    toast(e.message || 'Assign failed');
    if (btn) btn.disabled = false;
  }
}
let OV_CHECK_KEYS = null, OV_CHECK_KEYS_BY_OWNER = null;
let CHECK_KEYS_LOADED = false;
function applyCheckKeys(j) {
  // A cold cache ({loading: true}) or a malformed payload keeps
  // the last-known bars — never blank, never zero them.
  if (!j || j.loading) return;
  if (j.check_keys) OV_CHECK_KEYS = j.check_keys;
  if (j.check_keys_by_owner) OV_CHECK_KEYS_BY_OWNER = j.check_keys_by_owner;
  CHECK_KEYS_LOADED = true;
  renderBarsNow();
  try { scheduleTabCacheWrite(); } catch (e) {}
}
// v6.2.62 (W4, item 5): re-render the server list (which holds
// the CREDIT / CHECK KEYS / MOVED KEYS bars) after a fast feed
// lands — renderServers() only touches the DOM when the HTML
// actually changed, so a no-change feed costs no flicker. The
// dashboard-element guard keeps this safe off the dashboard
// (applyCredits is also called from the server page's Paid flow).
function renderBarsNow() {
  try { if (document.getElementById('server-list')) renderServers(); } catch (e) {}
}
// v6.2.49 (item 4): pending CREDIT keys from /api/credits —
// {count, total_owed, credits[]}. Loaded with the dashboard
// feeds (separate fetch, independent of scan health); the CREDIT
// bar is ALWAYS visible, even at 0 pending.
let CREDITS = null, CREDITS_LOADED = false;
function applyCredits(j) {
  CREDITS_LOADED = true;
  CREDITS = j || {count: 0, total_owed: 0, credits: []};
  renderAdminDashRows();
  renderBarsNow(); // v6.2.62 (W4, item 5): the CREDIT bars live
  // inside renderServers(), not the summary bar — without this
  // the new counts sat unrendered until the slow overview landed.
  try { scheduleTabCacheWrite(); } catch (e) {}
}
/* v6.2.62 (W4, items 5 + 6): the three fast bar feeds — each
   fetches its OWN endpoint and applies + re-renders the moment
   it lands, INDEPENDENT of the slow full overview scan. A failed
   fetch keeps the last-known values: the loader swallows the
   error without touching any state, so the bars never blank and
   never flicker to 0. Callers fire these and never await them
   before rendering — awaiting them after `await ovP` is exactly
   what kept the bars stale for up to ~80s. */
async function loadCreditsFeed() {
  try { applyCredits(await api('/api/credits')); } catch (e) { /* keep last-known */ }
}
async function loadMovesFeed() {
  try { applyMoves(await api('/api/moves')); } catch (e) { /* keep last-known */ }
}
async function loadCheckKeysFeed() {
  try { applyCheckKeys(await api('/api/check-keys')); } catch (e) { /* keep last-known */ }
}
function refreshFastBars() {
  // Fire-and-forget, in parallel — each feed re-renders on arrival.
  loadCreditsFeed();
  loadMovesFeed();
  loadCheckKeysFeed();
}
// v6.2.62 (W4, item 5): the MOVED KEYS feed state lives HERE,
// above the snapshot-restore block — it used to be declared with
// the moved-keys code (~6,000 lines further down), so the restore
// block could not touch it (temporal dead zone: a restore read
// would throw and swallow the whole restore, the same TDZ bug
// SOLD was moved up for). The snapshot persists + restores these,
// so a dashboard re-entry renders the last-known MOVED KEYS bar
// at once instead of vanishing until the next tick.
let MOVES = null;             // caller's own moves, today {date, rows, total}
let MOVES_LOADED = false;
let MOVES_HIST = null;        // caller's own 30-day history {days, total30}
let MOVES_TOTAL = null;       // admin only: every owner's moves today
let MOVES_TOTAL_HIST = null;  // admin only: TOTAL 30-day history
let MOVES_BY_OWNER = null;    // admin only: owner -> {moves, moves_history}
let MOVES_BY_OWNER_LOADED = false;
// v6.2.51 (item 7): MANUAL per-user server pins for the SERVERS
// one-card, from /api/server-pins. PINS is the ordered pin list
// (the order the user pinned them in); PIN_SET is its membership
// set. A pinned server moves to the TOP of the expanded list AND
// shows on the collapsed dashboard card, with a gold "sales"
// word pill (v6.2.52 item 2 — the word only, never a count).
// Pins are per login user, persisted server-side, never automatic
// (no auto-pin).
// v6.2.52 (item 3 — the pin-loss bug): TWO defects made pins
// vanish on refresh. (a) applyPins trusted ANY payload — a 200
// response with a body that is not JSON (api() then returns {})
// or that lacks a pins array wiped PINS to [] and re-rendered
// the card pin-less; now only a real pins ARRAY is applied, and
// anything else keeps the last known set (same as a failed
// fetch). (b) pins were never in the sessionStorage snapshot, so
// the first render after ANY dashboard re-entry (reload, tab
// swap, snapshot restore) painted with PINS=[] until the pins
// fetch landed — now persistTabCache carries them and the
// restore block below puts them back before the first render.
let PINS = [], PIN_SET = new Set(), PINS_LOADED = false;
function applyPins(j) {
  if (!j || !Array.isArray(j.pins)) return; // malformed: keep last known
  PINS_LOADED = true;
  PINS = j.pins;
  PIN_SET = new Set(PINS);
  try { scheduleTabCacheWrite(); } catch (e) { /* snapshot best-effort */ }
  if (document.getElementById('server-list')) renderServers();
}
async function loadPins() {
  // v6.2.97 (item 11): pins are WWW's own — never apply them to
  // SBH's servers, and never fetch them in the SBH view. They
  // reload on the way back to WWW's dashboard.
  if (VIEW_AS) { PINS = []; PIN_SET = new Set(); return PINS; }
  try {
    const j = await api('/api/server-pins');
    applyPins(j);
  } catch (e) { /* a failed pins fetch leaves the last known set */ }
  return PINS;
}
// v6.2.25 (W4, r) + v6.2.26 (W5, items 17+18): the notices visible
// to the caller ([] = none / not loaded). Each: {text, updated_at,
// posted_by, posted_by_label}; the writer's own also carry
// recipients. The admin notice is first when visible; reseller
// notices follow, newest first.
let NOTICES = [];
// v6.2.48: auto-lock is REMOVED entirely (user order 2026-12-06).
// The idle timer (IDLE_MINUTES / IDLE_TIMER / IDLE_BOUND,
// armIdleTimer, ensureAutoLock, setAutoLockPill, saveAutoLock) and
// the v6.2.28 activity signal (noteUserActivity, X-KHP-Active) are
// gone. The dashboard stays logged in and its 60s auto-refresh
// keeps running while the page is open. SESSION_EXPIRED is set
// once on the first 401 — the dashboard keeps its last-known data
// and shows the re-login bar.
let SESSION_EXPIRED = false;
// v6.2.25 (W4, k): the canonical channel name as the server
// rendered it, so clearing a per-user channel label restores it.
let CANONICAL_DISPLAY = '';
try {
  const _h1 = document.querySelector('.hdr-brand h1');
  if (_h1) CANONICAL_DISPLAY = _h1.textContent || '';
} catch (e) { /* header absent on the login page */ }
// v6.1.4: per-server online counts from /api/key-overview
// (server_id -> N online now, or null when that server's scan
// failed). Null/missing = unknown — the row shows no count, never
// a fake number. Refreshed with the overview every 60s.
let OV_PER_SERVER_ONLINE = null;
let OV_PER_SERVER_ACTIVE = null; // v6.3.14 item 8
try { // v6.3.15 fix B: last-known active counts survive a
  // server-page trip, so Back-return never blanks them while
  // the overview scan is still in flight.
  const _ac = JSON.parse(localStorage.getItem(
    'khp_active_counts_' + BODY_USER) || 'null');
  if (_ac && typeof _ac === 'object') OV_PER_SERVER_ACTIVE = _ac;
} catch (e) {}
// v6.2.2: TODAY'S SALES (renamed from "TODAY'S SALES VPS" in v6.2.3)
// — the reseller's picks for today (Asia/Yangon date, from
// /api/today-sales). SALES is the pick list; applySalesToServers()
// stamps s.sale_today on every SERVERS entry, so the SALE badge
// renders on server rows in the country groups (reseller dashboard
// AND the admin's OTHERS' view) and the box. The 60s refresh
// re-fetches the set, so a pick made on another device shows up
// without a reload. SALES_LOADED gates the count badge: before the
// first fetch there is no badge — never a fake 0.
let SALES = [], SALES_DATE = '', SALES_LOADED = false;
function applySalesToServers() {
  const ids = new Set(SALES.map(s => s.id));
  SERVERS.forEach(s => { s.sale_today = ids.has(s.id); });
}
async function loadSales() {
  try {
    const j = await api('/api/today-sales');
    SALES = j.servers || [];
    SALES_DATE = j.date || '';
    SALES_LOADED = true;
    applySalesToServers();
  } catch (e) { /* a failed sales fetch leaves the last known set */ }
  return SALES;
}
// v6.1.1: the three key sections are per-owner now (MY SERVERS / one
// channel / a reseller's own servers). Each starts COLLAPSED; the
// choice is remembered on this device, per owner + section.
let SEC_COLLAPSED = {}; // 'owner|which' -> bool (default true)
let SEC_ALL = new Set(); // 'owner|which' expanded to the capped-100 list
let EXPANDED = new Set(); // v5: country groups start COLLAPSED on login — tap a country to expand
let CHECKED_AT = 0;
let DASH_TIMER = null; // 60s quiet auto-refresh timer (cleared on tab switch)
let NAV_CACHE = {}; // prefetched tab HTML, for instant tab switching
let lastServersHtml = null;
// v6.2.28 (W1, item 1): these MUST live above the snapshot-restore
// block below. They used to be declared ~3,500 lines further down
// (with the SOLD box code), so the restore block's `SOLD = _s.sold`
// threw ReferenceError (temporal dead zone) on EVERY page load — the
// try/catch swallowed it, SOLD / SOLD_LOADED / SOLD_BY_OWNER /
// EXPANDED never restored, and the first renderServers() after the
// restore re-rendered the SOLD box badge-less. That is how the SOLD
// badges vanished at 8:35 PM on 2026-12-02 even though the snapshot
// held them: health (fast) landed, the slow overview had not yet,
// and the badges were wiped by the restore itself.
let SOLD = null;
let SOLD_LOADED = false;
let SOLD_HIST = null; // v6.2.10 (item 2): {days: [...], total30}
let SOLD_DATE = null; // v6.2.10 (item 2): ISO date being viewed; null = today
// v6.2.29 (W2, item 8): the merged TODAY'S SUMMARY bar's viewed day
// (null = today) + drill-in owner (null = main view). Declared here,
// above the snapshot-restore block, for the same TDZ reason as SOLD.
let SUMMARY_DATE = null;
let SUMMARY_OWNER = null;
let SUMMARY_DAY_CACHE = {}; // iso -> on-demand day payload (item 2)
let SUMMARY_DAY_LOADING = null; // iso currently being fetched
// v6.2.19 (item 4): per-reseller TODAY'S SOLD KEY (admin only) —
// owner -> sold_payload for today, from /api/key-overview.
let SOLD_BY_OWNER = null;
let SOLD_BY_OWNER_LOADED = false;
// v6.1.1: the tab cache key is bumped (v2 -> v3) because the dashboard
// template changed shape again (sections moved inside owner groups) —
// and, crucially, the snapshot is now KEYED BY USER: restoring an
// admin's snapshot into a reseller's session (same tab, new login)
// leaked the admin's view. A snapshot restores only for its own user.
// v6.2.34 (W2, item 1): the last snapshot JSON actually written by
// persistTabCache — an unchanged re-serialization skips setItem
// entirely. Declared HERE, above the restore block, so the block
// below can seed it from the stored bytes (a `let` below the block
// would be a temporal-dead-zone throw inside this try, and the
// catch would swallow the whole restore).
let _lastTabCacheJson = null;
try {
  const _raw = sessionStorage.getItem('khp_nav_cache_v3');
  const _s = JSON.parse(_raw || 'null');
  if (_s && _s.user === BODY_USER) {
    // the stored bytes ARE the last write: the first persist after a
    // restore serializes to the same string and writes nothing.
    _lastTabCacheJson = _raw;
    NAV_CACHE = _s.nav || {};
    SERVERS = _s.servers || [];
    HEALTH = _s.health || {};
    CHECKED_AT = _s.checkedAt || 0;
    OV_BY_OWNER = _s.byOwner || {};
    OV_TOTAL = _s.ovTotal || null;
    OV_STATS = _s.ovStats || null;
    OVERVIEW_LOADED = !!_s.ovLoaded;
    SOLD = _s.sold || null; // v6.2.9: today's sold keys (own servers)
    SOLD_LOADED = !!_s.sold;
    SOLD_BY_OWNER = _s.soldByOwner || null; // v6.2.19 (item 4)
    SOLD_BY_OWNER_LOADED = !!_s.soldByOwner;
    SOLD_HIST = _s.soldHist || null; // v6.2.28 (W1): the 30-day list,
    SOLD_DATE = _s.soldDate || null; // else the re-render after a
    // restore drops it until the slow overview lands again.
    // v6.2.28 (W1): the TODAY bar's data — these were never persisted,
    // so after ANY reload the bar was gone until the slow overview
    // scan landed (the 8:35 PM 2026-12-02 report: bar gone, health
    // fresh at 8:34 PM, bar back only once the scan landed).
    OV_TVY = _s.ovTvy || null;
    OV_TODAY_MONEY = _s.ovTodayMoney || null;
    // v6.2.29 (W2, item 8): the drill-in owner + viewed day survive
    // a server-page visit + return, so Back returns to the buyers list.
    SUMMARY_DATE = _s.summaryDate || null;
    SUMMARY_OWNER = _s.summaryOwner || null;
    EXPANDED = new Set(_s.expanded || []);
    // v6.2.52 (item 3): pins restore with the snapshot, so the
    // first render after a reload/tab swap already shows them.
    // (A snapshot written before v6.2.52 has no pins key — the
    // pins fetch then fills them, as before.)
    if (Array.isArray(_s.pins)) {
      PINS = _s.pins;
      PIN_SET = new Set(PINS);
      PINS_LOADED = true;
    }
    // v6.2.34 (fix): the snapshot carries the map (persistTabCache
    // stores expCounts) — a restored slimmed preview must not be
    // re-counted from its 5 rows. An old snapshot without it falls
    // back to the row count, as before.
    OV_EXP_BY_SERVER = _s.expCounts || null;
    EXP_COUNTS = OV_EXP_BY_SERVER ? Object.assign({}, OV_EXP_BY_SERVER)
      : expCountsFromRows();
    // v6.2.62 (W4, items 5 + 6): the three fast bars restore with
    // the snapshot too — before, a dashboard re-entry (notably the
    // return from a moved key's destination server page) painted
    // CREDIT 0 / CHECK KEYS gone / MOVED KEYS gone until the next
    // full tick, and the restored HTML still showed the pre-move
    // credit list under the ORIGINAL server. An old snapshot
    // without these keys falls back to the feeds, as before.
    if (_s.credits) {
      CREDITS = _s.credits;
      CREDITS_LOADED = !!_s.creditsLoaded;
    }
    if (_s.moves !== undefined) {
      MOVES = _s.moves || null;
      MOVES_HIST = _s.movesHist || null;
      MOVES_TOTAL = _s.movesTotal || null;
      MOVES_TOTAL_HIST = _s.movesTotalHist || null;
      MOVES_BY_OWNER = _s.movesByOwner || null;
      MOVES_LOADED = !!_s.movesLoaded;
      MOVES_BY_OWNER_LOADED = !!_s.movesByOwnerLoaded;
    }
    if (_s.checkKeys) {
      OV_CHECK_KEYS = _s.checkKeys;
      OV_CHECK_KEYS_BY_OWNER = _s.checkKeysByOwner || null;
      CHECK_KEYS_LOADED = !!_s.checkKeysLoaded;
    }
  }
} catch (e) { /* private mode / quota: in-memory cache still works */ }
/* v6.2.34 (W2, item 1): the snapshot write is DEFERRED ~250 ms
   trailing — a tap answers at once and the snapshot lands a moment
   later; a burst of taps / ticks coalesces into ONE write. The HTML
   capture in snapshotTab still happens at call time; only the big
   JSON.stringify + setItem moves. flushTabCache() writes at once
   (pagehide / hidden tab), so a server-page visit or tab switch
   still captures the latest state. */
let _snapshotTimer = null;
function scheduleTabCacheWrite() {
  if (_snapshotTimer) clearTimeout(_snapshotTimer);
  _snapshotTimer = setTimeout(() => { _snapshotTimer = null; persistTabCache(); }, 250);
}
function flushTabCache() {
  if (_snapshotTimer) { clearTimeout(_snapshotTimer); _snapshotTimer = null; }
  persistTabCache();
}
function armTabCacheFlush() {
  try {
    if (typeof document !== 'undefined' && document.addEventListener) {
      document.addEventListener('visibilitychange', () => {
        if (document.hidden) flushTabCache();
      });
      if (typeof window !== 'undefined' && window.addEventListener)
        window.addEventListener('pagehide', flushTabCache);
    }
  } catch (e) { /* best-effort: the deferred write still lands */ }
}
armTabCacheFlush();
function persistTabCache() {
  // v6.2.97 (item 11): never persist the SBH view as www93's own
  // snapshot — a restore would paint SBH's servers/numbers as
  // WWW's dashboard. His own last snapshot stays untouched.
  if (VIEW_AS) return;
  try {
    const json = JSON.stringify({
      user: BODY_USER,
      nav: NAV_CACHE, servers: SERVERS, health: HEALTH,
      checkedAt: CHECKED_AT, byOwner: OV_BY_OWNER, ovTotal: OV_TOTAL,
      ovStats: OV_STATS, ovLoaded: OVERVIEW_LOADED, sold: SOLD,
      soldByOwner: SOLD_BY_OWNER, // v6.2.19 (item 4)
      soldHist: SOLD_HIST, soldDate: SOLD_DATE, // v6.2.28 (W1)
      ovTvy: OV_TVY, ovTodayMoney: OV_TODAY_MONEY, // v6.2.28 (W1)
      summaryDate: SUMMARY_DATE, summaryOwner: SUMMARY_OWNER, // v6.2.29 (W2)
      expanded: [...EXPANDED],
      pins: PINS, // v6.2.52 (item 3): pins survive a reload — the
      // first render after a restore already has them, instead of
      // painting pin-less until the pins fetch lands.
      // v6.2.62 (W4, items 5 + 6): the three fast bars survive a
      // reload too — the first render after a restore already shows
      // their last-known numbers (and the moved credit's LAST
      // server), instead of 0 / gone until the next tick.
      credits: CREDITS, creditsLoaded: CREDITS_LOADED,
      moves: MOVES, movesHist: MOVES_HIST, movesTotal: MOVES_TOTAL,
      movesTotalHist: MOVES_TOTAL_HIST, movesByOwner: MOVES_BY_OWNER,
      movesLoaded: MOVES_LOADED,
      movesByOwnerLoaded: MOVES_BY_OWNER_LOADED,
      checkKeys: OV_CHECK_KEYS, checkKeysByOwner: OV_CHECK_KEYS_BY_OWNER,
      checkKeysLoaded: CHECK_KEYS_LOADED,
      // v6.2.34 (fix): the per-server expiring-count map — a
      // restored snapshot must not re-count the slimmed preview.
      expCounts: EXP_COUNTS});
    // v6.2.34 (W2, item 1): unchanged state serializes identically
    // — an unchanged 60s tick writes NOTHING (was: a ~340 KB
    // synchronous write on every tap + every tick).
    if (json === _lastTabCacheJson) return;
    _lastTabCacheJson = json;
    sessionStorage.setItem('khp_nav_cache_v3', json);
  } catch (e) { /* ignore */ }
}
const COUNTRY_ORDER = ['Singapore', 'Japan', 'Thailand', 'United States'];
/* Inline SVG country flags (v3) — drawn shapes, NO emoji font needed.
   Emoji flags rendered as plain "SG"/"TH"/"JP" letters on the user's
   phone, so flags are real graphics now. Same three SVGs as in
   templates/flags.html — keep them in sync. */
function starPoints(cx, cy, rO, rI) {
  const pts = [];
  for (let i = 0; i < 10; i++) {
    const r = i % 2 === 0 ? rO : rI;
    const a = -Math.PI / 2 + i * Math.PI / 5;
    pts.push((cx + r * Math.cos(a)).toFixed(1) + ',' + (cy + r * Math.sin(a)).toFixed(1));
  }
  return pts.join(' ');
}
function flagSVG(country) {
  const c = (country || '').toLowerCase();
  const open = '<svg class="flag-svg" viewBox="0 0 60 40" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">';
  // Live DB stores country as codes (SG/JP/TH); accept those AND full names.
  if (c === 'singapore' || c === 'sg') {
    const stars = [[24, 4.5], [29.2, 8.3], [27.2, 14.5], [20.8, 14.5], [18.8, 8.3]]
      .map(([x, y]) => '<polygon points="' + starPoints(x, y, 2.3, 0.95) + '" fill="#fff"/>').join('');
    return open + '<rect width="60" height="20" fill="#ef3340"/><rect y="20" width="60" height="20" fill="#fff"/>' +
      '<circle cx="12" cy="10" r="8" fill="#fff"/><circle cx="16" cy="10" r="6.8" fill="#ef3340"/>' + stars + '</svg>';
  }
  if (c === 'thailand' || c === 'th') {
    return open + '<rect width="60" height="40" fill="#ef3340"/>' +
      '<rect y="6.7" width="60" height="6.6" fill="#fff"/>' +
      '<rect y="13.3" width="60" height="13.4" fill="#241d4f"/>' +
      '<rect y="26.7" width="60" height="6.6" fill="#fff"/></svg>';
  }
  if (c === 'japan' || c === 'jp') {
    return open + '<rect width="60" height="40" fill="#fff"/>' +
      '<circle cx="30" cy="20" r="12" fill="#bc002d"/></svg>';
  }
  if (c === 'us' || c === 'usa' || c === 'united states' ||
      c === 'united states of america') {
    // v6.2.96: US flag — 13 red/white stripes, blue canton with
    // simplified white stars (dots at flag size). Same drawing as
    // templates/flags.html — keep them in sync.
    let stripes = '';
    for (let i = 0; i < 13; i++) {
      stripes += '<rect y="' + (i * 40 / 13).toFixed(2) + '" width="60" height="' +
        (40 / 13 + 0.05).toFixed(2) + '" fill="' + (i % 2 ? '#fff' : '#b22234') + '"/>';
    }
    let stars = '';
    for (let r = 0; r < 4; r++) for (let q = 0; q < 5; q++) {
      stars += '<circle cx="' + (3 + q * 4.5) + '" cy="' + (3.4 + r * 4.6) +
        '" r="1.05" fill="#fff"/>';
    }
    return open + stripes + '<rect width="24" height="21.54" fill="#3c3b6e"/>' +
      stars + '</svg>';
  }
  return (country || '??').slice(0, 2).toUpperCase();
}
function flagFor(country) { return flagSVG(country); }
// Display name for a country value: live DB stores codes (SG/JP/TH).
function countryName(c) {
  const m = {sg: 'Singapore', jp: 'Japan', th: 'Thailand', us: 'United States',
    usa: 'United States', 'united states': 'United States'};
  return m[(c || '').toLowerCase()] || c || 'Other';
}
// v6.2.93 (user 2026-12-14): short code only — Thailand->TH.
function countryCode(c) {
  const m = {singapore: 'SG', japan: 'JP', thailand: 'TH',
    'united states': 'US', usa: 'US', us: 'US'};
  const v = (c || '').trim();
  return m[v.toLowerCase()] || v.toUpperCase();
}
function fmtGB(n) {
  if (!n) return '0 GB';
  return Math.round(n / 1073741824).toLocaleString('en-US') + ' GB';
}
function fmtGBBig(n) {
  // v6.2.52 (item 7): the Server Usage line — GB below 1 TB,
  // TB with 2 decimals above ("12.93 TB / 69.97 TB"). fmtGB
  // itself stays GB-only: it is used on key cards and dashboard
  // rows, where a TB switch would change surfaces nobody asked
  // to change ("2,300 GB" on a key card stays "2,300 GB").
  if (!n) return '0 GB';
  const gb = n / 1073741824;
  if (gb < 1024) return Math.round(gb).toLocaleString('en-US') + ' GB';
  return (n / 1099511627776).toFixed(2) + ' TB';
}
function fmtTime(ts) {
  if (!ts) return 'never';
  return new Date(ts * 1000).toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'});
}
const MONTHS_SHORT = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
/* v6.2.70: "Dec 10" from a YYYY-MM-DD date — the missed-payment
   note line ("Dec 10 ငွေလွှဲ — Dec 11 ကီးထုတ်"). */
function fmtShortDate(iso) {
  if (!iso || iso.length < 10) return '';
  const m = +iso.slice(5, 7), d = +iso.slice(8, 10);
  if (!m || m < 1 || m > 12 || !d) return '';
  return MONTHS_SHORT[m - 1] + ' ' + d;
}
/* v6.2.49 (item 2): the header "Last checked" line must ALWAYS be
   visible — the two health-fill sites below only run after
   /api/health resolves, and a snapshot restore / SPA dashboard
   entry never re-ran them, so the line sat empty (and hidden by
   #last-checked:empty) until the next tick. Every dashboard entry
   calls this helper, which re-fills from the restored CHECKED_AT
   (the last-known check time) at once; the health fills route
   through it too, so there is exactly ONE writer. */
function fillLastChecked() {
  const el = document.getElementById('last-checked');
  if (!el) return;
  el.textContent = 'Last checked - ' + fmtTime(CHECKED_AT);
}
/* v6.2.28 (W1, item 1): the overview is the slowest feed (full
   62-server scan, worst case ~80s). A failed fetch retries ONCE
   ~3s later — the retry often lands on a warm server cache — and
   after that the last-known bar + badges simply stay in place
   until the next 60s tick. A failure here must never blank
   anything: both callers treat a null result as "keep what we
   have" (applyOverview is only called with a real payload). */
async function fetchOverviewWithRetry(delayMs) {
  const wait = (typeof delayMs === 'number') ? delayMs : 3000;
  try {
    return await api('/api/key-overview');
  } catch (e) { /* one retry below */ }
  await new Promise(r => setTimeout(r, wait));
  return api('/api/key-overview').catch(() => null);
}
/* v4: load the three dashboard feeds IN PARALLEL (was sequential), and
   never show a spinner after the first load — the auto-refresh updates
   in place, silently. Each feed is applied as soon as it arrives: the
   server list must not wait for the (slow) expiring scan. */
/* v6.2.84: ONE health-apply writer (was copy-pasted in
   loadDashboard + refreshDashboardQuiet) — also used for the
   last-known paint, so all three paint identical tiles/cards. */
function applyHealth(h) {
  if (!h || !h.health) return;
  HEALTH = {};
  h.health.forEach(x => HEALTH[x.id] = x);
  CHECKED_AT = h.checked_at || 0;
  renderDownBanner(h.health);
  renderDownStrip();
  renderDownView();
  const online = h.health.filter(x => x.online).length;
  const statEl = document.getElementById('stat-servers');
  if (statEl) {
    statEl.textContent = online + ' / ' + h.health.length;
    statEl.parentElement.classList.toggle('down', online < h.health.length);
  }
  fillLastChecked(); // truthful: h.checked_at is when checked
}
async function loadDashboard(force) {
  try {
    // v6.2.28 (W1, item 1): a fresh load (no snapshot) renders the
    // TODAY bar from nothing until the slow overview lands — show
    // the loading shell at once (or the last-known bar on a reload).
    renderAdminDashRows();
    const healthP = api('/api/health' + (force ? '?force=1' : '')).catch(() => null);
    const ovP = fetchOverviewWithRetry();
    const salesP = loadSales().catch(() => null); // v6.2.2
    // v6.2.62 (W4, item 5): the three fast bar feeds start here AND
    // apply + re-render the moment each lands (see refreshFastBars)
    // — they are NOT awaited after `await ovP` below any more. The
    // old shape fetched them in parallel but only applied them
    // after the slow ~80s overview resolved, so the bars sat stale
    // (or blank) for the whole scan.
    refreshFastBars();
    const pinsP = loadPins().catch(() => null); // v6.2.51 (item 7)
    const labelsP = loadMyLabelsAndNotes().catch(() => null); // v6.2.25 (W4, k)
    const noticeP = loadNotice().catch(() => null); // v6.2.25 (W4, r)
    loadVersionBar().catch(() => null); // v6.2.86: non-blocking
    const sj = await api('/api/servers');
    SERVERS = sj.servers;
    IS_ADMIN = sj.role === 'admin';
    // v6.1: on the first load, MY SERVERS starts expanded for the admin
    // (OTHERS' + the person groups stay collapsed). Seeded once per device.
    if (IS_ADMIN && !localStorage.getItem('khp_owner_seeded_v61')) {
      EXPANDED.add('owner:admin');
      localStorage.setItem('khp_owner_seeded_v61', '1');
    }
    /* v6.2.84: paint NOW with the server-side last-known numbers
       (rides /api/servers, a fast DB read) instead of waiting for
       the slowest backend scan. Live health/overview below replace
       them the moment each lands. Never overwrite fresher data
       already on screen (snapshot restore / a landed feed). */
    // v6.2.97 (item 11): in the SBH view never paint last_known —
    // if the backend scopes it, it is SBH's; if it does not, it is
    // WWW's numbers under SBH's banner. Live feeds paint instead.
    const lk = VIEW_AS ? null : sj.last_known;
    if (lk && (lk.checked_at || 0) >= CHECKED_AT) {
      if (lk.health) applyHealth({health: lk.health,
        checked_at: lk.health_checked_at || lk.checked_at});
      if (lk.overview) applyOverview(lk.overview, {deferRender: true});
      renderServers();
    } else if (!CHECKED_AT) {
      renderServers(); // shell + server rows at once, numbers fill in
    }
    /* v6.2.84: each slow feed paints on arrival — the server list
       no longer waits for health AND overview AND sales in series. */
    healthP.then(h => { if (h) { applyHealth(h); renderServers(); } });
    let _ovPainted = false;
    ovP.then(oj => { if (oj && !_ovPainted) { _ovPainted = true; applyOverview(oj, {deferRender: true}); renderServers(); } });
    // v6.2.34 (W2, item 2): ONE render per load, at the end — the
    // intermediate renders after servers / health / sales / labels
    // are gone (each rebuilt the whole dashboard HTML string).
    const h = await healthP;
    if (h) applyHealth(h); // v6.2.84 (already painted on arrival)
    const oj = await ovP;
    if (oj && !_ovPainted) { _ovPainted = true; applyOverview(oj, {deferRender: true}); }
    // v6.2.2: the sale set landed in parallel — stamp the badges +
    // the box now that SERVERS is the fresh list (loadSales applied
    // them to the stale list while the fetch was in flight).
    await salesP;
    applySalesToServers();
    // v6.2.25 (W4, k/r): labels landed in parallel — the server
    // rows re-render with the caller's own names now that MY_LABELS
    // is filled (the early render above used canonical names).
    // (v6.2.26 item 5: the per-user notes (w) are gone.)
    await labelsP;
    await noticeP;
    renderNotice();
    // v6.2.62 (W4, item 5): the CREDIT / CHECK KEYS / MOVED KEYS
    // feeds already applied + re-rendered on arrival (refreshFastBars
    // above) — nothing to await here; the final renderServers()
    // below is for the overview-dependent sections only.
    // v6.2.51 (item 7): pins landed in parallel too — apply
    // them so the SERVERS card shows pinned rows on the first
    // load, not only on the next refresh.
    await pinsP;
    // v6.2.26 (item 4): a Main Back landing collapses every dashboard
    // section (consumes the one-shot flag; also finalizes the
    // collapse now that SERVERS is fresh — see
    // maybeCollapseAllDashboard).
    const _backBPend = typeof backBPending === 'function' &&
      backBPending();
    if (!_backBPend &&
        typeof maybeCollapseAllDashboard === 'function') {
      maybeCollapseAllDashboard(true);
    }
    renderServers(); // v6.2.34 (W2, item 2): THE one render of the load.
    snapshotTab('/dashboard');
    // v6.3.04: final back landing — B exact, wins over the rest.
    const _backB = typeof maybeRestoreBackB === 'function' &&
      maybeRestoreBackB(true);
    if (!_backB) {
      // v6.2.20 (item f): a return from a SALE server lands on the
      // Todays Sales card, not the dashboard top.
      if (typeof maybeReturnToServerGroup === 'function') maybeReturnToServerGroup();
      // v6.2.51 (item 9): a Back-to-Servers landing opens the SERVERS
      // card (consumes the one-shot flag set by backToServersFromServer).
      if (typeof maybeOpenServersCard === 'function') maybeOpenServersCard(true);
      // v6.2.26 (W5, item 16): a return from the Settings ‹ Back
      // button lands at the dashboard BOTTOM (Settings pill spot).
      maybeScrollSettingsBack();
    }
  } catch (e) {
    document.getElementById('server-list').innerHTML =
      '<div class="error">Could not load servers: ' + esc(e.message) + '</div>';
  }
}
/* v4: the 60s auto-refresh — quiet. No spinner, no "Loading servers…"
   flash, no resetting the user's See-all choice; the renderers only
   touch the DOM when the HTML actually changed. */
async function refreshDashboardQuiet() {
  if (!document.getElementById('server-list')) return; // not on dashboard
  // v6.2.25 (W4, k): the snapshot-restore path never runs
  // loadDashboard, so labels load here too.
  // v6.2.34 (W2, item 2): labels are AWAITED below and land before
  // the single end-of-tick render (was: a second renderServers in
  // a .then when the labels landed).
  const labelsP = loadMyLabelsAndNotes().catch(() => null);
  try {
    const healthP = api('/api/health').catch(() => null);
    const ovP = fetchOverviewWithRetry();
    const salesP = loadSales().catch(() => null); // v6.2.2
    // v6.2.62 (W4, item 5): same as loadDashboard — the fast bar
    // feeds apply + re-render on arrival, never after the overview.
    refreshFastBars();
    const pinsP = loadPins().catch(() => null); // v6.2.51 (item 7)
    const noticeP = loadNotice().catch(() => null); // v6.2.25 (W4, r)
    loadVersionBar().catch(() => null); // v6.2.86: non-blocking
    const h = await healthP;
    if (h) applyHealth(h); // v6.2.84
    const oj = await ovP;
    if (oj) applyOverview(oj, {deferRender: true});
    // v6.2.2: a pick made on another device shows up within 60s —
    // the sale set is re-fetched on every quiet tick.
    await salesP;
    applySalesToServers();
    // v6.2.62 (W4, item 5): the CREDIT / CHECK KEYS / MOVED KEYS
    // feeds already applied + re-rendered on arrival (refreshFastBars
    // above) — a failed feed keeps last-known values, so there is
    // nothing to apply here and no blanking on a failed tick.
    await pinsP; // v6.2.51 (item 7): same, for pins
    await noticeP; // v6.2.25 (W4, r): a new/edited notice shows up within 60s
    await labelsP; // v6.2.34 (W2, item 2): rows carry the caller's own names
    renderServers(); // v6.2.34 (W2, item 2): THE one render of the tick.
    snapshotTab('/dashboard');
    reassertMsgView(); // v6.2.18 (item 2): stats stay hidden in Messages
  } catch (e) { /* quiet: a failed background tick just tries again next minute */ }
}
/* v6.2.20 (item e): pull-to-refresh that works AND stays in
   place. The native pull-to-refresh is disabled (overscroll-
   behavior in CSS) because on the dashboard it reloads the whole
   page and dumps the user at the top, and inside the thread it
   does nothing at all. This binds a custom pull on a scroller
   (the window, or the thread's #msg-list): pull down past 70px
   at the very top, release, and the given refresh runs in place
   — same view, same scroll, never a jump. */
let PTR_IND = null;
function ensurePtrIndicator() {
  if (PTR_IND) return PTR_IND;
  try {
    const d = document.createElement('div');
    d.id = 'ptr-ind';
    d.hidden = true;
    document.body.appendChild(d);
    PTR_IND = d;
  } catch (e) { PTR_IND = null; }
  return PTR_IND;
}
function bindPullToRefresh(getScroller, onRefresh, key) {
  // key guards double-binding (the dashboard inits run on every
  // tab swap, the thread opens many times a day).
  bindPullToRefresh._bound = bindPullToRefresh._bound || {};
  if (bindPullToRefresh._bound[key]) return;
  let el = null;
  try { el = getScroller(); } catch (e) { return; }
  if (!el || !el.addEventListener) return;
  bindPullToRefresh._bound[key] = true;
  let startY = null, pulling = false, ready = false;
  const THRESH = 70;
  function topOf() {
    try {
      if (el === window) return (window.scrollY || window.pageYOffset || 0) <= 0;
      return (el.scrollTop || 0) <= 0;
    } catch (e) { return false; }
  }
  function showInd(txt) {
    const ind = ensurePtrIndicator();
    if (!ind) return;
    ind.hidden = false;
    ind.textContent = txt;
  }
  function hideInd() {
    if (PTR_IND) PTR_IND.hidden = true;
  }
  el.addEventListener('touchstart', function (ev) {
    if (!ev.touches || !ev.touches.length) return;
    if (!topOf()) { startY = null; return; }
    startY = ev.touches[0].clientY;
    pulling = false; ready = false;
  }, {passive: true});
  el.addEventListener('touchmove', function (ev) {
    if (startY === null || !ev.touches || !ev.touches.length) return;
    const dy = ev.touches[0].clientY - startY;
    if (dy <= 0) { pulling = false; ready = false; hideInd(); return; }
    if (!topOf()) { startY = null; pulling = false; hideInd(); return; }
    pulling = true;
    // Stop the native pull-to-refresh / scroll chaining while we
    // own the gesture (needs a non-passive listener).
    try { ev.preventDefault(); } catch (e) {}
    ready = dy >= THRESH;
    showInd(ready ? 'Release to refresh' : 'Pull to refresh');
  }, {passive: false});
  el.addEventListener('touchend', function () {
    if (startY === null) return;
    startY = null;
    hideInd();
    if (pulling && ready) {
      showInd('Refreshing…');
      try {
        const r = onRefresh();
        if (r && r.then) r.then(hideInd, hideInd);
        else setTimeout(hideInd, 800);
      } catch (e) { hideInd(); }
    }
    pulling = false; ready = false;
  }, {passive: true});
}
function bindDashPtr() {
  bindPullToRefresh(function () { return window; }, function () {
    const dv = document.getElementById('dash-view');
    const mv = document.getElementById('msg-view');
    if (!dv || dv.hidden) return;
    if (mv && !mv.hidden) return; // Messages owns its own pull
    return refreshDashboardQuiet();
  }, 'dash');
}
function refreshMsgThread() {
  // v6.2.25 (item u): while a search is active, refresh means
  // re-run the search — the full thread must never clobber the
  // filtered list (same guard as the 3s poll below).
  if (typeof MSG_SEARCH_Q !== 'undefined' && MSG_SEARCH_Q) {
    runMsgSearch(MSG_SEARCH_Q);
    return Promise.resolve();
  }
  // The same fetch the 3s poll runs — renderMsgList keeps the
  // reader exactly where they are (bottom follows, above stays).
  if (!MSG_STATE.key) return Promise.resolve();
  return api('/api/messages/thread/' + encodeURIComponent(MSG_STATE.key))
    .then(function (j) {
      renderMsgList(j.messages || [], j.peer_last_read_at || 0, undefined, j.peer_last_delivered_id || 0, j.pinned || null);
      MSG_TYPING = !!j.peer_typing;
      if (typeof updateMsgTyping === 'function') updateMsgTyping();
    }).catch(function () {});
}
function bindThreadPtr() {
  bindPullToRefresh(function () { return document.getElementById('msg-list'); },
    refreshMsgThread, 'thread');
}
function refreshServerPage() {
  // Same data reload as a fresh server-page load, with the scroll
  // position restored afterwards — never a jump to the top.
  let y = 0;
  try { y = window.scrollY || 0; } catch (e) {}
  return loadServerPage().then(function () {
    try { window.scrollTo(0, y); } catch (e) {}
  });
}
function bindServerPtr() {
  bindPullToRefresh(function () { return window; }, refreshServerPage, 'server');
}
/* v6.2.25 (item d): REAL refresh of the server-page key list — a
   fresh GET /api/server/<id>/clients from the panel, never a
   re-render of the stale local list, so a key deleted elsewhere
   disappears at once. Sort / filter / search stay exactly as the
   user left them (no resetListToNewest here); scroll is untouched.
   Used by BOTH the Refresh button (d2) and the double-tap (d1). */
let REFRESHING_KEYS = false;
async function refreshServerKeys(btn) {
  if (REFRESHING_KEYS) return;
  // v6.2.50 (item 4): the floating button is server-page-only;
  // off the server page there is no key list to refresh — return
  // silently instead of fetching and crashing in renderClients.
  if (!document.getElementById('client-list')) return;
  REFRESHING_KEYS = true;
  const b = btn || document.getElementById('refresh-keys-btn');
  if (b) b.disabled = true;
  toast('Refreshing keys from server…');
  const seqAtFetch = CLIENTS_MUTATION_SEQ;
  try {
    const j = await api('/api/server/' + SERVER_ID + '/clients');
    if (!applyLiveClients(j, seqAtFetch)) {
      scheduleQuietSync(SERVER_ID); // v6.2.85: mutation won the race
    } else {
      const dot = document.getElementById('srv-dot');
      if (dot) dot.className = 'dot on';
      renderClients();
      renderServerUsage(); // v6.2.52 (item 7)
      toast('Keys refreshed');
    }
  } catch (e) { toast('Refresh failed: ' + e.message); }
  if (b) b.disabled = false;
  REFRESHING_KEYS = false;
}
/* v6.2.49 (items 3 + 8): tap gestures, simplified. 2-tap (copy)
   and 3-tap (refresh) are REMOVED entirely — the 1-tap Show/Hide
   waited 700ms to tell them apart, which made every tap feel
   laggy. 1-tap now fires INSTANTLY (no timer, no counting), and
   the GB line/bar tap no longer cycles the numbers (the v6.2.29
   GB cycle is gone too — the GB line shows used/total only).
   Copy is already on the key card; refresh is the floating lime
   button (see bindFloatingRefresh). Taps on buttons, the
   checkbox, links or the move picker are NOT empty space and
   never toggle — so Show/Hide, Renew, Delete etc. can never
   double-fire. The Online/Offline pill still shows last-online
   only. Bound once on #client-list (the element survives
   renderClients, only its innerHTML is replaced). */
function fmtGB1(n) {
  if (!n) return '0.0 GB';
  return (n / 1073741824).toFixed(1) + ' GB';
}
/* v6.2.29 (W3, items 4/5/6): identify the tapped card from its
   data-* attributes (renderClients stamps them) or, for old
   markup, from its .name-text + SERVER_ID. */
function cardFromTap(card) {
  const ds = (card && card.dataset) || {};
  const nm = card && card.querySelector ? card.querySelector('.name-text') : null;
  return {
    serverId: ds.server ? parseInt(ds.server, 10) :
      (typeof SERVER_ID !== 'undefined' ? SERVER_ID : 0),
    proto: ds.proto || 'outline',
    name: ds.name || (nm ? nm.textContent : '')
  };
}
function findClientForTap(info) {
  try {
    const list = (typeof ALL_CLIENTS !== 'undefined' && ALL_CLIENTS) || [];
    return list.find(c => c.name === info.name &&
      (c.protocol || 'outline') === info.proto) ||
      list.find(c => c.name === info.name);
  } catch (e) { return undefined; }
}
/* v6.2.29 (W3, item 6): friendly last-online text — the same
   "Today 2:15 PM" / "Yesterday 8:30 PM" style as the panel's
   other "last seen" lines. */
function fmtLastOnlineText(online, ts) {
  if (online === true) return 'Online now';
  if (!ts) return 'Never seen online';
  const d = new Date(ts * 1000);
  const now = new Date();
  const dayStart = x => new Date(x.getFullYear(), x.getMonth(), x.getDate());
  const diff = Math.round((dayStart(now) - dayStart(d)) / 86400000);
  const t = d.toLocaleTimeString('en-US', {hour: 'numeric', minute: '2-digit'});
  if (diff === 0) return 'Last online: Today ' + t;
  if (diff === 1) return 'Last online: Yesterday ' + t;
  if (diff > 1 && diff < 7) return 'Last online: ' + diff + ' days ago';
  return 'Last online: ' + d.toLocaleDateString('en-GB',
    {day: 'numeric', month: 'short', year: 'numeric'}) + ' ' + t;
}
/* v6.2.29 (W3, item 6): LAST-ONLINE CONTRACT (frontend side) —
   GET /api/server/<id>/clients/<name>/last-online, fetched on
   pill tap ONLY, never with the key list. Response:
   {online: bool, last_seen: <epoch seconds>|null} — the
   frontend also accepts `last_online` / `lastOnline` for the
   timestamp. Offline + no timestamp -> "Never seen online".
   The backend worker owns this route (3X-UI: POST
   /panel/api/clients/lastOnline; Marzban: driver data if it
   has one, else null). */
async function fetchLastOnline(serverId, name) {
  return api('/api/server/' + serverId + '/clients/' +
    encodeURIComponent(name) + '/last-online');
}
/* v6.3.10: last-online shows INSIDE the tapped key card only
   (the bottom toast left him unsure whose key it was).
   Offline tap -> grey bar "Last online: ..."; Online tap ->
   green bar "Online Now". Auto-hides after a few seconds. */
/* v6.3.26: Online Now snake runners REMOVED entirely
   (his order) — the Online badge alone shows online;
   tapping it shows the in-card bar below. */
function lastOnlineBar(pill, text, online) {
  const card = pill && pill.closest ? pill.closest('.card.client') : null;
  if (!card) { toast(text, 'lastonline'); return; }
  card.querySelectorAll('.last-online-bar')
    .forEach(el => el.remove());
  const bar = document.createElement('div');
  bar.className = 'last-online-bar ' + (online ? 'online' : 'offline');
  bar.innerHTML = '<span class="lo-dot"></span><span>' + esc(text) + '</span>';
  card.appendChild(bar);
  if (online) {
    /* v6.3.32: Online Now JUMPS for 3 seconds (JS-driven,
       MIUI-proof), like the Online badge bounce. */
    var t0 = performance.now();
    (function jump(now) {
      if (!bar.isConnected) return;
      var el = now - t0;
      if (el >= 3000) { bar.style.transform = ''; return; }
      var y = -Math.abs(Math.sin(el / 3000 * Math.PI * 6)) * 7;
      bar.style.transform = 'translateY(' + y.toFixed(1) + 'px)';
      requestAnimationFrame(jump);
    })(t0);
  }
  setTimeout(() => {
    bar.classList.add('hide');
    setTimeout(() => bar.remove(), 350);
  }, 3500);
}
async function showLastOnline(pill, serverId, name) {
  const pillOnline = (pill && pill.dataset && pill.dataset.online)
    ? (pill.dataset.online === 'online') : undefined;
  // v6.3.13 item 9: INSTANT bar from pill state, then refine
  // with last-seen time when fetch lands (no ms lag feeling).
  if (pillOnline !== undefined) {
    lastOnlineBar(pill, pillOnline ? 'Online Now' : 'Offline', pillOnline);
  }
  try {
    const j = await fetchLastOnline(serverId, name);
    let ts = j.last_seen || j.last_online || j.lastOnline || null;
    if (ts && ts > 1e12) ts = Math.floor(ts / 1000);
    const online = (pillOnline !== undefined) ? pillOnline
      : ((typeof j.online === 'boolean') ? j.online : undefined);
    lastOnlineBar(pill,
      online === true ? 'Online Now' : fmtLastOnlineText(online, ts),
      online === true);
  } catch (e) {
    lastOnlineBar(pill,
      pillOnline === true ? 'Online Now' : 'Last online unavailable',
      pillOnline === true);
  }
}
function bindClientListTap() {
  const list = document.getElementById('client-list');
  if (!list || list._khpTapBound) return;
  list._khpTapBound = true;
  list.addEventListener('click', (ev) => {
    const card = ev.target && ev.target.closest
      ? ev.target.closest('.card.client') : null;
    if (!card) return;
    if (window._khpLongPressFiredUntil &&
        Date.now() < window._khpLongPressFiredUntil) return;
    if (ev.target.closest('button, input, a, select, textarea, .move-picker')) return;
    // v6.2.29 (W3, item 6): a pill tap shows last-online only —
    // never toggles.
    const pill = ev.target.closest
      ? ev.target.closest('.pill-online, .pill-offline') : null;
    if (pill) {
      const info = cardFromTap(card);
      showLastOnline(pill, info.serverId, info.name);
      return;
    }
    // v6.2.49 (items 3 + 8): ONE tap, INSTANT — Show/Hide, the
    // same toggleCardCollapse as the ▼/▲ buttons. A GB line/bar
    // tap falls through here too (the GB cycle is gone — the GB
    // line shows used/total only).
    const info = cardFromTap(card);
    toggleCardCollapse(null, info.serverId, info.name, info.proto);
  });
}
/* v6.3.07: SWIPE gestures, one finger, FAST.
   RIGHT -> LEFT anywhere (key card too): Back — the exact
   onSystemBack step (A -> B, Back B -> A).
   LEFT -> RIGHT on a key card: copy the key (Outline at once;
   Vless one link = copy it; Vless two links = chooser popup,
   tap Vless-W / Vless-X to copy). Copy toast names the key:
   "<Name>'s Outline Copied" / "<Name>'s Vless Copied" (name
   root, no __date). The gesture fires the moment the finger
   crosses 36px horizontally — no waiting for touchend — and
   the card follows the finger 1:1 (translate3d, transition
   off while dragging) then snaps back, so it feels instant
   and adds no load. A mostly-vertical move is a scroll and
   never fires; a swipe starting on an input / select /
   textarea / move picker never fires; the click after a
   fired swipe is swallowed so Show/buttons never double-fire. */
let SWIPE_SUPPRESS_CLICK_UNTIL = 0;
function copiedToast(name, kind) {
  /* name ONLY — strip __date and (date) forms, no date shown */
  const root = String(name || '').split(/__|\(/)[0]
    .replace(/∞+$/, '').trim() || String(name || '');
  return root + "'s " + kind + ' Copied';
}
let copiedCardTimer = null;
function copiedInCard(card, msg) {
  if (!card) { toast(msg, 'copy'); return; }
  card.querySelectorAll('.copied-in-card').forEach(e => e.remove());
  const d = document.createElement('div');
  d.className = 'copied-in-card';
  d.textContent = msg;
  card.appendChild(d);
  const t0 = performance.now();
  (function rise(t) {
    /* v6.3.41: jumps up SLOWER, landing at the card CENTER
       (approved sample copied-center-slow-sample.gif). */
    const p = Math.min(1, (t - t0) / 780);
    const e = 1 - Math.pow(1 - p, 3);
    const hop = Math.sin(p * Math.PI) * -14;
    d.style.opacity = Math.min(1, p * 2).toFixed(3);
    d.style.transform = 'translate(-50%, calc(-50% + ' +
      ((1 - e) * 56 + hop).toFixed(1) + 'px))';
    if (p < 1 && d.isConnected) requestAnimationFrame(rise);
    else if (d.isConnected) d.style.transform =
        'translate(-50%, -50%)';
  })(t0);
  clearTimeout(copiedCardTimer);
  copiedCardTimer = setTimeout(() => d.remove(), 2600);
}
async function swipeCopyKey(card) {
  const info = cardFromTap(card);
  const rec = findClientForTap(info);
  const gb = rec && rec.limit ? Math.round(rec.limit / 1073741824) : 0;
  if (info.proto !== 'vless') {
    await copyLink(info.serverId, info.name, {disabled: false},
      'outline', gb, copiedToast(info.name, 'Outline'), card);
    return;
  }
  /* v6.3.41: the clipboard write starts inside the slide gesture
     (copyTextPromise) so no permission prompt pops; if the key
     turns out to have two Vless links the write aborts and the
     chooser opens instead — nothing is copied then. */
  const msg = copiedToast(info.name, 'Vless');
  const msgJs = esc(JSON.stringify(msg));
  const fetchP = api('/api/server/' + info.serverId +
    '/vless-link/' + encodeURIComponent(info.name));
  try {
    await copyTextPromise(fetchP.then(j => {
      const links = j.links || {};
      const ws = links.ws || null, xh = links.xhttp || null;
      const all = [];
      [ws, xh].forEach(l => { if (l && all.indexOf(l) < 0) all.push(l); });
      Object.keys(links).forEach(k => {
        if (k !== 'ws' && k !== 'xhttp' && k !== 'primary' &&
            links[k] && all.indexOf(links[k]) < 0) all.push(links[k]);
      });
      if (all.length === 1)
        return withGbFragment(all[0], info.serverId, info.name, gb);
      const e = new Error('__chooser__');
      e.ws = ws; e.xh = xh; e.all = all;
      throw e;
    }), msg, card);
  } catch (e) {
    if (e && e.message === '__chooser__') {
      const ws = e.ws, xh = e.xh, all = e.all || [];
      const n = esc(info.name).replace(/'/g, "\\'");
      if (ws && xh) {
        openActionModal('Vless \u2014 ' + info.name,
          '<button class="btn block" onclick="copyVlessLink(' +
          info.serverId + ', \'' + n + '\', \'ws\', this, ' + gb +
          ', ' + msgJs + ');closeActionModal()">Copy Vless-W</button>' +
          '<div style="height:10px"></div>' +
          '<button class="btn block" onclick="copyVlessLink(' +
          info.serverId + ', \'' + n + '\', \'xhttp\', this, ' + gb +
          ', ' + msgJs + ');closeActionModal()">Copy Vless-X</button>' +
          '<div style="height:10px"></div>' +
          '<button class="btn ghost block" ' +
          'onclick="closeActionModal()">Cancel</button>');
      } else if (all.length > 1) {
        openActionModal('Vless \u2014 ' + info.name,
          all.map((l, i) =>
            '<button class="btn block" onclick="copyText(\'' +
            esc(withGbFragment(l, info.serverId, info.name, gb)) +
            '\', ' + msgJs + ');closeActionModal()">' +
            'Copy Vless ' + (i + 1) + '</button>').join(
            '<div style="height:10px"></div>') +
          '<div style="height:10px"></div>' +
          '<button class="btn ghost block" ' +
          'onclick="closeActionModal()">Cancel</button>');
      } else {
        toast('This server has no Vless key');
      }
    } else if (/client not found|no VLESS inbound|VLESS is 3X-UI only/i
        .test(e.message || '')) toast('This server has no Vless key');
    else toast('Failed: ' + e.message);
  }
}
function swipeBackStep() {
  const m = document.querySelector('.modal-back.open');
  if (m) { m.classList.remove('open'); return; }
  onSystemBack();
}
function bindSwipeGestures() {
  if (bindSwipeGestures._bound) return;
  bindSwipeGestures._bound = true;
  let sx = null, sy = null, card = null, dead = false, fired = false;
  function snapBack(c) {
    if (!c) return;
    c.style.transition = 'transform .18s ease';
    c.style.transform = '';
    setTimeout(function () {
      c.style.transition = ''; c.style.willChange = '';
    }, 200);
  }
  document.addEventListener('touchstart', function (ev) {
    sx = sy = null; card = null; dead = false; fired = false;
    if (!LOGGED_IN) return;
    if (!ev.touches || ev.touches.length !== 1) return;
    const t = ev.target;
    if (!t || !t.closest) return;
    if (t.closest('input, select, textarea, .move-picker')) return;
    card = t.closest('.card.client');
    sx = ev.touches[0].clientX; sy = ev.touches[0].clientY;
    if (card) {
      card.style.transition = 'none';
      card.style.willChange = 'transform';
    }
  }, {passive: true});
  document.addEventListener('touchmove', function (ev) {
    if (sx === null || fired || !ev.touches ||
        ev.touches.length !== 1) return;
    const dx = ev.touches[0].clientX - sx;
    const dy = ev.touches[0].clientY - sy;
    if (Math.abs(dy) > 28 && Math.abs(dy) > Math.abs(dx)) {
      dead = true; // a scroll, never a swipe
      snapBack(card); card = null; sx = sy = null;
      if (typeof stopBackBLanding === 'function') stopBackBLanding();
      return;
    }
    if (dead) return;
    if (card)
      card.style.transform = 'translate3d(' +
        Math.max(-120, Math.min(120, dx)) + 'px,0,0)';
    // Fire the instant the finger crosses 36px horizontally —
    // no waiting for the finger to lift.
    if (Math.abs(dx) >= 36 && Math.abs(dy) < 36 &&
        Math.abs(dx) > Math.abs(dy) * 1.6) {
      fired = true;
      SWIPE_SUPPRESS_CLICK_UNTIL = Date.now() + 500;
      const c = card;
      snapBack(c);
      if (dx < 0) swipeBackStep();       // R -> L: Back anywhere
      else if (c) swipeCopyKey(c);       // L -> R on card: Copy
    }
  }, {passive: true});
  function endSwipe() {
    if (card && !fired) snapBack(card);
    sx = sy = null; card = null; dead = false; fired = false;
  }
  document.addEventListener('touchend', endSwipe, {passive: true});
  document.addEventListener('touchcancel', endSwipe, {passive: true});
  document.addEventListener('click', function (ev) {
    if (Date.now() < SWIPE_SUPPRESS_CLICK_UNTIL) {
      ev.preventDefault(); ev.stopPropagation();
    }
  }, true);
}
bindSwipeGestures();
document.addEventListener('wheel', function () {
  if (typeof stopBackBLanding === 'function') stopBackBLanding();
}, {passive: true});
/* v6.2.49 (item 8): FLOATING refresh button — a lime circle,
   fixed bottom-right on the server page ONLY (the dashboard
   already has pull-to-refresh + the 60s auto-refresh), always
   visible while scrolling, so the key list can be refreshed from
   anywhere on the page. Tapping it runs the same real re-fetch
   as the header ↻ Refresh button. Created once; the element
   survives renderClients (it is not inside #client-list). */
/* v6.2.97 (item 9): the DASHBOARD floating Refresh (template
   button .dash-float-refresh) — tap reloads the dashboard data
   in place (the quiet refresh: health + overview + sales + fast
   bars; in the SBH view the api() wrapper scopes them as=sbh04).
   The arrow makes ONE rotation per tap and is still when idle
   (v6.3.03 item 2); a second tap mid-refresh is a
   no-op, never a stacked double fetch. */
let DASH_FAB_REFRESHING = false;
async function refreshDashboardFab(btn) {
  if (DASH_FAB_REFRESHING) return;
  DASH_FAB_REFRESHING = true;
  const b = btn || document.getElementById('dash-float-refresh');
  if (b && b.classList) b.classList.add('spinning');
  try {
    // v6.3.03 (item 2): one full rotation per tap — hold the
    // spinning class for the .8s turn even if data lands fast.
    await Promise.all([refreshDashboardQuiet(),
      new Promise(r => setTimeout(r, 800))]);
    toast('Dashboard refreshed');
  } catch (e) { toast('Refresh failed: ' + e.message); }
  if (b && b.classList) b.classList.remove('spinning');
  DASH_FAB_REFRESHING = false;
}

/* v6.3.15 items 6+7: scroll arrows. Key list (server page): a
   thick black Up arrow in a yellow circle above the lime
   refresh, appears ONLY after scrolling down, tap = smooth top.
   Dashboard: ONE fixed spot (same place), direction flips —
   at top a Down arrow (tap = down to MY SERVERS), scrolled
   down an Up arrow (tap = top). */
function scrollArrowBtn(id) {
  let b = document.getElementById(id);
  if (b) return b;
  b = document.createElement('button');
  b.type = 'button';
  b.id = id;
  b.className = 'scroll-arrow';
  b.setAttribute('aria-label', 'Scroll');
  b.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true">' +
    '<path d="M12 3 L21 13 L15.5 13 L15.5 21 L8.5 21 L8.5 13 ' +
    'L3 13 Z" fill="#111827"/></svg>';
  document.body.appendChild(b);
  return b;
}
function bindScrollArrows() {
  const onServer = !!document.getElementById('client-list');
  const onDash = !!document.getElementById('server-list');
  if (!onServer && !onDash) return;
  const b = scrollArrowBtn(onServer ? 'key-up-arrow' : 'dash-arrow');
  const serversTop = () => {
    const head = document.querySelector('.servers-card') ||
      document.querySelector('.group-h[data-group="owner:admin"]');
    if (!head) return 400;
    return head.getBoundingClientRect().top + (window.scrollY || 0);
  };
  const update = () => {
    const y = window.scrollY || 0;
    if (onServer) {
      // v6.3.17 item 2: server page flips BOTH ways too — at
      // the top a Downward arrow, scrolled down an Upward one.
      b.style.display = '';
      b.classList.toggle('down', y <= 400);
    } else {
      // v6.3.16 item 5: flip BOTH ways — at/above MY SERVERS the
      // arrow points Down, below it points Up. Recomputed on
      // every scroll tick, so landing back up flips it again.
      b.style.display = '';
      b.classList.toggle('down', y <= serversTop() + 8);
    }
  };
  if (!b._bound) {
    b._bound = true;
    b.addEventListener('click', (ev) => {
      ev.stopPropagation();
      if (b.classList.contains('down')) {
        // v6.3.16 item 7: Down = ALL the way to the bottom
        // (EXP / end of page), never stopping at REMINDER.
        const h = Math.max(document.documentElement.scrollHeight,
          document.body ? document.body.scrollHeight : 0);
        window.scrollTo({top: h, behavior: 'smooth'});
      } else if (onServer) {
        window.scrollTo({top: 0, behavior: 'smooth'});
      } else {
        /* v6.3.32: Up = MY SERVERS area IN FULL at once —
           expand the card and land its top fully in view. */
        try {
          var mk = IS_ADMIN ? 'owner:admin' : 'own';
          if (typeof EXPANDED !== 'undefined') EXPANDED.add(mk);
          localStorage.setItem('khp_servers_' + BODY_USER + '_open', mk);
          renderServers();
        } catch (e) {}
        if (!scrollServersCardIntoView(
              IS_ADMIN ? 'owner:admin' : 'own', true))
          window.scrollTo({top: 0, behavior: 'smooth'});
      }
      setTimeout(update, 700);
    });
    window.addEventListener('scroll', update, {passive: true});
  }
  update();
}
/* v6.3.15 item 13: long-press on EMPTY space -> MY SERVERS.
   No double-tap (mixes with 1-tap Show/Hide), no circle
   (mixes with scroll). Fires only when the press starts on a
   non-interactive area and the finger stays still ~600ms. */
function bindLongPressMyServers() {
  if (window._khpLongPressBound) return;
  window._khpLongPressBound = true;
  let timer = null, sx = 0, sy = 0;
  const cancel = () => { if (timer) { clearTimeout(timer); timer = null; } };
  document.addEventListener('touchstart', (ev) => {
    cancel();
    const t = ev.target;
    if (!t || !ev.touches || ev.touches.length !== 1) return;
    // v6.3.16 item 9: long-press INSIDE a key card's empty area
    // (between the GB text and the badges) -> MY SERVERS; other
    // empty space barely exists. Buttons/badges/name still excluded.
    if (t.closest && t.closest('button, a, input, select, textarea, ' +
        'label, .card:not(.client), .servers-row, .sec-head, .sold-row, ' +
        '.rem-row, .stat, .modal, .pager-btn, .findbox, header, nav, ' +
        '.chip-btn, .badges, .pill-online, .pill-offline, .name-text, ' +
        '.date-tap, .actions, .move-picker'))
      return;
    sx = ev.touches[0].clientX; sy = ev.touches[0].clientY;
    timer = setTimeout(() => {
      timer = null;
      window._khpLongPressFiredUntil = Date.now() + 800;
      goMyServers();
    }, 600);
  }, {passive: true});
  document.addEventListener('touchmove', (ev) => {
    if (!timer || !ev.touches || !ev.touches.length) return;
    if (Math.abs(ev.touches[0].clientX - sx) > 12 ||
        Math.abs(ev.touches[0].clientY - sy) > 12) cancel();
  }, {passive: true});
  document.addEventListener('touchend', cancel, {passive: true});
  document.addEventListener('touchcancel', cancel, {passive: true});
}
function goMyServers() {
  // On the dashboard: open MY SERVERS card + scroll to it.
  // Elsewhere: go to the dashboard with the card open.
  if (document.getElementById('server-list')) {
    try {
      const key = IS_ADMIN ? 'owner:admin' : 'own';
      if (IS_ADMIN && !EXPANDED.has('owner:admin')) {
        EXPANDED.add('owner:admin');
      }
      localStorage.setItem('khp_servers_' + BODY_USER + '_open', key);
      renderServers();
      scrollServersCardIntoView(key);
    } catch (e) {}
    return;
  }
  try {
    sessionStorage.setItem('khp_servers_open',
      IS_ADMIN ? 'owner:admin' : 'own');
  } catch (e) {}
  goTab('/dashboard');
}

function bindFloatingRefresh() {
  if (document.getElementById('float-refresh')) return;
  const b = document.createElement('button');
  b.type = 'button';
  b.id = 'float-refresh';
  b.className = 'float-refresh';
  b.setAttribute('aria-label', 'Refresh keys');
  b.innerHTML = '<svg class="refresh-arrow-svg" viewBox="0 0 24 24" aria-hidden="true"><path d="M16.8 5.2 A7.6 7.6 0 1 0 19.4 14.2" fill="none" stroke="#000000" stroke-width="3.8" stroke-linecap="round"/><path d="M12.6 1.6 L21.2 6.4 L13.2 10.4 Z" fill="#000000"/></svg>';
  b.addEventListener('click', (ev) => {
    ev.stopPropagation();
    refreshServerKeys(b);
  });
  document.body.appendChild(b);
}
/* v6.1.1: one overview payload feeds the blue/yellow/red stat cards
   (global TRUE totals) and the per-owner key sections. The server-card
   "N expiring" notes come from the combined per-owner 3-day lists.
   v6.2.28 (W1, item 1) RULE: the dashboard NEVER blanks data it once
   had — every field below is overwritten ONLY when the new payload
   actually carries it. A partial / missing field (or a payload that
   arrives while an older scan is still the truth) leaves the
   last-known bar + badges in place; the renderers below do the same. */
function applyOverview(j, opts) {
  if (!j) return; // a null payload must never clear anything
  OVERVIEW_LOADED = true;
  if (j.stats) OV_STATS = j.stats;
  if (j.by_owner) OV_BY_OWNER = j.by_owner;
  if (j.total) OV_TOTAL = j.total;
  // v6.2.34 (W2, item 3): a fresh overview replaces the buckets with
  // slimmed previews — drop any fetched full lists, so the next
  // "See all" / bulk action fetches fresh rows (a stale full list
  // would show keys another device already renewed / deleted).
  if (j.by_owner || j.total) SEC_FULL = {};
  // v6.2.9: TODAY'S SOLD KEY rides this payload (caller's own
  // servers only — the server scopes it, the client just renders).
  // v6.2.10 (item 2): the 30-day history rides along too.
  if (j.sold) { SOLD = j.sold; SOLD_LOADED = true; }
  if (j.sold_history) SOLD_HIST = j.sold_history;
  // v6.2.19 (item 4): per-reseller sold (admin only; null for a
  // reseller — their own box is already their `sold`).
  if (j.sold_by_owner) { SOLD_BY_OWNER = j.sold_by_owner; SOLD_BY_OWNER_LOADED = true; }
  // v6.1.4: per-server online counts (same scan as the strip).
  if (j.per_server_online) OV_PER_SERVER_ONLINE = j.per_server_online;
  if (j.per_server_active) {
    OV_PER_SERVER_ACTIVE = j.per_server_active;
    try { localStorage.setItem('khp_active_counts_' + BODY_USER,
      JSON.stringify(OV_PER_SERVER_ACTIVE)); } catch (e) {}
  }
  // v6.2.25 (W4, q/m): admin-dashboard additions ride this payload.
  if (j.over90) OV_OVER90 = j.over90;
  if (j.resellers_online) OV_RESELLERS_ONLINE = j.resellers_online;
  if (j.today_vs_yesterday) OV_TVY = j.today_vs_yesterday;
  if (j.today_money) OV_TODAY_MONEY = j.today_money;
  // v6.2.49 (item 5): CHECK KEYS warnings ride this payload too.
  if (j.check_keys) OV_CHECK_KEYS = j.check_keys;
  if (j.check_keys_by_owner) OV_CHECK_KEYS_BY_OWNER = j.check_keys_by_owner;
  if (j.unassigned_sales !== undefined) OV_UNASSIGNED = j.unassigned_sales;
  // v6.2.62 (W4, item 5): the overview is a second writer of the
  // same rows the fast /api/check-keys feed serves — landing here
  // clears the loading state too, so the bar never sits on '…'
  // after a scan when the fast feed has not run yet.
  if (j.check_keys || j.check_keys_by_owner) CHECK_KEYS_LOADED = true;
  renderOver90Strip();
  renderUnassigned();
  renderAdminDashRows();
  renderTodayMoneyBox();
  // v6.2.34 (fix): the per-server "N expiring" note reads the
  // server's map — TRUE counts from the full lists, never the
  // 5-row preview length (a slimmed preview showed 3 where the
  // true count is 44). A payload without the map falls back to
  // the old row count.
  OV_EXP_BY_SERVER = j.expiring_by_server || null;
  EXP_COUNTS = OV_EXP_BY_SERVER ? Object.assign({}, OV_EXP_BY_SERVER)
    : expCountsFromRows();
  const setStat = (id, v) => {
    const el = document.getElementById(id);
    if (el) el.textContent = v;
  };
  if (j.stats) { // v6.2.28 (W1): a payload without stats must not
    // throw here and skip the renders below — the cards keep their
    // last-known numbers instead.
    setStat('stat-keys', (j.stats.active || 0).toLocaleString('en-US'));
    setStat('stat-expiring3', j.stats.expiring_3d || 0);
    setStat('stat-expired', j.stats.expired || 0);
    // v6.1.3: keys connected right now (admin: all 54 servers;
    // reseller: own servers only — the payload is already scoped).
    setStat('stat-online', (j.stats.online || 0).toLocaleString('en-US'));
  }
  // v6.2.34 (W2, item 2): the 60s tick / load callers render once at
  // the end themselves — opts.deferRender skips this internal render
  // so the tick renders exactly once.
  if (!opts || !opts.deferRender) renderServers(); // sections live inside the server list now
  renderSoldKeyBox(); // v6.2.9: the box above the server list
  reassertMsgView(); // v6.2.18 (item 2): stats stay hidden in Messages
}
/* ---- v6.2.25 (W4) ---- */
/* (k) per-user labels: the display name for a server on THIS
   user's dashboard — their own label when set, else the canonical
   server name. The admin dashboard never calls this (it renders
   canonical names from the server payload). */
function serverLabel(s) {
  if (!s || IS_ADMIN) return s ? s.name : '';
  const lab = MY_LABELS.servers ? MY_LABELS.servers[s.id] : null;
  return lab || s.name;
}
function labelForServerId(id, fallback) {
  if (IS_ADMIN) return fallback || '';
  const lab = MY_LABELS.servers ? MY_LABELS.servers[id] : null;
  return lab || fallback || '';
}
function applyMyChannelLabel() {
  const h1 = document.querySelector('.hdr-brand h1');
  if (!h1) return;
  // A reseller's own channel label replaces the header name in
  // THEIR panel only; the admin header is untouched (admins have
  // no channel label — the endpoint only ever returns their own,
  // and the admin never sets one).
  // v6.2.99: WWW viewing SBH — header is SBH's name, not WWW's;
  // back on his own dashboard his own title returns.
  if (VIEW_AS) h1.textContent = 'SBH - NET SHIELD';
  else if (!IS_ADMIN && MY_LABELS.channel) h1.textContent = MY_LABELS.channel;
  else if (CANONICAL_DISPLAY) h1.textContent = CANONICAL_DISPLAY;
  try { fitHeaderTitle(); } catch (e) { /* header fit is best-effort */ }
}
async function loadMyLabelsAndNotes() {
  // v6.2.97 (item 11): WWW's labels/channel name never paint
  // over SBH's dashboard — canonical names + header there.
  if (VIEW_AS) {
    MY_LABELS = {channel: null, servers: {}};
    applyMyChannelLabel();
    return;
  }
  try {
    const j = await api('/api/me/labels');
    if (j.labels) MY_LABELS = j.labels;
  } catch (e) { /* labels stay empty — canonical names render */ }
  applyMyChannelLabel();
}
/* (r) notice bars at the top of the dashboard — every notice the
   caller may see (admin + reseller notices, server-enforced via
   /api/notices). v6.2.27 (item 10): WHITE card, violet stripe +
   "!" badge, violet "<label> notice:" label, message dark bold;
   a second line of the notice text (after the first newline, if
   any) renders muted grey underneath. Same text, same recipients,
   same stacking — presentation only. */
function renderNotice() {
  const el = document.getElementById('khp-notice-box');
  if (!el) return;
  el.innerHTML = (NOTICES || []).filter(n => n && n.text).map(n => {
    const lines = String(n.text).split('\n');
    const main = esc(lines[0]);
    const rest = lines.slice(1).join('\n').trim();
    const sub = rest ? '<span class="khp-notice-line2">' +
      esc(rest).replace(/\n/g, '<br>') + '</span>' : '';
    return '<div class="khp-notice"><span class="khp-notice-badge">!</span>' +
      '<span class="khp-notice-body"><span class="khp-notice-label">' +
      esc(n.posted_by_label || 'KHP') + ' notice:</span> ' + main + sub +
      '</span></div>';
  }).join('');
}
async function loadNotice() {
  try {
    const j = await api('/api/notices');
    NOTICES = j.notices || [];
  } catch (e) { /* notices stay as-is on a failed fetch */ }
  renderNotice();
}
/* v6.2.86: dashboard-top bars — (1) new-version banner, (2)
   unread-message bar. White, black text, red badge (approved
   sample; lime rejected — it blends with the DEC summary tile).
   Version bar stacks above the message bar. Both paint when
   their data arrives; neither blocks the instant dashboard
   paint. The message bar rides the existing 30s unread poll
   (refreshMsgBadge) and disappears once read; the version bar
   disappears once updated (running == latest). */
let TOP_BARS = {version: null, msg: null};
function renderTopBars() {
  const el = document.getElementById('khp-top-bars');
  if (!el) return;
  let html = '';
  if (TOP_BARS.version) {
    html += '<button type="button" class="khp-top-bar" ' +
      'onclick="location.href=\'/settings\'">' +
      '<span class="ktb-icon">↻</span>' +
      '<span class="ktb-text">Version ' + esc(TOP_BARS.version) +
      ' ကို Update တင်ပါ။</span></button>';
  }
  if (TOP_BARS.msg && TOP_BARS.msg.unread > 0) {
    const n = TOP_BARS.msg.unread;
    html += '<button type="button" class="khp-top-bar" ' +
      'onclick="openTopMsg()">' +
      '<span class="ktb-icon">✉</span>' +
      '<span class="ktb-text">' +
      esc(TOP_BARS.msg.sender || '') +
      ' က စာအသစ် ပို့ထားတယ်</span>' +
      '<span class="ktb-badge">' + (n > 99 ? '99+' : n) +
      '</span></button>';
  }
  el.innerHTML = html;
}
async function loadVersionBar() {
  try {
    const j = await api('/api/version/latest');
    TOP_BARS.version = (j && j.update_available && j.latest)
      ? j.latest : null;
  } catch (e) { /* banner stays as-is on a failed fetch */ }
  renderTopBars();
}
async function openTopMsg() {
  const key = TOP_BARS.msg && TOP_BARS.msg.thread_key;
  openMessages();
  if (key) {
    try { await renderMsgThreads(); } catch (e) {}
    openMsgThread(key);
  }
}
/* (q) the amber 90% strip — v6.2.27 (item 9b): moved OFF the
   dashboard into Settings > STATS. Same strip, same tap: tap it
   to see those keys; tap a key to open its server page. Count is
   the TRUE total (the list is capped at 100 rows by the server).
   Rendered into #stats-over90-wrap by renderStatsRows(); on the
   dashboard that element does not exist, so this is a no-op there. */
let OV90_OPEN = false;
function renderOver90Strip() {
  const wrap = document.getElementById('stats-over90-wrap');
  if (!wrap) return;
  if (!IS_ADMIN || !OV_OVER90) { wrap.innerHTML = ''; return; }
  const n = OV_OVER90.count || 0;
  if (!n) { wrap.innerHTML = ''; return; }
  let html = '<button type="button" class="over90-strip" onclick="toggleOver90()">' +
    '<span>Keys over 90% used: <b>' + n + '</b></span><span class="os-chev">›</span></button>';
  if (OV90_OPEN) {
    const keys = OV_OVER90.keys || [];
    html += '<div class="over90-list">' + (keys.length ? keys.map(c =>
      '<div class="over90-row" onclick="location.href=\'/server/' + c.server_id +
      '?key=' + encodeURIComponent(c.name) + '\'">' +
      '<span class="over90-name">' + esc(c.name) + '</span>' +
      '<span class="over90-srv">' + esc(labelForServerId(c.server_id, c.server_name)) + '</span>' +
      '<span class="over90-pct">' + (c.pct || 0) + '%</span></div>').join('') :
      '<div class="muted small" style="padding:8px 2px">List unavailable — count is ' + n + '.</div>') +
      '</div>';
  }
  wrap.innerHTML = html;
}
function toggleOver90() {
  OV90_OPEN = !OV90_OPEN;
  renderOver90Strip();
}
/* v6.2.27 (item 9): the merged TODAY bar + the moved STATS rows.
   - The merged bar (renderAdminDashRows) is ONE Lime #BFFF00 /
     dark #111827 bar (v6.2.30 items 1/2/6/7: lime header, dark body;
     the violet #8B5CF6 bar is gone) holding the day comparison AND
     TODAY'S INCOME: header line 1 is "{DATE} - SUMMARY", line 2 is
     "N keys • M mo • M Ks"; a tap opens BOTH details stacked (the
     date table, then the per-reseller income rows + TOTAL). The
     Resellers online row and the 90% strip no longer live on the
     dashboard — they render in Settings > STATS (renderStatsRows)
     from the same /api/key-overview payload.
   - Collapse state is per device + user (localStorage, default
     collapsed), like the sold-key box. The merged bar is open only
     when BOTH old keys are '0'; the Main Back landing (item 4, W4)
     forces both keys to '1', so it still lands collapsed. The old
     toggleTvyBox / toggleMoneyBox names stay as aliases so existing
     callers keep working. */
function tvyCollapsed() {
  try {
    return localStorage.getItem('khp_tvy_' + BODY_USER + '_collapsed') !== '0';
  } catch (e) { return true; } // default collapsed
}
function moneyCollapsed() {
  try {
    return localStorage.getItem('khp_tmoney_' + BODY_USER + '_collapsed') !== '0';
  } catch (e) { return true; } // default collapsed
}
function todayBarCollapsed() {
  return tvyCollapsed() && moneyCollapsed();
}
function toggleTodayBar() {
  const open = !todayBarCollapsed();
  if (!open) closeAllDashboardSectionsExcept('today');
  else SUMMARY_OWNER = null; // collapsing the bar leaves the drill-in too
  try {
    localStorage.setItem('khp_tvy_' + BODY_USER + '_collapsed', open ? '1' : '0');
    localStorage.setItem('khp_tmoney_' + BODY_USER + '_collapsed', open ? '1' : '0');
  } catch (e) {}
  renderAdminDashRows();
}
function toggleTvyBox() { toggleTodayBar(); }
function toggleMoneyBox() { toggleTodayBar(); }
/* v6.2.29 (W2, items 8 + 11): the merged TODAY'S SUMMARY bar.
   ONE lime bar for EVERY caller — the admin sees every owner, a
   reseller sees ONLY their own sales (the payloads are already
   caller-scoped server-side; a reseller never receives another
   owner's numbers). Collapsed: title only, "{DATE} - SUMMARY" + ▼ —
   no numbers, no money outside. Expanded (main view): the date
   table (viewed date / previous date / Change, columns date |
   keys | mo), one line per owner (name → keys → mo → money,
   justified with equal gaps), the TOTAL green block (dark
   green #166534 fill, bright green #4ADE80 text, with the combined
   "1M x63 • 2M x16 …" breakdown) and the ‹ Dec 3 › day navigation.
   v6.2.30 (W2): lime header #BFFF00 + dark text #111827, dark body
   #111827, owner rows as dark cards #1E293B with gold money, money
   never wraps (nowrap + auto-width money column), no Yesterday
   sub-line under the header, the date table's rows 1–2 values cyan
   #22D3EE and the Change row's per-column arrows up-green /
   down-red / zero-white, TOTAL as a headline row + separate
   #15803D chips, and NO owner row at all for a reseller (item 8 —
   their numbers already live in the header and TOTAL). The TOTAL
   block (id summary-total-block) carries a stable id; the reseller
   tap wiring lives on the reseller box itself
   (openOwnSummaryBuyers), not here.
   Owner-row money in GOLD (#FDE047); main rows white.
   Owner labels: WWW → "WW",
   X → "XX" (SUMMARY_SHORT). Tapping an owner row drills into THAT
   owner's buyers — chronological, FIRST buyer of the day is #1
   (the old SOLD box had it reversed) — with Summary + Last 30 days
   below; the day navigation carries into the drill-in. Tapping a
   buyer row opens that customer's key (goSoldKey, same as the old
   SOLD box). The lime SOLD box (main, channel and TOTAL) is gone:
   renderSoldKeyBox is a no-op and its call sites are removed.
   Past days are fetched ON DEMAND (item 2) — see fetchSummaryDay. */
const SUMMARY_SHORT = {admin: 'KHP', sth28: 'STH', sbh04: 'SBH', www93: 'WW', mk10: 'MK', xxx09: 'XX', mt95: 'MT'};
function summaryShort(owner) { return SUMMARY_SHORT[owner] || (owner || '').toUpperCase(); }
function yangonTodayIso() {
  try { return new Date().toLocaleDateString('en-CA', {timeZone: 'Asia/Yangon'}); }
  catch (e) { return new Date().toISOString().slice(0, 10); }
}
function summaryTodayIso() {
  if (SOLD && SOLD.date) return SOLD.date;
  if (OV_TODAY_MONEY && OV_TODAY_MONEY.date) return OV_TODAY_MONEY.date;
  return yangonTodayIso();
}
/* One day's sold payload for ONE owner: the caller's own `sold`
   for the admin himself / any reseller, sold_by_owner[owner] for
   the other owners (admin only — a reseller's payload has no
   sold_by_owner at all). */
function summaryDayPayloadFor(d, owner) {
  if (!IS_ADMIN) return d.sold;
  if (owner === 'admin') return d.sold;
  return d.soldByOwner ? (d.soldByOwner[owner] || null) : null;
}
function summaryHistoryFor(d, owner) {
  if (!IS_ADMIN) return d.soldHistory;
  if (owner === 'admin') return d.soldHistory;
  const p = d.soldByOwner ? d.soldByOwner[owner] : null;
  return p ? (p.history || null) : null;
}
/* Combined "1M x63 • 2M x16 • 3M x21 • 6M x3" split for the TOTAL
   block — every owner's summary buckets summed (the admin's own
   bucket is `sold`, the others ride sold_by_owner). */
function summaryCombinedSplit(d) {
  const agg = {};
  const add = (summary) => (summary || []).forEach(s => {
    agg[s.months] = (agg[s.months] || 0) + (s.count || 0);
  });
  if (d.sold) add(d.sold.summary);
  if (d.soldByOwner) Object.keys(d.soldByOwner).forEach(o => add(d.soldByOwner[o].summary));
  return Object.keys(agg).sort((a, b) => a - b)
    .map(m => m + 'M x' + agg[m]).join(' • ');
}
function summaryDataFromPayload(p, viewIso) {
  // p: {sold, sold_by_owner, today_money, today_vs_yesterday,
  //     sold_history, day_money_by_owner, day_money_total}
  const d = {date: viewIso, hasData: false, isToday: viewIso === summaryTodayIso(),
    tvyToday: 0, tvyYesterday: 0, tvyMonthsToday: null, tvyMonthsYesterday: null,
    rows: [], totalKeys: 0, totalMonths: 0,
    totalMoney: null, breakdown: '', sold: p.sold || null,
    soldByOwner: p.sold_by_owner || null, soldHistory: p.sold_history || null};
  if (!p.sold && !p.today_money && !p.sold_by_owner && !p.today_vs_yesterday) return d;
  d.hasData = true;
  if (p.today_money && p.today_money.rows) {
    const m = p.today_money;
    let rows = m.rows.slice();
    if (!IS_ADMIN) {
      rows = rows.filter(r => r.owner === effectiveOwner());
      if (!rows.length && m.rows.length === 1) rows = m.rows.slice();
    }
    d.rows = rows.map(r => ({owner: r.owner, short: summaryShort(r.owner),
      keys: r.keys || 0, months: r.months || 0,
      money: (typeof r.money === 'number') ? r.money : null}));
    // Totals fall back to the row sums when the (slim) payload
    // omits them — the bar must never show 0 while rows show sales.
    d.totalKeys = m.total_keys || d.rows.reduce((t, r) => t + r.keys, 0);
    d.totalMonths = m.total_months || d.rows.reduce((t, r) => t + r.months, 0);
    d.totalMoney = (typeof m.total_money === 'number') ? m.total_money
      : (d.rows.some(r => r.money !== null)
        ? d.rows.reduce((t, r) => t + (r.money || 0), 0) : null);
  }
  if (!d.rows.length) {
    // No money payload — the current backend only sends today_money
    // to the admin, so a reseller's rows come from their own sold
    // payload instead: keys + months are exact, money stays null
    // (never a guessed number) until the backend sends it.
    // v6.2.33 (W2, item 2): the backend DOES send past-day money
    // to the admin now — day_money_by_owner / day_money_total on
    // the ?day= response (W1, item 1) — so the rows below take
    // their money from it (see the block after the totals).
    const owners = [];
    if (!IS_ADMIN) owners.push(effectiveOwner());
    else {
      TOTAL_SOLD_ORDER.forEach(o => owners.push(o));
      if (d.soldByOwner) Object.keys(d.soldByOwner).forEach(o => {
        if (owners.indexOf(o) < 0) owners.push(o);
      });
    }
    d.rows = owners.map(o => {
      const pay = summaryDayPayloadFor(d, o);
      return {owner: o, short: summaryShort(o), keys: pay ? (pay.total || 0) : 0,
        months: soldMonthsOf(pay ? (pay.summary || []) : []), money: null};
    });
    d.totalKeys = d.rows.reduce((t, r) => t + r.keys, 0);
    d.totalMonths = d.rows.reduce((t, r) => t + r.months, 0);
    d.totalMoney = null;
    // v6.2.33 (W2, item 2): past-day money for the ADMIN — the
    // ?day= response carries day_money_by_owner / day_money_total
    // (W1, item 1); each owner row takes its own owner's money,
    // the TOTAL takes day_money_total. A reseller's ?day=
    // response never carries these fields, so the reseller path
    // is untouched (money stays null here; the reseller box reads
    // day_money instead). Absent (an old cached response) or a
    // missing owner -> null, never a guessed number; 0 is a real
    // value — a no-sales day shows "0 Ks", never blank.
    if (p.day_money_by_owner && typeof p.day_money_by_owner === 'object') {
      d.rows.forEach(r => {
        const m = p.day_money_by_owner[r.owner];
        if (typeof m === 'number') r.money = m;
      });
      d.totalMoney = (typeof p.day_money_total === 'number') ? p.day_money_total
        : (d.rows.some(r => r.money !== null)
          ? d.rows.reduce((t, r) => t + (r.money || 0), 0) : null);
    }
  }
  if (p.today_vs_yesterday) {
    d.tvyToday = p.today_vs_yesterday.today || 0;
    d.tvyYesterday = p.today_vs_yesterday.yesterday || 0;
    // v6.2.37 (W2, item 2): previous-day months ride the tvy
    // object (W1, item 1) — a number when present, null when the
    // payload predates it (old cached response / snapshot).
    if (typeof p.today_vs_yesterday.today_months === 'number')
      d.tvyMonthsToday = p.today_vs_yesterday.today_months;
    if (typeof p.today_vs_yesterday.yesterday_months === 'number')
      d.tvyMonthsYesterday = p.today_vs_yesterday.yesterday_months;
  } else {
    // No comparison in the payload (on-demand past day): today is
    // the viewed day's total, yesterday is the previous day in the
    // history when it is known.
    d.tvyToday = d.totalKeys;
    const prev = soldShiftDay(viewIso, -1);
    const hist = d.soldHistory ? (d.soldHistory.days || []) : [];
    const pd = hist.find(x => x.date === prev);
    d.tvyYesterday = pd ? (pd.total || 0) : 0;
  }
  // v6.2.37 (W2, item 2): months fallback for payloads without
  // tvy months (old cached responses / restored snapshots).
  // Viewed-day months = this day's own totalMonths; previous-day
  // months = the history entry for the previous date — an index
  // row carries `months` directly, a full day payload carries it
  // via its summary buckets. Absent -> null, never a guess.
  if (d.tvyMonthsToday === null) d.tvyMonthsToday = d.totalMonths;
  if (d.tvyMonthsYesterday === null) {
    const prev = soldShiftDay(viewIso, -1);
    const hist = d.soldHistory || {};
    const dayEnt = (hist.days || []).find(x => x.date === prev);
    const idxEnt = (hist.index || []).find(x => x.date === prev);
    if (dayEnt && typeof dayEnt.months === 'number') d.tvyMonthsYesterday = dayEnt.months;
    else if (dayEnt && dayEnt.summary) d.tvyMonthsYesterday = soldMonthsOf(dayEnt.summary);
    else if (idxEnt && typeof idxEnt.months === 'number') d.tvyMonthsYesterday = idxEnt.months;
    else d.tvyMonthsYesterday = null;
  }
  d.breakdown = summaryCombinedSplit(d);
  return d;
}
function summaryData(viewIso) {
  const todayIso = summaryTodayIso();
  if (viewIso === todayIso) {
    return summaryDataFromPayload({sold: SOLD, sold_by_owner: SOLD_BY_OWNER,
      today_money: OV_TODAY_MONEY, today_vs_yesterday: OV_TVY,
      sold_history: SOLD_HIST}, viewIso);
  }
  const c = SUMMARY_DAY_CACHE[viewIso];
  if (!c) {
    return {date: viewIso, hasData: false, isToday: false, loading: SUMMARY_DAY_LOADING === viewIso,
      tvyToday: 0, tvyYesterday: 0, tvyMonthsToday: null, tvyMonthsYesterday: null,
      rows: [], totalKeys: 0, totalMonths: 0,
      totalMoney: null, breakdown: '', sold: null, soldByOwner: null, soldHistory: null};
  }
  return summaryDataFromPayload(c, viewIso);
}
/* v6.2.32 (W2, item 3): the sales history starts on 2026-11-28 —
   no day before it exists (SPEC-v6232). Every sales day-nav
   clamps its earliest day to this floor, so the ‹ arrow can never
   reach Nov 27 or earlier. The 30-day sliding window still
   applies on top: once Nov 28 falls out of it, the sliding
   earliest (today − 29d) takes over. No new UI, no new text —
   the existing disabled-arrow behaviour is reused. */
const SOLD_HISTORY_START = '2026-11-28';
function soldHistoryEarliest(todayIso) {
  const sliding = soldShiftDay(todayIso, -29);
  return sliding > SOLD_HISTORY_START ? sliding : SOLD_HISTORY_START;
}
function summaryDayNavState(viewIso) {
  // v6.2.38 (item B2): shared by summaryDayNavHtml and the drill-in
  // TOTAL box's day nav — one place decides the boundaries, so the
  // two navs can never disagree.
  const todayIso = summaryTodayIso();
  const earliest = soldHistoryEarliest(todayIso);
  return {
    canPrev: !!viewIso && viewIso > earliest,
    canNext: !!viewIso && !!todayIso && viewIso < todayIso,
  };
}
function summaryDayNavHtml(viewIso) {
  const state = summaryDayNavState(viewIso);
  const canPrev = state.canPrev, canNext = state.canNext;
  return '<div class="summary-daynav">' +
    '<button type="button" class="summary-nav' + (canPrev ? '' : ' off') +
    '" onclick="viewSummaryDate(soldShiftDay(\'' + viewIso + '\', -1), event)" aria-label="Previous day">‹</button>' +
    '<span class="summary-daynav-date">' + esc(fmtSoldDate(viewIso)) + '</span>' +
    '<button type="button" class="summary-nav' + (canNext ? '' : ' off') +
    '" onclick="viewSummaryDate(soldShiftDay(\'' + viewIso + '\', 1), event)" aria-label="Next day">›</button></div>';
}
/* v6.2.42: per-owner mo Change for the summary rows — the viewed
   day's mo minus the previous day's mo, per owner, read off the MAIN
   payload's slim history index ({date, total, months} per day, 30
   days): the admin's own index is SOLD_HIST.index, each reseller's
   is SOLD_BY_OWNER[owner].history.index. Works for ANY viewed day
   (the index covers the 30 days ending today, so a past day's
   previous day is in it too) — no second fetch, never live data
   for a past day. Null when the previous day is outside the history
   (e.g. the 2026-11-28 floor day) — the row renders "—", never a
   guessed number. */
function summaryOwnerPrevMonths(owner, viewIso) {
  const prevIso = soldShiftDay(viewIso, -1);
  let idx = null;
  if (owner === 'admin') idx = (SOLD_HIST && SOLD_HIST.index) || null;
  else {
    const p = SOLD_BY_OWNER ? SOLD_BY_OWNER[owner] : null;
    idx = (p && p.history && p.history.index) || null;
    // v6.2.43: a reseller caller's main payload has sold_by_owner
    // null (their own box is already their `sold`), so the
    // per-owner index above never exists for them — their own
    // history IS SOLD_HIST (same slim {date, total, months} shape,
    // same frozen sold data), so fall back to it. Only for the
    // caller themself (BODY_USER); another owner's months are never
    // read off the caller's history. Admin path untouched: the
    // admin's SOLD_BY_OWNER is populated, and 'admin' takes the
    // first branch above.
    if (!idx && owner === effectiveOwner()) idx = (SOLD_HIST && SOLD_HIST.index) || null;
  }
  if (!idx) return null;
  const ent = idx.find(x => x.date === prevIso);
  return (ent && typeof ent.months === 'number') ? ent.months : null;
}
function summaryMainHtml(data, viewIso, isToday) {
  const fmtKs = n => (n || 0).toLocaleString('en-US') + ' Ks';
  // v6.2.37 (W2, item 3): the Today / Yesterday / Change tvy rows
  // are gone — ONE date table instead: viewed date / previous date
  // / Change, columns date | keys | mo. Rows 1–2 values cyan; the
  // Change row gives EACH column its own arrow + sign + colour
  // (the two deltas can differ in sign); a null mo value renders
  // the mo delta as "—", never a guessed number. The old
  // id="summary-today-row" hook and the reseller ownTap branch are
  // gone with the tvy rows — summaryMainHtml is admin-only (the
  // reseller path never calls it; the reseller box wires its own
  // tap via openOwnSummaryBuyers), so nothing else referenced them.
  const prevIso = soldShiftDay(viewIso, -1);
  const changeCell = (delta, unit) => {
    if (delta === null || delta === undefined)
      return '<span class="tvy-change-zero">—</span>';
    if (delta > 0) return '<span class="tvy-change-up">▲ +' + delta + ' ' + unit + '</span>';
    if (delta < 0) return '<span class="tvy-change-down">▼ ' + delta + ' ' + unit + '</span>';
    return '<span class="tvy-change-zero">— 0 ' + unit + '</span>';
  };
  const moCell = v => (v === null || v === undefined)
    ? '<span class="summary-date-mo">—</span>'
    : '<span class="summary-date-mo">' + v + ' mo</span>';
  const keysDelta = data.tvyToday - data.tvyYesterday;
  const moDelta = (data.tvyMonthsToday === null || data.tvyMonthsToday === undefined ||
    data.tvyMonthsYesterday === null || data.tvyMonthsYesterday === undefined)
    ? null : data.tvyMonthsToday - data.tvyMonthsYesterday;
  // v6.2.38 (item D2): the "Change" label takes the colour of its
  // values — keys delta decides; if keys is 0, mo decides; both 0
  // (or mo unknown) -> zero (white, as now).
  const changeSign = keysDelta > 0 || (keysDelta === 0 && moDelta !== null && moDelta > 0) ? 1
    : (keysDelta < 0 || (keysDelta === 0 && moDelta !== null && moDelta < 0) ? -1 : 0);
  const changeLabelCls = changeSign > 0 ? 'tvy-change-up'
    : (changeSign < 0 ? 'tvy-change-down' : 'tvy-change-zero');
  let h = '<div class="summary-date-table">' +
    '<div class="summary-date-row"><span class="summary-date-label">' + esc(fmtSoldDate(viewIso).toUpperCase()) + '</span>' +
    '<span class="summary-date-keys">' + data.tvyToday + ' keys</span>' +
    moCell(data.tvyMonthsToday) + '</div>' +
    '<div class="summary-date-row"><span class="summary-date-label">' + esc(fmtSoldDate(prevIso).toUpperCase()) + '</span>' +
    '<span class="summary-date-keys">' + data.tvyYesterday + ' keys</span>' +
    moCell(data.tvyMonthsYesterday) + '</div>' +
    '<div class="summary-date-row"><span class="summary-date-label ' + changeLabelCls + '">Change</span>' +
    changeCell(keysDelta, 'keys') + changeCell(moDelta, 'mo') + '</div></div>';
  // v6.2.30 (item 8): a reseller sees ONLY their own sales, so the
  // single owner row is removed — header + tvy rows + TOTAL + day
  // nav only. Admin keeps every owner row, tap → drill-in.
  // v6.2.42: mo Change at each row's right edge — same line as the
  // money, right-aligned in its own fixed track (CSS .summary-change),
  // mo ONLY, never keys. Up green / down red reuse the date table's
  // .tvy-change-*; zero is grey "±0", unknown (no previous day in
  // the history) is grey "—". Keys/mo stay white, money stays gold.
  if (IS_ADMIN) {
    h += '<div class="summary-rows">' + data.rows.map(r => {
      const prevMo = summaryOwnerPrevMonths(r.owner, viewIso);
      const delta = (prevMo === null || prevMo === undefined) ? null : r.months - prevMo;
      const chg = delta === null ? '<span class="summary-change summary-change-zero">—</span>'
        : delta > 0 ? '<span class="summary-change tvy-change-up">▲ +' + delta + '</span>'
        : delta < 0 ? '<span class="summary-change tvy-change-down">▼ ' + delta + '</span>'
        : '<span class="summary-change summary-change-zero">±0</span>';
      return '<div class="summary-row" onclick="openSummaryOwner(\'' + esc(r.owner).replace(/'/g, "\\'") + '\', event)">' +
      '<span class="summary-name">' + esc(r.short) + '</span>' +
      '<span class="summary-keys">' + r.keys + ' keys</span>' +
      '<span class="summary-mo">' + r.months + ' mo</span>' +
      '<span class="summary-money">' + (r.money !== null ? fmtKs(r.money) : '') + '</span>' +
      chg + '</div>';
    }).join('') + '</div>';
  }
  // v6.2.30 (item 3): TOTAL headline row (TOTAL + "N keys • N mo",
  // white) + the breakdown as separate chips, split on '•'. Zero
  // chips when the breakdown is empty — never an empty pill row.
  // id summary-total-block: stable hook (kept from v6.2.30).
  // v6.2.38 (item D1): the green block's label is the viewed DATE
  // ("DEC 4"), not the word TOTAL — same class, same box, same
  // "N keys • N mo" + chips.
  const chips = (data.breakdown || '').split('•').map(s => s.trim()).filter(s => s);
  h += '<div id="summary-total-block" class="summary-total">' +
    '<div class="summary-total-head"><span class="summary-total-title">' + esc(fmtSoldDate(viewIso).toUpperCase()) + '</span>' +
    '<span class="summary-total-keys">' + data.totalKeys + ' keys • ' + data.totalMonths + ' mo</span></div>' +
    (chips.length ? '<div class="summary-total-chips">' +
      chips.map(c => '<span class="summary-total-chip">' + esc(c) + '</span>').join('') + '</div>' : '') + '</div>';
  h += summaryDayNavHtml(viewIso);
  return h;
}
function summaryBuyerRowHtml(b, i, viewIso) {
  // Time = the KEY's created time (created_at, epoch seconds).
  const t = b.created_at ? fmtTime(b.created_at) : '';
  let cls = 'summary-buyer', extra = '';
  if (b.server_id && b.key) {
    cls += ' tappable';
    extra = ' onclick="goSoldKey(' + b.server_id + ', \'' +
      esc(b.key).replace(/'/g, "\\'") + '\', event)"';
  }
  let html = '<div class="' + cls + '"' + extra + '><span class="summary-num">' + (i + 1) + '.</span>' +
    '<span class="summary-buyer-name">' + esc(b.name) + '</span>' +
    '<span class="summary-buyer-time">' + esc(t) + '</span>' +
    '<span class="summary-buyer-dur">' + b.months + 'M</span>' +
    '<span class="summary-buyer-country">' + esc(countryCode(b.country)) + '</span>' +
    '<span class="sold-chev">›</span></div>';
  /* v6.2.70: missed-payment note — the sale's payment date is an
     earlier day than the issue day (viewIso): "Dec 10 ငွေလွှဲ —
     Dec 11 ကီးထုတ်". A same-day payment never gets a note. */
  if (b.paid_date && viewIso && b.paid_date < viewIso) {
    html += '<div class="summary-buyer-note">' + esc(fmtShortDate(b.paid_date)) + ' ငွေလွှဲ — ' + esc(fmtShortDate(viewIso)) + ' ကီးထုတ်</div>';
  }
  return html;
}
/* v6.2.30 (W3, item 4): the drill-in TOTAL chips — the owner's own
   per-month buckets (ascending), one pill each ("1M x9"). Empty
   breakdown renders NO chips row at all (never an empty pill row).
   v6.2.35 (item 3): each chip shows the multiplication —
   "1M x19 = 19" (plan x count = months). With 4+ buckets the
   container also carries `chips-many` so the CSS can shrink the
   chip font instead of wrapping to a second row. */
function summaryOwnerChipsHtml(summary) {
  const list = (summary || []).slice().sort((a, b) => (a.months || 0) - (b.months || 0));
  const chips = list
    .map(s => '<span class="summary-drill-chip">' + s.months + 'M x' + (s.count || 0) + ' = ' + ((s.months || 0) * (s.count || 0)) + '</span>').join('');
  return chips ? '<div class="summary-drill-chips' + (list.length >= 4 ? ' chips-many' : '') + '">' + chips + '</div>' : '';
}
function summaryDrillInHtml(data, viewIso, isToday) {
  const owner = SUMMARY_OWNER;
  const pay = summaryDayPayloadFor(data, owner);
  const buyers = pay ? (pay.buyers || []) : [];
  // Chronological: the FIRST buyer of the day is #1, the LATEST
  // buyer is the LAST number. The backend ships buyers newest-first,
  // so sort by created time ascending before numbering (the old SOLD
  // box numbered the reversed list, latest = #1 — wrong).
  const chrono = buyers.slice().sort((a, b) => (a.created_at || 0) - (b.created_at || 0));
  const summary = pay ? (pay.summary || []) : [];
  const total = pay ? (pay.total || 0) : 0;
  const mo = soldMonthsOf(summary);
  // v6.2.38 (item B1): the lime "Today's buyers" header box is GONE
  // — no head strip at all. The back action lives in the TOTAL box
  // below (the "< Back" pill); the day nav lives there too.
  const fmtKs = n => (n || 0).toLocaleString('en-US') + ' Ks';
  // v6.2.35 (item 3): TOTAL + buyers are ONE continuous card —
  // the wrapper opens here and closes after the buyers / "+ more"
  // line (or the empty state) below. Last 30 days + day nav stay
  // OUTSIDE the card, unchanged.
  // v6.2.38 (item B2): the TOTAL box head is the day nav (top-left,
  // GOLD) + the day's "N keys • M mo" (top-right, white) — the word
  // TOTAL is gone. Below the nav: the "< Back" pill (lime) + the
  // money (gold, right) on one row. Chips below, unchanged.
  const navState = summaryDayNavState(viewIso);
  const drillNavBtn = (dir, off) =>
    '<button type="button" class="summary-drill-navbtn' + (off ? ' off' : '') +
    '" onclick="viewSummaryDate(soldShiftDay(\'' + viewIso + '\', ' + dir + '), event)" aria-label="' +
    (dir < 0 ? 'Previous day' : 'Next day') + '">' + (dir < 0 ? '‹' : '›') + '</button>';
  // v6.2.61 (item 5): for a RESELLER, the day's "N keys • M mo"
  // (top-right) and the Ks money (Back row, right) are tap
  // targets that behave exactly like "< Back" (closeSummaryOwner)
  // — wherever the reseller taps in the circled area, it goes
  // back. Admin's own drill-in is UNCHANGED (no handler, no
  // pointer cursor); the renderer is shared, so the handlers are
  // scoped with !IS_ADMIN.
  const drillTappable = !IS_ADMIN
    ? ' onclick="closeSummaryOwner(event)" aria-label="Back to summary"' : '';
  let h = '<div class="summary-drill-card"><div class="summary-drill-total"><div class="summary-drill-total-head">' +
    '<span class="summary-drill-daynav">' + drillNavBtn(-1, !navState.canPrev) +
    '<span class="summary-drill-daynav-date">' + esc(fmtSoldDate(viewIso).toUpperCase()) + '</span>' +
    drillNavBtn(1, !navState.canNext) + '</span>' +
    '<span class="summary-drill-total-nums' + (!IS_ADMIN ? ' tappable' : '') + '"' + drillTappable + '>' + total + ' keys • ' + mo + ' mo</span></div>';
  // Money — SAME sources and conditions as v6.2.31/33, only
  // repositioned onto the Back row: a RESELLER's drill-in shows
  // their money (today: data.totalMoney off the today_money single
  // row; a past day: the ?day= response's `day_money` field, a
  // number or an object carrying total_money / money — null = no
  // source yet, the money is omitted, never a guessed number; a
  // no-history day carries day_money 0 -> "0 Ks", never blank).
  // Admin on a PAST day shows the DRILLED OWNER's day money
  // (from day_money_by_owner, already on data.rows — never the
  // all-owner total). Admin on TODAY: no money, unchanged.
  let drillMoney = null;
  if (!IS_ADMIN) {
    if (!isToday) {
      const c = SUMMARY_DAY_CACHE[viewIso];
      const dm = c ? c.day_money : undefined;
      if (typeof dm === 'number') drillMoney = dm;
      else if (dm && typeof dm === 'object') {
        if (typeof dm.total_money === 'number') drillMoney = dm.total_money;
        else if (typeof dm.money === 'number') drillMoney = dm.money;
        else if (typeof dm.total === 'number') drillMoney = dm.total;
      }
    }
    if (drillMoney === null || drillMoney === undefined) drillMoney = data.totalMoney;
  }
  if (IS_ADMIN && !isToday) {
    const row = (data.rows || []).find(r => r.owner === owner);
    drillMoney = row ? row.money : null;
  }
  // v6.2.47 (item 2): the EMPTY MIDDLE of the Back row — between
  // the "< Back" pill and the money — is its own tap target that
  // behaves exactly like "< Back" (closeSummaryOwner). The pill
  // and the money keep their own spots and behaviour; the middle
  // span (flex: 1) absorbs the free space, so the row's layout is
  // identical — only the empty area becomes tappable. Applies to
  // both the admin and the reseller drill-in (same renderer).
  h += '<div class="summary-drill-backrow">' +
    '<button type="button" class="summary-drill-backpill" onclick="closeSummaryOwner(event)" aria-label="Back to summary">‹ Back</button>' +
    '<span class="summary-drill-backmid" onclick="closeSummaryOwner(event)" aria-label="Back to summary"></span>' +
    (drillMoney !== null && drillMoney !== undefined
      ? '<span class="summary-drill-money' + (!IS_ADMIN ? ' tappable' : '') + '"' + drillTappable + '>' + fmtKs(drillMoney) + '</span>' : '') +
    '</div>';
  h += summaryOwnerChipsHtml(summary) + '</div>';
  if (!buyers.length) {
    h += '<div class="summary-empty">' + (isToday ? 'Nothing sold yet today.'
      : 'Nothing sold on ' + fmtSoldDate(viewIso) + '.') + '</div>';
  } else {
    h += '<div class="summary-buyers">' + chrono.map((b, i) => summaryBuyerRowHtml(b, i, viewIso)).join('') + '</div>' +
      (total > buyers.length
        ? '<div class="sold-more">+ ' + (total - buyers.length) + ' more buyers ' +
          (isToday ? 'today' : 'on ' + fmtSoldDate(viewIso)) + '</div>'
        : '');
  }
  h += '</div>'; // v6.2.35 (item 3): close .summary-drill-card
  // Summary — the same block as the old SOLD box detail. ADMIN ONLY
  // in v6.2.31 (W3, item 4): the reseller drill-in follows the
  // sample — TOTAL already carries keys/mo + chips — so the
  // per-month Summary rows below the buyers are dropped for
  // resellers. Admin keeps the block exactly as in v6.2.30.
  if (IS_ADMIN) {
    h += '<div class="sold-divider summary-divider"></div>' +
      '<div class="sold-label summary-label">Summary</div>';
    h += summary.map(s => '<div class="tvy-detail-row"><span>' + s.months + 'M key</span><span>' +
      s.count + ' key' + (s.count === 1 ? '' : 's') + '</span></div>').join('');
    h += '<div class="tvy-detail-row"><span>Total Keys</span><span>' + total +
      ' key' + (total === 1 ? '' : 's') + '</span></div>' +
      '<div class="tvy-detail-row"><span>Total Months</span><span>' + mo + ' mo</span></div>';
  }
  // Last 30 days — tap a day to view it (drill-in stays open).
  const hist = summaryHistoryFor(data, owner);
  // v6.2.31 (W3, item 4): the slim payload's `days` holds today only;
  // its `index` IS the Last-30-days list (see the ?day= contract in
  // app.py). A reseller's drill-in reads the index when `days`
  // carries no past day, so Dec 2 — 41 keys shows live, as in the
  // sample. Admin keeps the v6.2.30 days-only list, unchanged.
  let days = hist ? (hist.days || []) : [];
  if (!IS_ADMIN && hist && hist.index &&
      days.filter(dy => dy.date !== viewIso).length === 0) days = hist.index;
  const total30 = hist ? (hist.total30 || 0) : 0;
  if (days.length) {
    h += '<div class="sold-divider summary-divider"></div>' +
      '<div class="sold-label summary-label">Last 30 days</div>' +
      days.map(dy => '<div class="summary-day' +
        (dy.date === viewIso ? ' is-viewing' : '') +
        '" onclick="viewSummaryDate(\'' + dy.date + '\', event)">' +
        '<span>' + fmtSoldDate(dy.date) + '</span><span>' + dy.total +
        ' key' + (dy.total === 1 ? '' : 's') + '</span></div>').join('') +
      '<div class="tvy-detail-row"><span>30 days total</span><span>' + total30 +
      ' key' + (total30 === 1 ? '' : 's') + '</span></div>';
  }
  h += summaryDayNavHtml(viewIso);
  return h;
}
/* v6.2.30 (W3, item 9): reseller Today / TOTAL tap — opens the
   reseller's OWN buyers drill-in (their own owner, BODY_USER, only;
   a reseller's payload carries no other owner's numbers at all).
   Admin: does nothing — admin Today tap stays unwired (unchanged). */
function openOwnSummaryBuyers(ev) {
  if (IS_ADMIN) return;
  openSummaryOwner(effectiveOwner(), ev);
}

function openSummaryOwner(owner, ev) {
  if (ev) ev.stopPropagation();
  SUMMARY_OWNER = owner;
  try { persistTabCache(); } catch (e) {}
  renderAdminDashRows();
}
function closeSummaryOwner(ev) {
  if (ev) ev.stopPropagation();
  SUMMARY_OWNER = null;
  try { persistTabCache(); } catch (e) {}
  renderAdminDashRows();
}
function viewSummaryDate(iso, ev) {
  // Jump the merged bar to one day — clamped to the last 30 days
  // and never past today. A past day is fetched on demand (item 2);
  // today always comes from the live overview state, never a fetch.
  if (ev) ev.stopPropagation();
  const todayIso = summaryTodayIso();
  if (!iso || !todayIso) return;
  const earliest = soldHistoryEarliest(todayIso);
  if (iso < earliest) iso = earliest;
  if (iso > todayIso) iso = todayIso;
  const prevIso = SUMMARY_DATE || todayIso;
  SUMMARY_DATE = (iso === todayIso) ? null : iso;
  try { persistTabCache(); } catch (e) {}
  renderAdminDashRows();
  if (iso !== todayIso && iso !== prevIso && !SUMMARY_DAY_CACHE[iso]) fetchSummaryDay(iso);
}
/* v6.2.29 (W2, item 2) — ON-DEMAND DAY FETCH CONTRACT:
   GET /api/key-overview?day=YYYY-MM-DD returns that ONE day's sold
   payload for the caller (same shape as the main overview's
   day-scoped fields, caller-scoped exactly like the main payload):
     {ok: true, date: "2026-12-02",
      sold: {date, buyers: [{name, months, country, server, server_id,
             key, created_at}], summary: [{months, count}], total},
      sold_by_owner: {owner: {owner, display, date, buyers, summary,
             total, history: {days, total30}}} | null (admin only),
      today_money: {date, rows: [{owner, short, display, keys, months,
             money}], total_keys, total_months, total_money} | null,
      day_money: {date, money} | null — v6.2.31 (W1, item 5): the
             VIEWED day's money total for the CALLER (reseller =
             own sales only, same price rule as today_money).
             Admin responses do NOT carry it. The reseller SOLD
             box reads exactly this field for past days; today
             still uses today_money.
      day_money_by_owner: {owner: money} + day_money_total: money
             — v6.2.33 (W1, item 1): the same day's money for the
             ADMIN caller, per owner + the all-owner total, off
             the same day payloads the view renders. A pre-floor
             day carries neither field. The admin bar + drill-in
             read exactly these fields for past days (W2, items
             2 + 3); today still uses today_money.
      today_vs_yesterday: {today, yesterday}   (relative to the
             requested day: today = that day's count, yesterday =
             the day before's count),
      sold_history: {days: [{date, buyers, summary, total}], total30}}
   A response without today_money / today_vs_yesterday still renders
   (keys + months from the sold payloads; the Yesterday/Change rows
   fall back to the history). A failed fetch toasts and leaves the
   bar on the day it was already showing. */
async function fetchSummaryDay(iso) {
  if (SUMMARY_DAY_CACHE[iso] || SUMMARY_DAY_LOADING === iso) return;
  SUMMARY_DAY_LOADING = iso;
  renderAdminDashRows(); // shows the "Loading…" state for that day
  try {
    const j = await api('/api/key-overview?day=' + encodeURIComponent(iso));
    SUMMARY_DAY_CACHE[iso] = {
      sold: j.sold || j.day || null,
      sold_by_owner: j.sold_by_owner || null,
      today_money: j.today_money || j.money || null,
      // v6.2.31 (W2, item 5): the viewed day's money for the
      // caller — read by resellerSoldMoney for past days. Stored
      // verbatim (number, or {total_money} / {money} object);
      // absent (W1 not landed yet) means null, never a guess.
      day_money: (j.day_money !== undefined ? j.day_money : null),
      // v6.2.33 (W2, item 2): past-day money for the ADMIN —
      // read by summaryDataFromPayload (bar) + summaryDrillInHtml
      // (drill-in). Stored verbatim from the same ?day= response;
      // absent (an old cached response) means null, never a guess.
      day_money_by_owner: (j.day_money_by_owner !== undefined ? j.day_money_by_owner : null),
      day_money_total: (j.day_money_total !== undefined ? j.day_money_total : null),
      today_vs_yesterday: j.today_vs_yesterday || null,
      sold_history: j.sold_history || null};
  } catch (e) {
    toast('Could not load ' + fmtSoldDate(iso) + ': ' + e.message);
  }
  SUMMARY_DAY_LOADING = null;
  renderAdminDashRows();
}
/* v6.2.31 (W2, items 1-3): the RESELLER SOLD box — ONE compact
   lime box, old v6.2.28 SOLD style, REPLACING the merged Summary
   bar for resellers only. Admin never reaches this code (see the
   branch at the top of renderAdminDashRows): the admin bar,
   summaryMainHtml and summaryDrillInHtml are untouched.
   Box (v6.2.35, item 2): row 1 = "{DATE} - SUMMARY" title + keys
   dark pill + months green pill; row 2 = money (left) + ‹ › day
   nav (right, each arrow under its own pill). NO date line, NO
   Yesterday row, NO Change row, NO TOTAL chips block, NO owner row.
   Tap the box (not the nav arrows) opens the reseller's OWN
   buyers drill-in via the existing openOwnSummaryBuyers entry
   point — no second entry point is invented. Day nav flips days
   in the SAME box via viewSummaryDate (clamped, never past today).
   Money: today comes from the existing today_money single row
   (data.totalMoney); a past day comes from the ?day= response's
   `day_money` field (W1, item 5) — number, or an object carrying
   total_money / money. Until W1 lands, a past day has no money
   source, so the money line is omitted rather than guessed. */
function resellerSoldMoney(data, viewIso) {
  if (!viewIso || viewIso === summaryTodayIso()) return data.totalMoney;
  const c = SUMMARY_DAY_CACHE[viewIso];
  if (c && c.day_money !== undefined && c.day_money !== null) {
    const dm = c.day_money;
    if (typeof dm === 'number') return dm;
    if (typeof dm === 'object') {
      if (typeof dm.total_money === 'number') return dm.total_money;
      if (typeof dm.money === 'number') return dm.money;
      if (typeof dm.total === 'number') return dm.total;
    }
  }
  // Fallback: a ?day= payload whose today_money is scoped to the
  // viewed day (the v6.2.30 shape) already lands in totalMoney.
  return data.totalMoney;
}
function resellerSoldNavHtml(viewIso) {
  // v6.2.35 (item 2): the two arrows are returned BARE (no wrapper
  // span) — resellerSoldBoxHtml emits them as direct grid children
  // of the box, after the money span, so each arrow sits under its
  // own pill. viewSummaryDate stopPropagation is kept: tapping an
  // arrow must NOT open the buyers drill-in.
  const todayIso = summaryTodayIso();
  const earliest = soldHistoryEarliest(todayIso);
  const canPrev = !!viewIso && viewIso > earliest;
  const canNext = !!viewIso && !!todayIso && viewIso < todayIso;
  const prev = canPrev
    ? '<button type="button" class="reseller-sold-arrow" onclick="viewSummaryDate(soldShiftDay(\'' + viewIso + '\', -1), event)" aria-label="Previous day">‹</button>'
    : '<button type="button" class="reseller-sold-arrow off" disabled aria-label="Previous day">‹</button>';
  const next = canNext
    ? '<button type="button" class="reseller-sold-arrow" onclick="viewSummaryDate(soldShiftDay(\'' + viewIso + '\', 1), event)" aria-label="Next day">›</button>'
    : '<button type="button" class="reseller-sold-arrow off" disabled aria-label="Next day">›</button>';
  return prev + next;
}
function alignResellerSoldChange() {
  // v6.2.44: the reseller's OWN mo change sits with its RIGHT edge on
  // the title TEXT's right edge — the back of the Y in "DEC 5 -
  // SUMMARY" ("Y ရဲ့ ဖင် နဲ့ညီနေရမယ်"). Measured from the RENDERED
  // title every time — never a hardcoded pixel: the title length
  // varies by date ("DEC 5" vs "DEC 12") and the day-nav flips it.
  // The title box hugs its text (CSS justify-self: start on
  // .reseller-sold-title), but the edges are measured on the TEXT
  // itself (Range over the text node): a grid item's box can be
  // wider than its text (the money track) or narrower (money text
  // painting past its track) — both lie, the ink never does. The
  // change is shifted with translateX (layout untouched, vertical
  // centring on the money row automatic; no rounding — a fractional
  // shift keeps the edge exact). If the shifted change would come
  // within 8px of the money text, the 8px gap wins over exact
  // alignment — money and change never overlap or touch (only
  // triggers on very long-money days, e.g. STH Dec 4 "275,000 Ks"
  // at 360px, where exact alignment is geometrically impossible).
  // The transform is reset before measuring so a stale shift never
  // pollutes the next reading. Guards: loading shells and the
  // drill-in state have no change element — return silently.
  function textRight(el) {
    try {
      const r = document.createRange();
      r.selectNodeContents(el);
      return r.getBoundingClientRect().right;
    } catch (e) { return el.getBoundingClientRect().right; }
  }
  const box = document.getElementById('reseller-sold-box');
  if (!box) return;
  const title = box.querySelector('.reseller-sold-title');
  const money = box.querySelector('.reseller-sold-money');
  const chg = box.querySelector('.reseller-sold-change');
  if (!title || !chg) return;
  chg.style.transform = '';
  const titleR = textRight(title);
  const chgR = chg.getBoundingClientRect();
  let dx = titleR - chgR.right;
  if (money) {
    const minLeft = textRight(money) + 8;
    if (chgR.left + dx < minLeft) dx = minLeft - chgR.left;
  }
  if (dx) chg.style.transform = 'translateX(' + dx + 'px)';
}
function resellerSoldBoxHtml(data, viewIso, isToday) {
  // v6.2.35 (item 2): title is ALWAYS "{DATE} - SUMMARY" for every
  // day (today, past days). The middle date line is gone
  // (redundant once the title carries the date). The box root's children are SEVEN direct grid
  // children in this order — title, keys pill, months pill,
  // money, mo change, ‹ arrow, › arrow (CSS grids them with
  // "title title keys mo" / "money change prev next": the change
  // rides its own flexible track, centred in the free space
  // between the money and the arrows, clearly separated from both;
  // each arrow still centres under its own pill at any digit
  // count). No head/foot wrappers. Whole-box tap still opens the
  // drill-in.
  // v6.2.43: title carries a hyphen — "{DATE} - SUMMARY" (the
  // approved v4 sample). The mo change is the reseller's OWN viewed
  // day mo minus the previous day's mo (summaryOwnerPrevMonths
  // against data.totalMonths — same rule as the v6.2.42 admin rows,
  // same colours in lime variants); it follows the day-nav like
  // v6.2.42. Unknown previous day renders grey "—", never a guess.
  // PLACEMENT (v6.2.44): the change's RIGHT edge aligns with the
  // title text's right edge (back of the Y) — see
  // alignResellerSoldChange(), called after render + on resize.
  // The grid keeps the change in its own track (centred); the
  // function shifts it with translateX, layout untouched.
  const fmtKs = n => (n || 0).toLocaleString('en-US') + ' Ks';
  const title = esc(fmtSoldDate(viewIso)).toUpperCase() + ' - SUMMARY';
  const money = resellerSoldMoney(data, viewIso);
  const prevMo = summaryOwnerPrevMonths(effectiveOwner(), viewIso);
  const delta = (prevMo === null || prevMo === undefined) ? null : data.totalMonths - prevMo;
  const chg = delta === null ? '<span class="reseller-sold-change reseller-sold-change-zero">—</span>'
    : delta > 0 ? '<span class="reseller-sold-change tvy-change-up">▲ +' + delta + '</span>'
    : delta < 0 ? '<span class="reseller-sold-change tvy-change-down">▼ ' + delta + '</span>'
    : '<span class="reseller-sold-change reseller-sold-change-zero">±0</span>';
  let h = '<div id="reseller-sold-box" class="reseller-sold-box" onclick="openOwnSummaryBuyers(event)">' +
    '<span class="reseller-sold-title">' + title + '</span>' +
    '<span class="reseller-sold-keys">' + data.totalKeys + '</span>' +
    '<span class="reseller-sold-mo">' + data.totalMonths + ' M</span>';
  if (money !== null && money !== undefined) {
    h += '<span class="reseller-sold-money">' + fmtKs(money) + '</span>';
  }
  h += chg;
  h += resellerSoldNavHtml(viewIso);
  return h + '</div>';
}
function renderResellerDashRows(el, data, viewIso, isToday) {
  // Drill-in open: the buyers list itself is W3's page
  // (summaryDrillInHtml, untouched here) — it renders in the same
  // dark shell the merged bar used, so its white-on-dark rows
  // keep their colours. The box itself is NOT rendered behind it.
  if (SUMMARY_OWNER) {
    if (!data.hasData) {
      if (!OVERVIEW_LOADED || data.loading) {
        // v6.2.35 (item 2): same "{DATE} - SUMMARY" title as the
        // loaded box, no date line; the loading text rides the
        // money slot.
        el.innerHTML = '<div class="reseller-sold-box">' +
          '<span class="reseller-sold-title">' + esc(fmtSoldDate(viewIso)).toUpperCase() + ' - SUMMARY</span>' +
          '<span class="reseller-sold-money">Loading…</span></div>';
      }
      return;
    }
    el.innerHTML = '<div class="today-bar"><div class="today-bar-detail">' +
      summaryDrillInHtml(data, viewIso, isToday) + '</div></div>';
    return;
  }
  if (!data.hasData) {
    // Genuinely never had data (fresh load, slow overview still
    // scanning) -> a lime loading shell in the same spot. Data
    // loaded before but absent from this render -> leave the
    // last-known box exactly as it is.
    // v6.2.35 (item 2): loading shells carry the same
    // "{DATE} - SUMMARY" title as the loaded box, no date line;
    // the loading text rides the money slot.
    if (!OVERVIEW_LOADED && !data.loading) {
      el.innerHTML = '<div class="reseller-sold-box">' +
        '<span class="reseller-sold-title">' + esc(fmtSoldDate(viewIso)).toUpperCase() + ' - SUMMARY</span>' +
        '<span class="reseller-sold-money">Loading…</span></div>';
    } else if (data.loading) {
      el.innerHTML = '<div class="reseller-sold-box">' +
        '<span class="reseller-sold-title">' + esc(fmtSoldDate(viewIso)).toUpperCase() + ' - SUMMARY</span>' +
        '<span class="reseller-sold-money">Loading ' + esc(fmtSoldDate(viewIso)) + '…</span></div>';
    }
    return;
  }
  el.innerHTML = resellerSoldBoxHtml(data, viewIso, isToday);
  alignResellerSoldChange(); // v6.2.44: change right edge = title right edge
}
function renderAdminDashRows() {
  const el = document.getElementById('dash-admin-rows');
  if (!el) return;
  // v6.2.31 (W2): resellers get the simple SOLD box, NOT the merged
  // bar. Everything below this branch is the admin path, unchanged.
  const todayIso = summaryTodayIso();
  const viewIso = SUMMARY_DATE || todayIso;
  const isToday = viewIso === todayIso;
  const data = summaryData(viewIso);
  if (!IS_ADMIN) { renderResellerDashRows(el, data, viewIso, isToday); return; }
  // v6.2.39 (item A): ▲▼ day arrows on the head's right edge replace
  // the single ▼/▲ expand chevron. ▲ = newer day, ▼ = older day; one
  // tap moves the viewed day (viewSummaryDate stops propagation, so
  // the head toggle never fires). A disabled arrow swallows the tap
  // (stopPropagation, no toggle). Built once, reused by all four
  // head variants below (both loading shells, collapsed, open).
  const navState = summaryDayNavState(viewIso);
  const dayNavHtml = '<span class="today-bar-daynav">' +
    '<span class="today-bar-daybtn' + (navState.canNext ? '' : ' off') + '"' +
      (navState.canNext ? ' onclick="viewSummaryDate(soldShiftDay(\'' + viewIso + '\', 1), event)"' : ' onclick="event.stopPropagation();"') +
      ' aria-label="Next day">▲</span>' +
    '<span class="today-bar-daybtn' + (navState.canPrev ? '' : ' off') + '"' +
      (navState.canPrev ? ' onclick="viewSummaryDate(soldShiftDay(\'' + viewIso + '\', -1), event)"' : ' onclick="event.stopPropagation();"') +
      ' aria-label="Previous day">▼</span></span>';
  if (!data.hasData) {
    // Genuinely never had data (fresh load, slow overview still
    // scanning) -> a Lime loading shell in the same spot, same
    // shape as the real bar. Data loaded before but absent from
    // this render -> leave the last-known bar exactly as it is.
    if (!OVERVIEW_LOADED && !data.loading) {
      el.innerHTML = '<div class="today-bar"><div class="today-bar-head">' +
        '<span class="today-bar-main">' +
        '<span class="today-bar-title">' + esc(fmtSoldDate(viewIso)).toUpperCase() + ' - SUMMARY</span>' +
        '<span class="today-bar-sub">Loading…</span></span>' +
        dayNavHtml + '</div></div>';
    } else if (data.loading) {
      el.innerHTML = '<div class="today-bar"><div class="today-bar-head">' +
        '<span class="today-bar-main">' +
        '<span class="today-bar-title">' + esc(fmtSoldDate(viewIso)).toUpperCase() + ' - SUMMARY</span>' +
        '<span class="today-bar-sub">Loading ' + esc(fmtSoldDate(viewIso)) + '…</span></span>' +
        dayNavHtml + '</div></div>';
    }
    return;
  }
  const fmtKs = n => (n || 0).toLocaleString('en-US') + ' Ks';
  const open = !todayBarCollapsed();
  // v6.2.37 (W2, item 4): the head title is the viewed DATE
  // ("DEC 4 - SUMMARY"), never the old fixed title; the sub-line is
  // keys • mo (+ money), with no TODAY word and no date word.
  // v6.2.47 (item 5): the hyphen — the reseller bar has carried
  // "{DATE} - SUMMARY" since v6.2.43; the admin bar matches now.
  const dateTitle = esc(fmtSoldDate(viewIso)).toUpperCase() + ' - SUMMARY';
  let html = '<div class="today-bar">';
  if (!open) {
    // v6.2.38 (item C2): collapsed shows title + sub-line from the
    // start (keys • mo • money, like the open header) — the numbers
    // are visible at a glance, no tap needed. v6.2.39 (item A4): each
    // sub-line segment rides its own nowrap span, so a wrap (when
    // the values outgrow the line) breaks only at a "•" boundary.
    html += '<button type="button" class="today-bar-head" id="today-bar-head"' +
      ' onclick="toggleTodayBar()" aria-expanded="false">' +
      '<span class="today-bar-main">' +
      '<span class="today-bar-title">' + dateTitle + '</span>' +
      '<span class="today-bar-sub"><span class="today-bar-seg">' + data.totalKeys + ' keys</span> • <span class="today-bar-seg">' + data.totalMonths + ' mo</span>' +
      (data.totalMoney !== null ? ' • <span class="today-bar-money">' + fmtKs(data.totalMoney) + '</span>' : '') + '</span></span>' +
      dayNavHtml + '</button>';
  } else {
    // v6.2.37 (item 4): header = date title + "N keys • M mo"
    // (+ money) only (2 lines, lime). The date lives in the title
    // only — the sub-line carries no TODAY word and no date word.
    html += '<button type="button" class="today-bar-head" id="today-bar-head"' +
      ' onclick="toggleTodayBar()" aria-expanded="true">' +
      '<span class="today-bar-main">' +
      '<span class="today-bar-title">' + dateTitle + '</span>' +
      '<span class="today-bar-sub"><span class="today-bar-seg">' + data.totalKeys + ' keys</span> • <span class="today-bar-seg">' + data.totalMonths + ' mo</span>' +
      (data.totalMoney !== null ? ' • <span class="today-bar-money">' + fmtKs(data.totalMoney) + '</span>' : '') + '</span></span>' +
      dayNavHtml + '</button>';
  }
  if (open) {
    html += '<div class="today-bar-detail">';
    if (SUMMARY_OWNER) html += summaryDrillInHtml(data, viewIso, isToday);
    else html += summaryMainHtml(data, viewIso, isToday);
    html += '</div>';
  }
  html += '</div>';
  el.innerHTML = html;
  fitSummaryTotalChips(); // v6.2.47 (item 6): TOTAL chips fit one row
}
/* v6.2.38 (item C1): admin only — FIND A KEY sits ABOVE the
   summary bar. Template order is summary-then-find (resellers keep
   it); for the admin the find box + its results move up. Guarded by
   element existence so tab swaps / snapshots that lack the
   dashboard never throw. Moving a node keeps its inline handlers
   (no re-bind needed). Idempotent: already-ordered = no-op. */
function adminReorderDashboard() {
  if (BODY_ROLE !== 'admin') return;
  const rows = document.getElementById('dash-admin-rows');
  const box = document.getElementById('find-key-box');
  const res = document.getElementById('search-results');
  if (!rows || !box || !box.parentNode || !rows.parentNode) return;
  if (box.parentNode !== rows.parentNode) return;
  rows.parentNode.insertBefore(box, rows);
  if (res && res.parentNode === rows.parentNode) rows.parentNode.insertBefore(res, rows);
}
/* (m) TODAY'S INCOME — v6.2.27 (item 9a): the income rows now live
   inside the merged Lime TODAY bar (renderAdminDashRows above),
   so this renderer only clears the old #today-money-box container.
   The per-reseller rows, the TOTAL row and the money math are
   unchanged — only the two captions are gone (item 3). Kept as a
   function so the Main Back landing + applyOverview callers keep
   working. */
function renderTodayMoneyBox() {
  const el = document.getElementById('today-money-box');
  if (el) el.innerHTML = '';
}
/* v6.2.29 (W2, item 10): the green shortcut button on the
   RESELLER dashboard is GONE — its renderer, its shortcut handler
   and its dashboard container are all removed. The separate card
   in reseller Settings (templates/reseller_settings.html,
   sendContactKHP()) is untouched — the Messages thread with KHP
   stays. */
/* v6.2.48: auto-lock is REMOVED entirely (user order 2026-12-06).
   armIdleTimer, noteUserActivity and scheduleActivityPing are gone
   with it — no idle logout, no X-KHP-Active activity signal. */
/* v6.2.28 (W1): the session died server-side (401) — never blank
   the dashboard over it. Stop the timers hammering a dead session
   and show a sticky re-login bar; the last-known bar + badges stay
   exactly as they were until the user logs in again. */
function onSessionExpired() {
  if (SESSION_EXPIRED) return;
  SESSION_EXPIRED = true;
  try { if (DASH_TIMER) { clearInterval(DASH_TIMER); DASH_TIMER = null; } } catch (e) {}
  try { if (MSG_TIMER) { clearInterval(MSG_TIMER); MSG_TIMER = null; } } catch (e) {}
  try { if (MSG_THREAD_TIMER) { clearInterval(MSG_THREAD_TIMER); MSG_THREAD_TIMER = null; } } catch (e) {}
  try {
    if (document && document.body && !document.getElementById('session-expired-bar')) {
      const d = document.createElement('div');
      d.id = 'session-expired-bar';
      d.innerHTML = '<span>Session expired.</span>' +
        '<button type="button" class="btn" onclick="location.href=\'/login\'">Log in again</button>';
      d.style.cssText = 'position:sticky;top:0;z-index:9999;background:#dc2626;color:#fff;' +
        'padding:10px 12px;font-weight:700;display:flex;gap:10px;align-items:center;' +
        'justify-content:space-between;';
      document.body.insertBefore(d, document.body.firstChild);
    }
  } catch (e) {}
}
/* v6.2.48: ensureAutoLock / setAutoLockPill / saveAutoLock are
   REMOVED with auto-lock (user order 2026-12-06) — there is no
   idle timeout left to read, pick or save. */
/* v6.2.26 (W5, item 18): the notice recipient picker — the
   writer's can_message contacts (from /api/messages/peers) + an
   All row. All ticks every contact; unticking one unticks All.
   Saving with every contact ticked sends "all". Short labels match
   the server's _notice_short_label (sbh04 -> SBH, www93 -> WWW,
   mk10 -> MK); the full channel name rides in the title. */
function noticeShortLabel(username) {
  if (username === 'admin') return 'KHP';
  if (username === 'xxx09') return 'X';
  return (username || '').replace(/\d+$/, '').toUpperCase() || username;
}
function renderNoticePicker(boxId, peers, selected, allLabel) {
  const box = document.getElementById(boxId);
  if (!box) return;
  const list = peers || [];
  // selected: null = all (legacy notice / fresh editor); else the
  // checked usernames.
  const allOn = !selected || list.every(p => selected.indexOf(p.username) !== -1);
  let h = '<div class="notice-picker">' +
    '<label class="notice-pick-all"><input type="checkbox" data-pick="all"' +
    (allOn ? ' checked' : '') + ' onchange="onNoticePickAll(this)"> ' +
    esc(allLabel || 'All') + '</label>';
  h += list.map(p => {
    const on = allOn || (selected && selected.indexOf(p.username) !== -1);
    return '<label title="' + esc(p.display_name || p.username) + '">' +
      '<input type="checkbox" data-pick="' + esc(p.username) + '"' +
      (on ? ' checked' : '') + ' onchange="onNoticePickOne(this)"> ' +
      esc(noticeShortLabel(p.username)) + '</label>';
  }).join('');
  box.innerHTML = h + '</div>';
}
function onNoticePickAll(cb) {
  const box = cb.closest('.notice-picker');
  if (!box) return;
  box.querySelectorAll('input[data-pick]').forEach(i => { i.checked = cb.checked; });
}
function onNoticePickOne(cb) {
  const box = cb.closest('.notice-picker');
  if (!box) return;
  const all = box.querySelector('input[data-pick="all"]');
  if (!all) return;
  const ones = [...box.querySelectorAll('input[data-pick]:not([data-pick="all"])')];
  all.checked = ones.length > 0 && ones.every(i => i.checked);
}
function noticePickerRecipients(boxId) {
  // "all" when every contact is ticked, else the ticked usernames.
  const box = document.getElementById(boxId);
  if (!box) return 'all';
  const ones = [...box.querySelectorAll('input[data-pick]:not([data-pick="all"])')];
  const picked = ones.filter(i => i.checked).map(i => i.getAttribute('data-pick'));
  return (ones.length > 0 && picked.length === ones.length) ? 'all' : picked;
}
/* (r) admin notice editor (Settings → KHP NOTICE). */
let NOTICE_PEERS = [];
async function loadNoticeAdmin() {
  const wrap = document.getElementById('notice-list');
  if (!wrap) return;
  try {
    const j = await api('/api/notice');
    const p = await api('/api/messages/peers').catch(() => ({peers: []}));
    NOTICE_PEERS = p.peers || [];
    const notices = (j.notices && j.notices.length) ? j.notices
      : [{text: '', recipients: null}];
    wrap.innerHTML = notices.map((n, i) =>
      '<div class="notice-edit" data-i="' + i + '">' +
      '<label>Send to:</label><div id="notice-picker-' + i + '"></div>' +
      '<label>Notice</label>' +
      '<textarea class="notice-text-i" rows="3" maxlength="500">' +
      esc(n.text || '') + '</textarea></div>').join('');
    notices.forEach((n, i) => renderNoticePicker(
      'notice-picker-' + i, NOTICE_PEERS, n.recipients, 'All (everyone)'));
  } catch (e) { /* stays blank on failed load */ }
}
async function saveNotice() {
  const msg = document.getElementById('notice-msg');
  const blocks = [...document.querySelectorAll('.notice-edit')];
  const notices = blocks.map((b, i) => ({
    text: (b.querySelector('.notice-text-i') || {}).value || '',
    recipients: noticePickerRecipients('notice-picker-' + i)
  })).filter(n => n.text.trim());
  if (notices.some(n => Array.isArray(n.recipients) && !n.recipients.length)) {
    if (msg) msg.textContent = 'Pick at least one recipient — or All.';
    return;
  }
  try {
    await api('/api/notice', {method: 'PUT',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({notices: notices})});
    loadNotice().catch(() => {});
    if (msg) msg.textContent = notices.length
      ? 'Notice saved — only ticked resellers see each notice.'
      : 'Notice cleared.';
    toast('Notice saved');
    loadNoticeAdmin();
  } catch (e) { if (msg) msg.textContent = 'Save failed: ' + e.message; }
}
async function clearNotice() {
  document.querySelectorAll('.notice-text-i').forEach(t => t.value = '');
  await saveNotice();
}
function addNoticeBlock() {
  const wrap = document.getElementById('notice-list');
  if (!wrap) return;
  const i = wrap.querySelectorAll('.notice-edit').length;
  const d = document.createElement('div');
  d.className = 'notice-edit'; d.dataset.i = i;
  d.innerHTML = '<label>Send to:</label><div id="notice-picker-' + i + '"></div>' +
    '<label>Notice</label><textarea class="notice-text-i" rows="3" maxlength="500"></textarea>';
  wrap.appendChild(d);
  renderNoticePicker('notice-picker-' + i, NOTICE_PEERS, null, 'All (everyone)');
}
/* v6.2.26 (W5, item 18): the reseller's own notice (Settings → My
   notice) — same editor as the admin's, but the picker offers only
   their can_message contacts (KHP only for X / STH / MT; KHP +
   peers for SBH / WWW / MK). KHP is never forced: untick KHP and
   the admin sees nothing. */
async function loadMyNotice() {
  const ta = document.getElementById('my-notice-text');
  if (!ta) return;
  try {
    const p = await api('/api/messages/peers');
    let mine = null;
    try {
      const j = await api('/api/notices');
      const me = document.body ? document.body.getAttribute('data-user') : '';
      mine = (j.notices || []).find(n => n.posted_by === me) || null;
    } catch (e) { /* own notice stays blank on a failed load */ }
    renderNoticePicker('my-notice-picker', p.peers || [],
      mine ? mine.recipients : null, 'All');
    if (mine) ta.value = mine.text || '';
  } catch (e) { /* picker stays on "Loading…" on a failed load */ }
}
async function saveMyNotice() {
  const ta = document.getElementById('my-notice-text');
  const msg = document.getElementById('my-notice-msg');
  if (!ta) return;
  const picked = noticePickerRecipients('my-notice-picker');
  if (ta.value.trim() && Array.isArray(picked) && !picked.length) {
    if (msg) msg.textContent = 'Pick at least one recipient — or All.';
    return;
  }
  try {
    await api('/api/me/notice', {
      method: 'PUT', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({text: ta.value.trim(), recipients: picked})});
    if (msg) msg.textContent = ta.value.trim() ? 'Notice saved — only the people you picked see it.' : 'Notice cleared.';
    toast('Notice saved');
  } catch (e) { if (msg) msg.textContent = 'Save failed: ' + e.message; }
}
async function clearMyNotice() {
  const ta = document.getElementById('my-notice-text');
  if (ta) ta.value = '';
  await saveMyNotice();
}
/* (k) reseller server-names editor (Settings → My server names). */
async function loadMyServerNames() {
  const wrap = document.getElementById('rs-server-names');
  if (!wrap) return;
  try {
    const j = await api('/api/servers');
    const labels = MY_LABELS.servers || {};
    const rows = (j.servers || []).map(s =>
      '<div class="rs-srv-row"><span class="rs-srv-canon">' + esc(s.name) + '</span>' +
      '<input class="rs-srv-input" data-server-id="' + s.id + '" value="' +
      esc(labels[s.id] || s.name) + '" autocomplete="off"></div>').join('');
    wrap.innerHTML = rows || '<div class="muted small">No servers yet.</div>';
  } catch (e) {
    wrap.innerHTML = '<div class="error">Could not load servers: ' + esc(e.message) + '</div>';
  }
}
async function saveMyServerNames() {
  const wrap = document.getElementById('rs-server-names');
  const msg = document.getElementById('rs-server-names-msg');
  if (!wrap) return;
  const servers = {};
  wrap.querySelectorAll('.rs-srv-input').forEach(inp => {
    servers[inp.dataset.serverId] = inp.value.trim();
  });
  try {
    const j = await api('/api/me/labels', {
      method: 'PUT', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({servers: servers})});
    MY_LABELS = j.labels || MY_LABELS;
    applyMyChannelLabel();
    renderServers();
    if (msg) msg.textContent = 'Server names saved. Only you see these names.';
    toast('Server names saved');
  } catch (e) { if (msg) msg.textContent = 'Save failed: ' + e.message; }
}
/* v6.2.47 (item 6): TOTAL duration chips auto-fit — the breakdown
   chips ("1M x79" …) shrink their text until ALL of them fit on
   ONE row inside the green TOTAL box, never wrapping to a second
   row. Same step-down measurement pattern as fitKeyNames above:
   start from the stylesheet size (14px desktop / 13px phone),
   step down 0.5px while any chip's text overflows its chip, floor
   9px. A day with fewer chips never overflows, so it never
   shrinks — the size adapts to the day's numbers, never a
   hardcoded size that only fits Dec 5. Runs after every render
   that produces the bar (renderAdminDashRows) and on resize.
   Hidden/collapsed bars have no chips, so this is a no-op there. */
function fitSummaryTotalChips() {
  var rows = document.querySelectorAll('.summary-total-chips');
  for (var i = 0; i < rows.length; i++) {
    var chips = rows[i].querySelectorAll('.summary-total-chip');
    if (!chips.length) continue;
    var k;
    for (k = 0; k < chips.length; k++) chips[k].style.fontSize = '';
    if (!chips[0].clientWidth) continue; // not laid out yet
    var size = parseFloat(getComputedStyle(chips[0]).fontSize) || 14;
    var overflowing = function () {
      for (var j = 0; j < chips.length; j++) {
        if (chips[j].scrollWidth > chips[j].clientWidth + 1) return true;
      }
      return false;
    };
    while (size > 9 && overflowing()) {
      size -= 0.5;
      for (k = 0; k < chips.length; k++) chips[k].style.fontSize = size + 'px';
    }
  }
}
function initDashboard() {
  if (DASH_TIMER) { clearInterval(DASH_TIMER); DASH_TIMER = null; }
  bindScrollArrows(); bindLongPressMyServers(); // v6.3.15 items 7+13
  loadDashboard();
  bindDashPtr(); // v6.2.20 (item e): pull-to-refresh, in place
  DASH_TIMER = setInterval(refreshDashboardQuiet, 60000);
  bindDashboardInputs();
  startMsgTimer(); // v6.2.15 (item 13): unread badge + inbox refresh
  setTimeout(() => prefetchTab('/settings'), 800); // other tab, ready instantly
}
function initSettings() {
  if (DASH_TIMER) { clearInterval(DASH_TIMER); DASH_TIMER = null; }
  // v6.2.26 (W5, item 16): direct load — the template already sets
  // body.settings-page, but re-assert it (a snapshot restore can
  // rebuild <main> without the class).
  if (document.body && document.body.classList) { document.body.classList.add('settings-page'); document.body.classList.remove('dashboard-page'); }
  loadSettings();
  loadBackupStatus();  // v6.2.0
  setTimeout(() => prefetchTab('/dashboard'), 800);
}
/* v6.2.83: down cards + count are per BACKEND, not per entry —
   TH-XI's 5 entries (admin/SBH/WWW/X/clone) rendered 5 identical
   "is down" cards for ONE server. /api/health rows carry an
   opaque backend id; keep one row per backend, preferring the
   admin-owned entry's name (resellers only see their own rows,
   so theirs is the one kept). */
function dedupeDownByBackend(rows, idOf, backendOf, ownerOf) {
  const byBackend = {};
  const out = [];
  rows.forEach(x => {
    const b = backendOf(x) || ('id:' + idOf(x));
    if (!(b in byBackend)) { byBackend[b] = out.length; out.push(x); }
    else if (ownerOf(x) === 'admin' &&
             ownerOf(out[byBackend[b]]) !== 'admin') {
      out[byBackend[b]] = x;
    }
  });
  return out;
}
function renderDownBanner(health) {
  const el = document.getElementById('down-banner');
  const ownerById = {};
  SERVERS.forEach(s => { ownerById[s.id] = s.owner || ''; });
  const down = dedupeDownByBackend(
    health.filter(x => !x.online),
    x => x.id, x => x.backend, x => ownerById[x.id] || '');
  if (!down.length) { el.innerHTML = ''; return; }
  el.innerHTML = down.map(x => {
    const seen = x.last_seen ? 'last seen ' + fmtTime(x.last_seen) : 'never seen';
    return '<div class="alert-banner"><div class="warn">!</div>' +
      '<div class="grow"><b>' + esc(x.name) + ' is down</b>' +
      '<div class="sub">' + seen + ' • keys on it still work if already connected</div></div>' +
      '<button class="retry" onclick="retryServer(' + x.id + ', this)">Retry</button></div>';
  }).join('');
}
async function retryServer(id, btn) {
  btn.disabled = true; btn.textContent = '…';
  try {
    await api('/api/server/' + id + '/test', {method: 'POST'});
    toast('Server is back online');
  } catch (e) {
    toast('Still down: ' + e.message);
  }
  btn.disabled = false; btn.textContent = 'Retry';
  loadDashboard(true);
}
/* v6.2.1: Down Servers — the red box beside the online strip opens a
   down-only view; each row navigates to that server's page, exactly
   like tapping an up server row. The count comes from the same
   /api/health payload as the down banner (already scoped to visible
   servers, so resellers see only their own). The banner itself is
   untouched. */
function downServers() {
  /* v6.2.83: one row per down BACKEND (see dedupeDownByBackend)
     — the tile count and the down view count servers, not
     entries. Retry/open uses the kept entry (admin's when the
     admin is looking; a reseller's own entry otherwise). */
  return dedupeDownByBackend(
    SERVERS.filter(s => HEALTH[s.id] && !HEALTH[s.id].online),
    s => s.id, s => HEALTH[s.id].backend, s => s.owner || '');
}
function renderDownStrip() {
  const el = document.getElementById('stat-down');
  if (!el) return;
  const n = downServers().length;
  el.textContent = n;
  const badge = document.getElementById('down-view-count');
  if (badge) badge.textContent = n;
}
function downRowHtml(s) {
  const h = HEALTH[s.id] || {};
  const seen = h.last_seen ? 'last seen ' + fmtTime(h.last_seen) : 'never seen';
  const type = s.type === 'xui' ? '3X-UI' : 'Marzban';
  // Owner shown in the admin view only — a reseller's down list holds
  // their own servers, so the owner there is always themselves.
  const owner = IS_ADMIN ? ' • ' + esc(s.owner_display || s.owner || '') : '';
  return '<div class="server down down-row" onclick="openServer(' + s.id + ', \'' + esc(s.country || '').replace(/'/g, "\\'") + '\', \'' + esc(s.owner || '').replace(/'/g, "\\'") + '\')">' +
    '<div class="flag">' + flagFor(s.country) + '</div>' +
    '<div class="grow"><b style="font-size:15px">' + esc(serverLabel(s)) + '</b>' +
    '<div class="muted small">' + type + ' • ' + esc(countryName(s.country)) + owner + '</div>' +
    '<div class="muted small down-seen">' + seen + '</div></div>' +
    '<span class="chev chev-l3">›</span></div>';
}
function renderDownView() {
  const list = document.getElementById('down-list');
  if (!list) return;
  if (!Object.keys(HEALTH).length) {
    list.innerHTML = '<div class="muted" style="padding:14px 4px">Checking servers…</div>';
    return;
  }
  const down = downServers();
  if (!down.length) {
    list.innerHTML = '<div class="muted" style="padding:14px 4px">No servers down — all ' + SERVERS.length + ' servers online.</div>';
    return;
  }
  list.innerHTML = down.map(downRowHtml).join('');
}
function openDownView(fromRestore) {
  const main = document.getElementById('dash-view');
  const view = document.getElementById('down-view');
  if (!main || !view) return;
  if (!fromRestore) captureBackB('place'); // v6.3.04
  renderDownStrip();
  renderDownView();
  main.hidden = true;
  view.hidden = false;
  window.scrollTo(0, 0);
}
function closeDownView() {
  const main = document.getElementById('dash-view');
  const view = document.getElementById('down-view');
  if (!main || !view) return;
  view.hidden = true;
  main.hidden = false;
  // v6.3.04: B (down list) -> A (exact dashboard place).
  const st = readBackB();
  if (st) {
    const y = st.dashScrollY || 0;
    const wasB = st.prevKind === 'list' || st.kind === 'list';
    clearBackB();
    BACK_B_AT = wasB;
    try { window.scrollTo(0, y); } catch (e) {}
  }
}

/* ---- v6.2.69: SBH's day view + online-by-server view ---- */
/* SBH's day view — WWW's blue "Active keys" tile opens it. The tile
   itself is visually unchanged (no TAP label, no lime frame — the
   tap is invisible); only www93 (SBH's husband) and the admin get
   the tap — every other reseller's tile stays dead, exactly as
   today. The view ALWAYS opens on TODAY (its own date state,
   independent of the dashboard's SUMMARY_DATE — WWW's own day
   arrows never touch it); its own ‹ › arrows browse SBH's other
   days within the same [2026-11-28, today] bounds. Summary only:
   the endpoint never sends buyer names, so no name can ever leak
   into this view. */
let SPOUSE_DATE = null;
/* v6.2.97 (item 11): the blue Active Keys tile is WWW's door to
   SBH's dashboard. www93 ONLY — SBH's own login and the admin
   keep the dead tile exactly as before (no behaviour rendered
   for them at all). Tap on WWW's dashboard -> SBH dashboard
   view (every dashboard GET scoped ?as=sbh04 by api(), banner
   shows SBH + a Back pill); tap again in the SBH view -> back
   to WWW's dashboard. This replaces the v6.2.69 spouse-day
   summary the tile used to open. */
function updateSbhBanner() {
  const banner = document.getElementById('sbh-view-banner');
  const tile = document.getElementById('stat-keys-box');
  if (tile && tile.classList) {
    const tappable = BODY_USER === 'www93';
    tile.classList.toggle('sbh-tappable', tappable);
    tile.title = !tappable ? 'Active keys'
      : (VIEW_AS ? 'Tap to go back to your (WWW) dashboard'
                 : "Tap to see SBH's dashboard");
  }
  if (!banner) return;
  if (!VIEW_AS) { banner.innerHTML = ''; return; }
  banner.innerHTML = '<div class="sbh-view-banner">' +
    '<span class="sbh-view-text">SBH dashboard' +
    '<span class="sbh-view-sub">SBH - NET SHIELD \u2022 read-only \u2022 tap Active Keys to go back</span></span>' +
    '<button type="button" class="sbh-view-back" ' +
    'onclick="toggleSbhView(event)">\u2039 WWW</button></div>';
}
function resetDashboardStateForViewSwitch() {
  // Nothing from the old view may paint under the new banner:
  // servers, stats, sections, bars, summary, search all reset
  // to their loading state, then loadDashboard() refills them
  // scoped to the new view.
  SERVERS = []; HEALTH = {}; CHECKED_AT = 0;
  OV_BY_OWNER = {}; OV_TOTAL = null; OV_STATS = null;
  OVERVIEW_LOADED = false; OV_PER_SERVER_ONLINE = null;
  OV_EXP_BY_SERVER = null; EXP_COUNTS = {}; SEC_FULL = {};
  OV_TVY = null; OV_TODAY_MONEY = null; OV_OVER90 = null;
  OV_RESELLERS_ONLINE = null; OV_UNASSIGNED = null;
  SOLD = null; SOLD_LOADED = false; SOLD_HIST = null;
  SOLD_BY_OWNER = null; SOLD_BY_OWNER_LOADED = false;
  SUMMARY_DATE = null; SUMMARY_OWNER = null; SUMMARY_DAY_CACHE = {};
  CREDITS = null; CREDITS_LOADED = false;
  MOVES = null; MOVES_HIST = null; MOVES_TOTAL = null;
  MOVES_TOTAL_HIST = null; MOVES_BY_OWNER = null;
  MOVES_LOADED = false; MOVES_BY_OWNER_LOADED = false;
  OV_CHECK_KEYS = null; OV_CHECK_KEYS_BY_OWNER = null;
  CHECK_KEYS_LOADED = false;
  SALES = []; SALES_LOADED = false;
  PINS = []; PIN_SET = new Set();
  REM_OPEN = {}; REM_PAST_OPEN = {};
  try { MOVED_DAY_OPEN = null; MOVED_DAY_CACHE = {}; } catch (e) {}
  try { LAST_SEARCH = []; } catch (e) {}
  lastServersHtml = null;
  ['stat-servers', 'stat-keys', 'stat-expiring3', 'stat-expired',
   'stat-online', 'stat-down'].forEach(id => {
    const el = document.getElementById(id);
    if (el) el.textContent = '\u2013';
  });
  const sr = document.getElementById('search-results');
  if (sr) sr.innerHTML = '';
  const sl = document.getElementById('server-list');
  if (sl) sl.innerHTML = '<div class="spin">Loading servers\u2026</div>';
  renderAdminDashRows();
  renderUnassigned();
}
function toggleSbhView(ev) {
  if (ev) ev.stopPropagation();
  if (BODY_USER !== 'www93') return false;
  clearBackB(); // v6.3.04: a view switch is a new A
  VIEW_AS = VIEW_AS ? null : 'sbh04';
  resetDashboardStateForViewSwitch();
  updateSbhBanner();
  try { applyMyChannelLabel(); } catch (e) {}
  try { window.scrollTo(0, 0); } catch (e) {}
  loadDashboard(true);
  return false;
}
function openSpouseDay(ev) {
  // Template onclick name kept; the tile now toggles the SBH
  // dashboard view (v6.2.97 item 11).
  return toggleSbhView(ev);
}
async function loadSpouseDay() {
  const card = document.getElementById('spouse-card');
  if (!card || !SPOUSE_DATE) return;
  card.innerHTML = '<div class="muted" style="padding:14px 4px">Loading SBH sales…</div>';
  try {
    const j = await api('/api/spouse-day?date=' + encodeURIComponent(SPOUSE_DATE));
    if (!j.ok) throw new Error(j.error || 'failed');
    renderSpouseDay(j);
  } catch (e) {
    card.innerHTML = '<div class="error">Could not load SBH sales: ' + esc(e.message) + '</div>';
  }
}
function renderSpouseDay(j) {
  const card = document.getElementById('spouse-card');
  if (!card) return;
  const d = j.date || SPOUSE_DATE;
  const fmtKs = n => (n || 0).toLocaleString('en-US') + ' Ks';
  const navState = summaryDayNavState(d);
  const navBtn = (dir, off) =>
    '<button type="button" class="summary-drill-navbtn' + (off ? ' off' : '') +
    '" onclick="spouseDayNav(' + dir + ', event)" aria-label="' +
    (dir < 0 ? 'Previous day' : 'Next day') + '">' + (dir < 0 ? '‹' : '›') + '</button>';
  const empty = !(j.keys || 0) && !(j.summary || []).length;
  card.innerHTML = '<div class="summary-drill-card"><div class="summary-drill-total">' +
    '<div class="summary-drill-total-head">' +
    '<span class="summary-drill-daynav">' + navBtn(-1, !navState.canPrev) +
    '<span class="summary-drill-daynav-date">' + esc(fmtSoldDate(d).toUpperCase()) + '</span>' +
    navBtn(1, !navState.canNext) + '</span>' +
    '<span class="summary-drill-total-nums">' + (j.keys || 0) + ' keys • ' + (j.months || 0) + ' mo</span></div>' +
    '<div class="summary-drill-backrow">' +
    '<button type="button" class="summary-drill-backpill" onclick="closeSpouseDay(event)" aria-label="Back to dashboard">‹ Back</button>' +
    '<span class="summary-drill-backmid" onclick="closeSpouseDay(event)" aria-label="Back to dashboard"></span>' +
    '<span class="summary-drill-money">' + fmtKs(j.money) + '</span></div>' +
    (empty ? '' : summaryOwnerChipsHtml(j.summary || [])) +
    '</div>' +
    (empty ? '<div class="summary-empty">Nothing sold on ' + esc(fmtSoldDate(d)) + '.</div>' : '') +
    '</div>';
}
function spouseDayNav(dir, ev) {
  if (ev) ev.stopPropagation();
  if (!SPOUSE_DATE) return;
  const next = soldShiftDay(SPOUSE_DATE, dir);
  const state = summaryDayNavState(SPOUSE_DATE);
  if ((dir < 0 && !state.canPrev) || (dir > 0 && !state.canNext)) return;
  SPOUSE_DATE = next;
  loadSpouseDay();
}
function closeSpouseDay(ev) {
  if (ev) ev.stopPropagation();
  const main = document.getElementById('dash-view');
  const view = document.getElementById('spouse-view');
  if (!main || !view) return;
  view.hidden = true;
  main.hidden = false;
}

/* Users Online Now — the strip opens the online-by-server view.
   Rows come from SERVERS (already caller-scoped) + the overview's
   per-server online map (v6.1.4): null renders "checking…", never
   a fake number. Sorted online-desc, unknown last; tapping a row
   opens that server, like a down row. */
function openOnlineView(ev, fromRestore) {
  if (ev) ev.stopPropagation();
  const main = document.getElementById('dash-view');
  const view = document.getElementById('online-view');
  if (!main || !view) return false;
  if (!fromRestore) captureBackB('place'); // v6.3.04
  renderOnlineView();
  main.hidden = true;
  view.hidden = false;
  window.scrollTo(0, 0);
  return false;
}
function onlineRowHtml(s) {
  const pso = OV_PER_SERVER_ONLINE ? OV_PER_SERVER_ONLINE[s.id] : null;
  const type = s.type === 'xui' ? '3X-UI' : 'Marzban';
  const owner = IS_ADMIN ? ' • ' + esc(s.owner_display || s.owner || '') : '';
  const right = (pso != null)
    ? '<span class="srv-online"><div class="n"><span class="dot on"></span>' + pso + ' online</div></span>'
    : '<span class="muted small">checking…</span>';
  return '<div class="server" data-server-row="' + s.id + '" onclick="openServer(' + s.id + ', \'' + esc(s.country || '').replace(/'/g, "\\'") + '\', \'' + esc(s.owner || '').replace(/'/g, "\\'") + '\')">' +
    '<div class="flag">' + flagFor(s.country) + '</div>' +
    '<div class="grow"><b style="font-size:15px">' + esc(serverLabel(s)) + '</b>' +
    '<div class="muted small">' + type + ' • ' + esc(countryName(s.country)) + owner + '</div></div>' +
    right + '<span class="chev chev-l3">›</span></div>';
}
function renderOnlineView() {
  const list = document.getElementById('online-list');
  const badge = document.getElementById('online-view-count');
  if (!list) return;
  const rows = (SERVERS || []).slice();
  const onlineOf = s => (OV_PER_SERVER_ONLINE ? OV_PER_SERVER_ONLINE[s.id] : null);
  rows.sort((a, b) => {
    const oa = onlineOf(a), ob = onlineOf(b);
    if ((oa == null) !== (ob == null)) return oa == null ? 1 : -1;
    if ((oa || 0) !== (ob || 0)) return (ob || 0) - (oa || 0);
    return String(serverLabel(a)).localeCompare(String(serverLabel(b)));
  });
  const total = rows.reduce((t, s) => t + (onlineOf(s) || 0), 0);
  if (badge) badge.textContent = total;
  if (!rows.length) {
    list.innerHTML = '<div class="muted" style="padding:14px 4px">No servers yet.</div>';
    return;
  }
  list.innerHTML = rows.map(onlineRowHtml).join('');
}
function closeOnlineView(ev) {
  if (ev) ev.stopPropagation();
  const main = document.getElementById('dash-view');
  const view = document.getElementById('online-view');
  if (!main || !view) return;
  view.hidden = true;
  main.hidden = false;
  // v6.3.04: B (online list) -> A (exact dashboard place).
  const st = readBackB();
  if (st) {
    const y = st.dashScrollY || 0;
    const wasB = st.prevKind === 'list' || st.kind === 'list';
    clearBackB();
    BACK_B_AT = wasB;
    try { window.scrollTo(0, y); } catch (e) {}
  }
}

/* ---- v6.2.15 ---- */
/* (8) The EXPIRED stat card is tappable — scroll to + expand the
   expired-keys section. Admin: TOTAL EXPIRED KEYS; reseller: their
   own expired section (their totals ARE their own sections — no
   TOTAL sections on a reseller dashboard). The EXPIRING card stays
   dead (dashboard.html: stat-dead, no handler). */
function goExpiredSection(ev, owner) {
  if (ev) ev.preventDefault();
  // v6.2.61 (item 1): the tile shows the viewing owner's OWN
  // expired count (v6.2.58 item 2: the top stat cards are
  // own-only), so it must open the owner's OWN expired section.
  // Before, the admin tile always opened TOTAL ('total') even
  // though it showed his own 7 — the tap landed on TOTAL
  // EXPIRED KEY instead of his own list. A tap from a TOTAL
  // context passes 'total' explicitly; no such caller exists yet.
  const o = owner || effectiveOwner();
  const k = secKey(o, 'expired');
  // v6.2.62 (item 2): the section head only exists in the DOM while
  // its OWNER GROUP is expanded — ownerGroupHtml returns early
  // (header only) when the group is collapsed, so ownerSectionsHtml
  // is never rendered and the selector below finds nothing. The
  // MINE group starts expanded but the accordion (toggleGroup ->
  // closeAllDashboardSectionsExcept) closes it whenever another
  // group opens, so the tile went dead after any other group was
  // opened — the v6.2.61 fix only re-rendered when the SECTION was
  // collapsed, never when the GROUP was. Expand the containing
  // group (with its ancestors, e.g. group:other for a channel) the
  // same way toggleGroup persists it (EXPANDED + snapshotTab),
  // then the section, then render ONCE, then scroll. Reseller
  // dashboards have no groups, and TOTAL sections sit outside
  // every group — neither needs the group step.
  let needRender = false;
  if (IS_ADMIN && o !== 'total') {
    const gk = o === 'admin' ? 'owner:admin' : 'owner:' + o;
    [gk].concat(groupAncestors(gk)).forEach(g => {
      if (!EXPANDED.has(g)) { EXPANDED.add(g); needRender = true; }
    });
  }
  if (secCollapsed(o, 'expired')) {
    SEC_COLLAPSED[k] = false;
    localStorage.setItem('khp_sec_' + BODY_USER + '_' + o + '_expired_collapsed', '0');
    needRender = true;
  }
  if (needRender) {
    renderServers();
    try { snapshotTab('/dashboard'); } catch (e) { /* best-effort */ }
  }
  const head = document.querySelector('.sec-head.owner-sec[data-owner="' + o + '"][data-which="expired"]');
  if (head) head.scrollIntoView({behavior: 'smooth', block: 'start'});
  else if (typeof toast === 'function') toast('Expired list is not available right now — try again');
  return false;
}

/* (13/14) Messages — reseller <-> admin (two-way) and
   reseller-to-reseller among SBH + WWW + Dolly only. The inbox is a
   thread LIST; tap opens a 1:1 thread (own messages blue right,
   theirs dark left, input + Send). The admin sees every thread
   (read access) but can only write in threads he belongs to — a
   reseller-to-reseller thread renders read-only for him (no input
   row). No push: new messages appear on the next dashboard refresh
   (60s) or when the inbox is opened. */
let MSG_TIMER = null;
let MSG_STATE = {key: null, peer: null, title: '', writable: true};
/* v6.2.18 (item 1): the green New badge — the server decides
   (c.is_new from is_new_key); the client only renders it, under
   Active/Offline in the right-hand status column. */
function newBadgeHtml(c) {
  return c && c.is_new ? '<span class="pill-new">New</span>' : '';
}
/* v6.2.21 (item 7b): the LIFECYCLE badge — it REPLACES the v6.2.18
   green "New" badge in renderClients, in that exact 3rd spot of
   the .badges column (under Online/Offline), so the card does NOT
   grow. One badge, one spot, five states:
   - issued TODAY (local calendar day) -> "New-1M" violet #8B5CF6
     ("New-2M" / "New-3M" for longer plans);
   - from the NEXT day -> "1Month" violet #8B5CF6 (2Month / 3Month)
     — the full word, not "1M"; violet so it never clashes with
     the grey Offline pill (v6.2.24, item 4);
   - 5..1 days before expiry -> "5d-left" / "4d-left" amber #F59E0B,
     "3d-left" / "2d-left" orange #F97316, "1d-left" red #EF4444
     (the countdown wins over New/plan in the last 5 days).
   NO Expired/Disabled badge: when expired/disabled the TOP status
   pill already says so, so the spot stays empty. Plan months come
   from created_at + expiry (monthsForDuration, the same days/30
   half-up rounding as the server's months_for_duration in app.py);
   created_at is already in the client payload (public_client), so
   NO API change was needed. created_at 0 (unknown — created
   elsewhere / before v4) -> no badge, rather than a wrong one.
   daysLeft uses the panel's own floor() convention (api_expiring):
   under 24h left still reads "1d-left" (the last day), never "0d". */
function monthsForDuration(created, expiry) {
  if (!created || !expiry || expiry <= created) return 0;
  var days = (expiry - created) / 86400;
  return Math.max(1, Math.floor(days / 30 + 0.5));
}
function lifecycleBadgeHtml(c) {
  if (!c) return '';
  // Expired (date passed or GB used up — the panel's own expired
  // set, isExpiredKey) or Disabled: the top pill already says so.
  if (isExpiredKey(c) || c.status === 'expired' ||
      c.status === 'disabled' || c.enable === false) return '';
  var now = Date.now() / 1000;
  if (c.expiry && c.expiry <= now) return '';
  // The countdown needs only the expiry, so it comes first: a key
  // expiring in 3 days shows "3d-left" even when its created_at
  // is unknown (no months to show, but the urgency is known).
  if (c.expiry) {
    var daysLeft = Math.floor((c.expiry - now) / 86400);
    if (daysLeft <= 5) {
      var d = Math.max(1, daysLeft);
      var cls = d >= 4 ? 'pill-life-amber'
        : (d >= 2 ? 'pill-life-orange' : 'pill-life-red');
      return '<span class="pill-life ' + cls + '">' + d + 'd-left</span>';
    }
  }
  // v6.3.45: the month pill judges the PRE-bonus term — a 1M
  // key with referral +7d still reads 1Month, never 2Month.
  var _refDays = (c.referral && c.referral.total_days) || 0;
  var months = monthsForDuration(
    c.created_at, c.expiry ? c.expiry - _refDays * 86400 : c.expiry);
  if (!months) return '';
  var isToday = false;
  if (c.created_at) {
    var cd = new Date(c.created_at * 1000), td = new Date();
    isToday = cd.getFullYear() === td.getFullYear() &&
      cd.getMonth() === td.getMonth() &&
      cd.getDate() === td.getDate();
  }
  if (isToday)
    return '<span class="pill-life pill-life-new">New-' + months + 'M</span>';
  return '<span class="pill-life pill-life-plan">' + months + 'Month</span>';
}
/* v6.3.45: referral bonus pill — ONLY on keys with a recorded
   referral bonus (c.referral from /clients), sitting in the
   pill column directly under the 1Month lifecycle pill, same
   84px width (approved sample). Label is the TOTAL bonus
   (+7d \u00b7 50GB, +14d \u00b7 100GB after two). Tap shows who
   was invited. */
function referralPillHtml(c) {
  if (!c || !c.referral || !c.referral.count) return '';
  var r = c.referral;
  var n = esc(c.name).replace(/'/g, "\\'");
  var small = (r.total_days >= 14 || r.total_gb >= 100)
    ? ' style="font-size:11px"' : '';
  return '<button type="button" class="pill-referral"' + small + ' ' +
    'onclick="event.stopPropagation();showReferralDetail(' +
    c.server_id + ', \'' + n + '\')">+' + (r.total_days || 0) +
    'd \u00b7 ' + (r.total_gb || 0) + 'GB</button>';
}
function showReferralDetail(serverId, name) {
  var c = (typeof ALL_CLIENTS !== 'undefined' ? ALL_CLIENTS : [])
    .find(function (x) {
      return x.server_id === serverId && x.name === name; });
  if (!c || !c.referral) return;
  var r = c.referral;
  var lines = ['Referral Bonus +' + (r.total_days || 0) + 'd \u00b7 ' +
    (r.total_gb || 0) + 'GB' +
    (r.count > 1 ? ' (' + r.count + ' referrals)' : '')];
  (r.records || []).forEach(function (rec) {
    var who = rec.invited_name || rec.invited_id ||
      'Invited customer';
    lines.push('\u2022 ' + who +
      (rec.created_h ? ' \u2014 ' + rec.created_h : '') +
      ' (+' + (rec.days || 0) + 'd \u00b7 ' + (rec.gb || 0) + 'GB)');
  });
  toast(lines.join('\n'));
}
/* v6.2.21 (item 7c): collapse / expand state for server-page key
   cards. v6.2.24 (item 2): cards are COLLAPSED BY DEFAULT — the
   state is now the set of keys the user (or a just-finished
   create/edit) has EXPANDED, keyed "serverId|proto|name" (like
   SEL) so it survives re-renders. A card renders EXPANDED only
   when its key is in this set: right after its key was newly
   created (submitAddKey) or edited (submitEdit), or after the
   user tapped Show. Renew / Swap / Delete / Move never add to
   it. A deleted key's entry dies with it (applyKeyPatch), so a
   later key with the same name still starts collapsed. The card
   itself has NO onclick navigation on the server page (only the
   search cards navigate onclick), but Hide/Show still
   stopPropagation, so a tap on them can never navigate even if a
   card-level handler is added later. */
let EXPANDED_CARDS = new Set();
function cardCollapseKey(serverId, proto, name) {
  return serverId + '|' + proto + '|' + name;
}
/* v6.2.26 (item 11): ONE card open at a time (accordion) — when a
   card is expanded, every other expanded card collapses first, so
   EXPANDED_CARDS never holds more than one key. Tapping Show on a
   second card auto-hides the first. Create / Edit auto-expand goes
   through markCardExpanded below, which clears the same way (the
   new card opens, the others close — as wanted). The exit-reset
   (item 10, another worker) still clears the whole Set on
   back-navigation; this Set stays the single source of truth. */
function markCardExpanded(serverId, proto, name) {
  EXPANDED_CARDS.clear();
  EXPANDED_CARDS.add(cardCollapseKey(serverId, proto, name));
}
function toggleCardCollapse(btn, serverId, name, proto) {
  if (btn && btn.blur) btn.blur();
  const k = cardCollapseKey(serverId, proto, name);
  if (EXPANDED_CARDS.has(k)) EXPANDED_CARDS.delete(k);
  else { EXPANDED_CARDS.clear(); EXPANDED_CARDS.add(k); }
  renderClients();
}
/* v6.2.18 (item 7): message clocks — 12-hour times like the
   sample ("7:08 PM"), and day labels for the date separators. */
function fmtMsgClock(ts) {
  return new Date(ts * 1000).toLocaleTimeString('en-US',
    {hour: 'numeric', minute: '2-digit'});
}
function fmtMsgTimeShort(ts) {
  const d = new Date(ts * 1000);
  if (d.toDateString() === new Date().toDateString()) return fmtMsgClock(ts);
  return d.toLocaleDateString('en-GB', {day: 'numeric', month: 'short'});
}
function msgDayKey(ts) {
  const d = new Date(ts * 1000);
  return d.getFullYear() + '-' + (d.getMonth() + 1) + '-' + d.getDate();
}
function msgDayLabel(ts) {
  const d = new Date(ts * 1000);
  const now = new Date();
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const day = new Date(d.getFullYear(), d.getMonth(), d.getDate());
  const diff = Math.round((today - day) / 86400000);
  if (diff === 0) return 'Today';
  if (diff === 1) return 'Yesterday';
  return d.toLocaleDateString('en-GB',
    {day: 'numeric', month: 'short', year: 'numeric'});
}
function msgAvatarLetter(name) {
  const s = (name || '').trim();
  return s ? s.charAt(0).toUpperCase() : '?';
}
/* v6.2.19 (item 1): scroll helpers — the thread list is its OWN
   scroll container now (a fixed 100dvh chat box; the page itself
   never scrolls while a thread is open), so "at the bottom" means
   the LIST is near its bottom, and "scroll to y" scrolls the LIST.
   The v6.2.18 versions read window.scrollY / document.body height
   and scrolled the WINDOW — that is the typing-box jump: with the
   Android keyboard open the window's height and scroll position
   shift under the thread, so every poll re-render yanked the page.
   The names stay (old harness + callers), the meaning changes. */
function isNearPageBottom() {
  try {
    const l = document.getElementById('msg-list');
    if (!l) return true;
    return ((l.scrollTop || 0) + (l.clientHeight || 0)) >=
      ((l.scrollHeight || 0) - 80);
  } catch (e) { return true; }
}
function scrollPageTo(y) {
  try {
    const l = document.getElementById('msg-list');
    if (l) l.scrollTop = y;
  } catch (e) { /* no list (tests) */ }
}
/* v6.2.19 (item 2): the open thread survives a page reload — a
   reload used to drop the user to the Messages LIST (the thread
   lived only in MSG_STATE, and the #messages hash restores the
   list, never the thread). The key + scroll position ride in
   sessionStorage (per user, this tab only) and restoreMsgThread()
   reopens them on load. Every access is guarded: the frozen old
   harnesses have no sessionStorage, and a throw here must never
   break a send or an open. */
let MSG_RESTORE_SCROLL = null; // {top, atBottom} consumed by the next open
function msgThreadStoreKey() { return 'khp_msg_thread_' + BODY_USER; }
function persistMsgThread() {
  try {
    if (typeof sessionStorage === 'undefined') return;
    if (!MSG_STATE || !MSG_STATE.key) {
      sessionStorage.removeItem(msgThreadStoreKey());
      sessionStorage.removeItem(msgThreadStoreKey() + '_scroll');
      return;
    }
    sessionStorage.setItem(msgThreadStoreKey(), JSON.stringify({
      key: MSG_STATE.key, peer: MSG_STATE.peer,
      title: MSG_STATE.title, writable: MSG_STATE.writable}));
  } catch (e) { /* private mode / quota: the thread just won't restore */ }
}
function persistMsgScroll() {
  try {
    if (typeof sessionStorage === 'undefined') return;
    const l = document.getElementById('msg-list');
    if (!l || !MSG_STATE || !MSG_STATE.key) return;
    sessionStorage.setItem(msgThreadStoreKey() + '_scroll',
      JSON.stringify({top: l.scrollTop || 0,
                      atBottom: isNearPageBottom()}));
  } catch (e) { /* scroll restore is best-effort */ }
}
function readStoredMsgThread() {
  try {
    if (typeof sessionStorage === 'undefined') return null;
    return JSON.parse(sessionStorage.getItem(msgThreadStoreKey()) || 'null');
  } catch (e) { return null; }
}
function restoreMsgThread() {
  const st = readStoredMsgThread();
  if (!st || !st.key) return;
  // Seed the thread cache so openMsgThread finds its title /
  // writable without a thread-list fetch (the list has not loaded
  // yet on a fresh page load).
  if (typeof MSG_THREADS !== 'undefined') {
    MSG_THREADS[st.key] = {key: st.key, title: st.title || 'Messages',
                           writable: st.writable !== false};
  }
  try {
    if (typeof sessionStorage !== 'undefined') {
      const sc = JSON.parse(
        sessionStorage.getItem(msgThreadStoreKey() + '_scroll') || 'null');
      if (sc) MSG_RESTORE_SCROLL = sc;
    }
  } catch (e) { /* no stored scroll: open at the bottom */ }
  openMsgThread(st.key);
}
/* v6.2.19 (item 1): when the Android keyboard opens/closes, the
   visual viewport resizes — re-anchor the list so it never jumps:
   at the bottom stays at the bottom, scrolled-up stays exactly
   where it was. (The viewport meta's interactive-widget tag does
   the same for the fixed box; this is the second layer.) */
function onMsgViewportResize() {
  try {
    const t = document.getElementById('msg-thread');
    const list = document.getElementById('msg-list');
    if (!t || t.hidden || !list) return;
    if (isNearPageBottom()) list.scrollTop = list.scrollHeight;
  } catch (e) { /* resize anchoring is best-effort */ }
}
try {
  if (typeof window !== 'undefined' && window.visualViewport &&
      window.visualViewport.addEventListener) {
    window.visualViewport.addEventListener('resize', function () {
      if (typeof onMsgViewportResize === 'function') onMsgViewportResize();
    });
  }
} catch (e) { /* no visualViewport (tests / old browsers) */ }
let MSG_LIST_SIG = ''; // last rendered thread signature (item 8)
let MSG_THREADS_SIG = ''; // last rendered thread-list signature
let MSG_TYPING = false; // the peer is typing right now (item 7)
let MSG_THREAD_TIMER = null; // 3s thread poll while a thread is open
let MSG_TYPING_LAST_PING = 0; // client throttle: 1 ping / 3s
function updateMsgTyping() {
  const row = document.getElementById('msg-typing');
  if (!row) return;
  if (!MSG_TYPING || !MSG_STATE.key) { row.style.display = 'none'; return; }
  const label = (typeof ownerShort === 'function')
    ? ownerShort(MSG_STATE.peer) : (MSG_STATE.peer || '?');
  const txt = document.getElementById('msg-typing-text');
  if (txt) txt.textContent = label + ' is typing...';
  row.style.display = '';
}
function startMsgThreadPoll() {
  // v6.2.18 (item 7): while a thread is open, poll it every 3s —
  // the 30s dashboard poll is far too slow for a typing indicator
  // that expires after 5s. renderMsgList's signature skip makes
  // the re-render a no-op when nothing changed (item 8).
  stopMsgThreadPoll();
  MSG_THREAD_TIMER = setInterval(async () => {
    if (!MSG_STATE.key || MSG_STATE.key === 'admin|KHP') return;
    // v6.2.25 (item u): an active search owns the list — the
    // poll must not replace the filtered rows with the full
    // thread (refreshMsgThread re-runs the search instead).
    if (typeof MSG_SEARCH_Q !== 'undefined' && MSG_SEARCH_Q) return;
    try {
      const j = await api('/api/messages/thread/' +
        encodeURIComponent(MSG_STATE.key));
      renderMsgList(j.messages || [], j.peer_last_read_at || 0, undefined, j.peer_last_delivered_id || 0, j.pinned || null);
      MSG_TYPING = !!j.peer_typing;
      updateMsgTyping();
    } catch (e) { /* a failed tick just tries again in 3s */ }
  }, 3000);
}
function stopMsgThreadPoll() {
  if (MSG_THREAD_TIMER) {
    clearInterval(MSG_THREAD_TIMER);
    MSG_THREAD_TIMER = null;
  }
}
function onMsgInput() {
  // v6.2.20 (item h): grow the box while typing (the typed text
  // must stay visible — the old one-line input let it run off).
  if (typeof autoGrowMsgInput === 'function') autoGrowMsgInput();
  // v6.2.18 (item 7): typing ping, throttled to 1 per 3s and only
  // while there is text — fire-and-forget, never blocks typing.
  const inp = document.getElementById('msg-input');
  if (!inp || !inp.value.trim() || !MSG_STATE.key) return;
  const now = Date.now();
  if (now - MSG_TYPING_LAST_PING < 3000) return;
  MSG_TYPING_LAST_PING = now;
  try {
    const p = api('/api/messages/typing', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({key: MSG_STATE.key})});
    if (p && p.catch) p.catch(function () {});
  } catch (e) { /* typing is best-effort */ }
}
function goMessages(ev) {
  if (ev) ev.preventDefault();
  if (document.getElementById('msg-view')) {
    openMessages();
  } else {
    goTab('/dashboard').then(() => openMessages());
  }
  return false;
}
function openMessages() {
  captureBackB('place'); // v6.3.04: A place for the back step
  const main = document.getElementById('dash-view');
  const down = document.getElementById('down-view');
  const view = document.getElementById('msg-view');
  if (!view) return;
  if (main) main.hidden = true;
  if (down) down.hidden = true;
  // v6.2.16 (item 1): the stat cards live OUTSIDE #dash-view, so
  // they must be hidden here too — the Messages page shows ONLY
  // Messenger content.
  // v6.2.18 (item 2): the ROOT CAUSE of the v6.2.16 failure —
  // `.stats { display: grid }` in style.css BEATS the browser's
  // `[hidden] { display: none }` rule, so `stats.hidden = true`
  // did nothing visible on the real phone (the node harness fakes
  // `hidden` as truth, so its test passed while the phone still
  // showed the cards). Fixed in style.css with
  // `.stats[hidden] { display: none }`; the body class below is a
  // second layer (it survives snapshot restores, which rebuild
  // <main> from innerHTML), and reassertMsgView() re-hides the
  // cards on every quiet refresh while Messages is open.
  const stats = document.querySelector('.stats');
  if (stats) stats.hidden = true;
  if (document.body && document.body.classList) {
    document.body.classList.add('msg-open');
  }
  view.hidden = false;
  backToMsgList();
  // v6.2.19 (item 3): preserve the entry's state — replaceState
  // with null used to wipe the guard marker off the top entry.
  history.replaceState((typeof history.state !== 'undefined' && history.state) || null, '', '/dashboard#messages');
  window.scrollTo(0, 0);
}
function reassertMsgView() {
  // v6.2.18 (item 2): while the Messages view is open, the stat
  // cards (and the bottom pills, via body.msg-open) stay hidden —
  // called at the end of every quiet refresh + overview apply, so
  // no re-render can ever re-show them mid-conversation.
  const view = document.getElementById('msg-view');
  if (!view || view.hidden) return;
  const stats = document.querySelector('.stats');
  if (stats) stats.hidden = true;
  if (document.body && document.body.classList) {
    document.body.classList.add('msg-open');
  }
}
function closeMessages() {
  const main = document.getElementById('dash-view');
  const view = document.getElementById('msg-view');
  if (!view) return;
  view.hidden = true;
  if (main) main.hidden = false;
  const stats = document.querySelector('.stats');
  if (stats) stats.hidden = false;
  if (document.body && document.body.classList) {
    document.body.classList.remove('msg-open');
  }
  hideEmojiPicker();
  if (typeof hideAttachMenu === 'function') hideAttachMenu();
  // v6.2.18 (item 7): the 3s thread poll stops (guarded for the
  // frozen v6.2.17 harness, which lacks the poll helper).
  if (typeof stopMsgThreadPoll === 'function') stopMsgThreadPoll();
  // v6.2.19 (items 1+2, reload-restore fix — same as backToMsgList):
  // only forget the stored thread when one was actually open in
  // this page session; a fresh load must not wipe it before the
  // restore runs.
  const _hadThread = !!(typeof MSG_STATE !== 'undefined' && MSG_STATE && MSG_STATE.key);
  MSG_STATE = {key: null, peer: null, title: '', writable: true};
  // v6.2.19 (items 1+2): the thread overlay goes away with the
  // Messages view, and the stored thread is forgotten — a reload
  // after closing returns to the dashboard, never a stale thread.
  if (document.body && document.body.classList) {
    document.body.classList.remove('msg-thread-open');
  }
  if (_hadThread && typeof persistMsgThread === 'function') persistMsgThread();
  // v6.2.19 (item 3): preserve the entry's state (see openMessages).
  history.replaceState((typeof history.state !== 'undefined' && history.state) || null, '', '/dashboard');
  // v6.2.26 (item 15): back returns to where you came from — the
  // Messages pill in the bottom nav — so land on the dashboard
  // BOTTOM, not the top. openMessages() scrolled to 0 on entry and
  // this function used to scroll nowhere, leaving the dashboard at
  // the top. The thread-level back (msgBack with a thread open ->
  // backToMsgList) is unchanged — this is only the list -> dashboard
  // step.
  // v6.3.04: back to the EXACT dashboard place he opened
  // Messages from; the old bottom landing is only the
  // fallback when nothing was captured.
  const _st = (typeof readBackB === 'function') ? readBackB() : null;
  if (_st && (_st.kind === 'place' || _st.kind === 'list')) {
    const _y = _st.dashScrollY || 0;
    const _wasB = _st.kind === 'list';
    clearBackB();
    BACK_B_AT = _wasB;
    try { window.scrollTo(0, _y); } catch (e) {}
  } else {
    try {
      var _bh = Math.max(
        (document.body && document.body.scrollHeight) || 0,
        (document.documentElement && document.documentElement.scrollHeight) || 0);
      window.scrollTo(0, _bh);
    } catch (e) {}
  }
}
function msgBack() {
  if (MSG_STATE.key) backToMsgList();
  else closeMessages();
}
function fmtMsgTime(ts) {
  return new Date(ts * 1000).toLocaleString('en-GB', {day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit'});
}
async function refreshMsgBadge() {
  const badge = document.getElementById('msg-badge');
  if (!badge) return;
  try {
    const j = await api('/api/messages/unread');
    const n = j.unread || 0;
    badge.hidden = n === 0;
    badge.textContent = n > 99 ? '99+' : String(n);
    // v6.2.86: dashboard-top message bar rides this same poll —
    // appears with unread, gone once read (n back to 0).
    if (typeof TOP_BARS !== 'undefined') {
      TOP_BARS.msg = n > 0
        ? {unread: n, sender: j.latest_sender || '',
           thread_key: j.latest_thread_key || null}
        : null;
      if (typeof renderTopBars === 'function') renderTopBars();
    }
    const total = document.getElementById('msg-total-badge');
    if (total) { total.hidden = n === 0; total.textContent = n > 99 ? '99+' : String(n); }
  } catch (e) { /* badge stays as-is on a failed poll */ }
}
let MSG_THREADS = {};
let MSG_PEERS = [];
let MSG_PEERS_SIG = ''; // last rendered peer-list signature (v6.2.24 item 13)
async function renderMsgPeers() {
  // v6.2.16 (item 5): who the caller may START a chat with — the
  // admin sees every reseller; a reseller sees KHP + their group
  // peers. Tapping a peer opens a fresh 1:1 thread (the key is
  // derived from the two usernames, exactly as the server does).
  const wrap = document.getElementById('msg-peer-list');
  if (!wrap) return;
  try {
    const j = await api('/api/messages/peers');
    MSG_PEERS = j.peers || [];
    // v6.2.24 (item 13): unchanged-skip, like the thread list —
    // the 30s poll rebuilt this list on EVERY tick (the list
    // jumping/duplicating mid-refresh). Signature: peer names +
    // presence (online/label). (typeof guard: frozen old harnesses
    // extract this function without the sig variable.)
    const sig = MSG_PEERS.map(function (p) {
      return (p.username || p.display_name || '') + '|' +
        (p.presence ? (p.presence.online ? '1' : '0') + ':' +
          (p.presence.label || '') : '');
    }).join('|');
    if (typeof MSG_PEERS_SIG !== 'undefined' && sig === MSG_PEERS_SIG) return;
    MSG_PEERS_SIG = sig;
    if (!MSG_PEERS.length) { wrap.innerHTML = ''; return; }
    wrap.innerHTML = '<div class="msg-sec-label">' +
      (IS_ADMIN ? 'Message a reseller' : 'Message') + '</div>' +
      MSG_PEERS.map((p, i) =>
        '<button type="button" class="msg-thread-row" onclick="openNewMsgThread(' + i + ')">' +
        '<span class="msg-thread-text"><span class="msg-thread-name">' + esc(p.display_name) + '</span><br>' +
        '<span class="msg-thread-preview">Tap to start a chat</span>' +
        // v6.2.17 (item 3): presence under the peer name (green
        // dot + Online, or Offline • N min/hr/day ago). Guarded —
        // old cached peer rows carry no presence object.
        (p.presence ? '<br><span class="msg-presence"><span class="msg-dot ' +
          (p.presence.online ? 'online' : 'offline') + '"></span>' +
          esc(p.presence.label) + '</span>' : '') +
        '</span></button>').join('');
  } catch (e) {
    // v6.2.24 (item 13): clear the sig with the list, so the next
    // successful poll re-renders instead of skipping on a stale sig.
    MSG_PEERS_SIG = '';
    wrap.innerHTML = '';
  }
}
async function renderMsgThreads() {
  const list = document.getElementById('msg-thread-list');
  if (!list) return;
  // v6.2.25 (item g): chat-list long-press binds once (delegation
  // on #msg-thread-list) — same pattern as bindMsgLongPress.
  if (typeof bindMsgThreadLongPress === 'function') bindMsgThreadLongPress();
  await renderMsgPeers();
  // v6.2.24 (item 13): retry the threads fetch ONCE (~1s) before
  // showing the error. A single failed tick used to wipe the whole
  // list, and the old catch never cleared MSG_THREADS_SIG — so the
  // next successful refresh with unchanged data hit the early
  // return below and left the stale "Could not load messages" on
  // screen forever. While the retry runs, the last good list stays
  // visible (innerHTML is only touched once the retry fails too).
  let j = null;
  let lastErr = null;
  for (let _attempt = 0; _attempt < 2; _attempt++) {
    try {
      j = await api('/api/messages/threads');
      lastErr = null;
      break;
    } catch (e) {
      lastErr = e;
      if (_attempt === 0) {
        await new Promise(function (res) { setTimeout(res, 1000); });
      }
    }
  }
  if (lastErr) {
    // The sig is cleared with the error, so the next successful
    // refresh always re-renders — even when the data is unchanged.
    MSG_THREADS_SIG = '';
    // v6.2.48: a 401 here means the session died server-side
    // ("login required" / "session expired") — the user never
    // logged out, so offer re-login instead of a dead error. Any
    // other failure keeps the old message (and the last good list
    // stays visible until this point — innerHTML is only touched
    // now).
    const authErr = /login required|session expired|session revoked/i.test(lastErr.message || '');
    list.innerHTML = authErr
      ? '<div class="msg-empty">Session expired.<br><button type="button" class="btn block" onclick="location.href=\'/login\'">Log in again</button></div>'
      : '<div class="msg-empty">Could not load messages: ' + esc(lastErr.message) + '</div>';
    return;
  }
  const threads = j.threads || [];
  MSG_THREADS = {};
  threads.forEach(t => { MSG_THREADS[t.key] = t; });
  if (!threads.length) {
    MSG_THREADS_SIG = '';
    list.innerHTML = '<div class="msg-empty">' +
      (IS_ADMIN ? 'No messages yet.' : 'No messages yet — tap below to message KHP.') + '</div>' +
      (IS_ADMIN ? '' : '<button type="button" class="btn block" onclick="openNewKHPThread()">Message KHP</button>');
    return;
  }
  // v6.2.18 (item 8): skip the rewrite when the list is
  // unchanged — the 30s poll rebuilt it every tick (same jump
  // as the thread view). v6.2.18 (item 7): each row shows the
  // last message AND its time under the (green) name.
  // (typeof guard for fmtMsgTimeShort: the frozen v6.2.17
  // harness extracts this function without the new helper.)
  const _short = typeof fmtMsgTimeShort === 'function' ? fmtMsgTimeShort : function () { return ''; };
  const sig = threads.map(t => t.key + ':' + t.last_at + ':' +
    (t.unread || 0) + ':' + (t.pinned ? 1 : 0)).join('|');
  if (typeof MSG_THREADS_SIG !== 'undefined' && sig === MSG_THREADS_SIG) return;
  MSG_THREADS_SIG = sig;
  // v6.2.21 (item 9): the section heading is "CHAT LISTS" (was
  // "Chats") — the user asked for that wording; the blue-box
  // styling comes from .msg-sec-label. The frozen v6.2.16
  // harness still pins "Chats" — classified intentional in the
  // v6.2.21 suite.
  list.innerHTML = '<div class="msg-sec-label">CHAT LISTS</div>' + threads.map(t =>
    '<button type="button" class="msg-thread-row" data-tkey="' + esc(t.key) + '" onclick="openMsgThread(\'' + esc(t.key) + '\')">' +
    '<span class="msg-thread-text"><span class="msg-thread-name">' + esc(t.title) + '</span><br>' +
    '<span class="msg-thread-preview">' + esc(t.last_sender) + ': ' + esc(t.last_body) + ' • ' + _short(t.last_at) + '</span></span>' +
    // v6.2.25 (item g): a pinned thread carries a PINNED pill
    // (server sorts pinned rows to the top).
    (t.pinned ? '<span class="msg-pinned-pill">PINNED</span>' : '') +
    (t.unread ? '<span class="msg-unread">' + (t.unread > 99 ? '99+' : t.unread) + '</span>' : '') +
    '</button>').join('');
}
function backToMsgList() {
  // v6.2.19 (items 1+2, reload-restore fix): only FORGET the stored
  // thread when a thread was actually open in THIS page session.
  // openMessages() calls backToMsgList() on every load — including a
  // reload into #messages — and the unconditional persist below used
  // to wipe the stored thread BEFORE restoreMsgThread() could read
  // it, so a reload never restored the thread at all. When no thread
  // was open (fresh load, or already back on the list) there is
  // nothing to forget and the stored thread survives for the restore.
  const _hadThread = !!(typeof MSG_STATE !== 'undefined' && MSG_STATE && MSG_STATE.key);
  MSG_STATE = {key: null, peer: null, title: '', writable: true};
  hideEmojiPicker();
  clearMsgFile();
  // v6.2.19 (items 1+2): leave the thread overlay + forget the
  // stored thread — a reload now returns to the list, never to the
  // thread that was just closed. (typeof guard: the frozen old
  // harnesses extract this function without the persist helper.)
  if (document.body && document.body.classList) {
    document.body.classList.remove('msg-thread-open');
  }
  if (_hadThread && typeof persistMsgThread === 'function') persistMsgThread();
  // v6.2.18 (item 7/8): typeof guards — the frozen v6.2.17 harness
  // extracts this function without the new poll/typing helpers.
  if (typeof stopMsgThreadPoll === 'function') stopMsgThreadPoll();
  MSG_TYPING = false;
  MSG_LIST_SIG = ''; // v6.2.18 (item 8): next open re-renders fresh
  // v6.2.25 (item u): leaving the thread clears any search.
  if (typeof resetMsgSearch === 'function') resetMsgSearch();
  if (typeof updateMsgTyping === 'function') updateMsgTyping();
  // v6.2.17 (item 3): the thread header status belongs to the
  // open thread only — hide it back on the list.
  const st = document.getElementById('msg-thread-status');
  if (st) { st.hidden = true; st.innerHTML = ''; }
  // v6.2.18 (item 7): the header avatar belongs to the thread too.
  const av = document.getElementById('msg-thread-avatar');
  if (av) av.style.display = 'none';
  const list = document.getElementById('msg-thread-list');
  const peerList = document.getElementById('msg-peer-list');
  const thread = document.getElementById('msg-thread');
  const title = document.getElementById('msg-title');
  if (list) list.hidden = false;
  if (peerList) peerList.hidden = false;
  if (thread) thread.hidden = true;
  if (title) title.textContent = 'Messages';
  renderMsgThreads();
}
async function openMsgThread(key) {
  // v6.2.25 (item g): the ghost click from a long-press release
  // (touch fires click right after the 500ms hold) must not open
  // the thread behind the sheet. The sheet stamps
  // MSG_THREAD_LP_SUPPRESS when it opens; ignore opens within
  // 700ms of it, and while any action sheet is still open.
  if (typeof MSG_THREAD_LP_SUPPRESS !== 'undefined' &&
      Date.now() - MSG_THREAD_LP_SUPPRESS < 700) return;
  const _sheet = document.getElementById('msg-action-sheet');
  if (_sheet && !_sheet.hidden) return;
  // Title / writable / peer come from the MSG_THREADS cache (never
  // from inline onclick strings — a display name with an apostrophe
  // would break the handler). A fresh KHP thread (no messages yet)
  // is opened via openNewKHPThread() with a synthetic key.
  const t = MSG_THREADS[key] || {};
  const title = t.title || 'Messages';
  const writable = t.writable !== false;
  const peer = (key.split('|').filter(p => p !== BODY_USER)[0]) || 'admin';
  MSG_STATE = {key: key, peer: peer, title: title, writable: writable};
  // v6.2.19 (items 1+2): the thread opens as the fixed chat box
  // (body.msg-thread-open), and the open thread is stored so a
  // reload reopens it. (typeof guard: the frozen old harnesses
  // extract this function without the persist helper.)
  if (document.body && document.body.classList) {
    document.body.classList.add('msg-thread-open');
  }
  if (typeof persistMsgThread === 'function') persistMsgThread();
  const list = document.getElementById('msg-thread-list');
  const peerList = document.getElementById('msg-peer-list');
  const thread = document.getElementById('msg-thread');
  const titleEl = document.getElementById('msg-title');
  const threadTitle = document.getElementById('msg-thread-title');
  const inputRow = document.getElementById('msg-input-row');
  const msgList = document.getElementById('msg-list');
  if (!thread) return;
  if (list) list.hidden = true;
  if (peerList) peerList.hidden = true;
  thread.hidden = false;
  // v6.2.20 (item e): pull-to-refresh inside the thread, in place.
  if (typeof bindThreadPtr === 'function') bindThreadPtr();
  if (titleEl) titleEl.textContent = 'Messages';
  if (threadTitle) threadTitle.textContent = title;
  // v6.2.18 (item 7): green avatar circle with the peer's initial.
  // (typeof guard: the frozen v6.2.17 harness extracts this
  // function without msgAvatarLetter.)
  const _avLetter = typeof msgAvatarLetter === 'function' ? msgAvatarLetter : function (n) { const s = (n || '').trim(); return s ? s.charAt(0).toUpperCase() : '?'; };
  const av = document.getElementById('msg-thread-avatar');
  if (av) { av.style.display = ''; av.textContent = _avLetter(title); }
  if (inputRow) inputRow.style.display = writable ? '' : 'none';
  if (msgList) msgList.innerHTML = '<div class="spin">Loading…</div>';
  MSG_LIST_SIG = ''; // v6.2.18 (item 8): fresh open re-renders
  // v6.2.25 (item u): a search never survives a thread change.
  if (typeof resetMsgSearch === 'function') resetMsgSearch();
  // v6.2.24 (item 10): long-press sheet binds once (delegation on
  // #msg-list); a reply draft never survives a thread change.
  if (typeof bindMsgLongPress === 'function') bindMsgLongPress();
  if (typeof clearMsgReply === 'function') clearMsgReply();
  // v6.2.18 (item 7): 3s poll for typing + new msgs (guarded for
  // the frozen v6.2.17 harness, which lacks the poll helper).
  if (typeof startMsgThreadPoll === 'function') startMsgThreadPoll();
  try {
    const j = await api('/api/messages/thread/' + encodeURIComponent(key));
    // v6.2.21 (item 10): the fetch above does NOT mark the thread
    // read (the 30s poll fetches the same route). The EXPLICIT
    // open does — a dedicated POST, retried up to 2 more times
    // (3 tries total) so a flaky network cannot silently drop the
    // stamp the way the old fire-and-forget POST did (its errors
    // were swallowed). The retry chain runs in the background and
    // is never awaited, so a slow stamp never blocks the render;
    // on success the unread badge refreshes at once, so the count
    // drops promptly instead of waiting for the 30s poll. The
    // poll never calls this.
    (async function () {
      for (let _i = 0; _i < 3; _i++) {
        try {
          await api('/api/messages/read', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({key: key})});
          if (typeof refreshMsgBadge === 'function') refreshMsgBadge();
          return;
        } catch (e2) {
          if (_i < 2) await new Promise(function (res) { setTimeout(res, 200); });
        }
      }
    })();
    // v6.2.17 (item 3): peer presence under the thread title.
    const st = document.getElementById('msg-thread-status');
    if (st) {
      if (j.peer_presence) {
        st.hidden = false;
        st.innerHTML = '<span class="msg-dot ' +
          (j.peer_presence.online ? 'online' : 'offline') + '"></span><span>' +
          esc(j.peer_presence.label) + '</span>';
      } else { st.hidden = true; st.innerHTML = ''; }
    }
    renderMsgList(j.messages || [], j.peer_last_read_at || 0, true, j.peer_last_delivered_id || 0, j.pinned || null);
    // v6.2.19 (item 2): a reload restores the exact scroll position
    // the user was reading at (scrolled-up stays scrolled-up); a
    // fresh open pins to the bottom (the true above). Consumed once.
    if (typeof MSG_RESTORE_SCROLL !== 'undefined' && MSG_RESTORE_SCROLL) {
      const _rs = MSG_RESTORE_SCROLL;
      MSG_RESTORE_SCROLL = null;
      const _ml = document.getElementById('msg-list');
      if (_ml) {
        try {
          _ml.scrollTop = _rs.atBottom ? _ml.scrollHeight : (_rs.top || 0);
        } catch (e) { /* restore is best-effort */ }
      }
    }
    // v6.2.18 (item 7): the peer's typing state rides the thread
    // fetch — show the indicator under the messages. (typeof
    // guard: the frozen v6.2.17 harness lacks updateMsgTyping.)
    MSG_TYPING = !!j.peer_typing;
    if (typeof updateMsgTyping === 'function') updateMsgTyping();
    if (j.writable === false && inputRow) inputRow.style.display = 'none';
    refreshMsgBadge();
  } catch (e) {
    if (typeof MSG_RESTORE_SCROLL !== 'undefined') MSG_RESTORE_SCROLL = null;
    if (msgList) msgList.innerHTML = '<div class="msg-empty">Could not load this thread: ' + esc(e.message) + '</div>';
  }
}
function openNewMsgThread(idx) {
  // v6.2.16 (item 5): tap a peer in the "Message a reseller" list.
  const p = MSG_PEERS[idx];
  if (!p) return;
  openNewThread(p.username, p.display_name);
}
function openNewThread(peer, title) {
  // No messages with this peer yet — an empty thread, ready to send.
  // The thread key is the two usernames sorted, exactly as the
  // server derives it (thread_key_for), so the first send lands in
  // the right thread with no synthetic key.
  const key = [BODY_USER, peer].sort().join('|');
  MSG_STATE = {key: key, peer: peer, title: title, writable: true};
  // v6.2.19 (items 1+2): fixed chat box + stored thread (see
  // openMsgThread — same guards, same reason).
  if (document.body && document.body.classList) {
    document.body.classList.add('msg-thread-open');
  }
  if (typeof persistMsgThread === 'function') persistMsgThread();
  const list = document.getElementById('msg-thread-list');
  const peerList = document.getElementById('msg-peer-list');
  const thread = document.getElementById('msg-thread');
  const threadTitle = document.getElementById('msg-thread-title');
  const inputRow = document.getElementById('msg-input-row');
  const msgList = document.getElementById('msg-list');
  if (!thread) return;
  if (list) list.hidden = true;
  if (peerList) peerList.hidden = true;
  thread.hidden = false;
  // v6.2.20 (item e): pull-to-refresh inside the thread, in place.
  if (typeof bindThreadPtr === 'function') bindThreadPtr();
  if (threadTitle) threadTitle.textContent = title;
  // v6.2.18 (item 7): green avatar circle with the peer's initial
  // (typeof guard: the frozen v6.2.17 harness extracts this
  // function without msgAvatarLetter).
  const _avLetter2 = typeof msgAvatarLetter === 'function' ? msgAvatarLetter : function (n) { const s = (n || '').trim(); return s ? s.charAt(0).toUpperCase() : '?'; };
  const av = document.getElementById('msg-thread-avatar');
  if (av) { av.style.display = ''; av.textContent = _avLetter2(title); }
  if (inputRow) inputRow.style.display = '';
  if (msgList) msgList.innerHTML = '';
  MSG_LIST_SIG = ''; // v6.2.18 (item 8): fresh open re-renders
  // v6.2.18 (item 7): 3s poll for typing + new msgs (guarded for
  // the frozen v6.2.17 harness, which lacks the poll helper).
  if (typeof startMsgThreadPoll === 'function') startMsgThreadPoll();
  // v6.2.17 (item 3): peer presence under the title, from the
  // cached peer row (a fresh thread has no fetch to carry it).
  // A fresh thread has no messages, so no read is stamped here —
  // the explicit-open read happens in openMsgThread only.
  const st = document.getElementById('msg-thread-status');
  if (st) {
    const cached = (typeof MSG_PEERS !== 'undefined' ? MSG_PEERS : [])
      .filter(function (p) { return p.username === peer; })[0];
    if (cached && cached.presence) {
      st.hidden = false;
      st.innerHTML = '<span class="msg-dot ' +
        (cached.presence.online ? 'online' : 'offline') + '"></span><span>' +
        esc(cached.presence.label) + '</span>';
    } else { st.hidden = true; st.innerHTML = ''; }
  }
  const inp = document.getElementById('msg-input');
  if (inp) inp.focus();
}
function openNewKHPThread() {
  openNewThread('admin', 'KHP');
}
function linkifyText(s) {
  // v6.2.16 (item 6): pasted links become clickable (new tab).
  // Escape first, then linkify — the href is built from the escaped
  // text, so a URL with & stays correct (&amp; in the attribute).
  // Trailing punctuation (.,;:!?) is kept out of the link.
  return esc(s).replace(/https?:\/\/[^\s<>"']+/g, function (u) {
    let tail = '';
    while (u.length && /[.,;:!?]/.test(u[u.length - 1])) {
      tail = u[u.length - 1] + tail;
      u = u.slice(0, -1);
    }
    if (!u) return tail;
    return '<a href="' + u + '" target="_blank" rel="noopener">' + u + '</a>' + tail;
  });
}
function renderMsgList(messages, peerLastReadAt, scrollToBottom, peerLastDeliveredId, pinned) {
  const msgList = document.getElementById('msg-list');
  if (!msgList) return;
  // v6.2.18 (item 7/8): the new helpers below are separate
  // functions in the real file — but the FROZEN v6.2.17 harness
  // extracts functions selectively, so resolve them defensively
  // (typeof never throws for a missing function). In the real app
  // they are always present; the fallbacks only keep the old
  // harness green.
  const _nearBottom = typeof isNearPageBottom === 'function' ? isNearPageBottom : function () { return true; };
  const _scrollTo = typeof scrollPageTo === 'function' ? scrollPageTo : function (y) { try { var l = document.getElementById('msg-list'); if (l) l.scrollTop = y; } catch (e) {} };
  const _typing = typeof updateMsgTyping === 'function' ? updateMsgTyping : function () {};
  const _clock = typeof fmtMsgClock === 'function' ? fmtMsgClock : function (ts) { return new Date(ts * 1000).toLocaleTimeString('en-US', {hour: 'numeric', minute: '2-digit'}); };
  const _dayKey = typeof msgDayKey === 'function' ? msgDayKey : function (ts) { const d = new Date(ts * 1000); return d.getFullYear() + '-' + (d.getMonth() + 1) + '-' + d.getDate(); };
  const _dayLabel = typeof msgDayLabel === 'function' ? msgDayLabel : function () { return 'Today'; };
  const _avatar = typeof msgAvatarLetter === 'function' ? msgAvatarLetter : function (n) { const s = (n || '').trim(); return s ? s.charAt(0).toUpperCase() : '?'; };
  // v6.2.18 (item 8): SKIP the rewrite when nothing changed — the
  // 30s poll and the 3s thread poll used to rebuild the whole list
  // innerHTML on every tick, and renderMsgList ended with an
  // unconditional `scrollTop = scrollHeight` yank. Together they
  // are the page-jumping bug: the list rebuilt + jumped to the
  // bottom while the user was typing or reading above. The
  // signature is (count, last id, last time, Seen clock, Delivered
  // id) — any new message, or a Seen/Delivered change, still
  // re-renders.
  const last = messages.length ? messages[messages.length - 1] : null;
  // v6.2.24 (item 10): reactions / replies / the pin change the
  // render without changing the last message — fold them into the
  // signature, or the skip below would swallow a reaction tap.
  let _reactSig = '';
  for (let _ri = 0; _ri < messages.length; _ri++) {
    const _rm = messages[_ri];
    if ((_rm.reactions && _rm.reactions.length) || _rm.reply_to) {
      _reactSig += _rm.id + ':' +
        ((_rm.reactions || []).map(function (r) { return r.emoji + r.count + (r.mine ? 'm' : ''); }).join(',')) +
        ':' + (_rm.reply_to ? _rm.reply_to.id : 0) + ';';
    }
  }
  const sig = messages.length + ':' +
    (last ? last.id + ':' + last.created_at : '0') + ':' +
    (peerLastReadAt || 0) + ':' + (peerLastDeliveredId || 0) + ':' +
    (pinned ? pinned.id : 0) + ':' + _reactSig;
  if (typeof MSG_LIST_SIG !== 'undefined' && sig === MSG_LIST_SIG) { _typing(); return; }
  // Capture the scroll position BEFORE the rebuild: a user at (or
  // near) the bottom follows new messages down; a user reading
  // above keeps their exact position — never yanked. The position
  // lives on the LIST (v6.2.19 item 1), never on the window.
  const atBottom = _nearBottom();
  let prevY = 0;
  try { prevY = msgList.scrollTop || 0; } catch (e) { prevY = 0; }
  MSG_LIST_SIG = sig;
  // v6.2.21 (item 8): Seen under MY latest message — the last
  // message I sent, wherever it sits in the thread — whenever the
  // peer opened the thread at or after it was created
  // (peerLastReadAt from the thread fetch). The old "still the
  // thread's last message" condition is GONE: a peer reply after
  // my message no longer hides the Seen (sample A). Delivered
  // (grey) under the same message when the peer's client fetched
  // the thread (peerLastDeliveredId >= its id) but has not opened
  // it yet; Seen (green) replaces Delivered once they open it
  // (sample B). A thread the peer never fetched shows neither.
  let seenIdx = -1;
  let deliveredIdx = -1;
  let lastMineIdx = -1;
  for (let i = messages.length - 1; i >= 0; i--) {
    if (messages[i].sender === BODY_USER) { lastMineIdx = i; break; }
  }
  if (lastMineIdx >= 0) {
    const lastMine = messages[lastMineIdx];
    if (peerLastReadAt && lastMine.created_at <= peerLastReadAt)
      seenIdx = lastMineIdx;
    else if (peerLastDeliveredId && lastMine.id &&
      lastMine.id <= peerLastDeliveredId)
      deliveredIdx = lastMineIdx;
  }
  // v6.2.18 (item 7): cooler thread — avatar circles on their
  // messages, bubbles (mine blue right, theirs grey left), the
  // time INSIDE the bubble, a "Today" date separator when the day
  // changes, photo messages as images. The sender name line is
  // gone (the avatar identifies the sender, like the sample).
  // v6.2.24 (W3, items 10-11): the rendered messages + pin are
  // kept for the long-press sheet (mine vs theirs, pinned state).
  // (typeof guards: the frozen old harnesses extract this function
  // without the v6.2.24 block, so the lets may not exist there.)
  if (typeof MSG_LAST_MESSAGES !== 'undefined') MSG_LAST_MESSAGES = messages;
  if (typeof MSG_LAST_PINNED !== 'undefined') MSG_LAST_PINNED = pinned || null;
  let html = '';
  // v6.2.24 (item 10): the pinned message — a bar under the
  // thread header (the list sits right under it), tap scrolls to
  // the message.
  if (pinned) {
    html += '<div class="msg-pinned-bar" onclick="scrollToMsg(' + pinned.id + ')">' +
      '<span class="msg-pinned-pin">📌</span><span class="msg-pinned-text"><b>' +
      esc(pinned.sender_name) + ':</b> ' + esc(pinned.body) + '</span></div>';
  }
  let lastDay = '';
  messages.forEach((m, i) => {
    const day = _dayKey(m.created_at);
    if (day !== lastDay) {
      html += '<div class="msg-date-sep"><span>' +
        esc(_dayLabel(m.created_at)) + '</span></div>';
      lastDay = day;
    }
    // v6.2.24 (item 11): a missed call is a CENTRED grey row — no
    // bubble, no avatar, no long-press menu (no data-mid, so the
    // sheet can never open on it).
    if (m.msg_kind === 'missed_call') {
      html += '<div class="msg-missed"><span>☎ Missed voice call — ' +
        _clock(m.created_at) + '</span></div>';
      return;
    }
    const mine = m.sender === BODY_USER;
    let media = '';
    if (m.attach_kind === 'photo' && m.attach_url) {
      media = '<a href="' + esc(m.attach_url) + '" target="_blank" rel="noopener"><img class="msg-img" src="' + esc(m.attach_url) + '" alt="Photo"></a>';
    } else if (m.attach_kind === 'video' && m.attach_url) {
      media = '<video class="msg-video" src="' + esc(m.attach_url) + '" controls preload="metadata"></video>';
    } else if (m.attach_kind === 'audio' && m.attach_url) {
      // v6.2.20 (item g): voice/audio note — a player in the bubble.
      media = '<audio class="msg-audio" src="' + esc(m.attach_url) + '" controls preload="metadata"></audio>';
    } else if (m.attach_kind === 'file' && m.attach_url) {
      // v6.2.20 (item g): generic file — a download chip with the
      // original filename (the label is stored, never a path).
      media = '<a class="msg-file-chip" href="' + esc(m.attach_url) + '" target="_blank" rel="noopener" download>' +
        '<span>&#11015;</span><span>' + esc(m.attach_name || 'File') + '</span></a>';
    }
    const text = m.body ? '<div>' + linkifyText(m.body) + '</div>' : '';
    // v6.2.24 (item 10): the reply quote above the bubble.
    const quote = m.reply_to ?
      '<div class="msg-quote"><b>' + esc(m.reply_to.sender_name) + ':</b> ' +
      esc(m.reply_to.body) + '</div>' : '';
    // v6.2.24 (item 10): reaction chips under the bubble — tap
    // toggles your reaction with that emoji.
    const reacts = (m.reactions && m.reactions.length) ?
      '<div class="msg-reactions">' + m.reactions.map(function (r) {
        return '<button type="button" class="msg-react-chip' + (r.mine ? ' mine' : '') +
          '" onclick="toggleMsgReaction(' + m.id + ', \'' + r.emoji + '\')">' +
          r.emoji + ' ' + r.count + '</button>';
      }).join('') + '</div>' : '';
    html += '<div class="msg-row ' + (mine ? 'mine' : 'theirs') + '" data-mid="' + m.id + '">' +
      (mine ? '' : '<span class="msg-avatar">' +
        esc(_avatar(m.sender_name)) + '</span>') +
      '<div class="msg-bubble-wrap">' + quote +
      '<div class="msg-bubble ' + (mine ? 'mine' : 'theirs') + '">' +
      media + text +
      '<span class="msg-bubble-time">' + _clock(m.created_at) +
      '</span></div>' + reacts +
      (i === seenIdx ? '<div class="msg-seen">Seen</div>' :
        (i === deliveredIdx ? '<div class="msg-delivered">Delivered</div>' : '')) +
      '</div></div>';
  });
  if (!messages.length) {
    html = '<div class="msg-empty">No messages yet.</div>';
  }
  msgList.innerHTML = html;
  _typing();
  // v6.2.19 (item 1): scroll ONLY when the user was already at the
  // bottom (or the caller asked for it, e.g. opening a thread);
  // otherwise restore the exact pre-render position — on the LIST,
  // not the window (the v6.2.18 window scroll is what yanked the
  // page behind the thread when the keyboard was open).
  if (scrollToBottom || atBottom) {
    let h = 0;
    try { h = msgList.scrollHeight || 0; } catch (e) { h = 0; }
    _scrollTo(h);
  } else {
    _scrollTo(prevY);
  }
  // v6.2.19 (item 2): remember where the user was reading, so a
  // reload restores it. (typeof guard: the frozen old harnesses
  // extract this function without the persist helper.)
  if (typeof persistMsgScroll === 'function') persistMsgScroll();
}
/* v6.2.24 (W3, items 10-11): long-press a message -> Reply /
   Reaction / Pin / Delete for me / Delete for everyone, plus the
   missed-call row. One block, like the v6.2.22 call block below:
   the sheet + reply bar are created in JS (no template change),
   the long-press binds once by delegation on #msg-list (the list
   innerHTML is rebuilt on every render, so per-row listeners
   would die with it). Missed-call rows carry no data-mid, so the
   sheet can never open on them. */
const MSG_REACT_EMOJIS = ['❤️', '😂', '👍', '😮', '😢', '🙏'];
let MSG_LAST_MESSAGES = []; // last rendered thread (sheet lookups)
let MSG_LAST_PINNED = null; // the thread's pinned message, if any
let MSG_REPLY = null; // {id, sender_name, body} — the reply draft
// v6.2.25 (item u): in-thread search — the active query ('' = no
// search) + the input debounce timer. While a query is active
// the 3s poll and refreshMsgThread re-run the search instead of
// the full thread, so the filtered list is never clobbered.
let MSG_SEARCH_Q = '';
let MSG_SEARCH_TIMER = null;
let MSG_LP_BOUND = false; // long-press listeners bound once
let MSG_LP_TIMER = null;
let MSG_LP_MID = null;
function bindMsgLongPress() {
  if (MSG_LP_BOUND) return;
  const list = document.getElementById('msg-list');
  if (!list) return;
  MSG_LP_BOUND = true;
  const rowOf = function (ev) {
    const t = ev.target;
    if (!t || !t.closest) return null;
    return t.closest('.msg-row[data-mid]');
  };
  // 500ms hold opens the sheet; any move or lift cancels it.
  list.addEventListener('touchstart', function (ev) {
    const row = rowOf(ev);
    if (!row) return;
    MSG_LP_MID = row.getAttribute('data-mid');
    clearTimeout(MSG_LP_TIMER);
    MSG_LP_TIMER = setTimeout(function () {
      if (MSG_LP_MID) openMsgActionSheet(MSG_LP_MID);
    }, 500);
  }, {passive: true});
  list.addEventListener('touchmove', function () {
    MSG_LP_MID = null;
    clearTimeout(MSG_LP_TIMER);
  }, {passive: true});
  list.addEventListener('touchend', function () {
    clearTimeout(MSG_LP_TIMER);
  }, {passive: true});
  // Desktop: right-click opens the same sheet.
  list.addEventListener('contextmenu', function (ev) {
    const row = rowOf(ev);
    if (!row) return;
    try { ev.preventDefault(); } catch (e) {}
    openMsgActionSheet(row.getAttribute('data-mid'));
  });
}
function ensureMsgActionSheet() {
  let sheet = document.getElementById('msg-action-sheet');
  if (!sheet) {
    sheet = document.createElement('div');
    sheet.id = 'msg-action-sheet';
    sheet.hidden = true;
    document.body.appendChild(sheet);
    const back = document.createElement('div');
    back.id = 'msg-action-backdrop';
    back.hidden = true;
    back.onclick = closeMsgActionSheet;
    document.body.appendChild(back);
  }
  return sheet;
}
function openMsgActionSheet(mid) {
  const m = (MSG_LAST_MESSAGES || []).filter(function (x) { return String(x.id) === String(mid); })[0];
  if (!m) return;
  const sheet = ensureMsgActionSheet();
  const back = document.getElementById('msg-action-backdrop');
  const mine = m.sender === BODY_USER;
  const isPinned = MSG_LAST_PINNED && String(MSG_LAST_PINNED.id) === String(mid);
  const reacts = MSG_REACT_EMOJIS.map(function (e) {
    return '<button type="button" class="msg-sheet-emoji" onclick="sheetReact(' + m.id + ', \'' + e + '\')">' + e + '</button>';
  }).join('');
  sheet.innerHTML = '<div class="msg-sheet">' +
    '<div class="msg-sheet-reacts">' + reacts + '</div>' +
    '<button type="button" class="msg-sheet-btn" onclick="setMsgReply(' + m.id + ')">↩ Reply</button>' +
    '<button type="button" class="msg-sheet-btn" onclick="pinMsg(' + m.id + ', ' + (!isPinned) + ')">' +
    (isPinned ? '📌 Unpin' : '📌 Pin') + '</button>' +
    '<button type="button" class="msg-sheet-btn" onclick="deleteMsg(' + m.id + ', \'me\')">Delete for me</button>' +
    (mine ? '<button type="button" class="msg-sheet-btn msg-sheet-danger" onclick="deleteMsg(' + m.id + ', \'everyone\')">Delete for everyone</button>' : '') +
    '<button type="button" class="msg-sheet-btn" onclick="closeMsgActionSheet()">Cancel</button>' +
    '</div>';
  sheet.hidden = false;
  if (back) back.hidden = false;
}
function closeMsgActionSheet() {
  const sheet = document.getElementById('msg-action-sheet');
  if (sheet) sheet.hidden = true;
  const back = document.getElementById('msg-action-backdrop');
  if (back) back.hidden = true;
}
function sheetReact(mid, emoji) {
  closeMsgActionSheet();
  toggleMsgReaction(mid, emoji);
}
async function toggleMsgReaction(mid, emoji) {
  try {
    await api('/api/messages/' + mid + '/react', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({emoji: emoji})});
    refreshMsgThread();
  } catch (e) { toast('Reaction failed: ' + e.message); }
}
async function pinMsg(mid, pin) {
  closeMsgActionSheet();
  try {
    await api('/api/messages/' + mid + '/pin', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({pin: !!pin})});
    refreshMsgThread();
  } catch (e) { toast('Pin failed: ' + e.message); }
}
async function deleteMsg(mid, scope) {
  closeMsgActionSheet();
  try {
    await api('/api/messages/' + mid + '/delete', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({scope: scope})});
    refreshMsgThread();
  } catch (e) { toast('Delete failed: ' + e.message); }
}
/* v6.2.25 (item g): long-press a CHAT LISTS row -> Pin / Delete
   for me / Cancel. Same 500ms hold + delegation pattern as the
   message long-press above, but bound on #msg-thread-list — the
   peer rows in #msg-peer-list are NOT chats, so no sheet opens
   there. Pin is per-user (thread_pins): the thread stays at the
   TOP of MY list with a PINNED pill. Delete for me hides the
   thread from MY list only (thread_hidden); the other side
   keeps it. NO delete-for-everyone in this version. The sheet
   reuses the message sheet + backdrop (ensureMsgActionSheet).
   A long-press on touch ALSO fires a click on release — the
   sheet-open stamps MSG_THREAD_LP_SUPPRESS so openMsgThread
   ignores that ghost click (see the guard there). */
let MSG_THREAD_LP_BOUND = false; // long-press listeners bound once
let MSG_THREAD_LP_TIMER = null;
let MSG_THREAD_LP_KEY = null;
let MSG_THREAD_LP_SUPPRESS = 0; // Date.now() of the last sheet-open
function bindMsgThreadLongPress() {
  if (MSG_THREAD_LP_BOUND) return;
  const list = document.getElementById('msg-thread-list');
  if (!list) return;
  MSG_THREAD_LP_BOUND = true;
  const rowOf = function (ev) {
    const t = ev.target;
    if (!t || !t.closest) return null;
    return t.closest('.msg-thread-row[data-tkey]');
  };
  // 500ms hold opens the sheet; any move or lift cancels it.
  list.addEventListener('touchstart', function (ev) {
    const row = rowOf(ev);
    if (!row) return;
    MSG_THREAD_LP_KEY = row.getAttribute('data-tkey');
    clearTimeout(MSG_THREAD_LP_TIMER);
    MSG_THREAD_LP_TIMER = setTimeout(function () {
      if (MSG_THREAD_LP_KEY) openMsgThreadSheet(MSG_THREAD_LP_KEY);
    }, 500);
  }, {passive: true});
  list.addEventListener('touchmove', function () {
    MSG_THREAD_LP_KEY = null;
    clearTimeout(MSG_THREAD_LP_TIMER);
  }, {passive: true});
  list.addEventListener('touchend', function () {
    clearTimeout(MSG_THREAD_LP_TIMER);
  }, {passive: true});
  // Desktop: right-click opens the same sheet.
  list.addEventListener('contextmenu', function (ev) {
    const row = rowOf(ev);
    if (!row) return;
    try { ev.preventDefault(); } catch (e) {}
    openMsgThreadSheet(row.getAttribute('data-tkey'));
  });
}
function openMsgThreadSheet(key) {
  const t = (typeof MSG_THREADS !== 'undefined' && MSG_THREADS) ?
    MSG_THREADS[key] : null;
  if (!t) return;
  // The ghost click from the long-press release must not open
  // the thread behind the sheet (see openMsgThread guard).
  MSG_THREAD_LP_SUPPRESS = Date.now();
  const sheet = ensureMsgActionSheet();
  const back = document.getElementById('msg-action-backdrop');
  const pinned = !!t.pinned;
  sheet.innerHTML = '<div class="msg-sheet">' +
    '<div class="msg-sheet-title">' + esc(t.title) + '</div>' +
    '<button type="button" class="msg-sheet-btn" onclick="pinMsgThread(\'' +
    esc(key) + '\', ' + (!pinned) + ')">' +
    (pinned ? '📌 Unpin' : '📌 Pin') + '</button>' +
    '<button type="button" class="msg-sheet-btn msg-sheet-danger" onclick="hideMsgThread(\'' +
    esc(key) + '\')">Delete for me</button>' +
    '<button type="button" class="msg-sheet-btn" onclick="closeMsgThreadSheet()">Cancel</button>' +
    '</div>';
  sheet.hidden = false;
  if (back) {
    back.hidden = false;
    // Backdrop tap closes THIS sheet (and its green ring) —
    // closeMsgThreadSheet is a superset of closeMsgActionSheet,
    // so the message sheet keeps working too.
    back.onclick = closeMsgThreadSheet;
  }
  // The held row gets the green ring from the sample while the
  // sheet is open.
  const list = document.getElementById('msg-thread-list');
  if (list) {
    const row = list.querySelector(
      '.msg-thread-row[data-tkey="' + key + '"]');
    if (row) row.classList.add('lp-active');
  }
}
function closeMsgThreadSheet() {
  closeMsgActionSheet();
  const list = document.getElementById('msg-thread-list');
  if (list) {
    const rows = list.querySelectorAll('.msg-thread-row.lp-active');
    for (let i = 0; i < rows.length; i++) {
      rows[i].classList.remove('lp-active');
    }
  }
}
async function pinMsgThread(key, pin) {
  closeMsgThreadSheet();
  try {
    await api('/api/messages/thread/pin', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({key: key, pin: !!pin})});
    // The threads sig must not skip this re-render: the pin flag
    // is in the sig, but force it anyway — the list is cheap.
    if (typeof MSG_THREADS_SIG !== 'undefined') MSG_THREADS_SIG = '';
    renderMsgThreads();
  } catch (e) { toast('Pin failed: ' + e.message); }
}
async function hideMsgThread(key) {
  closeMsgThreadSheet();
  try {
    await api('/api/messages/thread/hide', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({key: key})});
    if (typeof MSG_THREADS_SIG !== 'undefined') MSG_THREADS_SIG = '';
    renderMsgThreads();
  } catch (e) { toast('Delete failed: ' + e.message); }
}
function scrollToMsg(mid) {
  const list = document.getElementById('msg-list');
  if (!list) return;
  const row = list.querySelector('[data-mid="' + mid + '"]');
  if (row && row.scrollIntoView) {
    try { row.scrollIntoView({behavior: 'smooth', block: 'center'}); } catch (e) { row.scrollIntoView(); }
  }
}
/* v6.2.25 (item u): search old messages INSIDE the open thread.
   Server-side, case-insensitive substring (body or attachment
   filename) — GET /api/messages/thread/<key>/search?q=. The
   list FILTERS to the matches (oldest first, same bubbles, no
   inline highlight — the simpler robust option); a result-count
   line shows above the list and × clears back to the full
   thread. The 3s poll + refreshMsgThread re-run the search
   while a query is active, so the filtered list is never
   clobbered. */
function onMsgSearchInput() {
  const inp = document.getElementById('msg-search-input');
  if (!inp || !MSG_STATE.key) return;
  const q = inp.value.trim();
  clearTimeout(MSG_SEARCH_TIMER);
  MSG_SEARCH_TIMER = setTimeout(function () {
    if (!q) { clearMsgSearch(); return; }
    runMsgSearch(q);
  }, 300);
}
async function runMsgSearch(q) {
  if (!MSG_STATE.key) return;
  MSG_SEARCH_Q = q;
  const clr = document.getElementById('msg-search-clear');
  if (clr) clr.hidden = false;
  try {
    const j = await api('/api/messages/thread/' +
      encodeURIComponent(MSG_STATE.key) + '/search?q=' +
      encodeURIComponent(q));
    // The user may have cleared the search while the fetch ran.
    if (MSG_SEARCH_Q !== q) return;
    renderMsgList(j.messages || [], 0, false, 0, null);
    const info = document.getElementById('msg-search-info');
    if (info) {
      info.hidden = false;
      info.textContent = (j.count || 0) + ' result' +
        ((j.count || 0) === 1 ? '' : 's') + ' for "' + q + '"';
    }
    // Matches read oldest-first, from the top.
    const list = document.getElementById('msg-list');
    if (list) { try { list.scrollTop = 0; } catch (e) {} }
  } catch (e) {
    const info = document.getElementById('msg-search-info');
    if (info) {
      info.hidden = false;
      info.textContent = 'Search failed: ' + e.message;
    }
  }
}
function clearMsgSearch() {
  if (!MSG_SEARCH_Q) { resetMsgSearch(); return; }
  resetMsgSearch();
  MSG_LIST_SIG = ''; // force the full thread to re-render
  refreshMsgThread();
}
function resetMsgSearch() {
  MSG_SEARCH_Q = '';
  if (MSG_SEARCH_TIMER) {
    clearTimeout(MSG_SEARCH_TIMER);
    MSG_SEARCH_TIMER = null;
  }
  const inp = document.getElementById('msg-search-input');
  if (inp) inp.value = '';
  const clr = document.getElementById('msg-search-clear');
  if (clr) clr.hidden = true;
  const info = document.getElementById('msg-search-info');
  if (info) { info.hidden = true; info.textContent = ''; }
}
function ensureMsgReplyBar() {
  let bar = document.getElementById('msg-reply-bar');
  if (!bar) {
    bar = document.createElement('div');
    bar.id = 'msg-reply-bar';
    bar.className = 'msg-reply-bar';
    bar.hidden = true;
    const row = document.getElementById('msg-input-row');
    if (row && row.parentNode) row.parentNode.insertBefore(bar, row);
  }
  return bar;
}
function setMsgReply(mid) {
  const m = (MSG_LAST_MESSAGES || []).filter(function (x) { return String(x.id) === String(mid); })[0];
  closeMsgActionSheet();
  if (!m) return;
  MSG_REPLY = {id: m.id, sender_name: m.sender_name,
    body: (m.body || '').slice(0, 100)};
  const bar = ensureMsgReplyBar();
  bar.innerHTML = '<span class="msg-reply-text"><b>Replying to ' +
    esc(m.sender_name) + ':</b> ' + esc(MSG_REPLY.body) + '</span>' +
    '<button type="button" class="msg-reply-x" onclick="clearMsgReply()" aria-label="Cancel reply">×</button>';
  bar.hidden = false;
  const inp = document.getElementById('msg-input');
  if (inp) inp.focus();
}
function clearMsgReply() {
  MSG_REPLY = null;
  const bar = document.getElementById('msg-reply-bar');
  if (bar) bar.hidden = true;
}
/* v6.2.16 (items 6-7): photo/video attach + emoji picker. The
   picked file rides with the caption in one multipart POST to
   /api/messages/upload; text-only sends keep the old JSON path.
   v6.2.21 (item 4): MULTIPLE files — MSG_FILES holds every picked
   file (MSG_FILE stays as the first one, for callers that read
   it); each gets a thumbnail tile above the composer with its own
   ×, and sendMsg uploads one file per POST, in order. */
let MSG_FILE = null;
let MSG_FILES = [];
let MSG_FILE_URLS = [];
function msgFileThumbUrl(f) {
  try {
    if (typeof URL !== 'undefined' && URL.createObjectURL) {
      const u = URL.createObjectURL(f);
      MSG_FILE_URLS.push(u);
      return u;
    }
  } catch (e) { /* no object URLs in this environment */ }
  return '';
}
function msgAttachTileHtml(f, i) {
  const name = esc(f.name || 'File');
  const size = fmtFileSize(f.size || 0);
  const x = '<button type="button" class="msg-attach-x" onclick="removeMsgFile(' + i + ')" aria-label="Remove attachment">×</button>';
  const type = (f.type || '');
  if (type.indexOf('image/') === 0) {
    const u = msgFileThumbUrl(f);
    if (u) return '<span class="msg-attach-item"><img class="msg-attach-thumb" src="' + esc(u) + '" alt="">' +
      '<span class="msg-attach-name">' + name + '</span>' + x + '</span>';
  }
  if (type.indexOf('video/') === 0) {
    const u = msgFileThumbUrl(f);
    if (u) return '<span class="msg-attach-item"><video class="msg-attach-thumb" src="' + esc(u) + '" muted preload="metadata"></video>' +
      '<span class="msg-attach-name">' + name + '</span>' + x + '</span>';
  }
  const kind = type.indexOf('audio/') === 0 ? '♪'
    : type.indexOf('video/') === 0 ? '▶' : 'FILE';
  return '<span class="msg-attach-item"><span class="msg-attach-kind">' + kind + '</span>' +
    '<span class="msg-attach-name">' + name + ' • ' + size + '</span>' + x + '</span>';
}
function renderMsgAttachPreview() {
  const prev = document.getElementById('msg-attach-preview');
  if (!prev) return;
  try {
    MSG_FILE_URLS.forEach(function (u) {
      if (typeof URL !== 'undefined' && URL.revokeObjectURL) URL.revokeObjectURL(u);
    });
  } catch (e) { /* revoking is best-effort */ }
  MSG_FILE_URLS = [];
  if (!MSG_FILES.length) { prev.hidden = true; prev.innerHTML = ''; return; }
  prev.hidden = false;
  prev.innerHTML = MSG_FILES.map(function (f, i) { return msgAttachTileHtml(f, i); }).join('');
}
function onMsgFilePicked(input) {
  const files = (input && input.files) ? input.files : [];
  for (let i = 0; i < files.length; i++) {
    const f = files[i];
    const dup = MSG_FILES.some(function (g) {
      return g.name === f.name && g.size === f.size && g.lastModified === f.lastModified;
    });
    if (!dup) MSG_FILES.push(f);
  }
  MSG_FILE = MSG_FILES[0] || null;
  // Reset the input so the same file can be picked again.
  if (input) input.value = '';
  renderMsgAttachPreview();
}
function removeMsgFile(i) {
  if (i < 0 || i >= MSG_FILES.length) return;
  MSG_FILES.splice(i, 1);
  MSG_FILE = MSG_FILES[0] || null;
  renderMsgAttachPreview();
}
function clearMsgFile() {
  MSG_FILES = [];
  MSG_FILE = null;
  try {
    MSG_FILE_URLS.forEach(function (u) {
      if (typeof URL !== 'undefined' && URL.revokeObjectURL) URL.revokeObjectURL(u);
    });
  } catch (e) { /* revoking is best-effort */ }
  MSG_FILE_URLS = [];
  ['msg-file-photo', 'msg-file-video', 'msg-file-file', 'msg-file'].forEach(function (id) {
    const inp = document.getElementById(id);
    if (inp) inp.value = '';
  });
  const prev = document.getElementById('msg-attach-preview');
  if (prev) { prev.hidden = true; prev.innerHTML = ''; }
}
const MSG_EMOJIS = ['😀', '😄', '😂', '🤣', '🙂', '😉', '😊', '😍', '😘', '🥰',
  '😎', '🤔', '😅', '😢', '😭', '😡', '😴', '😇', '🤗', '👍', '👎', '🙏',
  '👏', '🙌', '🤝', '🔥', '❤️', '💯', '🎉', '✅', '❌'];
function fmtFileSize(n) {
  if (n < 1024) return n + ' B';
  if (n < 1024 * 1024) return (n / 1024).toFixed(0) + ' KB';
  return (n / (1024 * 1024)).toFixed(1) + ' MB';
}
/* v6.2.20 (items g/h) + v6.2.21 (items 3-6): the composer's +
   menu + the growing box. The + button opens Photo / Video /
   File / Audio — one visually-hidden (offscreen, v6.2.24 item 12)
   file input PER kind now (v6.2.21
   item 5: Android Chrome ignores an accept changed in JS, so
   each accept is fixed in the template HTML); Audio starts voice
   recording instead of file-picking. The box is a textarea that
   grows up to 5 lines while typing; Enter is a NEW LINE now
   (v6.2.21 item 3 — send is SEND-button only), and focus hides
   + and emoji and widens the box (v6.2.21 item 6). */
function autoGrowMsgInput() {
  const inp = document.getElementById('msg-input');
  if (!inp) return;
  try {
    inp.style.height = 'auto';
    inp.style.height = Math.min(inp.scrollHeight, 132) + 'px';
  } catch (e) { /* a fixed height is still usable */ }
}
function onMsgKeyDown(ev) {
  // v6.2.21 (item 3): Enter is a NEW LINE now, like Muse's box
  // — the browser inserts it and oninput grows the box; send is
  // SEND-button only. Nothing is intercepted here (the template
  // still calls this hook). The old Enter-sends behaviour is gone
  // on purpose: a phone keyboard has no Shift+Enter, so Enter
  // used to fire every message away mid-sentence.
  void ev;
}
/* v6.2.21 (item 6): composer FOCUS — the moment the cursor goes
   into the typing box, + and the emoji icon disappear and the box
   gets wide (CSS: .msg-composer-focused on the row). After SEND
   they come back (sendMsg removes the class). Safety net: blur
   with an EMPTY box restores them too, or + would be unreachable
   without sending. Blur with text keeps the wide box — the text
   is still there to send. */
function onMsgInputFocus() {
  const row = document.getElementById('msg-input-row');
  if (row && row.classList) row.classList.add('msg-composer-focused');
  hideAttachMenu();
}
function onMsgInputBlur() {
  const inp = document.getElementById('msg-input');
  if (inp && inp.value.trim()) return;
  const row = document.getElementById('msg-input-row');
  if (row && row.classList) row.classList.remove('msg-composer-focused');
}
function clearMsgComposerFocus() {
  const row = document.getElementById('msg-input-row');
  if (row && row.classList) row.classList.remove('msg-composer-focused');
}
function toggleAttachMenu() {
  const m = document.getElementById('msg-attach-menu');
  if (!m) return;
  m.hidden = !m.hidden;
  if (!m.hidden) hideEmojiPicker();
}
function hideAttachMenu() {
  const m = document.getElementById('msg-attach-menu');
  if (m) m.hidden = true;
}
function pickAttach(kind) {
  hideAttachMenu();
  // (typeof guard: the frozen v6.2.20 harness extracts this
  // function without startVoiceRecording.)
  if (kind === 'audio') { if (typeof startVoiceRecording === 'function') startVoiceRecording(); return; }
  // v6.2.21 (item 5): separate visually-hidden inputs, one per
  // kind — the accept is fixed in the template HTML; this only
  // clicks the matching one. v6.2.24 (item 12): the inputs are
  // offscreen, NOT display:none, so the programmatic click opens
  // the system picker on Android Chrome. ('msg-file' is the
  // pre-6.2.21 fallback.)
  const id = kind === 'photo' ? 'msg-file-photo'
    : kind === 'video' ? 'msg-file-video' : 'msg-file-file';
  const inp = document.getElementById(id) ||
    document.getElementById('msg-file');
  if (inp) inp.click();
}
/* v6.2.21 (item 5): Audio is VOICE RECORDING, like Meta
   Messenger — not file-picking. Tap Audio -> the mic starts
   (MediaRecorder, webm/opus in Chrome); the red bar above the
   composer shows the timer, × cancels, SEND stops + uploads the
   voice note. The bar matches the approved sample: red dot +
   "Recording… 0:07" + "Tap SEND to send, X to cancel". */
let MSG_VOICE = {recorder: null, chunks: [], stream: null, timer: null, startedAt: 0, blob: null, sendOnStop: false};
function fmtVoiceTime(ms) {
  const s = Math.floor(ms / 1000);
  return Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
}
function updateVoiceTimer() {
  const t = document.getElementById('msg-voice-timer');
  if (t && MSG_VOICE.startedAt) t.textContent = fmtVoiceTime(Date.now() - MSG_VOICE.startedAt);
}
function showVoiceBar() {
  const b = document.getElementById('msg-voice-bar');
  if (b) b.hidden = false;
  updateVoiceTimer();
}
function hideVoiceBar() {
  const b = document.getElementById('msg-voice-bar');
  if (b) b.hidden = true;
}
function stopVoiceTracks() {
  try {
    if (MSG_VOICE.stream && MSG_VOICE.stream.getTracks) {
      MSG_VOICE.stream.getTracks().forEach(function (tr) { try { tr.stop(); } catch (e) {} });
    }
  } catch (e) { /* stopping tracks is best-effort */ }
  MSG_VOICE.stream = null;
}
function stopVoiceTimer() {
  if (MSG_VOICE.timer) { clearInterval(MSG_VOICE.timer); MSG_VOICE.timer = null; }
}
function startVoiceRecording() {
  if (MSG_VOICE.recorder) return Promise.resolve(false);
  const md = (typeof navigator !== 'undefined') ? navigator.mediaDevices : null;
  if (!md || !md.getUserMedia || typeof MediaRecorder === 'undefined') {
    toast('Voice recording is not supported in this browser');
    return Promise.resolve(false);
  }
  hideAttachMenu();
  return md.getUserMedia({audio: true}).then(function (stream) {
    MSG_VOICE.stream = stream;
    MSG_VOICE.chunks = [];
    MSG_VOICE.blob = null;
    let rec = null;
    try {
      rec = new MediaRecorder(stream, {mimeType: 'audio/webm;codecs=opus'});
    } catch (e1) {
      try { rec = new MediaRecorder(stream); } catch (e2) {
        toast('Voice recording failed to start');
        stopVoiceTracks();
        return false;
      }
    }
    MSG_VOICE.recorder = rec;
    rec.ondataavailable = function (ev) { if (ev && ev.data) MSG_VOICE.chunks.push(ev.data); };
    rec.onstop = function () { onVoiceStopped(); };
    try { rec.start(); } catch (e) {
      toast('Voice recording failed to start');
      MSG_VOICE.recorder = null;
      stopVoiceTracks();
      return false;
    }
    MSG_VOICE.startedAt = Date.now();
    MSG_VOICE.timer = setInterval(updateVoiceTimer, 250);
    showVoiceBar();
    return true;
  }).catch(function () {
    toast('Microphone is not available — allow mic access to record a voice message');
    return false;
  });
}
function onVoiceStopped() {
  stopVoiceTimer();
  stopVoiceTracks();
  MSG_VOICE.recorder = null;
  if (MSG_VOICE.sendOnStop) {
    try { MSG_VOICE.blob = new Blob(MSG_VOICE.chunks, {type: 'audio/webm'}); } catch (e) { MSG_VOICE.blob = null; }
    MSG_VOICE.chunks = [];
    hideVoiceBar();
    MSG_VOICE.sendOnStop = false;
    sendVoiceBlob();
  } else {
    // Cancelled (or the track just ended): the recording is
    // discarded — no blob is kept, so nothing can send it later.
    MSG_VOICE.chunks = [];
    MSG_VOICE.blob = null;
    hideVoiceBar();
  }
}
function cancelVoiceRecording() {
  MSG_VOICE.sendOnStop = false;
  MSG_VOICE.chunks = [];
  if (MSG_VOICE.recorder) {
    try { MSG_VOICE.recorder.stop(); } catch (e) { onVoiceStopped(); }
  } else {
    stopVoiceTimer();
    stopVoiceTracks();
    hideVoiceBar();
  }
}
function sendVoiceRecording() {
  if (MSG_VOICE.recorder) {
    MSG_VOICE.sendOnStop = true;
    try { MSG_VOICE.recorder.stop(); } catch (e) { onVoiceStopped(); }
    return;
  }
  if (MSG_VOICE.blob) sendVoiceBlob();
}
async function sendVoiceBlob() {
  const blob = MSG_VOICE.blob;
  MSG_VOICE.blob = null;
  if (!blob) return;
  const peer = MSG_STATE.peer;
  try {
    const fd = new FormData();
    fd.append('peer', peer);
    fd.append('caption', '');
    fd.append('file', blob, 'voice-message.webm');
    const r = await fetch('/api/messages/upload', {method: 'POST', credentials: 'same-origin', body: fd});
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status));
    if (j.key) MSG_STATE.key = j.key;
    // (typeof guard: the frozen old harnesses extract this
    // function without the persist helper.)
    if (typeof persistMsgThread === 'function') persistMsgThread();
    const j2 = await api('/api/messages/thread/' + encodeURIComponent(MSG_STATE.key));
    renderMsgList(j2.messages || [], j2.peer_last_read_at || 0, undefined, j2.peer_last_delivered_id || 0, j2.pinned || null);
    // (typeof guard: see sendMsg — the same frozen-harness reason.)
    if (typeof updateMsgTyping === 'function') {
      MSG_TYPING = !!j2.peer_typing;
      updateMsgTyping();
    }
    refreshMsgBadge();
    const inp = document.getElementById('msg-input');
    if (inp) inp.focus();
  } catch (e) { toast('Send failed: ' + e.message); }
}
function toggleEmojiPicker() {
  const panel = document.getElementById('msg-emoji-panel');
  if (!panel) return;
  if (panel.hidden) {
    hideAttachMenu();
    if (!panel.dataset.built) {
      panel.innerHTML = MSG_EMOJIS.map(e =>
        '<button type="button" class="msg-emoji-btn" onclick="insertMsgEmoji(\'' + e + '\')">' + e + '</button>').join('');
      panel.dataset.built = '1';
    }
    panel.hidden = false;
  } else {
    panel.hidden = true;
  }
}
function hideEmojiPicker() {
  const panel = document.getElementById('msg-emoji-panel');
  if (panel) panel.hidden = true;
}
function insertMsgEmoji(e) {
  const inp = document.getElementById('msg-input');
  if (!inp) return;
  const s = inp.selectionStart || 0;
  const en = inp.selectionEnd || 0;
  inp.value = inp.value.slice(0, s) + e + inp.value.slice(en);
  inp.focus();
  const pos = s + e.length;
  try { inp.setSelectionRange(pos, pos); } catch (err) { /* old browsers */ }
  if (typeof autoGrowMsgInput === 'function') autoGrowMsgInput();
}
async function sendMsg() {
  const inp = document.getElementById('msg-input');
  const body = inp ? inp.value.trim() : '';
  // v6.2.21 (item 4): every picked file, in order; MSG_FILE is
  // kept as a fallback for callers that set only it.
  const files = (typeof MSG_FILES !== 'undefined' && MSG_FILES.length)
    ? MSG_FILES.slice() : (MSG_FILE ? [MSG_FILE] : []);
  if (!files.length && !body) return;
  const peer = MSG_STATE.peer;
  if (inp) inp.value = '';
  if (typeof autoGrowMsgInput === 'function') autoGrowMsgInput();
  hideEmojiPicker();
  hideAttachMenu();
  // v6.2.21 (item 6): after SEND, + and emoji come back.
  if (typeof clearMsgComposerFocus === 'function') clearMsgComposerFocus();
  let sentFiles = 0;
  try {
    let j;
    if (files.length) {
      // One upload per file, in order; the caption rides only on
      // the first, so a multi-file send shows the text once. A
      // single file is exactly the old path (one POST, caption).
      for (let i = 0; i < files.length; i++) {
        const fd = new FormData();
        fd.append('peer', peer);
        fd.append('caption', i === 0 ? body : '');
        fd.append('file', files[i]);
        const r = await fetch('/api/messages/upload', {method: 'POST', credentials: 'same-origin', body: fd});
        j = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(j.error || ('HTTP ' + r.status));
        if (j.key) MSG_STATE.key = j.key;
        sentFiles++;
      }
    } else {
      // v6.2.24 (item 10): a reply draft rides as reply_to.
      const _payload = {peer: peer, body: body};
      if (typeof MSG_REPLY !== 'undefined' && MSG_REPLY) {
        _payload.reply_to = MSG_REPLY.id;
      }
      j = await api('/api/messages/send', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(_payload)});
    }
    clearMsgFile();
    // v6.2.24 (item 10): a sent reply clears the draft.
    if (typeof clearMsgReply === 'function') clearMsgReply();
    if (j.key) MSG_STATE.key = j.key;
    // v6.2.19 (item 2): the first send fixes the thread's real key
    // (a fresh thread starts with a derived key) — store it, so a
    // reload after sending still restores this thread.
    if (typeof persistMsgThread === 'function') persistMsgThread();
    const j2 = await api('/api/messages/thread/' + encodeURIComponent(MSG_STATE.key));
    renderMsgList(j2.messages || [], j2.peer_last_read_at || 0, undefined, j2.peer_last_delivered_id || 0, j2.pinned || null);
    // v6.2.18 (item 7): typing state from the thread fetch.
    // (typeof guard: the frozen v6.2.16/17 harnesses extract sendMsg
    // without updateMsgTyping — an unguarded call would throw here,
    // land in the catch below, and restore the input as "failed".)
    if (typeof updateMsgTyping === 'function') {
      MSG_TYPING = !!j2.peer_typing;
      updateMsgTyping();
    }
    refreshMsgBadge();
    // v6.2.18 (item 8): stay in the input — the user is mid-chat,
    // and the render above only scrolls when already at the bottom.
    if (inp) inp.focus();
  } catch (e) { toast('Send failed: ' + e.message); if (inp) { inp.value = body; if (typeof autoGrowMsgInput === 'function') autoGrowMsgInput(); } /* v6.2.21 (item 4): the text comes back AND the files that did NOT upload yet — files already sent stay sent, so a retry does not duplicate them. */ MSG_FILES = files.slice(sentFiles); MSG_FILE = MSG_FILES[0] || null; if (typeof renderMsgAttachPreview === 'function') renderMsgAttachPreview(); }
}
function startMsgTimer() {
  if (MSG_TIMER) { clearInterval(MSG_TIMER); MSG_TIMER = null; }
  refreshMsgBadge();
  MSG_TIMER = setInterval(() => {
    refreshMsgBadge();
    const view = document.getElementById('msg-view');
    if (view && !view.hidden) {
      if (MSG_STATE.key && MSG_STATE.key !== 'admin|KHP') {
        api('/api/messages/thread/' + encodeURIComponent(MSG_STATE.key))
          .then(j => renderMsgList(j.messages || [], j.peer_last_read_at || 0, undefined, j.peer_last_delivered_id || 0, j.pinned || null)).catch(() => {});
      } else if (!MSG_STATE.key) {
        renderMsgThreads();
      }
    }
  }, 30000);
}

/* (12) Reseller Settings — ONLY own channel name + own presets.
   The APIs enforce it server-side from the session (no username in
   the body can point them at anyone else); there is deliberately no
   password field here — the admin keeps password control. */
async function initResellerSettings() {
  // v6.2.26 (W5, item 16): same body class as the admin Settings
  // page — pills hidden, single ‹ Back button (see initSettings).
  if (document.body && document.body.classList) document.body.classList.add('settings-page');
  // v6.2.26 (W5, item 18): the reseller's own notice editor.
  loadMyNotice();
  try {
    const me = await api('/api/me');
    // v6.2.25 (W4, k): the channel input shows the caller's OWN
    // label when set, else their canonical channel name. The label
    // is loaded with the presets below (loadMyLabelsAndNotes fills
    // MY_LABELS and the header); the input reads it from there.
    await loadMyLabelsAndNotes();
    const nameEl = document.getElementById('rs-name');
    if (nameEl) nameEl.value = MY_LABELS.channel || me.display_name || '';
  } catch (e) { /* name stays blank on a failed load */ }
  // v6.2.25 (W4, k): the per-user server-names editor.
  loadMyServerNames();
  const wrap = document.getElementById('rs-presets');
  if (wrap) {
    try {
      const j = await api('/api/presets');
      wrap.innerHTML = '<div class="preset-ed">' +
        myPresetSectionHtml('outline', j.presets) +
        myPresetSectionHtml('vless', j.presets) + '</div>';
    } catch (e) {
      wrap.innerHTML = '<div class="error">Could not load prices: ' + esc(e.message) + '</div>';
    }
  }
  const inp = document.getElementById('rs-contact-input');
  if (inp) inp.addEventListener('keydown', ev => { if (ev.key === 'Enter') sendContactKHP(); });
  // v6.2.25 (W3): reseller Security cards load on this page too.
  if (typeof loadTfaStatus === 'function') loadTfaStatus();
  if (typeof loadLoginHistory === 'function') loadLoginHistory();
  if (typeof loadSessions === 'function') loadSessions();
}
function myPresetSectionHtml(proto, presets) {
  const rows = (presets[proto] || []).map(presetRowHtml).join('');
  return '<label style="margin-top:10px">' + (proto === 'outline' ? 'Outline' : 'VLESS') + ' presets</label>' +
    '<div class="preset-rows" data-proto="' + proto + '">' + rows + '</div>' +
    '<button type="button" class="btn ghost sm" onclick="addMyPresetRow(\'' + proto + '\')">+ Add tier</button>';
}
function addMyPresetRow(proto) {
  const box = document.querySelector('#rs-presets .preset-rows[data-proto="' + proto + '"]');
  if (!box) return;
  const tmp = document.createElement('div');
  tmp.innerHTML = presetRowHtml({months: 1, gb: 400, price: 4000});
  box.appendChild(tmp.firstElementChild);
}
async function saveMyDisplayName() {
  // v6.2.25 (W4, k): the channel name is a PER-USER label now —
  // it goes to /api/me/labels, NOT to /api/me/display-name (that
  // endpoint writes the shared users.display_name, which the Admin
  // dashboard shows). Saving here changes nothing for the admin.
  const nameEl = document.getElementById('rs-name');
  const msg = document.getElementById('rs-name-msg');
  if (!nameEl || !nameEl.value.trim()) return;
  try {
    const j = await api('/api/me/labels', {
      method: 'PUT', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({channel: nameEl.value.trim()})});
    MY_LABELS = j.labels || MY_LABELS;
    applyMyChannelLabel();
    if (msg) msg.textContent = 'Channel name saved. Only you see this name.';
    toast('Channel name saved');
  } catch (e) { if (msg) msg.textContent = 'Save failed: ' + e.message; }
}
async function saveMyPresets() {
  const wrap = document.getElementById('rs-presets');
  const msg = document.getElementById('rs-presets-msg');
  if (!wrap) return;
  const collect = proto => [...wrap.querySelectorAll('.preset-rows[data-proto="' + proto + '"] .preset-row')].map(r => ({
    months: parseInt(r.querySelector('.pm').value, 10),
    gb: parseInt(r.querySelector('.pg').value, 10),
    price: parseInt(r.querySelector('.pp').value, 10)}));
  try {
    await api('/api/me/presets', {
      method: 'PUT', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({outline: collect('outline'), vless: collect('vless')})});
    if (msg) msg.textContent = 'Prices saved.';
    toast('Prices saved');
  } catch (e) { if (msg) msg.textContent = 'Save failed: ' + e.message; }
}
async function sendContactKHP() {
  // (13) Contact KHP from reseller Settings — the same thread the
  // admin sees in his inbox; his reply lands in the reseller's
  // Messages list too.
  const inp = document.getElementById('rs-contact-input');
  const msg = document.getElementById('rs-contact-msg');
  if (!inp || !inp.value.trim()) return;
  const body = inp.value.trim();
  inp.value = '';
  try {
    await api('/api/messages/send', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({peer: 'admin', body: body})});
    if (msg) msg.textContent = 'Sent — KHP will reply in Messages.';
    toast('Message sent to KHP');
  } catch (e) {
    if (msg) msg.textContent = 'Send failed: ' + e.message;
    inp.value = body;
  }
}
/* v6.1: one server row, shared by the country grouping (resellers)
   and the owner grouping (admin). */
function serverRowHtml(s) {
  const h = HEALTH[s.id];
  const online = h ? h.online : null;
  const dot = online === null ? '' : (online ? 'on' : 'off');
  const expN = EXP_COUNTS[s.id] || 0;
  const expHtml = expN ? ' <span class="exp-count">• ' + expN + ' expiring</span>' : '';
  const badges = (s.is_free ? '<span class="badge-free">FREE</span>' : '') +
    (s.is_sales ? '<span class="badge-sales">SALES</span>' : '') +
    // v6.2.2: SALE badge — this server is in its owner's picks for
    // today (Asia/Yangon). Same dark pill everywhere it shows.
    (s.sale_today ? '<span class="sale-badge">SALE</span>' : '');
  if (online === false) {
    const seen = h.last_seen ? 'last seen ' + fmtTime(h.last_seen) : 'never seen';
    return '<div class="server down">' +
      '<div class="flag">' + flagFor(s.country) + '</div>' +
      '<div class="grow"><b style="font-size:15px">' + esc(serverLabel(s)) +
      (s.sale_today ? '<span class="sale-badge">SALE</span>' : '') +
      '<span class="badge-down">DOWN</span></b>' +
      '<div class="muted small">' + '<span style="white-space:nowrap">' + (s.type === 'xui' ? '3X-UI' : 'Marzban') + '</span>' + ' • ' + h.clients + ' clients</div></div>' +
      // v6.1.13: Edit pill is ADMIN-ONLY — resellers never see it on
      // any server row (they have no server-edit permission; the
      // button was dead weight for them). Admin keeps it everywhere.
      (IS_ADMIN ? '<button class="btn ghost sm srv-edit" onclick="event.stopPropagation();editServerFromDashboard(' + s.id + ')">Edit</button>' : '') +
      '<div class="used"><span class="dot off"></span><div class="muted small" style="color:var(--red)">' + seen + '</div></div>' +
      '<button class="keybtn" style="background:transparent;color:var(--red);border:1px solid var(--red)" onclick="event.stopPropagation();retryServer(' + s.id + ', this)">Retry</button></div>';
  }
  // v6.1.8: the panel-type token ("3X-UI") must never split mid-word
  // ("3X-" / "UI") — it sits in a nowrap span; the sub-line CSS also
  // sets word-break: keep-all as a second guard.
  const sub = online === null
    ? (s.country + ' • checking…')
    : '<span style="white-space:nowrap">' + (s.type === 'xui' ? '3X-UI' : 'Marzban') + '</span>' + (activeKeysOf(s) != null ? ' • ' + activeKeysOf(s) + ' keys' : '') + expHtml;
  // usage bar (v3): real numbers — used vs sum of clients' GB limits
  const pct = (h && h.online && h.limit) ? Math.min(100, Math.round(h.used * 100 / h.limit)) : 0;
  const bar = (h && h.online && h.limit)
    ? '<div class="serverbar"><i style="width:' + pct + '%"></i></div>' : '';
  // v6.1.4: per-server online count on the row's right, next to the
  // grey chevron — same live source as the Total online strip.
  // Shown only when the overview has loaded AND this server's scan
  // succeeded; unknown is omitted, never a fake number. The DOWN
  // branch above never shows it (the row shows DOWN + last seen).
  const pso = OV_PER_SERVER_ONLINE ? OV_PER_SERVER_ONLINE[s.id] : null;
  const onlineHtml = (h && h.online && pso != null)
    ? '<div class="srv-online"><div class="n"><span class="dot on"></span>' +
      pso + ' online</div>' + (activeKeysOf(s) != null ? '<div class="lbl">of ' + activeKeysOf(s) + ' keys</div>' : '') + '</div>'
    : '';
  return '<div class="server" data-server-row="' + s.id + '" onclick="openServer(' + s.id + ', \'' + esc(s.country || '').replace(/'/g, "\\'") + '\', \'' + esc(s.owner || '').replace(/'/g, "\\'") + '\')">' +
    '<div class="flag">' + flagFor(s.country) + '</div>' +
    '<div class="grow"><b style="font-size:15px">' + esc(serverLabel(s)) + badges + '</b>' +
    '<div class="muted small">' + sub + '</div></div>' +
    // v6.1.13: Edit pill is ADMIN-ONLY (see the DOWN branch above).
    (IS_ADMIN ? '<button class="btn ghost sm srv-edit" onclick="event.stopPropagation();editServerFromDashboard(' + s.id + ')">Edit</button>' : '') +
    '<div class="used"><span class="dot ' + dot + '"></span>' +
    (h && h.online ? '<div class="muted small">' + fmtGB(h.used) + '</div>' : '') + '</div>' +
    onlineHtml +
    // v6.1.13: the "+ Key" button is GONE from dashboard server rows
    // (all users) — everyone knows to tap the server to add a key
    // inside. The Add Key button on the server page itself stays.
    '<span class="chev chev-l3">›</span>' + bar + '</div>';
}
/* Right side of a group header: server count + total keys + whether the
   whole group is online, with a green dot.
   v6.1.11: line=true renders ONE line — "6 servers • 444 keys • all
   online" — for country-group headers (and reseller channel headers):
   the two-line version wrapped word-by-word into a vertical stack
   ("6 / servers / 444 keys / • all / online") on a 360px phone once
   the name + flag + dot + "+" + chevron squeezed the meta narrow.
   The one-line version lives on its own dedicated line (see
   style.css v6.1.11) and can never stack. line=false keeps the old
   two-line meta for the owner headers (MY SERVERS / OTHERS'), whose
   short fixed names leave the meta room. */
function groupMetaHtml(items, line) {
  const hasHealth = items.some(s => HEALTH[s.id]);
  const allOnline = hasHealth && items.every(s => HEALTH[s.id] && HEALTH[s.id].online);
  const keysTotal = items.reduce((a, s) =>
    a + (activeKeysOf(s) || 0), 0); // v6.3.14 item 8: active only
  const sText = hasHealth ? keysTotal.toLocaleString('en-US') + ' keys • ' +
    (allOnline ? 'all online' : 'some down') : 'checking…';
  if (line) {
    return (allOnline ? '<span class="dot"></span>' : '') +
      '<div class="meta meta-line"><span class="n">' + items.length + ' server' +
      (items.length === 1 ? '' : 's') + '</span> • <span class="s">' +
      sText + '</span></div>';
  }
  return (allOnline ? '<span class="dot"></span>' : '') +
    '<div class="meta"><div class="n">' + items.length + ' server' +
    (items.length === 1 ? '' : 's') + '</div>' +
    '<div class="s">' + sText + '</div></div>';
}
function renderServers() {
  const el = document.getElementById('server-list');
  // v6.2.9: FIND A SERVER is gone — no server filter any more, the
  // list is never filtered (scroll instead). f stays '' so the group
  // renderers below behave exactly as the no-filter case.
  const f = '';
  renderSoldKeyBox(); // the box lives above the server list
  const list = SERVERS.filter(s => s.name.toLowerCase().includes(f) ||
    (s.country || '').toLowerCase().includes(f) ||
    (s.owner_display || '').toLowerCase().includes(f));
  if (!list.length) {
    const html = '<div class="empty">No servers yet — add one in Settings.</div>';
    if (lastServersHtml !== html) { el.innerHTML = html; lastServersHtml = html; }
    return;
  }
  // v6.1: the Super Admin sees owner grouping — MY SERVERS on top, then
  // OTHERS' with one sub-group per reseller (channel name). Resellers
  // see their own servers as ONE SERVERS card (v6.2.51 item 7 — no
  // country accordion any more).
  if (IS_ADMIN) { renderServersByOwner(el, list, f);
    applyReturnHighlight();
    try { bindScrollArrows(); bindLongPressMyServers(); } catch (e) {}
    return; }
  // v6.2.51 (item 7): the reseller's own servers are ONE SERVERS
  // card (no country accordion any more) — same card as the
  // admin's MINE / channel cards, key 'own'.
  const html = serversCardHtml(list, f, '') +
  // v6.1.1: reseller dashboards end with the three key sections,
  // scoped to ALL of the reseller's own servers (same pattern as the
  // admin's MY SERVERS group, below the country groups).
  ownerSectionsHtml(list.length ? list[0].owner : '');
  // v4: only touch the DOM when the HTML actually changed — replacing
  // identical markup every 60s is what made the list visibly flicker.
  if (lastServersHtml !== html) { el.innerHTML = html; lastServersHtml = html; }
  fitKeyNames(); // v6.2.12: key names shrink to fit, never "…"
  applyReturnHighlight(); // v6.3.18 item 8
  try { bindScrollArrows(); bindLongPressMyServers(); } catch (e) {}
}
/* v6.1.1: admin owner grouping — nested drill-down.
   MY SERVERS (his 12) expanded by default; OTHERS' (the 42 reseller
   servers) collapsed by default; inside it one collapsed sub-group
   per reseller, headed by their channel name. v6.2.51 (item 7):
   inside each owner/channel sits ONE SERVERS card (no SG/JP/TH
   country groups any more — the card lists every server flat,
   pinned first). Below each owner/channel's SERVERS card sit the
   key sections, scoped to ALL of that owner's servers. */
function renderServersByOwner(el, list, f) {
  const mine = list.filter(s => s.owner === 'admin');
  const others = list.filter(s => s.owner !== 'admin');
  const persons = {};
  others.forEach(s => { (persons[s.owner] = persons[s.owner] || []).push(s); });
  const personOrder = Object.keys(persons).sort((a, b) =>
    (persons[a][0].owner_display || a).localeCompare(persons[b][0].owner_display || b));
  let html = '';
  // a filter hides a top group with no matches (like country groups)
  if (mine.length || !f) html += ownerGroupHtml('owner:admin', 'MINE', mine, f, null);
  if (others.length || !f) html += ownerGroupHtml('group:other', "OTHERS'", others, f,
    personOrder.map(o => ({owner: o, servers: persons[o]})));
  // v6.1.2: TOTAL sections below the owner groups (admin only) — the
  // same three lists aggregated across ALL visible servers.
  html += totalSectionsHtml();
  if (lastServersHtml !== html) { el.innerHTML = html; lastServersHtml = html; }
  fitKeyNames(); // v6.2.12: key names shrink to fit, never "…"
}
/* v6.2.51 (item 7): SERVERS one-card — ONE solid deep-blue
   (#1D4ED8) card per owner area, replacing the SG/JP/TH country
   accordion (countryGroupsHtml is GONE). keyPrefix is
   'owner:admin' (MINE), 'owner:<owner>' (channel) or '' for a
   reseller's own dashboard — the card key is that, or 'own' for
   the reseller case. Collapsed: title + totals subtitle + the
   PINNED rows only. Expanded: ALL servers FLAT (no country
   grouping), 60px rows (pin | flag | name | N keys | online dot).
   Pinned rows move to the TOP of the expanded list, in pin order.
   The pin state is MANUAL, per user, server-side (user_server_pins);
   NO auto-pin, NO "MAIN" label. v6.2.53 (item 6): the gold "sales"
   word pill is REMOVED from pinned rows (it squeezed the row on
   the ~390px phone) — the pin itself is the marker.
   v6.2.52 (item 2): the pill is the word "sales" only — the
   count badge is gone. (item 4) the title is "MY SERVERS".
   (item 8) the collapsed hint is tappable — it expands the card.
   (item 1) expanding scrolls the list into view. */
function serversCardKey(keyPrefix) {
  return keyPrefix || 'own';
}
function serversCardOpenKey() {
  try {
    return localStorage.getItem('khp_servers_' + BODY_USER + '_open') || '';
  } catch (e) { return ''; }
}
function serversCardIsOpen(key) {
  return serversCardOpenKey() === key;
}
function serversCardAncestors(key) {
  // Owner/channel headers that must stay open for the card to be
  // visible (the card itself is NOT in EXPANDED — its open state
  // lives in localStorage).
  if (key === 'own') return [];
  if (key === 'owner:admin') return ['owner:admin'];
  return ['group:other', key];
}
function serversCardSub(servers) {
  // The totals line under the title. All online: "13 servers •
  // 1,374 keys • all online" (the approved sample). Any down:
  // "13 Servers • 12 online • 1 Down" with the down count in
  // light red. Keys count only online servers' clients, like
  // groupMetaHtml. No health yet: "13 servers • checking…".
  const hasHealth = servers.some(s => HEALTH[s.id]);
  const online = servers.filter(s => HEALTH[s.id] && HEALTH[s.id].online).length;
  const down = servers.length - online;
  const keysTotal = servers.reduce((a, s) =>
    a + ((HEALTH[s.id] && HEALTH[s.id].online) ? (HEALTH[s.id].clients || 0) : 0), 0);
  const n = servers.length + ' server' + (servers.length === 1 ? '' : 's');
  if (!hasHealth) return n + ' • checking…';
  if (down === 0) {
    return n + ' • ' + keysTotal.toLocaleString('en-US') + ' keys • all online';
  }
  return servers.length + ' Servers • ' + online + ' online • ' +
    '<span class="servers-down">' + down + ' Down</span>';
}
function serversPinSVG(pinned) {
  // Map-pin glyph (feather path): filled lime when pinned, outline
  // light-blue when not — the approved samples.
  if (pinned) return '<svg viewBox="0 0 24 24" width="15" height="15" aria-hidden="true"><path d="M21 10c0 7-9 13-9 13s-9-6-9-13a9 9 0 0 1 18 0z" fill="#A3E635"/><circle cx="12" cy="10" r="3" fill="#1D4ED8"/></svg>';
  return '<svg viewBox="0 0 24 24" width="15" height="15" aria-hidden="true"><path d="M21 10c0 7-9 13-9 13s-9-6-9-13a9 9 0 0 1 18 0z" fill="none" stroke="#93C5FD" stroke-width="2"/><circle cx="12" cy="10" r="3" fill="none" stroke="#93C5FD" stroke-width="2"/></svg>';
}
function serversCardSort(list) {
  // Pinned first, in pin order; then the rest by country (SG, JP,
  // TH, other — the order the samples show) then name.
  const pinned = [], rest = [];
  list.forEach(s => (PIN_SET.has(s.id) ? pinned : rest).push(s));
  pinned.sort((a, b) => PINS.indexOf(a.id) - PINS.indexOf(b.id));
  rest.sort((a, b) => {
    const ia = COUNTRY_ORDER.indexOf(countryName(a.country || 'Other')),
      ib = COUNTRY_ORDER.indexOf(countryName(b.country || 'Other'));
    if (ia !== -1 || ib !== -1) return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib);
    return a.name.localeCompare(b.name);
  });
  return pinned.concat(rest);
}
function activeKeysOf(s) {
  // v6.3.14 item 8: Active keys only (overview scan); unknown
  // until the scan lands — never fall back to total clients.
  if (OV_PER_SERVER_ACTIVE && OV_PER_SERVER_ACTIVE[s.id] != null)
    return OV_PER_SERVER_ACTIVE[s.id];
  return null;
}
function serversCardRowHtml(s, showPin) {
  const h = HEALTH[s.id] || {};
  const online = h.online === true;
  const pinned = PIN_SET.has(s.id);
  // v6.2.53 (item 6): the gold "sales" word pill is GONE — it
  // squeezed the row on the ~390px phone so server names truncated
  // ("SBH-JP-PREMI..") and key counts were cut off ("9.. keys").
  // The pin itself (row pinned to the top) is the marker — no badge
  // needed. A row now shows: pin | flag | full name | N keys |
  // online dot. (v6.2.52 item 2 added the pill; the user ordered
  // it removed 2026-12-07 11:12.)
  const _ak = activeKeysOf(s);
  const keys = (_ak != null) ?
    '<span class="servers-keys">' + _ak.toLocaleString('en-US') + ' keys</span>' : '';
  // The pin button shows ONLY in the expanded list (the approved
  // samples): on the collapsed card the pinned rows have no pin
  // (they are already pinned — unpin from the expanded list).
  const pin = (showPin && !VIEW_AS) ?
    '<button type="button" class="servers-pin" title="' + (pinned ? 'Unpin' : 'Pin') + '" onclick="event.stopPropagation();togglePin(' + s.id + ', event)">' + serversPinSVG(pinned) + '</button>' : '';
  return '<div class="servers-row' + (pinned ? ' pinned-sale' : '') + '" data-server-row="' + s.id + '" onclick="openServer(' + s.id + ', \'' + esc(s.country || '').replace(/'/g, "\\'") + '\', \'' + esc(s.owner || '').replace(/'/g, "\\'") + '\')">' +
    pin +
    '<span class="servers-flag">' + flagFor(s.country || '') + '</span>' +
    '<span class="servers-name">' + esc(s.name) + '</span>' +
    (pinned ? '<span class="servers-sale-badge">SALE</span>' : '') +
    keys +
    '<span class="dot ' + (online ? 'on' : 'off') + '"></span></div>';
}
function serversCardHtml(servers, f, keyPrefix) {
  if (!servers.length) return '';
  const key = serversCardKey(keyPrefix);
  const open = serversCardIsOpen(key);
  const chev = open ? '▲' : '▼';
  const rows = serversCardSort(servers);
  // Collapsed: the pinned rows only. Expanded: every row.
  const shown = open ? rows : rows.filter(s => PIN_SET.has(s.id));
  const k = esc(key).replace(/'/g, "\\'");
  let html = '<div class="servers-card" data-servers-key="' + esc(key) + '">' +
    '<div class="servers-head" onclick="toggleServersCard(\'' + k + '\')">' +
    '<div class="servers-head-row"><span class="servers-title">' +
    (VIEW_AS && key === 'own' ? 'SBH SERVERS' : 'MY SERVERS') + '</span>' +
    '<span class="servers-chev">' + chev + '</span></div>' +
    '<div class="servers-sub">' + serversCardSub(servers) + '</div></div>';
  if (shown.length) html += '<div class="servers-list">' + shown.map(s => serversCardRowHtml(s, open)).join('') + '</div>';
  // The hint (the approved samples): collapsed — how to see them
  // all; expanded — how to pin. v6.2.52 (item 8): the collapsed
  // hint is TAPPABLE — it expands the card, exactly like the
  // header/chevron (the user found it did nothing when tapped).
  // The expanded hint stays an instruction, not a button.
  html += open ? '<div class="servers-hint">Tap the pin to pin a server</div>'
    : '<div class="servers-hint servers-hint-tap" onclick="toggleServersCard(\'' + k + '\')">Tap ▼ to see all ' + servers.length + ' servers</div>';
  return html + '</div>';
}
function scrollServersCardIntoView(key, smooth) {
  // v6.2.52 (items 1 + 6): land on the SERVERS card FULLY IN
  // VIEW — the card's top at the viewport top, never the page top
  // with the card cut off. key = the card key ('own',
  // 'owner:admin', 'owner:<owner>'); with no key, the first card
  // in the DOM (the reseller's own card, or the admin's MINE
  // card). When the card itself is not rendered (its owner group
  // is collapsed), the group's header is the anchor — the card
  // sits directly under it, one tap away. Returns false only
  // when nothing to land on is in the DOM.
  let head = null;
  try {
    if (key) {
      head = document.querySelector('.servers-card[data-servers-key="' + key + '"]')
        || document.querySelector('.group-h[data-group="' + key + '"]')
        || document.querySelector('.person-h[data-group="' + key + '"]');
    } else {
      head = document.querySelector('.servers-card')
        || document.querySelector('.group-h[data-group="owner:admin"]');
    }
  } catch (e) { head = null; }
  if (!head) return false;
  try {
    /* v6.3.32: land BELOW the sticky header, card top fully
       visible (scrollIntoView hid it under the header). */
    var y = head.getBoundingClientRect().top +
      (window.scrollY || 0) - 72;
    window.scrollTo({top: Math.max(0, y),
      behavior: smooth ? 'smooth' : 'auto'});
  } catch (e) {
    try { head.scrollIntoView(); } catch (e2) { return false; }
  }
  return true;
}
function toggleServersCard(key) {
  // One open SERVERS card at a time (the same accordion rule as
  // the country groups had): opening one closes every other
  // dashboard section; tapping the open card closes it.
  const wasOpen = serversCardIsOpen(key);
  if (!wasOpen) closeAllDashboardSectionsExcept('servers', key);
  try {
    if (wasOpen) localStorage.removeItem('khp_servers_' + BODY_USER + '_open');
    else localStorage.setItem('khp_servers_' + BODY_USER + '_open', key);
  } catch (e) {}
  renderServers();
  // v6.2.52 (item 1): expanding must show the list SCROLLED INTO
  // VIEW (the full list filling the screen), not the card expanded
  // with the page stuck at the top showing only a couple of rows.
  // Scroll AFTER the re-render (innerHTML was just replaced).
  if (!wasOpen) scrollServersCardIntoView(key);
  snapshotTab('/dashboard');
}
async function togglePin(serverId, ev) {
  if (ev) { ev.stopPropagation(); ev.preventDefault(); }
  try {
    const j = await api('/api/server-pins/toggle',
      {method: 'POST', headers: {'Content-Type': 'application/json'},
       body: JSON.stringify({server_id: serverId})});
    if (j && j.pins) { PINS = j.pins; PIN_SET = new Set(PINS); PINS_LOADED = true; }
    // v6.2.52 (item 3): a pin/unpin is captured in the snapshot
    // at once, so a refresh right after pinning still shows it.
    try { scheduleTabCacheWrite(); } catch (e) { /* best-effort */ }
    // No toast on success — the pin fills lime at once, which IS
    // the feedback; a toast would be noise on every tap.
    renderServers();
  } catch (e) { toast('Pin failed: ' + e.message); }
}
function ownerGroupHtml(key, title, servers, f, persons) {
  const collapsed = f ? false : !EXPANDED.has(key);
  const chev = collapsed ? '▼' : '▲';
  // v6.1.15: owner headers are SOLID colour boxes — MY SERVERS solid
  // cyan, OTHERS' solid light purple (dark text, dark dot + chevron
  // via CSS). The class comes from the group key, so the reseller
  // channel headers (.person-h) and country groups are untouched.
  const ownCls = key === 'owner:admin' ? ' owner-mine' :
    key === 'group:other' ? ' owner-others' : '';
  let html = '<div class="group-h' + ownCls + '" data-group="' + esc(key) + '" onclick="toggleGroup(\'' + esc(key) + '\')">' +
    '<b>' + esc(title) + '</b>' + groupMetaHtml(servers) +
    // v6.1.13: chevron in .g-actions (same wrapper as the country /
    // channel headers — the two-line meta's margin-left:auto still
    // pushes the whole right side to the far right, as before).
    '<span class="g-actions"><span class="chev chev-l1">' + chev + '</span></span></div>';
  if (collapsed) return html;
  if (persons) {
    html += persons.map(p => {
      const pkey = 'owner:' + p.owner;
      const pCollapsed = f ? false : !EXPANDED.has(pkey);
      const pchev = pCollapsed ? '▼' : '▲';
      let ph = '<div class="person-h" data-group="' + esc(pkey) + '" onclick="toggleGroup(\'' + esc(pkey) + '\')">' +
        '<b>' + esc(p.servers[0].owner_display || p.owner) + '</b>' +
        groupMetaHtml(p.servers, true) +
        // v6.1.17: "+" on every reseller owner-group header (admin
        // only) — opens the add-server form with that reseller as
        // the Owner. Same circular button, same far-right spot in
        // .g-actions before the chevron, as the country-group "+"
        // (v6.1.10). The reseller username is passed so the new
        // server joins this reseller.
        '<span class="g-actions">' +
        (IS_ADMIN ? '<button class="group-add" title="Add server for ' + esc(p.servers[0].owner_display || p.owner) + '" onclick="event.stopPropagation();addServerForOwner(\'' + esc(p.owner).replace(/'/g, "\\'") + '\')">+</button>' : '') +
        '<span class="chev chev-l2">' + pchev + '</span></span></div>';
      if (pCollapsed) return ph;
      // v6.2.19 (item 5): no SERVERS heading inside a channel
      // expansion — the servers drop down directly under the
      // channel name (the label sat above Dolly's 4 servers).
      // v6.2.20 (item a): the channel's TODAY'S SOLD KEYS box
      // sits first — directly under the channel card, ABOVE the
      // country groups (the reseller's own panel layout).
      // v6.2.29 (W2, item 8): the channel TODAY'S SOLD KEYS box is
      // gone — its buyers now live in the merged bar's drill-in.
      return ph + '<div class="person-body">' +
        serversCardHtml(p.servers, f, pkey) +
        ownerSectionsHtml(p.owner) + '</div>';
    }).join('');
  } else {
    html += serversCardHtml(servers, f, key) + ownerSectionsHtml('admin');
  }
  return html;
}
function toggleGroup(g) {
  // v6.2.29 (W2, items 7 + 9): country groups are an accordion —
  // opening one closes every other group (same owner/channel AND
  // every other one) and every other dashboard section; tapping the
  // already-open header closes it, so all can be closed. The
  // group’s owner/channel ancestors stay open (or the group would
  // be invisible). Owner/channel open state itself is unchanged
  // except by its own tap.
  const wasOpen = EXPANDED.has(g);
  if (!wasOpen) closeAllDashboardSectionsExcept('group', g);
  else EXPANDED.delete(g);
  renderServers();
  // v5: persist the choice at once, so the expanded group survives a
  // server-page visit and the return shows it straight away.
  snapshotTab('/dashboard');
}
/* v6.1.1: the three key sections — EXPIRING IN 3 DAYS (yellow),
   LOW GB (orange), EXPIRED KEYS (red) — live INSIDE one owner/channel
   group, as siblings BELOW its SG/JP/TH country groups, scoped to ALL
   of that owner's servers. Each starts COLLAPSED; the choice is
   remembered on this device, per owner + section. The header badge
   shows the owner's TRUE total (from /api/key-overview by_owner);
   the list itself is capped at 100 rows with a "See all N" button. */
/* v6.2.96 (item 12): Gemini-style dashboard tiles — white outline
   SVG icon + white title + white count pill (black number) on a
   solid colour, for every user (owner tiles + admin TOTAL tiles).
   Icons are simple stroke drawings, never emoji. */
function tileIcon(name) {
  const paths = {
    card: '<rect x="3" y="6" width="18" height="13" rx="2"/><path d="M3 10h18"/><path d="M7 15h4"/>',
    key: '<circle cx="8" cy="15" r="4.5"/><path d="M11.2 11.8 20 3"/><path d="M16.5 6.5l3 3"/><path d="M13.8 9.2l2.2 2.2"/>',
    moved: '<circle cx="7" cy="17" r="3.5"/><path d="M9.5 14.5 14 10"/><path d="M12 4h8v8"/><path d="M20 4l-6.5 6.5"/>',
    clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3.5 2"/>',
    bell: '<path d="M18 9a6 6 0 1 0-12 0c0 6-2.5 7-2.5 7h17S18 15 18 9"/><path d="M10 20a2.2 2.2 0 0 0 4 0"/>',
    cloud: '<path d="M7 18h10a4 4 0 0 0 .8-7.9A6 6 0 0 0 6.2 12 3.5 3.5 0 0 0 7 18z"/><path d="M12 11v4"/><path d="M12 17.8h.01"/>',
    crossed: '<circle cx="8" cy="15" r="4.5"/><path d="M11.2 11.8 20 3"/><path d="M16.5 6.5l3 3"/><path d="M4 4l16 16"/>',
  };
  return '<span class="gem-ico" aria-hidden="true"><svg viewBox="0 0 24 24" ' +
    'fill="none" stroke="currentColor" stroke-width="1.9" ' +
    'stroke-linecap="round" stroke-linejoin="round">' +
    (paths[name] || paths.key) + '</svg></span>';
}
const SEC_META = {
  exp3: {title: 'EXPIRING IN 3 DAYS', cls: 'sec-exp3', badge: 'badge-exp',
         icon: 'clock', listKey: 'expiring',
         empty: 'Nothing expiring in the next 3 days.', row: expiringRowHtml},
  lowgb: {title: 'UNDER 10GB LEFT', cls: 'sec-lowgb', badge: 'badge-lowgb',
          icon: 'cloud', listKey: 'low_gb',
          empty: 'No keys under 10 GB left.', row: lowGbRowHtml},
  expired: {title: 'EXPIRED KEY', cls: 'sec-expired', badge: 'badge-expired',
            icon: 'crossed', listKey: 'expired',
            empty: 'No expired keys.', row: expiredRowHtml},
};
const SEC_WHICH = ['exp3', 'lowgb', 'expired'];
function secKey(owner, which) { return owner + '|' + which; }
function secCollapsed(owner, which) {
  const k = secKey(owner, which);
  if (!(k in SEC_COLLAPSED)) {
    // v6.1.1: the preference key is scoped by the LOGGED-IN user too —
    // otherwise an admin previewing a channel's sections on this device
    // would flip the same sections for the reseller's own login
    // (same cross-user leak family as defect 1).
    SEC_COLLAPSED[k] = localStorage.getItem('khp_sec_' + BODY_USER + '_' + owner + '_' + which + '_collapsed') !== '0';
  }
  return SEC_COLLAPSED[k];
}
async function toggleOwnerSection(owner, which) {
  // v6.2.29 (W2, item 9): accordion everywhere — opening a section
  // closes every other dashboard section first.
  const k = secKey(owner, which);
  const wasOpen = !secCollapsed(owner, which);
  if (!wasOpen) closeAllDashboardSectionsExcept('sec', k);
  const v = wasOpen;
  SEC_COLLAPSED[k] = v;
  localStorage.setItem('khp_sec_' + BODY_USER + '_' + owner + '_' + which + '_collapsed', v ? '1' : '0');
  renderServers();
  // v6.3.15 item 16: pagination needs the whole list in hand.
  if (!wasOpen) {
    await ensureFullSecList(owner, which);
    renderServers();
  }
}
async function toggleOwnerSectionAll(owner, which, showAll) {
  const k = secKey(owner, which);
  if (showAll) {
    // v6.2.34 (W2, item 3): "See all" fetches the full list FIRST —
    // the preview's 5 rows are not the whole section. A failed fetch
    // leaves the preview in place (no expansion, no error toast).
    if (!(k in SEC_FULL) && secTotal(owner, which) > secRows(owner, which).length) {
      const ok = await ensureFullSecList(owner, which);
      if (!ok) return;
    }
    SEC_ALL.add(k);
  } else SEC_ALL.delete(k);
  renderServers();
}
/* v6.2.34 (W2, item 3): the overview payload now carries only a
   5-row PREVIEW per section (W1 slimmed the lists); the full
   capped-100 list loads ON DEMAND from /api/key-overview/lists.
   SEC_FULL caches a fetched full list per section (owner|which);
   the cache is dropped whenever a fresh overview replaces the
   buckets (see applyOverview), so a re-expand always fetches
   fresh rows. */
let SEC_FULL = {}; // secKey -> full rows (fetched on demand)
let SEC_FULL_LOADING = {}; // secKey -> true while a fetch is in flight
async function fetchFullKeyList(listKey, owner) {
  // ONE place that builds the on-demand lists URL (v6.2.34 W1
  // contract): /api/key-overview/lists?which=<expiring|low_gb|expired>
  // &owner=<owner id, empty for the TOTAL sections>. Returns the
  // rows array (the capped-100 list, same sort as the overview).
  const o = (owner === 'total') ? '' : owner;
  const j = await api('/api/key-overview/lists?which=' + encodeURIComponent(listKey) +
    '&owner=' + encodeURIComponent(o));
  return (j && j.rows) ? j.rows : [];
}
function secTotal(owner, which) {
  // the section's TRUE total (from the overview totals — never the
  // list length, which is only the 5-row preview now).
  const o = owner === 'total' ? OV_TOTAL : OV_BY_OWNER[owner];
  const t = o ? o.totals : null;
  if (!t) return 0;
  return t[which === 'exp3' ? 'expiring_3d' : which === 'lowgb' ? 'low_gb' : 'expired'] || 0;
}
function secRows(owner, which) {
  // the rows a section shows / acts on: the fetched full list when
  // cached, else the slimmed preview from the overview payload.
  const full = SEC_FULL[secKey(owner, which)];
  if (full) return full;
  const m = SEC_META[which];
  if (owner === 'total') return OV_TOTAL ? (OV_TOTAL[m.listKey] || []) : [];
  const o = OV_BY_OWNER[owner];
  return o ? (o[m.listKey] || []) : [];
}
async function ensureFullSecList(owner, which) {
  // Fetch the full list for a section when the preview is not the
  // whole truth (true total > preview rows) and no full list is
  // cached yet. Merges the rows into the overview bucket (so
  // applyKeyPatch sees the same rows) and returns true when the
  // full list is in hand.
  const k = secKey(owner, which);
  if (k in SEC_FULL || SEC_FULL_LOADING[k]) return k in SEC_FULL;
  const preview = secRows(owner, which);
  if (secTotal(owner, which) <= preview.length) return true; // preview IS all
  SEC_FULL_LOADING[k] = true;
  try {
    const rows = await fetchFullKeyList(SEC_META[which].listKey, owner);
    SEC_FULL[k] = rows;
    const m = SEC_META[which];
    if (owner === 'total') { if (OV_TOTAL) OV_TOTAL[m.listKey] = rows; }
    else if (OV_BY_OWNER[owner]) OV_BY_OWNER[owner][m.listKey] = rows;
    // v6.2.34 (fix): the map stays the source of truth for the
    // note — the fetched full rows agree with it (the same full
    // list the map was counted from), so never re-count from rows
    // while a map is in hand (other owners are still previews).
    // Without a map (old payload) the row count is the fallback.
    if (which === 'exp3' && !OV_EXP_BY_SERVER) {
      EXP_COUNTS = expCountsFromRows();
    }
    return true;
  } catch (e) { return false; } // preview stays: the tap simply does not expand further
  finally { delete SEC_FULL_LOADING[k]; }
}
function secHeaderHtml(owner, which, title, total) {
  const m = SEC_META[which];
  // v6.2.96: white count pill INSIDE the tile (black number);
  // '…' while the overview has not landed, never a fake 0.
  const badge = '<span class="' + m.badge + ' gem-pill">' +
    (OVERVIEW_LOADED ? (total || 0) : '…') + '</span>';
  // v6.1.13: NO chevron arrow and NO "tap to show" text beside the
  // bar anymore (user: the arrows are annoying/dizzying — everyone
  // already knows to tap the box to expand it). The whole header is
  // still clickable (toggleOwnerSection). The badge sits OUTSIDE the
  // bar, to its right, in the bar's own colour (see style.css
  // v6.1.13) — and the bar's flex rule guarantees room for it, so
  // the number can never be pushed off-screen the way the Low GB
  // count was in the old version.
  return '<div class="sec-head owner-sec" data-owner="' + esc(owner) + '" data-which="' + which +
    '" onclick="toggleOwnerSection(\'' + esc(owner) + '\', \'' + which + '\')">' +
    '<h2 class="sec ' + m.cls + ' gem-tile">' + tileIcon(m.icon) +
    '<span class="gem-title">' + title + '</span>' + badge + '</h2></div>';
}
function secBodyHtml(owner, which, list, total) {
  const m = SEC_META[which];
  if (!OVERVIEW_LOADED) return '<div class="spin">Loading…</div>';
  if (!list.length) {
    return '<div class="empty">' + m.empty + '</div>';
  }
  // v6.3.15 item 16: 20 per page like every list. The full
  // list is fetched on open (toggleOwnerSection); until it
  // lands the 5-row preview shows with a loading note.
  const pkey = 'sec:' + owner + ':' + which;
  const pg = pagerSlice(pkey, list);
  const shown = pg.rows;
  let body = '';
  // v6.1.2: bulk delete on EXPIRED sections only — Select all +
  // Delete selected above the rows, checkboxes on the rows. Expiring
  // / Low keys are still active, so they never get a delete bar.
  if (which === 'expired' && !VIEW_AS) body += expSelBarHtml(owner, list, total);
  // v6.1.3: bulk renew on EXPIRING sections only — Select all +
  // month picker + Renew selected above the rows, checkboxes on the
  // rows. Expired / Low keys never get a renew bar.
  if (which === 'exp3' && !VIEW_AS) body += renSelBarHtml(owner, list, total);
  body += shown.map(m.row).join('');
  body += pagerHtml(pkey, list.length);
  if (list.length < total) {
    body += '<div class="muted small" style="text-align:center;padding:6px 0">' +
      (secKey(owner, which) in SEC_FULL
        ? 'Showing ' + list.length + ' of ' + total
        : 'Loading…') + '</div>';
  }
  return body;
}
/* v6.2.91: ဒီနေ့ Reminder ပို့ရန် — lime tile directly under
   EXPIRING IN 3 DAYS, for every user in their own scope.
   Rows = keys expiring Yangon today+2 (from the overview
   bucket's reminder payload); badge = unsent count (red),
   green once all sent; tomorrow preview = today+3 count.
   Sent marks persist server-side per user+scope+name+date. */
let REM_OPEN = {}; // owner|'total' -> true when expanded
let REM_PAST_OPEN = {}; // owner+'|'+date -> true (past-5-days groups)
function reminderData(owner) {
  const b = owner === 'total' ? OV_TOTAL : OV_BY_OWNER[owner];
  return (b && b.reminder) || null;
}
function reminderUnsent(owner) {
  const r = reminderData(owner);
  if (!r) return 0;
  const marked = new Set(r.marked || []);
  return (r.rows || []).filter(x => !marked.has(x.name)).length;
}
function toggleReminderBox(owner) {
  REM_OPEN[owner] = !REM_OPEN[owner];
  renderServers();
}
async function toggleReminderMark(owner, name, expiryDate, checked, el) {
  const r = reminderData(owner);
  if (r) {
    const marked = new Set(r.marked || []);
    if (checked) marked.add(name); else marked.delete(name);
    r.marked = [...marked];
  }
  renderServers();
  try {
    await api('/api/reminder-mark', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({owner: owner, name: name,
        expiry_date: expiryDate, marked: !!checked})});
  } catch (e) {
    // revert local state on failure
    if (r) {
      const marked = new Set(r.marked || []);
      if (checked) marked.delete(name); else marked.add(name);
      r.marked = [...marked];
    }
    renderServers();
    toast('မှတ်လို့ မရဘူး — ထပ်နှိပ်ကြည့်ပါ');
  }
}
function reminderRowHtml(owner, x, marked) {
  // v6.2.99: two lines — name + expiry day (line 1), server
  // name (line 2); tapping the server name jumps to the key.
  // The checkbox alone toggles the sent-mark (label tap no
  // longer toggles it, so the server tap cannot mark sent).
  const o = esc(owner).replace(/'/g, "\\'");
  const done = marked.has(x.name);
  const n = esc(x.name).replace(/'/g, "\\'");
  const dp = (x.expiry_date || '').split('-');
  // v6.3.15 fix C: red date on TWO lines in the card.
  // v6.3.17 item 6: bottom line = server name + night time,
  // ONE aligned line (name alone on line 1).
  const dlabel = dp.length === 3
    ? parseInt(dp[2], 10) + ' \u101b\u1000\u103a\u1014\u1031\u1037 \u100a ( 12:00 )' : '';
  const srv = x.server_id
    ? '<span class="rem-server tappable" onclick="goSoldKey(' +
      x.server_id + ', \'' + n + '\', event)">' +
      esc(x.server_name || '') + '</span>'
    : '<span class="rem-server">' + esc(x.server_name || '') + '</span>';
  return '<div class="rem-row' + (done ? ' rem-done' : '') + '">' +
    '<input type="checkbox" class="rem-check"' +
    (VIEW_AS ? ' disabled' : '') +
    (done ? ' checked' : '') +
    ' onchange="toggleReminderMark(\'' + o + '\', \'' + n +
    '\', \'' + esc(x.expiry_date || '') +
    '\', this.checked, this)">' +
    '<span class="rem-main"><span class="rem-line1">' +
    '<span class="rem-name">' + esc(x.name) + '</span></span>' +
    '<span class="rem-line2">' + srv +
    '<span class="rem-date">' + dlabel + '</span></span>' +
    '</span></div>';
}
function toggleReminderPast(owner, date) {
  const k = owner + '|' + date;
  REM_PAST_OPEN[k] = !REM_PAST_OPEN[k];
  renderServers();
}
function reminderBoxHtml(owner) {
  const r = reminderData(owner);
  if (!OVERVIEW_LOADED || !r) return '';
  const o = esc(owner).replace(/'/g, "\\'");
  const total = r.total || 0;
  const unsent = reminderUnsent(owner);
  // v6.2.96 (items 12+13): green REMINDER tile; the white pill
  // counts UNSENT only — sent rows leave the count (the list
  // below still shows every row with its checkbox).
  const badgeText = String(unsent);
  const remTitle = owner === 'total' ? 'TOTAL REMINDER' : 'REMINDER';
  let html = '<div class="sec-head rem-head" onclick="toggleReminderBox(\'' + o + '\')">' +
    '<h2 class="sec sec-reminder gem-tile">' + tileIcon('bell') +
    '<span class="gem-title">' + remTitle + '</span>' +
    '<span class="rem-badge gem-pill">' + badgeText + '</span></h2></div>';
  if (!REM_OPEN[owner]) return html;
  const marked = new Set(r.marked || []);
  const dparts = (r.date || '').split('-');
  const dlabel = dparts.length === 3
    ? parseInt(dparts[2], 10) + ' \u101b\u1000\u103a\u1014\u1031\u1037' : '';
  html += '<div class="rem-list">' +
    // v6.3.15 fix C: his exact header wording.
    // v6.3.16 item 8: ONE line, his exact wording.
    '<div class="rem-sub">' + esc(dlabel) + ' - \u100a 12:00 \u1000\u102f\u1014\u103a\u1019\u100a\u1037\u103a\u101e\u1030 - (' + total + ') \u1026\u1038</div>';
  if (!total) {
    html += '<div class="empty">\u1012\u102e\u1014\u1031\u1037 Reminder \u1015\u102d\u102f\u1037\u101b\u1014\u103a \u1019\u101b\u103e\u102d\u1018\u1030\u1038</div>';
  } else {
    const rpg = pagerSlice('rem:' + owner, r.rows || []);
    html += rpg.rows.map(x =>
      reminderRowHtml(owner, x, marked)).join('') +
      pagerHtml('rem:' + owner, (r.rows || []).length);
  }
  html += '<div class="rem-tomorrow">\u1019\u1014\u1000\u103a\u1016\u103c\u1014\u103a Reminder ' +
    (r.tomorrow || 0) + ' \u101a\u1031\u102c\u1000\u103a</div>';
  // v6.2.99 (item 5): previous 5 days' reminder groups below,
  // Dec 16 / Dec 15 style rows with counts; tap expands the
  // same two-line rows (expired keys included while on server).
  const past = r.past || [];
  if (past.length) {
    html += '<div class="sold-divider"></div>' +
      '<div class="sold-label">Last 5 days</div>' +
      past.map(g => {
        const open = !!REM_PAST_OPEN[owner + '|' + g.date];
        const gmarked = new Set(g.marked || []);
        return '<div class="sold-row sold-day tappable' +
          (open ? ' is-open' : '') +
          '" onclick="toggleReminderPast(\'' + o + '\', \'' +
          esc(g.date) + '\')">' +
          '<span class="sold-name">' + fmtSoldDate(g.date) + '</span>' +
          '<span class="sold-count">' + (g.total || 0) +
          ' key' + (g.total === 1 ? '' : 's') + '</span>' +
          '<span class="sold-chev">' + (open ? '\u2304' : '\u203a') +
          '</span></div>' +
          (open ? pagerSlice('rempast:' + owner + ':' + g.date,
              g.rows || []).rows.map(x =>
              reminderRowHtml(owner, x, gmarked)).join('') +
            pagerHtml('rempast:' + owner + ':' + g.date,
              (g.rows || []).length) : '');
      }).join('');
  }
  return html + '</div>';
}
/* v6.2.3: TODAY'S SALES — reseller-only box directly ABOVE the
   EXPIRING IN 3 DAYS bar. Works like the TOTAL bars: tapping the bar
   toggles expand/collapse (no chevron — the user had it removed);
   the + / − round buttons are separate controls (stopPropagation, so
   they never toggle the box). The bar is ONE line, exactly the TOTAL
   bars' height (same h2.sec padding + 19px label; the "N servers on
   sale" sub-line is gone — the count badge at the far right edge
   already shows the number). Expanded shows the picked servers as
   rows (name + dark SALE pill); tapping a row opens that server's
   page (/server/<id>), where keys are issued — user order 2026-11-29
   12:56, reversing the v6.2.2 display-only rule. The picks are dated
   Asia/Yangon: each new day the box starts empty until the reseller
   picks again (rows are never deleted server-side).
   v6.2.4: one box per OWNER page (ownerSectionsHtml) + an admin TOTAL
   box (totalSectionsHtml). The + / − buttons appear ONLY when the
   logged-in user owns that page's servers (owner === BODY_USER) — the
   admin on his own page gets them, on a reseller's page the box is
   display-only. The channel name in the title is the owner's display
   name (admin: KHP PANEL); .sales-title truncates it with an ellipsis
   at 360px. Collapse state is per box now (key = the owner, or
   'total' for the TOTAL box). */
function salesBoxCollapsed(key) {
  try {
    return localStorage.getItem('khp_sales_' + BODY_USER + '_' + key + '_collapsed') !== '0';
  } catch (e) { return true; } // default collapsed
}
function toggleSalesBoxKey(key) {
  // v6.2.29 (W2, item 9): accordion everywhere.
  const wasOpen = !salesBoxCollapsed(key);
  if (!wasOpen) closeAllDashboardSectionsExcept('sales', key);
  try {
    localStorage.setItem('khp_sales_' + BODY_USER + '_' + key + '_collapsed',
      wasOpen ? '1' : '0');
  } catch (e) {}
  renderServers();
}
function ownerDisplayOf(owner) {
  const s = SERVERS.find(x => x.owner === owner);
  return (s && s.owner_display) || owner;
}
function salesRowHtml(s) {
  return '<div class="sales-row" onclick="openServerFromSales(' + s.id + ', \'' + esc(s.owner || '').replace(/'/g, "\\'") + '\', \'' + esc(s.country || '').replace(/'/g, "\\'") + '\')"><span>' + esc(s.name) + '</span>' +
    '<span class="sale-badge">SALE</span></div>';
}
function totalSalesRowHtml(s) {
  // TOTAL box rows (admin only): name + country + owner, like the
  // down-servers view — the owner is what makes the TOTAL box useful.
  return '<div class="sales-row" onclick="openServerFromSales(' + s.id + ', \'' + esc(s.owner || '').replace(/'/g, "\\'") + '\', \'' + esc(s.country || '').replace(/'/g, "\\'") + '\')"><span>' + esc(s.name) + '</span>' +
    '<span class="muted small" style="color:rgba(11,18,32,.72)">' + esc(countryName(s.country)) + ' • ' + esc(ownerDisplayOf(s.owner)) + '</span>' +
    '<span class="sale-badge">SALE</span></div>';
}
/* v6.2.20 (item f): a server opened from a TODAY'S SALES box
   remembers its box — pressing back on the server page must land
   back on that box (the dashboard scrolled to the Todays Sales
   card), not at the dashboard top. The flag lives in
   sessionStorage (this tab only) and is consumed once, on the
   next dashboard arrival. */
function openServerFromSales(id, owner, country) {
  try {
    if (typeof sessionStorage !== 'undefined' && owner) {
      sessionStorage.setItem('khp_return_sales', owner);
    }
  } catch (e) { /* no storage: back just goes to the dashboard top */ }
  // v6.2.25 (item c/h): the sales box is ALSO inside a country
  // group — remember that group too, so the group return still
  // lands on B when the sales box is gone (e.g. no longer on sale).
  captureBackB('list'); // v6.3.04
  rememberServerReturn(country, owner);
  location.href = '/server/' + id;
}
/* v6.2.25 (items c+h) — UNIVERSAL BACK RULE: A (dashboard country
   groups) -> B (country group expanded) -> C (server key list);
   back is C -> B -> A, one step at a time, never skipping to A.
   Every entry to a server page remembers its country group in
   sessionStorage (this tab only, consumed once on the next
   dashboard arrival) — the same return-memory pattern as the
   v6.2.20 sales-box return. The group KEY matches the dashboard
   renderers exactly: a reseller's own dashboard uses the bare
   country code ('SG'); the admin's MY SERVERS groups are
   'owner:admin:SG' and a channel's are 'owner:<owner>:SG', with
   their owner/channel headers as ancestors that must be expanded
   first or the group header is not in the DOM at all. */
function groupKeyForServer(country, owner) {
  const g = country || 'Other';
  if (!IS_ADMIN) return g;
  if (owner === 'admin') return 'owner:admin:' + g;
  return 'owner:' + owner + ':' + g;
}
function groupAncestorsForServer(country, owner) {
  if (!IS_ADMIN) return [];
  if (owner === 'admin') return ['owner:admin'];
  return ['group:other', 'owner:' + owner];
}
function rememberServerReturn(country, owner) {
  try {
    if (typeof sessionStorage !== 'undefined') {
      sessionStorage.setItem('khp_return_group', JSON.stringify({
        key: groupKeyForServer(country, owner),
        ancestors: groupAncestorsForServer(country, owner)}));
    }
  } catch (e) { /* no storage: back just goes to the dashboard top */ }
}

/* v6.3.04 (item 2) — BACK RULE A-B-C / C-B-A, EVERYWHERE.
   A = dashboard root, B = the exact list/place he came from
   (expanded, same scroll), C = server page / section / thread.
   ANY back — on-screen button or phone back — steps C -> B,
   then B -> A, one step at a time, never skipping B.
   The old return remembered only a country group (dead since
   the country accordion went in v6.2.51), so a CREDIT / KEYS
   TO CHECK / MOVED / REMINDER row tap landed back at the
   dashboard TOP. Now leaving the dashboard captures B whole:
   scroll, expanded groups, every collapse key, summary drill,
   moved/reminder open state, search box, SBH view. The back
   action arms khp_back_b_pending; the dashboard landing
   (swapMain / initDashboardSmart / loadDashboard) restores B
   exactly and marks BACK_B_AT, so the NEXT phone back is the
   B -> A step (all sections closed, dashboard top). */
let BACK_B_AT = false;
let BACK_B_Y = null;
function backBStorageKey() { return 'khp_back_b_' + BODY_USER; }
function readBackB() {
  try {
    const st = JSON.parse(
      sessionStorage.getItem(backBStorageKey()) || 'null');
    return (st && st.user === BODY_USER) ? st : null;
  } catch (e) { return null; }
}
function backBPending() {
  try {
    return sessionStorage.getItem('khp_back_b_pending') === '1';
  } catch (e) { return false; }
}
function clearBackB() {
  if (typeof stopBackBLanding === 'function') stopBackBLanding();
  BACK_B_AT = false; BACK_B_Y = null;
  try {
    sessionStorage.removeItem(backBStorageKey());
    sessionStorage.removeItem('khp_back_b_pending');
  } catch (e) {}
}
function backBAnchorFor(sel) {
  // v6.3.05: the exact element he tapped / the section he was
  // in, with its viewport offset — scrollY alone landed at the
  // top while late feeds re-rendered and grew the page.
  try {
    let el = sel ? document.querySelector(sel) : null;
    if (!el) {
      const secs = document.querySelectorAll(
        '.servers-card, h2.sec, .summary-bar, .sold-box, .credit-box');
      for (let i = secs.length - 1; i >= 0; i--) {
        if (secs[i].getBoundingClientRect().top <= 140) { el = secs[i]; break; }
      }
    }
    if (!el) return null;
    let aSel = sel || null;
    if (!aSel && el.dataset && el.dataset.serversKey)
      aSel = '[data-servers-key="' + el.dataset.serversKey + '"]';
    if (!aSel && el.id) aSel = '#' + el.id;
    if (!aSel) return null;
    return {sel: aSel, top: Math.round(el.getBoundingClientRect().top)};
  } catch (e) { return null; }
}
function captureBackB(kind, anchorSel, highlightSel) {
  // kind 'list': B is a dashboard list (next back after B is A).
  // kind 'place': B is the dashboard place itself (settings /
  // messages entry — returning there IS A, no extra step).
  // An open down/online overlay is B itself; the dashboard
  // scroll under it rides along as dashScrollY for its close.
  try {
    if (!document.getElementById('server-list')) return false;
    const dash = document.getElementById('dash-view');
    let overlay = null;
    if (dash && dash.hidden) {
      const dv = document.getElementById('down-view');
      const on = document.getElementById('online-view');
      if (dv && !dv.hidden) overlay = 'down';
      else if (on && !on.hidden) overlay = 'online';
      else return false; // messages etc: B was captured on entry
    }
    const prev = readBackB();
    const ls = {};
    try {
      for (let i = 0; i < localStorage.length; i++) {
        const k = localStorage.key(i);
        if (k && k.indexOf('khp_') === 0 &&
            k.indexOf('_' + BODY_USER + '_') !== -1 &&
            (k.slice(-10) === '_collapsed' ||
             k.slice(-5) === '_open')) {
          ls[k] = localStorage.getItem(k);
        }
      }
    } catch (e) {}
    const q = document.getElementById('q');
    const findBox = document.getElementById('find-key-box');
    const st = {
      v: 1, user: BODY_USER,
      kind: overlay ? 'overlay'
        : (kind === 'place' && BACK_B_AT) ? 'list' : kind,
      prevKind: (prev && prev.kind) ||
        (BACK_B_AT ? 'list' : 'place'),
      overlay: overlay,
      scrollY: window.scrollY || 0,
      dashScrollY: overlay
        ? ((prev && prev.dashScrollY != null)
            ? prev.dashScrollY : (window.scrollY || 0))
        : (window.scrollY || 0),
      expanded: [...EXPANDED], ls: ls, viewAs: VIEW_AS || null,
      summaryOwner: SUMMARY_OWNER, summaryDate: SUMMARY_DATE,
      soldDate: SOLD_DATE,
      anchor: backBAnchorFor(anchorSel),
      highlightSel: highlightSel || anchorSel || null, // v6.3.14 items 4+5
      q: q ? (q.value || '') : '',
      findOpen: !!(findBox && findBox.classList &&
                   findBox.classList.contains('open')),
    };
    try { st.movedDate = MOVED_DATE; } catch (e) {}
    try { st.movedTotalDate = MOVED_TOTAL_DATE; } catch (e) {}
    try { st.movedDayOpen = MOVED_DAY_OPEN; } catch (e) {}
    try { st.remOpen = REM_OPEN; } catch (e) {}
    try { st.remPastOpen = REM_PAST_OPEN; } catch (e) {}
    try { st.secAll = [...SEC_ALL]; } catch (e) {}
    RETURN_HIGHLIGHT = null; // new entry: old Box is done
    sessionStorage.setItem(backBStorageKey(), JSON.stringify(st));
    sessionStorage.removeItem('khp_back_b_pending');
    BACK_B_AT = false; BACK_B_Y = null;
    return true;
  } catch (e) { return false; }
}
function armBackBReturn() {
  // A back action heading for the dashboard: restore B on
  // arrival. False when nothing was captured (direct entry) —
  // the caller then uses its old fallback landing.
  if (!readBackB()) return false;
  try { sessionStorage.setItem('khp_back_b_pending', '1'); }
  catch (e) { return false; }
  return true;
}
function applyBackBState(st) {
  try {
    const drop = [];
    for (let i = 0; i < localStorage.length; i++) {
      const k = localStorage.key(i);
      if (k && k.indexOf('khp_') === 0 &&
          k.indexOf('_' + BODY_USER + '_') !== -1 &&
          (k.slice(-10) === '_collapsed' ||
           k.slice(-5) === '_open') &&
          !(st.ls && k in st.ls)) drop.push(k);
    }
    drop.forEach(k => localStorage.removeItem(k));
    Object.keys(st.ls || {}).forEach(k =>
      localStorage.setItem(k, st.ls[k]));
  } catch (e) {}
  EXPANDED = new Set(st.expanded || []);
  SEC_COLLAPSED = {};
  SUMMARY_OWNER = st.summaryOwner || null;
  SUMMARY_DATE = st.summaryDate || null;
  SOLD_DATE = st.soldDate || null;
  try { if (st.movedDate) MOVED_DATE = st.movedDate; } catch (e) {}
  try { MOVED_TOTAL_DATE = st.movedTotalDate || null; } catch (e) {}
  try { MOVED_DAY_OPEN = st.movedDayOpen || null; } catch (e) {}
  try { if (st.remOpen) REM_OPEN = st.remOpen; } catch (e) {}
  try {
    if (st.remPastOpen) REM_PAST_OPEN = st.remPastOpen;
  } catch (e) {}
  try { SEC_ALL = new Set(st.secAll || []); } catch (e) {}
}
let BACK_B_LANDING = null;
/* v6.3.18 item 8: Back-return Box highlight must SURVIVE the
   late-feed re-renders (overview/active counts landing after
   the landing interval stopped wiped the class in v6.3.17 —
   "ဘာလို့ မဖမ်းပေးတော့လဲ"). The selector is remembered for
   60s and re-applied after every renderServers(). */
let RETURN_HIGHLIGHT = null; // {sel, until}
function applyReturnHighlight() {
  try {
    if (!RETURN_HIGHLIGHT) return;
    if (Date.now() > RETURN_HIGHLIGHT.until) {
      RETURN_HIGHLIGHT = null; return;
    }
    const els = document.querySelectorAll(RETURN_HIGHLIGHT.sel);
    els.forEach(el => {
      const r = el.getBoundingClientRect();
      if (r.height > 0) el.classList.add('return-highlight');
    });
  } catch (e) {}
}
function visibleMatch(sel) {
  try {
    const els = document.querySelectorAll(sel);
    for (let i = 0; i < els.length; i++) {
      if (els[i].getBoundingClientRect().height > 0) return els[i];
    }
    return els[0] || null;
  } catch (e) { return null; }
}
function stopBackBLanding() {
  if (BACK_B_LANDING) { clearInterval(BACK_B_LANDING); BACK_B_LANDING = null; }
}
function startBackBLanding(st, final) {
  // v6.3.05: land on B and STAY there while late feeds
  // re-render and grow the page (the live 6.3.04 failure: the
  // one-shot scroll ran before the overview landed, the page
  // was still short, and he was dumped at the top). Re-land
  // every 80ms on the captured anchor (or scrollY) until the
  // anchor sits at its captured offset AND the dashboard data
  // has landed; give up after 12s; his own touch/wheel wins.
  stopBackBLanding();
  BACK_B_AT = st.kind !== 'place';
  BACK_B_Y = st.scrollY || 0;
  let stable = 0, ticks = 0;
  const tick = () => {
    ticks++;
    let landed = false;
    try {
      const a = st.anchor && visibleMatch(st.anchor.sel);
      if (a) {
        const delta = a.getBoundingClientRect().top - (st.anchor.top || 0);
        if (Math.abs(delta) > 2) window.scrollBy(0, delta);
        landed = Math.abs(a.getBoundingClientRect().top -
          (st.anchor.top || 0)) <= 4;
      } else if ((document.documentElement.scrollHeight || 0) >=
                 BACK_B_Y + (window.innerHeight || 0) - 4) {
        if (Math.abs((window.scrollY || 0) - BACK_B_Y) > 2)
          window.scrollTo(0, BACK_B_Y);
        landed = Math.abs((window.scrollY || 0) - BACK_B_Y) <= 4;
      }
    } catch (e) {}
    // v6.3.14 items 4+5 + v6.3.18 item 8: Box-highlight where
    // he came from, re-applied after every re-render for 60s.
    if (st.highlightSel) {
      if (!RETURN_HIGHLIGHT ||
          RETURN_HIGHLIGHT.sel !== st.highlightSel) {
        RETURN_HIGHLIGHT = {sel: st.highlightSel,
          until: Date.now() + 60000};
      }
      applyReturnHighlight();
    }
    const dataIn = final || (SERVERS && SERVERS.length &&
      !dashboardListLoading());
    stable = (landed && dataIn) ? stable + 1 : 0;
    if (stable >= 3 || ticks > 150) {
      stopBackBLanding();
      BACK_B_Y = null;
      try { sessionStorage.removeItem('khp_back_b_pending'); } catch (e) {}
      if (st.kind === 'place') clearBackB();
    }
  };
  tick();
  BACK_B_LANDING = setInterval(tick, 80);
}
function maybeRestoreBackB(final) {
  if (!backBPending()) return false;
  if (!document.getElementById('server-list')) return false;
  const st = readBackB();
  if (!st) { clearBackB(); return false; }
  const wantView = (BODY_USER === 'www93' && st.viewAs === 'sbh04')
    ? 'sbh04' : null;
  if (wantView !== VIEW_AS) {
    VIEW_AS = wantView;
    try { resetDashboardStateForViewSwitch(); } catch (e) {}
    try { updateSbhBanner(); } catch (e) {}
    try { applyMyChannelLabel(); } catch (e) {}
    applyBackBState(st);
    loadDashboard(true);
    startBackBLanding(st, false);
    return true;
  }
  // v6.3.05: apply B at once, even while data loads — never
  // wait for the slow overview to show his place again.
  applyBackBState(st);
  try { updateSbhBanner(); } catch (e) {}
  try { renderAdminDashRows(); } catch (e) {}
  try { renderServers(); } catch (e) {}
  const q = document.getElementById('q');
  if (q && st.q) q.value = st.q;
  if (st.findOpen) {
    try { openFindBox('key', false); } catch (e) {}
  }
  if (st.overlay === 'down') {
    try { openDownView(true); } catch (e) {}
  } else if (st.overlay === 'online') {
    try { openOnlineView(null, true); } catch (e) {}
  }
  startBackBLanding(st, final);
  return true;
}
function backBToA() {
  // The B -> A step: every section closed, dashboard top.
  RETURN_HIGHLIGHT = null;
  if (typeof stopBackBLanding === 'function') stopBackBLanding();
  clearBackB();
  try { collapseAllDashboardSections(); } catch (e) {}
  try { renderServers(); } catch (e) {}
  try { renderAdminDashRows(); } catch (e) {}
  try { window.scrollTo(0, 0); } catch (e) {}
}
/* One funnel for every dashboard -> server-page navigation (server
   row, down-servers row, search result, sold/moved/expired row).
   suffix is e.g. '?key=<name>' for the ?key= search highlight. */
function openServer(id, country, owner, suffix) {
  captureBackB('list', '[data-server-row="' + id + '"]'); // v6.3.05 anchor
  rememberServerReturn(country, owner);
  location.href = '/server/' + id + (suffix || '');
}
function serverOf(serverId) {
  try {
    return (SERVERS || []).find(x => x.id === serverId) || null;
  } catch (e) { return null; }
}
function openServerFromSearch(serverId, key) {
  const s = serverOf(serverId);
  if (s) openServer(serverId, s.country, s.owner,
    '?key=' + encodeURIComponent(key));
  else {
    captureBackB('list'); // v6.3.04
    location.href = '/server/' + serverId +
      '?key=' + encodeURIComponent(key);
  }
}
/* The dashboard list is still the template spinner (a fresh fetch
   is in flight) — a return flag read now would find no group
   header and be wasted, so the caller leaves it for the later
   loadDashboard call, which runs after the list renders. */
function dashboardListLoading() {
  const el = document.getElementById('server-list');
  return !!el && el.innerHTML.indexOf('Loading servers') !== -1;
}
function maybeReturnToSales() {
  let owner = null;
  try {
    if (typeof sessionStorage === 'undefined') return false;
    owner = sessionStorage.getItem('khp_return_sales');
    if (!owner) return false;
    // v6.2.25 (item c/h): don't consume the flag while the list is
    // still loading — the late loadDashboard call lands it instead.
    if (dashboardListLoading()) return false;
    sessionStorage.removeItem('khp_return_sales');
  } catch (e) { return false; }
  let head = null;
  try {
    head = document.querySelector('.sales-head[data-sales-owner="' + owner + '"]');
  } catch (e) { return false; }
  if (!head) return false;
  // The box may be collapsed (default) — open it, so the SALE rows
  // are right there, exactly as the user left them.
  if (typeof salesBoxCollapsed === 'function' && salesBoxCollapsed(owner)) {
    // v6.2.29 (W2, item 9): the sales box is the ONE open section
    // on this landing.
    closeAllDashboardSectionsExcept('sales', owner);
    try {
      localStorage.setItem('khp_sales_' + BODY_USER + '_' + owner + '_collapsed', '0');
    } catch (e) {}
    if (typeof renderServers === 'function') renderServers();
    try {
      head = document.querySelector('.sales-head[data-sales-owner="' + owner + '"]');
    } catch (e) { return false; }
    if (!head) return false;
  }
  try {
    if (head.scrollIntoView) head.scrollIntoView({block: 'start'});
  } catch (e) {
    try { head.scrollIntoView(); } catch (e2) { /* scroll is best-effort */ }
  }
  return true;
}
/* v6.2.25 (items c+h): land back on the remembered country group
   (B) — group expanded as left, scrolled to the TOP of the page,
   never the dashboard top. Returns true only when it landed; a
   missing group (or a still-loading list) leaves the flag for the
   next dashboard-arrival call instead of dropping it. Runs only
   when the sales return did not land (that one wins). */
function maybeReturnToGroup() {
  let saved = null;
  try {
    if (typeof sessionStorage === 'undefined') return false;
    const raw = sessionStorage.getItem('khp_return_group');
    if (!raw) return false;
    // Still loading: leave the flag for the late loadDashboard call.
    if (dashboardListLoading()) return false;
    saved = JSON.parse(raw);
    if (!saved || !saved.key) {
      sessionStorage.removeItem('khp_return_group');
      return false;
    }
    sessionStorage.removeItem('khp_return_group');
  } catch (e) { return false; }
  // v6.2.29 (W2, item 9): the remembered group is the ONE open
  // section on the return landing, like a tap.
  closeAllDashboardSectionsExcept('group', saved.key);
  try { if (typeof persistTabCache === 'function') persistTabCache(); } catch (e) {}
  if (typeof renderServers === 'function') renderServers();
  let head = null;
  try {
    head = document.querySelector('.group-h[data-group="' + saved.key + '"]');
  } catch (e) { return false; }
  if (!head) return false;
  try {
    if (head.scrollIntoView) head.scrollIntoView({block: 'start'});
  } catch (e) {
    try { head.scrollIntoView(); } catch (e2) { /* scroll is best-effort */ }
  }
  return true;
}
function maybeReturnToServerGroup() {
  // Sales return wins; the group return is the fallback. When the
  // sales return lands, the group flag is spent too — otherwise it
  // would fire on a LATER dashboard arrival and scroll unexpectedly.
  if (typeof maybeReturnToSales === 'function' && maybeReturnToSales()) {
    try { sessionStorage.removeItem('khp_return_group'); } catch (e) {}
    return;
  }
  if (typeof maybeReturnToGroup === 'function') maybeReturnToGroup();
}
/* v6.2.26 (items 4 + 10): leaving a server page.
   EXPANDED_CARDS is the in-memory set of expanded key cards — SPA
   navigation never reloads the page, so it survives leaving and
   re-entering, and an expanded card stays expanded. Both back
   buttons + the phone system back clear it on the way out (item
   10), so re-entry renders all cards collapsed. Server-page LOAD
   never clears it: a just-created / just-edited key still
   auto-expands on the same page (markCardExpanded in submitAddKey
   / submitEdit). */
function clearExpandedCards() {
  try { EXPANDED_CARDS.clear(); } catch (e) { /* no set (harness) */ }
}
/* v6.2.26 (item 10): the bottom "‹ Back to servers" button (C -> B).
   Clears the expanded cards, then the normal SPA trip to the
   dashboard — the return-memory flags (khp_return_group /
   khp_return_sales) are LEFT alone, so the landing is the
   remembered country group, exactly as in v6.2.25. */
function backToServersFromServer(ev) {
  if (ev && ev.preventDefault) ev.preventDefault();
  clearExpandedCards();
  // v6.3.04: ANY back steps C -> B first — the exact list he
  // came from. Only a direct server entry (nothing captured)
  // keeps the old Back-to-Servers landing (servers card open).
  if (armBackBReturn()) { goTab('/dashboard'); return false; }
  try {
    if (typeof sessionStorage !== 'undefined') {
      sessionStorage.removeItem('khp_return_group');
      sessionStorage.removeItem('khp_return_sales');
      sessionStorage.setItem('khp_servers_open',
        serversCardKeyFor(typeof SERVER_OWNER !== 'undefined' ? SERVER_OWNER : ''));
    }
  } catch (e) {}
  goTab('/dashboard');
  return false;
}
function serversCardKeyFor(owner) {
  // v6.2.51 (item 9): the SERVERS card key for a server's owner
  // context — a reseller's own dashboard is 'own', the admin's
  // MINE is 'owner:admin', a channel is 'owner:<owner>'.
  if (!IS_ADMIN) return 'own';
  if (!owner || owner === 'admin') return 'owner:admin';
  return 'owner:' + owner;
}
function maybeOpenServersCard(final) {
  // v6.2.51 (item 9) + v6.2.52 (item 6): the Back-to-Servers
  // landing — consume the one-shot flag set by
  // backToServersFromServer and open that SERVERS card (plus its
  // owner/channel ancestors), then scroll to it. Mirrors
  // maybeReturnToServerGroup, which the country accordion used.
  // The flag is consumed ONLY once the card is actually found
  // and scrolled to: the swapMain call runs before the dashboard
  // data has loaded (the card may not be in the DOM yet), and
  // consuming there lost the scroll — the picture-3 landing
  // (page at the top, card cut off). A failed non-final attempt
  // leaves the flag for the loadDashboard call, which is the
  // final attempt (final=true consumes it either way, so a flag
  // for a deleted server can never linger past one load).
  let key = null;
  try {
    if (typeof sessionStorage === 'undefined') return false;
    key = sessionStorage.getItem('khp_servers_open');
    if (!key) return false;
  } catch (e) { return false; }
  closeAllDashboardSectionsExcept('servers', key);
  try { if (typeof persistTabCache === 'function') persistTabCache(); } catch (e) {}
  if (typeof renderServers === 'function') renderServers();
  const ok = scrollServersCardIntoView(key);
  if (ok || final) {
    try { sessionStorage.removeItem('khp_servers_open'); } catch (e) {}
  }
  return ok;
}
/* v6.2.26 (item 4): the top MAIN "‹ Back" button (C -> A).
   Clears the expanded cards, DROPS the return-memory flags (this
   landing is the dashboard TOP, never the remembered group or
   sales card), arms the one-shot collapse-all landing, then the
   SPA trip to the dashboard. */
let MAIN_BACK_PENDING = false;
function mainBackFromServer(ev) {
  if (ev && ev.preventDefault) ev.preventDefault();
  clearExpandedCards();
  // v6.3.04: the top back button is a back step too — C -> B,
  // never straight to A while a B was captured. Direct entry
  // (nothing captured) keeps the old all-closed home landing.
  if (armBackBReturn()) { goTab('/dashboard'); return false; }
  try {
    if (typeof sessionStorage !== 'undefined') {
      sessionStorage.removeItem('khp_return_group');
      sessionStorage.removeItem('khp_return_sales');
      sessionStorage.setItem('khp_main_back_landing', '1');
    }
  } catch (e) { /* no storage: the in-memory flag still lands it */ }
  MAIN_BACK_PENDING = true;
  goTab('/dashboard');
  return false;
}
/* v6.2.26 (item 4): force EVERY dashboard collapsible section
   closed — the Main Back landing state (sample
   khp-panel-main-back-sample.png: all ▼, dashboard top).
   - Country groups + MINE / OTHERS / channels: EXPANDED.clear().
   - Per-owner key sections (Expiring / Low GB / Expired):
     SEC_COLLAPSED all true + the localStorage keys to '1'.
   - TODAY'S SOLD KEYS (own + per-channel + TOTAL): the
     khp_soldkey_ / khp_chsold_ / khp_tsold_ keys to '1'.
   - The merged Lime TODAY bar (v6.2.27 item 9a, v6.2.30 lime: Today &
     Yesterday + TODAY'S INCOME in one bar): the khp_tvy_ /
     khp_tmoney_ keys to '1' — the merged renderer reads
     localStorage at render time, so the re-render in
     maybeCollapseAllDashboard closes it.
   - "Keys over 90% used" strip (now in Settings > STATS):
     OV90_OPEN = false.
   Today's Sales boxes are NOT touched: the sales box is not in
   item 4's list, and its own return rule (v6.2.20 item f) owns
   that landing. */
/* v6.2.29 (W2, items 7 + 9): ACCORDION EVERYWHERE — one open
   section at a time, dashboard-wide. kind/key names the section
   being OPENED (it stays open); everything else closes. kind is
   'today' (the merged bar), 'group' (a country/owner/channel
   header — its owner/channel ancestors stay open, or the group
   would be invisible), 'sec' (an Expiring / Low GB / Expired
   section, key 'owner|which'), 'sales' (a TODAY'S SALES box) or
   'moved' (a MOVED KEYS bar); kind null closes everything. */
function dashboardOwners() {
  const owners = ['total', 'admin'];
  try {
    (SERVERS || []).forEach(s => {
      if (s.owner && owners.indexOf(s.owner) < 0) owners.push(s.owner);
    });
  } catch (e) {}
  try {
    if (typeof BODY_USER !== 'undefined' && BODY_USER &&
        owners.indexOf(BODY_USER) < 0) owners.push(BODY_USER);
  } catch (e) {}
  return owners;
}
function groupAncestors(key) {
  // A country-group key's owner/channel headers, which must stay
  // open for the group to be visible at all.
  if (!key) return [];
  const parts = key.split(':');
  if (parts[0] === 'owner' && parts.length === 3) {
    if (parts[1] === 'admin') return ['owner:admin'];
    return ['group:other', 'owner:' + parts[1]];
  }
  // v6.2.32 (W2, item 5): a 2-part reseller CHANNEL key
  // (owner:<name>) — tapping it inside OTHERS' must keep
  // group:other open, or the channel's expansion is invisible
  // (regression from the v6.2.29 accordion: this returned [] and
  // EXPANDED.clear() dropped group:other, so NO reseller could
  // be entered from OTHERS'). owner:admin has no parent.
  if (parts[0] === 'owner' && parts.length === 2) {
    if (parts[1] === 'admin') return [];
    return ['group:other'];
  }
  return [];
}
function closeAllDashboardSectionsExcept(kind, key) {
  try { OV90_OPEN = false; } catch (e) {}
  try {
    const keep = new Set();
    if (kind === 'group' && key) {
      keep.add(key);
      groupAncestors(key).forEach(k => keep.add(k));
    }
    if (kind === 'sec' && key) {
      // v6.2.63: opening an owner section must NOT collapse its
      // OWN containing group. Before, keep stayed empty for 'sec',
      // so EXPANDED.clear() dropped every group — ownerGroupHtml
      // then rendered header-only and the section just opened
      // vanished from the DOM entirely (the MY SERVERS EXPIRED
      // KEY tile tap landed on TOTAL with no list shown; same
      // for every owner section: expiring / low-GB / expired).
      // Keep the section owner's group + ancestors (same pattern
      // as goExpiredSection); TOTAL sections sit outside every
      // group and keep nothing.
      const ow = String(key).split('|')[0];
      if (ow && ow !== 'total') {
        const gk = ow === 'admin' ? 'owner:admin' : 'owner:' + ow;
        keep.add(gk);
        groupAncestors(gk).forEach(k => keep.add(k));
      }
    }
    if (['moved','credit','check','reminder','sales'].includes(kind) && key && key !== 'total') {
      // v6.3.34: opening an owner box must keep its MINE/channel
      // group open, or the opened list is rendered inside a closed
      // group and tap shows nothing (KEYS TO CHECK/MOVED/CREDIT).
      const gk = 'owner:' + key;
      keep.add(gk);
      groupAncestors(gk).forEach(k => keep.add(k));
    }
    if (kind === 'servers' && key) {
      // v6.2.51 (item 7): the SERVERS card itself is NOT in
      // EXPANDED (its open state lives in localStorage), but its
      // owner/channel ancestors must stay open or the card is
      // invisible — same rule as a country group's ancestors.
      serversCardAncestors(key).forEach(k => keep.add(k));
    }
    EXPANDED.clear();
    keep.forEach(k => EXPANDED.add(k));
  } catch (e) {}
  // v6.2.51 (items 7 + 8): the SERVERS card open state lives in
  // localStorage (one open card at a time). Opening a card sets
  // it; anything else (including kind null = collapse-all, the
  // Back-to-Home landing) clears it.
  try {
    if (kind === 'servers' && key) {
      localStorage.setItem('khp_servers_' + BODY_USER + '_open', key);
    } else {
      localStorage.removeItem('khp_servers_' + BODY_USER + '_open');
    }
  } catch (e) {}
  try {
    if (typeof SEC_WHICH !== 'undefined') {
      dashboardOwners().forEach(o => SEC_WHICH.forEach(w => {
        const k = o + '|' + w;
        const isExcept = kind === 'sec' && key === k;
        try { SEC_COLLAPSED[k] = !isExcept; } catch (e) {}
        try {
          localStorage.setItem('khp_sec_' + BODY_USER + '_' + o + '_' + w + '_collapsed',
            isExcept ? '0' : '1');
        } catch (e) {}
      }));
      try {
        Object.keys(SEC_COLLAPSED).forEach(k => {
          if (!(kind === 'sec' && k === key)) SEC_COLLAPSED[k] = true;
        });
      } catch (e) {}
    }
  } catch (e) {}
  try {
    if (kind !== 'today') {
      localStorage.setItem('khp_tvy_' + BODY_USER + '_collapsed', '1');
      localStorage.setItem('khp_tmoney_' + BODY_USER + '_collapsed', '1');
    }
  } catch (e) {}
  try { if (kind !== 'today') SUMMARY_OWNER = null; } catch (e) {}
  try {
    localStorage.setItem('khp_soldkey_' + BODY_USER + '_collapsed', '1');
    localStorage.setItem('khp_tsold_' + BODY_USER + '_collapsed', '1');
    dashboardOwners().forEach(o => {
      try {
        localStorage.setItem('khp_chsold_' + BODY_USER + '_' + o + '_collapsed', '1');
      } catch (e) {}
    });
  } catch (e) {}
  // v6.3.15 item 9: the SALE box is NEVER closed by the
  // accordion — opening MY SERVERS (or anything else) must not
  // cover/hide the SALE servers, his main work place. Only its
  // own tap toggles it.
  try {
    dashboardOwners().forEach(o => {
      if (!(kind === 'moved' && key === o)) {
        try {
          localStorage.setItem('khp_moved_' + BODY_USER + '_' + o + '_collapsed', '1');
        } catch (e) {}
      }
    });
  } catch (e) {}
  // v6.2.49 (items 4 + 5): the CREDIT and CHECK KEYS bars collapse
  // with the same accordion rule as MOVED KEYS.
  try {
    dashboardOwners().forEach(o => {
      if (!(kind === 'credit' && key === o)) {
        try {
          localStorage.setItem('khp_credit_' + BODY_USER + '_' + o + '_collapsed', '1');
        } catch (e) {}
      }
      if (!(kind === 'check' && key === o)) {
        try {
          localStorage.setItem('khp_check_' + BODY_USER + '_' + o + '_collapsed', '1');
        } catch (e) {}
      }
    });
    if (kind !== 'credit') {
      try {
        localStorage.setItem('khp_credit_' + BODY_USER + '_total_collapsed', '1');
      } catch (e) {}
    }
    if (kind !== 'check') {
      try {
        localStorage.setItem('khp_check_' + BODY_USER + '_total_collapsed', '1');
      } catch (e) {}
    }
  } catch (e) {}
}
function collapseAllDashboardSections() {
  // v6.2.26 (item 4) Main Back landing + v6.2.29 (item 9) fresh
  // login: EVERY dashboard collapsible section closed.
  closeAllDashboardSectionsExcept(null, null);
  try { SUMMARY_DATE = null; SUMMARY_OWNER = null; } catch (e) {}
  try { persistTabCache(); } catch (e) {}
}
/* v6.2.29 (W2, item 9): FRESH LOGIN = ALL CLOSED. No matter what
   was open at logout, after login everything starts closed — the
   collapse keys in localStorage AND the expanded set in the
   sessionStorage snapshot (khp_nav_cache_v3) are reset, so no open
   state survives logout. Called from the Logout link (base.html)
   and the login page itself (see the
   login-page block at the end of this file). */
function resetDashboardCollapseState() {
  try { clearBackB(); } catch (e) {} // v6.3.04
  try { collapseAllDashboardSections(); } catch (e) {}
  try {
    if (typeof sessionStorage !== 'undefined') {
      const raw = sessionStorage.getItem('khp_nav_cache_v3');
      if (raw) {
        const s = JSON.parse(raw);
        if (s) {
          s.expanded = [];
          s.summaryDate = null;
          s.summaryOwner = null;
          sessionStorage.setItem('khp_nav_cache_v3', JSON.stringify(s));
          // v6.2.34 (W2, item 1): the stored bytes changed behind
          // persistTabCache's back — forget the last-written string
          // so the next persist is not wrongly skipped.
          _lastTabCacheJson = null;
        }
      }
      sessionStorage.removeItem('khp_main_back_landing');
    }
  } catch (e) { /* storage unavailable: the keys above still reset */ }
}
/* v6.2.26 (item 4): consume the one-shot Main Back landing flag
   (sessionStorage survives a full-reload fallback; the in-memory
   flag covers the SPA trip) and apply the forced-closed landing:
   collapse every section, re-render the dashboard boxes, scroll
   to the very top. Returns true only when it landed; a normal
   dashboard arrival finds no flag and this is a no-op — the
   return-memory landing (maybeReturnToServerGroup) is untouched. */
function maybeCollapseAllDashboard(final) {
  let pending = false;
  try { pending = MAIN_BACK_PENDING === true; } catch (e) {}
  try {
    if (typeof sessionStorage !== 'undefined' &&
        sessionStorage.getItem('khp_main_back_landing')) pending = true;
  } catch (e) {}
  if (!pending) return false;
  collapseAllDashboardSections();
  try {
    if (typeof renderServers === 'function' && document.getElementById('server-list')) renderServers();
  } catch (e) {}
  try { if (typeof renderAdminDashRows === 'function') renderAdminDashRows(); } catch (e) {}
  try { if (typeof renderTodayMoneyBox === 'function') renderTodayMoneyBox(); } catch (e) {}
  try { if (typeof renderSoldKeyBox === 'function') renderSoldKeyBox(); } catch (e) {}
  try { if (typeof renderOver90Strip === 'function') renderOver90Strip(); } catch (e) {}
  // v6.2.52 (item 6): a Main Back landing must land with the
  // SERVERS card FULLY IN VIEW (his picture 2), never at the page
  // top with the card cut off (picture 3). The old scrollTo(0, 0)
  // here did exactly the picture-3 landing. The card is closed
  // here (all sections collapsed) but still rendered for a
  // reseller; for the admin the MINE group header is the anchor
  // (the card itself is hidden while the group is closed — one
  // tap opens it). Like maybeOpenServersCard, the flag is
  // consumed only once the scroll lands; a failed non-final
  // attempt leaves it for the loadDashboard call (final=true
  // consumes it either way).
  const ok = scrollServersCardIntoView();
  if (ok || final) {
    MAIN_BACK_PENDING = false;
    try {
      if (typeof sessionStorage !== 'undefined') sessionStorage.removeItem('khp_main_back_landing');
    } catch (e) {}
  }
  return ok;
}
function salesBoxInner(title, rowsHtml, open, key, canManage, emptyText) {
  // Shared bar + list for the owner box and the TOTAL box.
  const n = rowsHtml.length;
  const badge = SALES_LOADED ? '<span class="badge-sale">' + n + '</span>' : '';
  const k = esc(key).replace(/'/g, "\\'");
  const actions = canManage
    ? '<span class="sales-actions">' +
      '<button type="button" class="sales-round" aria-label="Add servers to today\'s sale" onclick="event.stopPropagation();openSalesAdd(\'' + k + '\')">+</button>' +
      '<button type="button" class="sales-round" aria-label="Remove servers from today\'s sale" onclick="event.stopPropagation();openSalesRemove(\'' + k + '\')">\u2212</button>' +
      '</span>'
    : '';
  let html = '<div class="sec-head sales-head' + (open ? ' sales-open' : '') +
    '" data-sales-owner="' + k + '"' +
    ' onclick="toggleSalesBoxKey(\'' + k + '\')">' +
    '<h2 class="sec sec-sale"><span class="sales-title">' + esc(title) + '</span>' +
    actions + '</h2>' + badge + '</div>';
  if (open) {
    html += '<div class="sales-list">' +
      (n ? rowsHtml.join('') : '<div class="sales-empty">' + emptyText + '</div>') +
      '</div>';
  }
  return html;
}
function ownerSalesBoxHtml(owner) {
  if (!owner) return '';
  const list = SALES.filter(s => s.owner === owner);
  const canManage = owner === BODY_USER;
  // v6.2.7: the "- <name>" suffix lives ONLY on the admin's own owner
  // page ("Today's Sales - KHP"). Every other owner page — a reseller's
  // own dashboard, or an owner page the admin is viewing — is plain
  // "Today's Sales" (the old "- STH - ..." title truncated at 360px).
  const title = owner === 'admin' ? "Today's Sales - KHP" : "Today's Sales";
  const empty = canManage
    ? 'Nothing on sale today yet — tap + to pick servers.'
    : 'Nothing on sale today yet.';
  return salesBoxInner(title, list.map(salesRowHtml),
    !salesBoxCollapsed(owner), owner, canManage, empty);
}
function totalSalesBoxHtml() {
  // Admin TOTAL box: every owner's sale servers for today, above the
  // EXPIRING section (totalSectionsHtml). Display-only — no + / −,
  // it spans other owners. Rows show the owner (admin only).
  if (!IS_ADMIN) return '';
  return salesBoxInner("Total Today's Sales", SALES.map(totalSalesRowHtml),
    !salesBoxCollapsed('total'), 'total', false,
    'Nothing on sale today yet.');
}
/* v6.2.9: TODAY'S SOLD KEY — the orange box that replaced FIND A
   SERVER (user order 2026-11-29 23:37). Data rides the
   /api/key-overview "sold" payload (same scan, same 60s refresh —
   no extra fetch, so a sale made on Telegram shows up within one
   refresh after the panel first sees the key). The box shows the
   CALLER's own servers only (admin: his own, never the all-servers
   total). Tapping the bar toggles expand/collapse (no chevron —
   same as TODAY'S SALES). The expanded list shows FIRST today's
   buyers in detail (number + name with the date stripped + duration
   + server country, newest sale first), then the summary
   (per-duration counts, only durations actually sold), then the
   Total Keys row. Counts only — no prices anywhere in this box.
   Collapse state is per device + user, like the sales box.
   (The SOLD state lets live above the snapshot-restore block —
   v6.2.28 W1: declaring them here put them in the temporal dead
   zone at restore time, which wiped the restored SOLD on every
   page load. Do NOT move them back down.) */
function soldKeyCollapsed() {
  try {
    return localStorage.getItem('khp_soldkey_' + BODY_USER + '_collapsed') !== '0';
  } catch (e) { return true; } // default collapsed
}
function toggleSoldKeyBox() {
  try {
    localStorage.setItem('khp_soldkey_' + BODY_USER + '_collapsed',
      soldKeyCollapsed() ? '0' : '1');
  } catch (e) {}
  renderSoldKeyBox();
}
/* v6.2.20 (item a): TODAY'S SOLD KEYS inside one reseller channel
   (OTHERS' -> tap a channel), directly under the channel card and
   ABOVE the country groups — the layout of the reseller's own
   panel. Admin only; a reseller's own dashboard already has the
   main box at the top. Today + 30-day history ride the
   sold_by_owner payload (same counting rules as the main box:
   swaps + test keys excluded); the ‹ › arrows navigate days
   exactly like the main box, and the expanded list is the same
   buyers + Summary + Total Keys + Total Months. The v6.2.19
   per-reseller rows on the admin dashboard are gone (user order
   2026-12-01: they were never what he asked for). */
let SOLD_CH_DATE = {}; // owner -> viewed ISO date (null = today)
function channelSoldCollapsed(owner) {
  try {
    return localStorage.getItem('khp_chsold_' + BODY_USER + '_' + owner + '_collapsed') !== '0';
  } catch (e) { return true; } // default collapsed
}
function toggleChannelSold(owner, ev) {
  if (ev) ev.stopPropagation();
  try {
    localStorage.setItem('khp_chsold_' + BODY_USER + '_' + owner + '_collapsed',
      channelSoldCollapsed(owner) ? '0' : '1');
  } catch (e) {}
  renderServers();
}
function channelSoldDayPayload(owner, iso) {
  const p = SOLD_BY_OWNER ? SOLD_BY_OWNER[owner] : null;
  if (!p) return null;
  if (!iso || iso === p.date) return p;
  const days = (p.history && p.history.days) || [];
  return days.find(x => x.date === iso) || null;
}
function viewChannelSoldDate(owner, iso, ev) {
  if (ev) ev.stopPropagation();
  const p = SOLD_BY_OWNER ? SOLD_BY_OWNER[owner] : null;
  if (!p || !p.date) return;
  const todayIso = p.date;
  const earliest = soldHistoryEarliest(todayIso);
  if (iso < earliest) iso = earliest;
  if (iso > todayIso) iso = todayIso;
  SOLD_CH_DATE[owner] = iso;
  renderServers();
}
function channelSoldBoxHtml(owner) {
  if (!IS_ADMIN || !SOLD_BY_OWNER_LOADED || !SOLD_BY_OWNER) return '';
  const p = SOLD_BY_OWNER[owner];
  if (!p) return '';
  const todayIso = p.date || '';
  const viewIso = SOLD_CH_DATE[owner] || todayIso;
  const day = channelSoldDayPayload(owner, viewIso);
  const total = day ? (day.total || 0) : 0;
  const open = !channelSoldCollapsed(owner);
  const isToday = !viewIso || viewIso === todayIso;
  const earliest = soldHistoryEarliest(todayIso || new Date().toISOString().slice(0, 10));
  const canPrev = !!viewIso && viewIso > earliest;
  const canNext = !!viewIso && !!todayIso && viewIso < todayIso;
  // v6.2.21 (item 2): the S drops ("TODAY'S SOLD KEY", like the
  // main box) so the one-line header fits 360px, and the header
  // carries the M pill too — same one-line header as the main
  // box. The NEW tag is gone.
  const title = isToday ? "TODAY'S SOLD KEY" : 'SOLD KEY';
  const dateLine = viewIso ? fmtSoldDate(viewIso) : '';
  const mo = soldMonthsOf(day ? (day.summary || []) : []);
  let html = '<div class="chsold-box">' +
    '<div class="sec-head chsold-head' + (open ? ' chsold-open' : '') +
    '" onclick="toggleChannelSold(\'' + esc(owner) + '\', event)">' +
    '<h2 class="sec sec-chsold"><span class="sold-title-wrap"><span class="sales-title">' + title + '</span>' +
    (dateLine ? '<span class="sold-date">' + dateLine + '</span>' : '') + '</span>' +
    '<span class="sold-controls"><span class="sold-chevs"><button type="button" class="sold-nav chsold-nav' + (canPrev ? '' : ' off') +
    '" onclick="viewChannelSoldDate(\'' + esc(owner) + '\', soldShiftDay(\'' + viewIso + '\', -1), event)" aria-label="Previous day">◀</button>' +
    '<button type="button" class="sold-nav chsold-nav' + (canNext ? '' : ' off') +
    '" onclick="viewChannelSoldDate(\'' + esc(owner) + '\', soldShiftDay(\'' + viewIso + '\', 1), event)" aria-label="Next day">▶</button></span>' +
    '<span class="sold-badges"><span class="badge-sold">' + total + '</span>' +
    '<span class="badge-mo">' + mo + ' M</span></span></span></h2></div>';
  if (open) {
    const buyers = day ? (day.buyers || []) : [];
    const summary = day ? (day.summary || []) : [];
    let inner = '';
    if (!buyers.length) {
      inner = '<div class="sold-empty">' + (isToday ? 'Nothing sold yet today.'
        : 'Nothing sold on ' + fmtSoldDate(viewIso) + '.') + '</div>';
    } else {
      inner = '<div class="sold-label">' + (isToday ? "Today's buyers"
          : fmtSoldDate(viewIso) + ' buyers') + '</div>' +
        pagerSlice('sold:' + owner, buyers).rows.map(soldBuyerRowHtml).join('') +
        pagerHtml('sold:' + owner, buyers.length) +
        (total > buyers.length
          ? '<div class="sold-more">+ ' + (total - buyers.length) + ' more buyers ' +
            (isToday ? 'today' : 'on ' + fmtSoldDate(viewIso)) + '</div>'
          : '') +
        soldSummaryRowsHtml(summary, total);
    }
    const days = (p.history && p.history.days) || [];
    const total30 = (p.history && p.history.total30) || 0;
    if (days.length) {
      inner += '<div class="sold-divider"></div>' +
        '<div class="sold-label">Last 30 days</div>' +
        days.map(dy => '<div class="sold-row sold-day' +
          (dy.date === viewIso ? ' is-viewing' : '') +
          '" onclick="viewChannelSoldDate(\'' + esc(owner) + '\', \'' + dy.date + '\', event)">' +
          '<span class="sold-name">' + fmtSoldDate(dy.date) + '</span>' +
          '<span class="sold-count">' + dy.total +
          ' key' + (dy.total === 1 ? '' : 's') + '</span></div>').join('') +
        '<div class="sold-row sold-total"><span class="sold-name">30 days total</span>' +
        '<span class="sold-count">' + total30 + ' key' + (total30 === 1 ? '' : 's') +
        '</span></div>';
    }
    html += '<div class="sold-list chsold-list">' + inner + '</div>';
  }
  return html + '</div>';
}
/* v6.2.20 (item c): TOTAL TODAY'S SOLD KEYS — admin only, the lime
   box at the TOP of the TOTAL sections (totalSectionsHtml), above
   TOTAL TODAY'S SALES. One row per owner in the user's order —
   KHP (himself) first, then STH SBH WW MK XX MT — each with that
   day's count + 1M/2M/3M split + months total; the bottom TOTAL
   row has the grand keys + grand months + grand split. Rows are
   display-only (no onclick anywhere — the user's words). The ‹ ›
   arrows navigate days like the main box (per-owner history rides
   the sold_by_owner payload); the header carries the mo pill
   (item d, A) and the TOTAL row carries the months (item d, B). */
const TOTAL_SOLD_ORDER = ['admin', 'sth28', 'sbh04', 'www93', 'mk10', 'xxx09', 'mt95'];
const TOTAL_SOLD_SHORT = {admin: 'KHP', sth28: 'STH', sbh04: 'SBH', www93: 'WW', mk10: 'MK', xxx09: 'XX', mt95: 'MT'};
let SOLD_TOTAL_DATE = null;
function totalSoldCollapsed() {
  try {
    return localStorage.getItem('khp_tsold_' + BODY_USER + '_collapsed') !== '0';
  } catch (e) { return true; } // default collapsed
}
function toggleTotalSoldBox(ev) {
  if (ev) ev.stopPropagation();
  try {
    localStorage.setItem('khp_tsold_' + BODY_USER + '_collapsed',
      totalSoldCollapsed() ? '0' : '1');
  } catch (e) {}
  renderServers();
}
function totalSoldDayPayload(owner, iso) {
  if (owner === 'admin') {
    if (!iso || (SOLD && iso === SOLD.date)) return SOLD;
    const days = (SOLD_HIST && SOLD_HIST.days) || [];
    return days.find(x => x.date === iso) || null;
  }
  return channelSoldDayPayload(owner, iso);
}
function viewTotalSoldDate(iso, ev) {
  if (ev) ev.stopPropagation();
  const todayIso = SOLD ? SOLD.date : '';
  if (!iso || !todayIso) return;
  const earliest = soldHistoryEarliest(todayIso);
  if (iso < earliest) iso = earliest;
  if (iso > todayIso) iso = todayIso;
  SOLD_TOTAL_DATE = iso;
  renderServers();
}
function totalSoldBoxHtml() {
  if (!IS_ADMIN || !SOLD_LOADED) return '';
  const todayIso = SOLD ? SOLD.date : '';
  const viewIso = SOLD_TOTAL_DATE || todayIso;
  const isToday = !viewIso || viewIso === todayIso;
  const earliest = soldHistoryEarliest(todayIso || new Date().toISOString().slice(0, 10));
  const canPrev = !!viewIso && viewIso > earliest;
  const canNext = !!viewIso && !!todayIso && viewIso < todayIso;
  let grandKeys = 0, grandMo = 0;
  const grandSummary = {};
  const rows = TOTAL_SOLD_ORDER.map(owner => {
    const day = totalSoldDayPayload(owner, viewIso);
    const total = day ? (day.total || 0) : 0;
    const summary = day ? (day.summary || []) : [];
    const mo = soldMonthsOf(summary);
    grandKeys += total; grandMo += mo;
    summary.forEach(s => { grandSummary[s.months] = (grandSummary[s.months] || 0) + s.count; });
    return {short: TOTAL_SOLD_SHORT[owner] || owner.toUpperCase(),
            total: total, summary: summary, mo: mo};
  });
  const grandSplit = Object.keys(grandSummary).sort((a, b) => a - b)
    .map(m => m + 'M x' + grandSummary[m]).join(' • ');
  const open = !totalSoldCollapsed();
  const dateLine = viewIso ? fmtSoldDate(viewIso) : '';
  let html = '<div class="tsold-box">' +
    '<div class="sec-head sold-head' + (open ? ' sold-open' : '') +
    '" onclick="toggleTotalSoldBox(event)">' +
    '<h2 class="sec sec-sold"><span class="sold-title-wrap"><span class="sales-title">T TODAY SOLD KEY</span>' +
    (dateLine ? '<span class="sold-date">' + dateLine + '</span>' : '') + '</span>' +
    '<span class="sold-controls"><span class="sold-chevs"><button type="button" class="sold-nav' + (canPrev ? '' : ' off') +
    '" onclick="viewTotalSoldDate(soldShiftDay(\'' + viewIso + '\', -1), event)" aria-label="Previous day">◀</button>' +
    '<button type="button" class="sold-nav' + (canNext ? '' : ' off') +
    '" onclick="viewTotalSoldDate(soldShiftDay(\'' + viewIso + '\', 1), event)" aria-label="Next day">▶</button></span>' +
    '<span class="sold-badges"><span class="badge-sold">' + grandKeys + '</span>' +
    '<span class="badge-mo">' + grandMo + ' M</span></span></span></h2></div>';
  if (open) {
    let inner = '<div class="sold-label">' + (isToday ? "Today's sold keys" : fmtSoldDate(viewIso) + ' sold keys') + '</div>';
    inner += rows.map(r => {
      const split = soldSplitText(r.summary);
      const sub = r.total ? split + ' = ' + r.mo + ' mo' : '';
      return '<div class="sold-row tsold-row"><span class="tsold-name">' + esc(r.short) +
        (sub ? '<span class="tsold-sub">' + esc(sub) + '</span>' : '') + '</span>' +
        '<span class="sold-count">' + r.total + ' key' + (r.total === 1 ? '' : 's') + '</span></div>';
    }).join('');
    inner += '<div class="sold-row sold-total tsold-total"><span class="tsold-name">TOTAL' +
      (grandSplit ? '<span class="tsold-sub">' + esc(grandSplit) + '</span>' : '') + '</span>' +
      '<span class="sold-count">' + grandKeys + ' key' + (grandKeys === 1 ? '' : 's') +
      '<br>' + grandMo + ' mo</span></div>';
    html += '<div class="sold-list">' + inner + '</div>';
  }
  return html + '</div>';
}
function fmtSoldDate(iso) {
  // "2026-11-29" -> "Nov 29" (English short month, as the panel
  // shows dates everywhere else).
  const m = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const p = (iso || '').split('-');
  if (p.length !== 3) return iso || '';
  return m[parseInt(p[1], 10) - 1] + ' ' + parseInt(p[2], 10);
}
function soldShiftDay(iso, delta) {
  // One calendar day from an ISO date, via noon UTC so no timezone
  // can push it to the wrong day.
  const d = new Date(iso + 'T12:00:00Z');
  d.setUTCDate(d.getUTCDate() + delta);
  return d.toISOString().slice(0, 10);
}
function soldDayPayload(iso) {
  // The day being viewed: today comes from SOLD, any other day from
  // the history. A day with no sales is null (empty state).
  if (!iso || (SOLD && iso === SOLD.date)) return SOLD;
  const days = (SOLD_HIST && SOLD_HIST.days) || [];
  return days.find(x => x.date === iso) || null;
}
/* v6.2.20 (item d): months are the sum of each sale's duration
   (1M=1, 2M=2, 3M=3) — the summary already buckets by duration,
   so the months total is sum(months * count). The split line is
   the same buckets as text ("1M x3 • 3M x2"). */
function soldMonthsOf(summary) {
  return (summary || []).reduce((t, s) =>
    t + (s.months || 0) * (s.count || 0), 0);
}
function soldSplitText(summary) {
  // Only durations actually sold, ascending.
  return (summary || []).map(s =>
    s.months + 'M x' + s.count).join(' • ');
}
function soldSummaryRowsHtml(summary, total) {
  // The shared Summary block: per-duration rows, the Total Keys
  // row, then the Total Months row (item d, B). Used by the main
  // box and every channel box so the numbers can never drift.
  const mo = soldMonthsOf(summary);
  return '<div class="sold-divider"></div>' +
    '<div class="sold-label">Summary</div>' +
    (summary || []).map(s => '<div class="sold-row"><span class="sold-name">' +
      s.months + 'M key</span><span class="sold-count">' + s.count +
      ' key' + (s.count === 1 ? '' : 's') + '</span></div>').join('') +
    '<div class="sold-row sold-total"><span class="sold-name">Total Keys</span>' +
    '<span class="sold-count">' + total + ' key' + (total === 1 ? '' : 's') +
    '</span></div>' +
    '<div class="sold-row sold-months"><span class="sold-name">Total Months</span>' +
    '<span class="sold-count">' + mo + ' mo</span></div>';
}
function viewSoldDate(iso, ev) {
  // v6.2.10 (item 2): jump the sold box to one day — clamped to the
  // last 30 days and never past today. The click is stopped so the
  // day change never also collapses the box.
  if (ev) ev.stopPropagation();
  const todayIso = SOLD ? SOLD.date : '';
  if (!iso || !todayIso) return;
  const earliest = soldHistoryEarliest(todayIso);
  if (iso < earliest) iso = earliest;
  if (iso > todayIso) iso = todayIso;
  SOLD_DATE = iso;
  renderSoldKeyBox();
}
function goSoldKey(serverId, key, ev) {
  // v6.3.14 item 4: remember the exact list row for Back Box.
  let _hl = null;
  try {
    const row = ev && ev.target && ev.target.closest
      ? ev.target.closest('[data-check-key]') : null;
    if (row) _hl = '[data-check-server="' + serverId + '"][data-check-key="' +
      String(key).replace(/"/g, '\\"') + '"]';
  } catch (e) {}
  // v6.2.10 (item 3): a buyer name tap jumps straight to that key —
  // the server page's ?key= search highlight (v6.2.5, v6.2.29 W3 item 1) does the rest.
  // v6.2.25 (item c/h): via openServer, so the return remembers
  // this server's country group (B), like every other entry.
  if (ev) ev.stopPropagation();
  // v6.3.34: entered from KEYS TO CHECK -> Edit must never add sale.
  try {
    const _cr = ev && ev.target && ev.target.closest
      ? ev.target.closest('.check-row') : null;
    if (_cr) sessionStorage.setItem('khp_from_check', serverId + '|' + key);
    else sessionStorage.removeItem('khp_from_check');
  } catch (e) {}
  const s = serverOf(serverId);
  if (s) {
    captureBackB('list', _hl || ('[data-server-row="' + serverId + '"]'), _hl);
    rememberServerReturn(s.country, s.owner);
    location.href = '/server/' + serverId + '?key=' + encodeURIComponent(key);
  } else {
    captureBackB('list', _hl, _hl);
    location.href = '/server/' + serverId + '?key=' + encodeURIComponent(key);
  }
}
function soldBuyerRowHtml(b, i) {
  // v6.2.10 (item 3): the name is a live link to the key when the
  // payload carries its server + full name; old payloads (no ids)
  // render exactly as before.
  let cls = 'sold-row', extra = '', chev = '';
  if (b.server_id && b.key) {
    cls += ' tappable';
    extra = ' onclick="goSoldKey(' + b.server_id + ', \'' +
      esc(b.key).replace(/'/g, "\\'") + '\', event)"';
    chev = '<span class="sold-chev">›</span>';
  }
  return '<div class="' + cls + '"' + extra + '><span class="sold-num">' + (i + 1) + '.</span>' +
    '<span class="sold-name">' + esc(b.name) + '</span>' +
    '<span class="sold-dur">' + b.months + 'M</span>' +
    '<span class="sold-country">' + esc(countryCode(b.country)) + '</span>' + chev + '</div>';
}
function renderSoldKeyBox() {
  // v6.2.29 (W2, item 8): the lime TODAY'S SOLD KEY box is GONE —
  // merged into the TODAY'S SUMMARY bar (renderAdminDashRows).
  // Kept as a function so the applyOverview / renderServers /
  // snapshotTab callers keep working; it only clears the (removed)
  // container if an old snapshot still carries one.
  const el = document.getElementById('sold-key-box');
  if (el) el.innerHTML = '';
}
/* v6.2.4: "my box" shortcuts — the logged-in user's own owner box.
   Nothing in the dashboard calls these any more (ownerSectionsHtml
   calls ownerSalesBoxHtml(owner) directly), but they stay: the v6.2.2
   suite pins these names (its js.index() lookups crash without
   them), and they remain the correct one-liner for "my sales box". */
function salesBoxHtml() { return ownerSalesBoxHtml(BODY_USER); }
function salesCollapsed() { return salesBoxCollapsed(BODY_USER); }
function toggleSalesBox() { toggleSalesBoxKey(BODY_USER); }
/* v6.2.2: the + / − pickers — plain checkbox lists inside the shared
   action modal. Add shows ALL of the reseller's own servers grouped
   by country (SG / JP / TH first, as on the dashboard); servers
   already on sale are shown disabled, already added. Remove shows
   ONLY the badged servers. The confirm button counts the selection
   live ("Add N servers" / "Remove N servers"). */
let SALES_ADD_SEL = new Set(), SALES_REM_SEL = new Set();
function salesPickedIds() { return new Set(SALES.map(s => s.id)); }
function salesGroups(servers) {
  const groups = {};
  servers.forEach(s => {
    const g = s.country || 'Other';
    (groups[g] = groups[g] || []).push(s);
  });
  const order = Object.keys(groups).sort((a, b) => {
    const ia = COUNTRY_ORDER.indexOf(countryName(a)), ib = COUNTRY_ORDER.indexOf(countryName(b));
    if (ia !== -1 || ib !== -1) return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib);
    return a.localeCompare(b);
  });
  return order.map(g => ({country: g, items: groups[g]}));
}
function salesPickRowHtml(s, kind, disabled, note) {
  const id = 'sales-pick-' + kind + '-' + s.id;
  return '<label class="sales-pick-row' + (disabled ? ' is-disabled' : '') + '" for="' + id + '">' +
    '<input type="checkbox" class="key-check" id="' + id + '" value="' + s.id + '"' +
    (disabled ? ' disabled' : '') +
    ' onchange="toggleSalesPick(' + s.id + ', this.checked, \'' + kind + '\')">' +
    '<span class="sales-pick-name">' + esc(s.name) + '</span>' +
    '<span class="muted small">' + esc(countryName(s.country)) + ' • ' +
    (s.type === 'xui' ? '3X-UI' : 'Marzban') + (note ? ' • ' + note : '') + '</span></label>';
}
function salesPickGroupsHtml(kind, owner) {
  // v6.2.4: the pickers are scoped to the box's owner — the admin's
  // own box lists only his servers (not every owner's), and Remove
  // lists only that owner's badged servers. A reseller's SERVERS are
  // already their own, so the filter is a no-op there.
  const picked = salesPickedIds();
  const list = kind === 'add'
    ? SERVERS.filter(s => !owner || s.owner === owner).slice()
        .sort((a, b) => a.name.localeCompare(b.name))
    : SALES.filter(s => !owner || s.owner === owner).slice();
  if (!list.length) {
    return '<div class="empty">' + (kind === 'add'
      ? 'No servers yet.' : 'Nothing on sale today.') + '</div>';
  }
  return salesGroups(list).map(g =>
    '<div class="sales-pick-country"><span class="gflag">' +
    flagFor(g.country === 'Other' ? '' : g.country) + '</span><b>' +
    esc(countryName(g.country)) + '</b></div>' +
    g.items.map(s => kind === 'add'
      ? salesPickRowHtml(s, 'add', picked.has(s.id), picked.has(s.id) ? 'on sale' : '')
      : salesPickRowHtml(s, 'rem', false, '')).join('')
  ).join('');
}
function toggleSalesPick(id, on, kind) {
  const sel = kind === 'add' ? SALES_ADD_SEL : SALES_REM_SEL;
  if (on) sel.add(id); else sel.delete(id);
  const btn = document.getElementById('sales-confirm-btn');
  if (btn) {
    btn.disabled = sel.size === 0;
    btn.textContent = (kind === 'add' ? 'Add ' : 'Remove ') + sel.size +
      ' server' + (sel.size === 1 ? '' : 's');
  }
}
function openSalesAdd(owner) {
  SALES_ADD_SEL = new Set();
  openActionModal('Add to today\'s sale',
    '<p class="muted">Pick the servers on sale today. They get a SALE badge everywhere they show — on this dashboard, on the server page, and in the box below.</p>' +
    '<div style="height:12px"></div>' +
    salesPickGroupsHtml('add', owner) +
    '<div style="height:16px"></div>' +
    '<button class="btn block" id="sales-confirm-btn" disabled onclick="submitSalesAdd(this)">Add 0 servers</button>' +
    '<div style="height:10px"></div>' +
    '<button class="btn ghost block" onclick="closeActionModal()">Cancel</button>');
}
function openSalesRemove(owner) {
  SALES_REM_SEL = new Set();
  openActionModal('Remove from today\'s sale',
    '<p class="muted">Only the servers on sale today are listed. Removing takes the SALE badge off everywhere.</p>' +
    '<div style="height:12px"></div>' +
    salesPickGroupsHtml('rem', owner) +
    '<div style="height:16px"></div>' +
    '<button class="btn danger block" id="sales-confirm-btn" disabled onclick="submitSalesRemove(this)">Remove 0 servers</button>' +
    '<div style="height:10px"></div>' +
    '<button class="btn ghost block" onclick="closeActionModal()">Cancel</button>');
}
async function submitSalesAdd(btn) {
  if (!SALES_ADD_SEL.size) return;
  btn.disabled = true;
  try {
    const j = await api('/api/today-sales/add', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({server_ids: [...SALES_ADD_SEL]})});
    SALES = j.servers || [];
    SALES_DATE = j.date || SALES_DATE;
    SALES_LOADED = true;
    applySalesToServers();
    closeActionModal();
    const n = (j.added || []).length;
    toast('Added ' + n + ' server' + (n === 1 ? '' : 's') + ' to today\'s sale');
    renderServers();
  } catch (e) { toast('Failed: ' + e.message); }
  btn.disabled = false;
}
async function submitSalesRemove(btn) {
  if (!SALES_REM_SEL.size) return;
  btn.disabled = true;
  try {
    const j = await api('/api/today-sales/remove', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({server_ids: [...SALES_REM_SEL]})});
    SALES = j.servers || [];
    SALES_DATE = j.date || SALES_DATE;
    SALES_LOADED = true;
    applySalesToServers();
    closeActionModal();
    const n = (j.removed || []).length;
    toast('Removed ' + n + ' server' + (n === 1 ? '' : 's') + ' from today\'s sale');
    renderServers();
  } catch (e) { toast('Failed: ' + e.message); }
  btn.disabled = false;
}
function ownerSectionsHtml(owner) {
  if (!owner) return '';
  const o = OV_BY_OWNER[owner];
  const totals = o ? o.totals : {expiring_3d: 0, low_gb: 0, expired: 0};
  // v6.2.20 (item a): the v6.2.19 per-reseller rows section is GONE
  // from the admin dashboard (it was never what the user asked
  // for) — the per-reseller sold box now lives INSIDE each channel
  // view (channelSoldBoxHtml, above the country groups).
  // v6.2.22 (W2, item 4): the MOVED KEYS bar sits after TODAY'S
  // SALES, before EXPIRING IN 3 DAYS (reseller's own moves; on the
  // admin dashboard one bar per channel, from moves_by_owner).
  // v6.2.49 (items 4 + 5): the CREDIT bar sits right after TODAY'S
  // SALES and the CHECK KEYS bar right after CREDIT — the order in
  // the sample (SALES, CREDIT, CHECK KEYS, MOVED KEYS, EXPIRING).
  // v6.2.51 (item 11): the green TODAY'S SALES bar is GONE — the
  // sales box (ownerSalesBoxHtml) is no longer rendered here.
  // Nothing else changes: CREDIT, CHECK KEYS, MOVED KEYS and
  // EXPIRING stay in the same order.
  return creditBoxHtml(owner) +
    checkKeysBoxHtml(owner) + movedBoxHtml(owner) + SEC_WHICH.map(which => {
    const m = SEC_META[which];
    const total = totals[which === 'exp3' ? 'expiring_3d' : which === 'lowgb' ? 'low_gb' : 'expired'];
    // the payload lists are keyed 'expiring' / 'low_gb' / 'expired',
    // NOT by the section id ('exp3' / 'lowgb') — see SEC_META.listKey.
    // v6.2.34 (W2, item 3): the fetched full list when cached, else
    // the slimmed preview — one source for render + bulk actions.
    const list = secRows(owner, which);
    const collapsed = secCollapsed(owner, which);
    const h = secHeaderHtml(owner, which, m.title, total);
    const rem = which === 'exp3' ? reminderBoxHtml(owner) : '';
    if (collapsed) return h + rem;
    return h + '<div class="owner-sec-list" data-owner="' + esc(owner) + '" data-which="' + which + '">' +
      secBodyHtml(owner, which, list, total) + '</div>' + rem;
  }).join('');
}
/* v6.1.2: the TOTAL sections — same three lists aggregated across ALL
   visible servers (the admin's 54), rendered below MY SERVERS / OTHERS'.
   Titles are the per-owner titles with "Total " in front (the h2.sec
   CSS uppercases them). Reseller dashboards never render these: their
   own three sections already ARE their totals. Collapse state reuses
   secCollapsed with the pseudo-owner 'total' (per-user keys, as usual). */
function totalSectionsHtml() {
  const totals = OV_TOTAL ? OV_TOTAL.totals : {expiring_3d: 0, low_gb: 0, expired: 0};
  // v6.2.4: the admin TOTAL TODAY'S SALES box sits above EXPIRING.
  // v6.2.20 (item c): the TOTAL TODAY'S SOLD KEYS box sits above
  // it — every TOTAL bar shifts down one step to free the top spot.
  // v6.2.22 (W2, item 4): the TOTAL MOVED KEYS bar sits between
  // TOTAL TODAY'S SALES and TOTAL EXPIRING IN 3 DAYS.
  // v6.2.29 (W2, item 8): the TOTAL TODAY'S SOLD KEYS box is gone
  // — merged into the TODAY'S SUMMARY bar.
  // v6.2.49 (items 4 + 5): TOTAL CREDIT after TOTAL TODAY'S SALES,
  // TOTAL CHECK KEYS after CREDIT — same order as the owner bars.
  // v6.2.51 (item 11): the green TOTAL TODAY'S SALES bar is GONE
  // too (totalSalesBoxHtml) — same feature as the owner bar, same
  // removal. Nothing else changes.
  return creditBoxHtml('admin', true) +
    checkKeysBoxHtml('admin', true) + totalMovedBoxHtml() + SEC_WHICH.map(which => {
    const m = SEC_META[which];
    const total = totals[which === 'exp3' ? 'expiring_3d' : which === 'lowgb' ? 'low_gb' : 'expired'];
    // v6.2.34 (W2, item 3): the fetched full list when cached, else
    // the slimmed preview — one source for render + bulk actions.
    const list = secRows('total', which);
    const collapsed = secCollapsed('total', which);
    const h = secHeaderHtml('total', which, 'TOTAL ' + m.title, total);
    const rem = which === 'exp3' ? reminderBoxHtml('total') : '';
    if (collapsed) return h + rem;
    return h + '<div class="owner-sec-list" data-owner="total" data-which="' + which + '">' +
      secBodyHtml('total', which, list, total) + '</div>' + rem;
  }).join('');
}
/* v6.2.22 (W2, items 2+4): Change Server + Moved Keys — ONE block.
   Item 2: a full-width blue "Change Server" button on the key card
   (ROW 4, under the 3-row .actions grid — renderClients, call site
   below) opens an inline picker of the caller's OWN servers
   (/api/servers: admin sees all, a reseller only their own); the
   current server is greyed out ("Current server"), a tap on a
   target arms ("Tap again to move") and the second tap moves:
   POST /api/server/<id>/clients/<name>/move. The old key is
   deleted, the new one keeps the same name + expiry + remaining
   GB with a fresh password/UUID — a move is never a sale (the
   backend records source='move' + a panel_moves row). The moved
   tag (movedTagHtml) sits in the .badges column UNDER the
   lifecycle badge: format B, "SG → JP" (country codes only,
   never the long server name); tapping it toasts the full origin
   + date ("Moved from STH-PREMIUM9 • 1 Dec 2026") — there is no
   key-detail view in the app, so the tag tap IS the detail.
   Item 4: the cyan MOVED KEYS bars. Admin: "TOTAL MOVED KEYS"
   (totalMovedBoxHtml) between TOTAL TODAY'S SALES and TOTAL
   EXPIRING IN 3 DAYS; reseller/owner: "MOVED KEYS" (no TOTAL
   prefix, movedBoxHtml) after TODAY'S SALES, before EXPIRING.
   Both have the sold boxes' ◀ ▶ day navigation (30 days) and an
   expandable list (key name tap jumps to the key). Data rides a
   separate /api/moves fetch (panel_moves only — moves never enter
   any sold total). Cyan #06B6D4 with DARK text, never blue (blue
   is the Active key-name colour). */
/* (moved to the top, above the snapshot-restore block, in
   v6.2.62 W4 item 5 — see the MOVES declarations there.) */
let MOVED_TOTAL_DATE = null;  // viewed ISO date for the TOTAL bar
let MOVED_DATE = {};          // owner -> viewed ISO date for owner bars
/* v6.2.97 (item 12): the expanded Last-30-days day inside a
   MOVED KEYS bar — {key: 'total'|owner, day: 'YYYY-MM-DD'} or
   null; MOVED_DAY_CACHE['key|day'] = {loading, keys, error}
   from GET /api/moved-keys?day=YYYY-MM-DD. */
let MOVED_DAY_OPEN = null;
let MOVED_DAY_CACHE = {};
let MOVE_SERVERS = null;      // cached /api/servers list for the picker
let MOVE_ARMED_KEY = null;    // 'serverId|name|targetId' awaiting 2nd tap
// v6.2.62 (W2, item 3): the armed state is keyed by that STRING, never
// by an element reference — a quiet re-render rebuilds the picker
// rows, so the old MOVE_ARMED_EL went stale (isConnected false) and
// the armed hint vanished with it. MOVE_ARMED_EL / MOVE_ARMED_TIMER
// are kept (null, never set) only so older harnesses referencing the
// names do not crash; nothing reads them any more. There is NO disarm
// timer any more: the arm persists while the picker is open, so a
// slow second tap (>4s) still moves. MOVE_OPEN_KEY tracks which
// key's picker is open so renderClients() can rebuild it (with the
// armed row re-applied) after a quiet re-render.
let MOVE_ARMED_EL = null;     // v6.2.62: unused, kept for compat (see above)
let MOVE_ARMED_TIMER = null;  // v6.2.62: unused, kept for compat (see above)
let MOVE_OPEN_KEY = null;     // 'serverId|name' of the open picker, or null
function applyMoves(j) {
  MOVES_LOADED = true;
  MOVES = j.moves || null;
  MOVES_HIST = j.moves_history || null;
  MOVES_TOTAL = j.total_moves || null;
  MOVES_TOTAL_HIST = j.total_moves_history || null;
  MOVES_BY_OWNER = j.moves_by_owner || null;
  MOVES_BY_OWNER_LOADED = !!j.moves_by_owner;
  renderBarsNow(); // v6.2.62 (W4, item 5): the MOVED KEYS bars live
  // inside renderServers() — applyMoves never re-rendered at all,
  // so the counts sat unrendered until the tick's final render.
  try { scheduleTabCacheWrite(); } catch (e) {}
}
function fmtMovedDate(ts) {
  // "1 Dec 2026" — the full origin line on the tag tap.
  return new Date(ts * 1000).toLocaleDateString('en-GB',
    {day: 'numeric', month: 'short', year: 'numeric'});
}
function movedTagHtml(c) {
  if (!c || !c.moved_from || !c.moved_to) return '';
  const label = c.moved_from + ' → ' + c.moved_to;
  const origin = (c.moved_from_server || c.moved_from || '').replace(/'/g, "\\'");
  const when = c.moved_at ? fmtMovedDate(c.moved_at) : '';
  return '<span class="pill-moved" title="Moved from ' + esc(c.moved_from_server || c.moved_from) +
    (when ? ' • ' + when : '') + '" onclick="event.stopPropagation();toast(\'Moved from ' +
    esc(origin) + (when ? ' • ' + when : '') + '\')">' + esc(label) + '</span>';
}
// v6.2.57 (item 2): the TG / VB source pill on the key card —
// immediately LEFT of the orange Show / Hide button. TG blue
// #229ED9 for BOTH (his pick), never orange. Facebook keys
// (channel '' / missing) show NO pill.
/* v6.2.96 (items 6+8): moved-key grace + arrived-key marks.
   moved_old = the OLD key kept 24h on the source server after a
   Change Server ({to_server_id,to_country,delete_at,moved_at});
   from_country (alias moved_from_country) = a key that arrived
   from another server. */
function movedOldOf(c) { return (c && c.moved_old) || null; }
function fromCountryOf(c) {
  return (c && (c.from_country || c.moved_from_country)) || '';
}
function fmtMovedDateTime(ts) {
  // "16 Dec 2026, 4:23 AM" — local time, the From-badge popup
  // and the MOVED KEYS day rows share this one format.
  const t = graceTs(ts);
  if (!t) return '';
  const d = new Date(t * 1000);
  let h = d.getHours();
  const ap = h >= 12 ? 'PM' : 'AM';
  h = h % 12 || 12;
  const min = String(d.getMinutes()).padStart(2, '0');
  return d.getDate() + ' ' + MONTHS_SHORT[d.getMonth()] + ' ' +
    d.getFullYear() + ', ' + h + ':' + min + ' ' + ap;
}
function fromBadgeInfoText(serverName, cc, movedAt) {
  // Exact origin when the backend sent it; country only as the
  // fallback when from_server_name / moved_at are absent.
  const when = fmtMovedDateTime(movedAt);
  const origin = serverName || cc || '';
  return 'From ' + origin + (when ? ' \u2022 ' + when : '');
}
/* v6.2.98 (item 2): From-badge popup old-key status + tap-anywhere.
   While the old key still lives on the origin server, tapping
   ANYWHERE on the popup (title, body, backdrop) except the Close
   button jumps to that old key (goSoldKey on from_old_server_id);
   Close only closes. Once deleted, no tap jumps. The tap target
   + countdown timer are cleared whenever the shared action modal
   opens for anything else or closes (open/closeActionModal). */
let FROM_INFO_TAP = null;
let FROM_INFO_TIMER = null;
function clearFromInfoState() {
  FROM_INFO_TAP = null;
  if (FROM_INFO_TIMER) { clearInterval(FROM_INFO_TIMER); FROM_INFO_TIMER = null; }
  try {
    const m = document.getElementById('action-modal');
    if (m) m.onclick = null;
  } catch (e) { /* no modal host (tests) */ }
}
function fromInfoPopupTap(ev) {
  if (!FROM_INFO_TAP) return;
  const t = ev && ev.target;
  // Close is the ONE exception: it only closes, never jumps.
  if (t && t.closest && t.closest('.from-info-close')) return;
  const tap = FROM_INFO_TAP;
  clearFromInfoState();
  closeActionModal();
  goSoldKey(tap.serverId, tap.keyName, ev);
}
function fromOldCountdownText(deleteAt, nowSec) {
  // "Old key deletes in 23h 5m" — live from from_old_delete_at.
  const left = Math.max(0, Math.floor(deleteAt - nowSec));
  const h = Math.floor(left / 3600);
  const min = Math.floor((left % 3600) / 60);
  return 'Old key deletes in ' + h + 'h ' + min + 'm';
}
function showFromBadge(el) {
  const ds = (el && el.dataset) || {};
  const serverName = ds.fromServer || '';
  const cc = ds.fromCountry || '';
  const when = fmtMovedDateTime(ds.movedAt || '');
  const keyName = ds.keyName || '';
  const oldServerId = ds.fromOldServerId || '';
  const deleteAt = graceTs(ds.fromOldDeleteAt || '');
  const deletedAt = graceTs(ds.fromOldDeletedAt || '');
  const nowSec = Date.now() / 1000;
  // Status line under the moved date/time: deleted (red) wins;
  // otherwise a future delete_at counts down live (orange).
  let statusHtml = '', statusText = '';
  if (deletedAt) {
    statusText = 'Old key deleted';
    statusHtml = '<div class="from-info-status from-info-deleted">' +
      'Old key deleted</div>' +
      '<div class="from-info-deleted-when">' +
      esc(fmtMovedDateTime(deletedAt)) + '</div>';
  } else if (deleteAt && deleteAt > nowSec) {
    statusText = fromOldCountdownText(deleteAt, nowSec);
    statusHtml = '<div class="from-info-status from-info-pending" ' +
      'id="from-info-countdown">' + esc(statusText) + '</div>';
  }
  const text = fromBadgeInfoText(serverName, cc, ds.movedAt || '') +
    (statusText ? ' • ' + statusText : '');
  const tappable = !deletedAt && !!oldServerId && !!keyName;
  try {
    if (document.getElementById('action-modal')) {
      openActionModal('Moved from',
        '<div class="from-info' + (tappable ? ' from-info-tappable' : '') + '">' +
        '<div class="from-info-server">' +
        esc(serverName || cc) + '</div>' +
        (when ? '<div class="from-info-when">' + esc(when) + '</div>' : '') +
        statusHtml +
        '<div style="height:14px"></div>' +
        '<button class="btn ghost block from-info-close" ' +
        'onclick="event.stopPropagation();closeActionModal()">Close</button></div>');
      if (tappable) {
        FROM_INFO_TAP = {serverId: oldServerId, keyName: keyName};
        document.getElementById('action-modal').onclick = fromInfoPopupTap;
      }
      if (!deletedAt && deleteAt && deleteAt > nowSec) {
        // Live countdown: re-render the line while the popup is
        // open; clearFromInfoState stops it on close / re-open.
        FROM_INFO_TIMER = setInterval(() => {
          const cd = document.getElementById('from-info-countdown');
          if (!cd) { clearFromInfoState(); return; }
          cd.textContent = fromOldCountdownText(deleteAt, Date.now() / 1000);
        }, 20000);
      }
      return text;
    }
  } catch (e) { /* fall through to the toast */ }
  try { toast(text); } catch (e) { /* no toast host (tests) */ }
  return text;
}
function fromBadgeHtml(c) {
  const cc = countryCode(fromCountryOf(c));
  const serverName = (c && c.from_server_name) || '';
  if (!cc && !serverName) return '';
  // v6.2.97 (item 4): tap = popup with the EXACT origin server
  // (from_server_name) + moved date/time (moved_at); absent
  // fields fall back to the country only. Data rides data-*
  // attributes (esc()d), never inline JS strings.
  // v6.2.98 (item 2): + key name and the old key's origin server
  // / pending delete_at / deleted_at for the popup status line
  // and its tap-anywhere jump to the old key.
  const attr = v => esc(v == null ? '' : v);
  return '<span class="pill-from" role="button" ' +
    'title="Tap to see where this key came from" ' +
    'data-from-server="' + esc(serverName) + '" ' +
    'data-from-country="' + esc(cc) + '" ' +
    'data-moved-at="' + attr(c.moved_at) + '" ' +
    'data-key-name="' + attr(c.name) + '" ' +
    'data-from-old-server-id="' + attr(c.from_old_server_id) + '" ' +
    'data-from-old-delete-at="' + attr(c.from_old_delete_at) + '" ' +
    'data-from-old-deleted-at="' + attr(c.from_old_deleted_at) + '" ' +
    'onclick="event.stopPropagation();showFromBadge(this)">From' +
    (cc ? ' ' + esc(cc) : '') + '</span>';
}
function graceTs(v) {
  // delete_at / moved_at may arrive as epoch seconds, epoch ms,
  // a numeric string, or an ISO date string — accept all four.
  if (v == null || v === '') return 0;
  if (typeof v === 'number') return v > 1e12 ? v / 1000 : v;
  const num = Number(v);
  if (!isNaN(num) && num > 0) return num > 1e12 ? num / 1000 : num;
  const t = Date.parse(v);
  return isNaN(t) ? 0 : t / 1000;
}
function movedGraceBadgeHtml(c) {
  const m = movedOldOf(c);
  if (!m) return '';
  const n = esc(c.name).replace(/'/g, "\\'");
  const tap = m.to_server_id
    ? ' role="button" title="Open this key on its new server" ' +
      'onclick="goSoldKey(' + m.to_server_id + ', \'' + n + '\', event)"'
    : '';
  return '<span class="pill-moved-grace"' + tap + '>Moved</span>';
}
function graceCountdownHtml(c) {
  const m = movedOldOf(c);
  if (!m) return '';
  const del = graceTs(m.delete_at);
  if (!del) return '';
  const now = Date.now() / 1000;
  const left = del - now;
  const movedAt = graceTs(m.moved_at);
  const span = (movedAt && del > movedAt) ? (del - movedAt) : 86400;
  const pct = Math.max(0, Math.min(100, Math.round(left * 100 / span)));
  let label;
  if (left <= 0) label = 'Deleting soon';
  else {
    const h = Math.floor(left / 3600);
    const min = Math.floor((left % 3600) / 60);
    label = 'Deletes in ' + (h ? h + 'h ' : '') + min + 'm';
  }
  return '<div class="grace-count"><div class="grace-bar"><i style="width:' +
    pct + '%"></i></div><span>' + label + '</span></div>';
}
function srcPillHtml(c) {
  if (!c || !c.channel) return '';
  if (c.channel === 'tg') return '<span class="pill-src">TG</span>';
  if (c.channel === 'viber') return '<span class="pill-src">VB</span>';
  return '';
}
function movedDayPayload(todayP, hist, iso) {
  if (!iso || (todayP && iso === todayP.date)) return todayP;
  const days = (hist && hist.days) || [];
  return days.find(x => x.date === iso) || null;
}
function movedCollapsed(key) {
  try {
    return localStorage.getItem('khp_moved_' + BODY_USER + '_' + key + '_collapsed') !== '0';
  } catch (e) { return true; } // default collapsed
}
function toggleMovedBoxKey(key, ev) {
  if (ev) ev.stopPropagation();
  // v6.2.29 (W2, item 9): accordion everywhere.
  const wasOpen = !movedCollapsed(key);
  if (!wasOpen) closeAllDashboardSectionsExcept('moved', key);
  try {
    localStorage.setItem('khp_moved_' + BODY_USER + '_' + key + '_collapsed',
      wasOpen ? '1' : '0');
  } catch (e) {}
  renderServers();
}
function viewTotalMovedDate(iso, ev) {
  if (ev) ev.stopPropagation();
  const todayIso = (MOVES_TOTAL && MOVES_TOTAL.date) || (MOVES && MOVES.date) || '';
  if (!iso || !todayIso) return;
  const earliest = soldShiftDay(todayIso, -29);
  if (iso < earliest) iso = earliest;
  if (iso > todayIso) iso = todayIso;
  MOVED_TOTAL_DATE = iso;
  renderServers();
}
function viewMovedDate(owner, iso, ev) {
  if (ev) ev.stopPropagation();
  const todayIso = (MOVES && MOVES.date) || '';
  if (!iso || !todayIso) return;
  const earliest = soldShiftDay(todayIso, -29);
  if (iso < earliest) iso = earliest;
  if (iso > todayIso) iso = todayIso;
  MOVED_DATE[owner] = iso;
  renderServers();
}
function movedRowHtml(m, i, fallbackWhen) {
  // v6.2.98 (item 3): today's moved rows use the EXACT same
  // renderer/markup as the last-30-days day lists
  // (movedDayKeyRowHtml) — one format everywhere.
  return movedDayKeyRowHtml(m, i, fallbackWhen);
}
function movedDayCacheKey(ctxKey, dayIso) { return ctxKey + '|' + dayIso; }
function movedDayKeyRowHtml(k, i, fallbackWhen) {
  // v6.2.97 (item 12) + v6.2.98 (item 3): the ONE moved-row
  // format for today AND day lists — line 1 '1. Name' (white
  // aligned number, full name wraps), line 2 origin server
  // ORANGE -> target server GREEN (exact server names; country
  // code only when a name is absent), line 3 moved date+time
  // (fmtMovedDateTime(moved_at); fallback Today / the day's
  // date). Tap jumps to the key on its target server.
  const n = esc(k.name || '').replace(/'/g, "\\'");
  const targetId = k.to_server_id || k.server_id || '';
  const tap = targetId
    ? ' onclick="goSoldKey(' + (k.to_server_id || k.server_id) +
      ', \'' + n + '\', event)"'
    : '';
  const fromName = k.from_server || countryCode(k.from_country || '');
  const toName = k.to_server || countryCode(k.to_country || '');
  const todayIso = (MOVES && MOVES.date) || '';
  const when = fmtMovedDateTime(k.moved_at) ||
    (k.date ? (k.date === todayIso ? 'Today' : fmtSoldDate(k.date))
      : (fallbackWhen || ''));
  return '<div class="moved-day-key' + (targetId ? ' tappable' : '') + '"' + tap + '>' +
    '<span class="moved-day-num">' + (i + 1) + '.</span>' +
    '<span class="moved-day-main">' +
    '<span class="sold-name">' + esc(k.name || '') + '</span>' +
    '<span class="moved-day-route">' +
    '<span class="moved-from-srv">' + esc(fromName) + '</span>' +
    ' <span class="moved-route-arrow">\u2192</span> ' +
    '<span class="moved-to-srv">' + esc(toName) + '</span></span>' +
    '<span class="moved-day-when">' + esc(when) + '</span>' +
    '</span><span class="sold-chev">\u203a</span></div>';
}
function movedDayKeysHtml(ctxKey, dayIso) {
  const ent = MOVED_DAY_CACHE[movedDayCacheKey(ctxKey, dayIso)];
  if (!ent || (ent.loading && !ent.keys)) {
    return '<div class="moved-day-keys"><div class="moved-day-loading">' +
      'Loading moved keys\u2026</div></div>';
  }
  if (ent.error && !ent.keys) {
    return '<div class="moved-day-keys"><div class="moved-day-error">' +
      'Could not load: ' + esc(ent.error) + '</div></div>';
  }
  const keys = ent.keys || [];
  if (!keys.length) {
    return '<div class="moved-day-keys"><div class="moved-day-empty">' +
      'No moved keys on ' + esc(fmtSoldDate(dayIso)) + '.</div></div>';
  }
  const todayIso = (MOVES && MOVES.date) || '';
  const fallbackWhen = dayIso === todayIso ? 'Today' : fmtSoldDate(dayIso);
  return '<div class="moved-day-keys">' +
    keys.map((k, idx) => movedDayKeyRowHtml(k, idx, fallbackWhen)).join('') +
    '</div>';
}
async function fetchMovedDay(ctxKey, ctxOwner, dayIso) {
  const ck = movedDayCacheKey(ctxKey, dayIso);
  const prev = MOVED_DAY_CACHE[ck];
  MOVED_DAY_CACHE[ck] = {loading: true,
    keys: prev ? prev.keys : null, error: null};
  try {
    // Owner bars on the admin dashboard pass their owner too;
    // a backend that scopes by session simply ignores it, and
    // rows carrying owner/moved_by are filtered below either way.
    let url = '/api/moved-keys?day=' + encodeURIComponent(dayIso);
    if (ctxOwner && IS_ADMIN) {
      url += '&owner=' + encodeURIComponent(ctxOwner);
    }
    const j = await api(url);
    let keys = (j && j.keys) || [];
    if (ctxOwner && IS_ADMIN) {
      keys = keys.filter(k => {
        const o = k.owner || k.moved_by;
        return !o || o === ctxOwner;
      });
    }
    MOVED_DAY_CACHE[ck] = {loading: false, keys: keys, error: null};
  } catch (e) {
    MOVED_DAY_CACHE[ck] = {loading: false,
      keys: prev ? prev.keys : null, error: e.message};
  }
  try { renderServers(); } catch (e) { /* off-dashboard */ }
}
function toggleMovedDay(ctxKey, ctxOwner, dayIso, ev) {
  if (ev) ev.stopPropagation();
  if (MOVED_DAY_OPEN && MOVED_DAY_OPEN.key === ctxKey &&
      MOVED_DAY_OPEN.day === dayIso) {
    MOVED_DAY_OPEN = null;
    renderServers();
    return;
  }
  MOVED_DAY_OPEN = {key: ctxKey, day: dayIso};
  renderServers();
  fetchMovedDay(ctxKey, ctxOwner, dayIso);
}
function movedListHtml(day, hist, viewIso, isToday, ctxKey, ctxOwner) {
  // ctxKey/ctxOwner identify this bar ('total' or the owner) for
  // the Last-30-days day expansion (v6.2.97 item 12).
  let inner = '';
  const rows = day ? (day.rows || []) : [];
  if (!rows.length) {
    inner = '<div class="sold-empty">' + (isToday ? 'Nothing moved yet today.'
      : 'Nothing moved on ' + fmtSoldDate(viewIso) + '.') + '</div>';
  } else {
    inner = '<div class="sold-label">' + (isToday ? "Today's moved keys"
        : fmtSoldDate(viewIso) + ' moved keys') + '</div>' +
      pagerSlice('moved:' + ctxKey, rows).rows.map((r, idx) =>
        movedRowHtml(r, idx,
        isToday ? 'Today' : fmtSoldDate(viewIso))).join('') +
      pagerHtml('moved:' + ctxKey, rows.length) +
      ((day.total || 0) > rows.length
        ? '<div class="sold-more">+ ' + ((day.total || 0) - rows.length) + ' more moved keys ' +
          (isToday ? 'today' : 'on ' + fmtSoldDate(viewIso)) + '</div>'
        : '');
  }
  const days = (hist && hist.days) || [];
  const total30 = (hist && hist.total30) || 0;
  if (days.length) {
    inner += '<div class="sold-divider"></div>' +
      '<div class="sold-label">Last 30 days</div>' +
      days.map(dy => {
        const dayOpen = MOVED_DAY_OPEN &&
          MOVED_DAY_OPEN.key === ctxKey &&
          MOVED_DAY_OPEN.day === dy.date;
        const kk = esc(ctxKey).replace(/'/g, "\\'");
        const oo = esc(ctxOwner || '').replace(/'/g, "\\'");
        return '<div class="sold-row sold-day tappable' +
          (dy.date === viewIso ? ' is-viewing' : '') +
          (dayOpen ? ' is-open' : '') +
          '" onclick="toggleMovedDay(\'' + kk + '\', \'' + oo +
          '\', \'' + dy.date + '\', event)">' +
          '<span class="sold-name">' + fmtSoldDate(dy.date) + '</span>' +
          '<span class="sold-count">' + dy.total +
          ' key' + (dy.total === 1 ? '' : 's') + '</span>' +
          '<span class="sold-chev">' + (dayOpen ? '\u2304' : '\u203a') +
          '</span></div>' +
          (dayOpen ? movedDayKeysHtml(ctxKey, dy.date) : '');
      }).join('') +
      '<div class="sold-row sold-total"><span class="sold-name">30 days total</span>' +
      '<span class="sold-count">' + total30 + ' key' + (total30 === 1 ? '' : 's') +
      '</span></div>';
  }
  return '<div class="sold-list moved-list">' + inner + '</div>';
}
function totalMovedBoxHtml() {
  // Admin only: solid CYAN bar between TOTAL TODAY'S SALES and
  // TOTAL EXPIRING IN 3 DAYS (totalSectionsHtml). Count pill at
  // the right. v6.2.49 (item 7): PLAIN bar, like EXPIRING /
  // UNDER 10GB — title + TODAY's count only, no ◀ ▶ day-nav
  // arrows, no date sub-line (moves are very rare, so day
  // navigation for them is pointless).
  // v6.2.62 (W4, item 5): NEVER vanishes while loading — the old
  // `!MOVES_LOADED` gate returned '' until the feed landed. Now
  // the badge shows '…' and an open list shows 'Loading…'.
  if (!IS_ADMIN) return '';
  const loading = !MOVES_LOADED;
  const todayIso = (MOVES_TOTAL && MOVES_TOTAL.date) || (MOVES && MOVES.date) || '';
  const day = loading ? null : movedDayPayload(MOVES_TOTAL, MOVES_TOTAL_HIST, todayIso);
  const total = day ? (day.total || 0) : 0;
  const open = !movedCollapsed('total');
  let html = '<div class="moved-box">' +
    '<div class="sec-head moved-head' + (open ? ' moved-open' : '') +
    '" onclick="toggleMovedBoxKey(\'total\', event)">' +
    '<h2 class="sec sec-moved gem-tile">' + tileIcon('moved') +
    '<span class="sold-title-wrap"><span class="sales-title gem-title">TOTAL MOVED KEYS</span></span>' +
    '<span class="sold-controls">' +
    '<span class="sold-badges"><span class="badge-moved gem-pill">' + (loading ? '…' : total) + '</span></span></span></h2></div>';
  if (open) {
    html += loading
      ? '<div class="sold-list moved-list"><div class="sold-empty">Loading…</div></div>'
      : movedListHtml(day, MOVES_TOTAL_HIST, todayIso, true,
          'total', null);
  }
  return html + '</div>';
}
function movedBoxHtml(owner) {
  // Owner bar: same CYAN, NO "TOTAL" prefix — the reseller sees
  // only their own moves (the server scopes /api/moves by
  // moved_by); on the admin dashboard each channel gets its own
  // bar from moves_by_owner, and his own page shows his moves.
  // v6.2.62 (W4, item 5): NEVER vanishes while loading (see
  // totalMovedBoxHtml above) — '…' badge + 'Loading…' list.
  if (!owner) return '';
  const loading = !MOVES_LOADED;
  const todayIso = (MOVES && MOVES.date) || '';
  let todayP, hist;
  if (IS_ADMIN) {
    const b = MOVES_BY_OWNER ? MOVES_BY_OWNER[owner] : null;
    todayP = b ? b.moves : {date: todayIso, rows: [], total: 0};
    hist = b ? b.moves_history : {days: [], total30: 0};
  } else {
    todayP = MOVES;
    hist = MOVES_HIST;
  }
  const viewIso = todayIso;
  const day = loading ? null : movedDayPayload(todayP, hist, viewIso);
  const total = day ? (day.total || 0) : 0;
  const isToday = true;
  const open = !movedCollapsed(owner);
  const k = esc(owner).replace(/'/g, "\\'");
  let html = '<div class="moved-box">' +
    '<div class="sec-head moved-head' + (open ? ' moved-open' : '') +
    '" onclick="toggleMovedBoxKey(\'' + k + '\', event)">' +
    '<h2 class="sec sec-moved gem-tile">' + tileIcon('moved') +
    '<span class="sold-title-wrap"><span class="sales-title gem-title">MOVED KEYS</span></span>' +
    '<span class="sold-controls">' +
    '<span class="sold-badges"><span class="badge-moved gem-pill">' + (loading ? '…' : total) + '</span></span></span></h2></div>';
  if (open) {
    html += loading
      ? '<div class="sold-list moved-list"><div class="sold-empty">Loading…</div></div>'
      : movedListHtml(day, hist, viewIso, isToday, owner, owner);
  }
  return html + '</div>';
}
/* ---- v6.2.49 (item 4): CREDIT bar + pending list ---- */
function creditCollapsed(key) {
  try {
    return localStorage.getItem('khp_credit_' + BODY_USER + '_' + key + '_collapsed') !== '0';
  } catch (e) { return true; } // default collapsed
}
function toggleCreditBoxKey(key, ev) {
  if (ev) ev.stopPropagation();
  const wasOpen = !creditCollapsed(key);
  if (!wasOpen) closeAllDashboardSectionsExcept('credit', key);
  try {
    localStorage.setItem('khp_credit_' + BODY_USER + '_' + key + '_collapsed',
      wasOpen ? '1' : '0');
  } catch (e) {}
  renderServers();
}
function creditRowsFor(owner) {
  if (!CREDITS_LOADED || !CREDITS) return [];
  const rows = CREDITS.credits || [];
  if (owner === 'total') return rows;
  return rows.filter(r => r.owner === owner);
}
function creditIssuedText(r) {
  // "16 Dec 2026, 9:15 AM" from created_at epoch; fallback the
  // created_date day ("16 Dec 2026") when no epoch arrived.
  const dt = fmtMovedDateTime(r && r.created_at);
  if (dt) return dt;
  const iso = (r && r.created_date) || '';
  const p = String(iso).slice(0, 10).split('-');
  if (p.length === 3 && +p[1] >= 1 && +p[1] <= 12) {
    return (+p[2]) + ' ' + MONTHS_SHORT[+p[1] - 1] + ' ' + p[0];
  }
  return iso ? String(iso) : '';
}
function creditListHtml(rows, pkey) {
  if (!rows.length) {
    return '<div class="sold-list credit-list"><div class="sold-empty">No pending credit — nothing owed.</div></div>';
  }
  // v6.2.98 (item 4): numbered card, 3 lines — '1. FullName'
  // (wraps, never truncates), 'SERVER - 1M - 5,000 Ks', issued
  // date+time + waiting ('16 Dec 2026, 9:15 AM - today' /
  // '15 Dec 2026, 3:30 PM - 1 day waiting'). Paid sits at the
  // BOTTOM of the card (bottom-right row, lime).
  // v6.3.03 (item 1): tapping the card anywhere EXCEPT Paid
  // jumps to the key to check it (goSoldKey); ONLY the Paid
  // button itself marks paid (it stopPropagation()s, so a card
  // tap can never pay). Colours exactly as the approved
  // sample: server-months-money cyan, date yellow, Paid lime
  // (style.css .credit-sub/.credit-when/.credit-paid).
  const cpg = pagerSlice(pkey || 'credit', rows);
  const inner = cpg.rows.map((r, i0) => {
    const i = cpg.start + i0;
    const n = esc(r.name || '').replace(/'/g, "\\'");
    // v6.3.18 item 3: '1D Waiting' / '2D Waiting', in RED.
    const wait = r.days_waiting == null ? ''
      : r.days_waiting + 'D Waiting';
    const issued = creditIssuedText(r);
    const whenLine = issued && wait
      ? esc(issued) + ' - <span class="credit-wait">' + wait + '</span>'
      : esc(issued || wait);
    return '<div class="sold-row credit-row tappable" onclick="goSoldKey(' +
      r.server_id + ', \'' + n + '\', event)">' +
      '<span class="credit-num">' + (i + 1) + '.</span>' +
      '<span class="credit-main">' +
      '<span class="sold-name">' + esc(r.name || '') + '</span>' +
      '<span class="credit-sub">' + esc(r.server_name || '') + ' - ' +
      r.months + 'M - ' + fmtKs(r.price_ks) + '</span>' +
      (whenLine
        ? '<span class="credit-when">' + whenLine + '</span>' : '') +
      (VIEW_AS ? '' :
      '<span class="credit-paid-row">' +
      '<button type="button" class="btn sm credit-paid" onclick="event.stopPropagation();markCreditPaid(' +
      r.server_id + ', \'' + n + '\', this)">Paid</button></span>') +
      '</span></div>';
  }).join('');
  return '<div class="sold-list credit-list">' + inner +
    pagerHtml(pkey || 'credit', rows.length) + '</div>';
}
function creditBoxHtml(owner, total) {
  // Purple CREDIT bar, right after TODAY'S SALES. ALWAYS visible,
  // even at 0 pending (the user ruled it must never disappear).
  // Sub-line: the Ks waiting; tap opens the pending list.
  // v6.2.62 (W4, item 5): while the feed has not landed the badge
  // shows '…' and the sub-line 'loading…' — never a fake 0 while
  // loading, and the bar itself never vanishes. (Item 6: the list
  // renders r.server_name from /api/credits, so a moved credit
  // shows under its LAST server the moment the feed lands.)
  if (!owner) return '';
  const rows = creditRowsFor(total ? 'total' : owner);
  const count = (total && CREDITS && CREDITS.count != null)
    ? CREDITS.count : rows.length;
  const owed = rows.reduce((s, r) => s + (r.price_ks || 0), 0);
  const key = total ? 'total' : owner;
  const open = !creditCollapsed(key);
  const k = esc(key).replace(/'/g, "\\'");
  // v6.2.96 (item 12): "CREDIT KEYS - <money> KS" in the tile
  // title itself (admin TOTAL variant keeps the TOTAL prefix);
  // no WAITING sub-line. Money = /api/credits total_owed for the
  // TOTAL tile, the owner's own owed sum for an owner tile.
  const money = (total && CREDITS && CREDITS.total_owed != null)
    ? CREDITS.total_owed : owed;
  const title = (total ? 'TOTAL CREDIT' : 'CREDIT KEYS') + // v6.3.13 item 10: KS one line
    (CREDITS_LOADED ? ' - ' + Number(money || 0).toLocaleString('en-US') + ' KS' : '');
  const loading = !CREDITS_LOADED;
  let html = '<div class="credit-box">' +
    '<div class="sec-head credit-head' + (open ? ' credit-open' : '') +
    '" onclick="toggleCreditBoxKey(\'' + k + '\', event)">' +
    '<h2 class="sec sec-credit gem-tile">' + tileIcon('card') +
    '<span class="sold-title-wrap"><span class="sales-title gem-title">' + title + '</span></span>' +
    '<span class="sold-controls">' +
    '<span class="sold-badges"><span class="badge-credit gem-pill">' + (loading ? '…' : count) + '</span></span></span></h2></div>';
  if (open) {
    html += loading
      ? '<div class="sold-list credit-list"><div class="sold-empty">Loading…</div></div>'
      : creditListHtml(rows, 'credit:' + key);
  }
  return html + '</div>';
}
async function markCreditPaid(serverId, name, btn) {
  // v6.2.49 (item 4): "Paid" — the sale lands in TODAY's (the
  // payment day's) sales. The backend flips the key to a sale
  // dated now; the dashboard re-fetches credits + the overview
  // so the CREDIT bar drops by one and TODAY'S SALES gains one.
  if (btn) btn.disabled = true;
  try {
    const j = await api('/api/credits/paid', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({server_id: serverId, name: name})});
    if (!j.ok) throw new Error(j.error || 'failed');
    toast('Paid — sale counted today (' + fmtKs(j.price_ks) + ')');
    try { applyCredits(await api('/api/credits')); } catch (e) {}
    refreshDashboardQuiet();
  } catch (e) { toast('Failed: ' + e.message); }
  if (btn) btn.disabled = false;
}
/* ---- v6.2.49 (item 5): CHECK KEYS bar + list ---- */
function checkCollapsed(key) {
  try {
    return localStorage.getItem('khp_check_' + BODY_USER + '_' + key + '_collapsed') !== '0';
  } catch (e) { return true; } // default collapsed
}
function toggleCheckBoxKey(key, ev) {
  if (ev) ev.stopPropagation();
  const wasOpen = !checkCollapsed(key);
  if (!wasOpen) closeAllDashboardSectionsExcept('check', key);
  try {
    localStorage.setItem('khp_check_' + BODY_USER + '_' + key + '_collapsed',
      wasOpen ? '1' : '0');
  } catch (e) {}
  renderServers();
}
function checkRowsFor(owner) {
  // v6.2.62 (W4, item 5): no OVERVIEW_LOADED gate any more — the
  // rows come from the fast /api/check-keys feed (CHECK_KEYS_LOADED)
  // as well as the overview, and an unloaded feed reads as [] (the
  // bar shows its loading state), never null / never ''.
  if (owner === 'total') {
    if (!OV_CHECK_KEYS_BY_OWNER) return [];
    let rows = [];
    Object.values(OV_CHECK_KEYS_BY_OWNER).forEach(b => {
      rows = rows.concat(b.keys || []);
    });
    return rows;
  }
  if (IS_ADMIN && OV_CHECK_KEYS_BY_OWNER && OV_CHECK_KEYS_BY_OWNER[owner]) {
    return OV_CHECK_KEYS_BY_OWNER[owner].keys || [];
  }
  if (OV_CHECK_KEYS) return OV_CHECK_KEYS.keys || [];
  return [];
}
function checkIssueHtml(w) {
  // v6.3.03 (item 4): sample colours — 'GB 250 / 39d' yellow,
  // 'std 30d (1M tier)' pink/red (v6.3.04 item 1: 'standard'
  // shortened to 'std' so the line fits ONE line at phone
  // width, never wrapping under; the old long word still
  // splits, for snapshot data written before v6.3.04).
  // Other warnings stay yellow whole (no std part to split).
  const m = String(w || '').match(/^(GB .*?d) \u2014 ((?:std|standard) .*)$/);
  if (m) {
    return '<span class="check-issue"><span class="check-gb">' +
      esc(m[1]) + '</span>' +
      '<span class="check-std"> - ' +
      esc(m[2].replace(/^standard /, 'std ')) + '</span></span>';
  }
  return '<span class="check-gb">' + esc(w) + '</span>';
}
function checkKeysListHtml(rows, boxOwner, total) {
  if (!rows || !rows.length) {
    return '<div class="sold-list check-list"><div class="sold-empty">No keys to check.</div></div>';
  }
  // v6.2.99: numbered — '1. FullName' (dates visible, wraps,
  // never truncates), then owner/server and reason. Tap opens
  // the key. v6.3.03 (items 4+5): sample colours (owner
  // orange, server cyan, GB/days yellow, standard pink/red)
  // and the redundant owner prefix is dropped on the owner's
  // OWN dashboard (WWW - on WWW's dashboard; same for every
  // reseller, incl. WWW's SBH view) — admin and TOTAL keep it.
  const ownDash = !total && !IS_ADMIN &&
    (VIEW_AS || BODY_USER) === boxOwner;
  const kpg = pagerSlice('check:' + (total ? 'total' : boxOwner), rows);
  const inner = kpg.rows.map((r, i0) => {
    const i = kpg.start + i0;
    const n = esc(r.key).replace(/'/g, "\\'");
    // v6.3.17 items 5+7: NO owner prefix for ANY owner (server
    // name already carries it: KHP-PRE5S, not KHP - KHP-PRE5S);
    // no Checked button — the numbered Box is ticked instead
    // (same remove-from-list-only function).
    return '<div class="sold-row check-row tappable" data-check-server="' + r.server_id + '" data-check-key="' + esc(r.key) + '" onclick="goSoldKey(' + r.server_id + ', \'' + n + '\', event)">' +
      '<button type="button" class="check-num-box" title="Tick — remove from list only, key NOT deleted" onclick="event.stopPropagation();tickCheckBox(' + r.server_id + ', \'' + n + '\', this)">' + (i + 1) + '</button>' +
      '<span class="check-main"><span class="sold-name">' + esc(r.name) + '</span>' +
      '<span class="check-issues">' +
      '<span class="check-server-name">' + esc(r.server) + '</span>' +
      '</span>' +
      '<span class="check-issues">' +
      r.issues.map(checkIssueHtml).join(' \u2022 ') +
      '</span></span></div>';
  }).join('');
  return '<div class="sold-list check-list">' + inner +
    pagerHtml('check:' + (total ? 'total' : boxOwner), rows.length) +
    '<div class="check-hint">Tap a row to open the key on its server page.</div></div>';
}
function tickCheckBox(serverId, name, btn) {
  // v6.3.17 item 7: tick the numbered box, then remove from
  // list only (key NOT deleted).
  if (btn) { btn.textContent = '\u2713'; btn.classList.add('ticked'); }
  setTimeout(() => markCheckChecked(serverId, name, btn), 280);
}
async function markCheckChecked(serverId, name, btn) {
  // v6.3.13 item 11: list-only removal, persisted server-side.
  const row = btn && btn.closest ? btn.closest('.check-row') : null;
  if (row) row.remove();
  try {
    await api('/api/check-keys/checked', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({server_id: serverId, name: name})});
  } catch (e) { toast('Checked save failed: ' + e.message); }
  // drop from local feeds so count drops and it does not reappear
  const drop = rows => (rows || []).filter(r =>
    !(r.server_id === serverId && (r.key || r.name) === name));
  if (OV_CHECK_KEYS) OV_CHECK_KEYS.keys = drop(OV_CHECK_KEYS.keys);
  if (OV_CHECK_KEYS_BY_OWNER) Object.values(OV_CHECK_KEYS_BY_OWNER)
    .forEach(b => { if (b) b.keys = drop(b.keys); });
  renderServers();
}
function checkKeysBoxHtml(owner, total) {
  // BLUE (#60A5FA) CHECK KEYS bar, right after CREDIT — NOT red
  // (EXPIRED KEYS is already red). Count badge at the right;
  // tap opens the list (name + server + what's wrong; tap a row
  // opens the key on its server page).
  // v6.2.62 (W4, item 5): NEVER returns '' and NEVER hides — the
  // old `!OVERVIEW_LOADED` gate (vanished until the slow scan
  // landed) and the v6.2.51 admin-hide-at-0 rule are both gone.
  // While the feed has not landed the badge shows '…' and the
  // sub-line 'loading…'; at 0 it shows 0 like every other bar.
  if (!owner) return '';
  const rows = checkRowsFor(total ? 'total' : owner);
  const key = total ? 'total' : owner;
  const open = !checkCollapsed(key);
  const k = esc(key).replace(/'/g, "\\'");
  // v6.2.96 (item 12): KEYS TO CHECK, no sub-line.
  const title = total ? 'TOTAL KEYS TO CHECK' : 'KEYS TO CHECK';
  const loading = !CHECK_KEYS_LOADED;
  let html = '<div class="check-box">' +
    '<div class="sec-head check-head' + (open ? ' check-open' : '') +
    '" onclick="toggleCheckBoxKey(\'' + k + '\', event)">' +
    '<h2 class="sec sec-check gem-tile">' + tileIcon('key') +
    '<span class="sold-title-wrap"><span class="sales-title gem-title">' + title + '</span></span>' +
    '<span class="sold-controls">' +
    '<span class="sold-badges"><span class="badge-check gem-pill">' + (loading ? '…' : rows.length) + '</span></span></span></h2></div>';
  if (open) {
    html += loading
      ? '<div class="sold-list check-list"><div class="sold-empty">Loading…</div></div>'
      : checkKeysListHtml(rows, owner, total);
  }
  return html + '</div>';
}
/* ---- Change Server picker (item 2) ---- */
function moveArmedRow() {
  // Resolve the armed row from the LIVE DOM by key string — the row
  // the user tapped may have been rebuilt by a re-render since.
  if (!MOVE_ARMED_KEY) return null;
  try {
    return document.querySelector('.move-pick[data-move-key="' + MOVE_ARMED_KEY + '"]');
  } catch (e) { return null; }
}
function applyMoveArmedState() {
  // (Re-)apply the armed look to whichever row element currently
  // carries MOVE_ARMED_KEY, and clear it from every other row.
  // Called after any (re-)render of the picker, so the armed row
  // stays visibly armed across the 60s quiet tick.
  try {
    document.querySelectorAll('.move-pick.armed').forEach(r => {
      if (!r.dataset || r.dataset.moveKey !== MOVE_ARMED_KEY) {
        r.classList.remove('armed');
        const h = r.querySelector('.move-hint');
        if (h) h.textContent = '';
      }
    });
  } catch (e) {}
  const row = moveArmedRow();
  if (row) {
    const hint = row.querySelector('.move-hint');
    if (hint) hint.textContent = 'Tap again to move';
    row.classList.add('armed');
  }
}
function disarmMovePicker() {
  const row = moveArmedRow();
  if (row) {
    const h = row.querySelector('.move-hint');
    if (h) h.textContent = '';
    row.classList.remove('armed');
  }
  MOVE_ARMED_KEY = null;
}
function restoreMovePicker() {
  // renderClients() rebuilt the cards: if a picker was open, put it
  // back (same key, same armed row) instead of silently dropping it.
  if (!MOVE_OPEN_KEY) return;
  const parts = MOVE_OPEN_KEY.split('|');
  const serverId = parseInt(parts[0], 10);
  const name = parts.slice(1).join('|');
  const list = document.getElementById('client-list');
  if (!list) return;
  let card = null;
  try {
    const cards = list.querySelectorAll('.card.client');
    cards.forEach(c => {
      if (c.dataset && String(c.dataset.server) === String(serverId) && c.dataset.name === name) card = c;
    });
  } catch (e) { card = null; }
  if (!card) return;
  const picker = card.querySelector('.move-picker');
  if (!picker) return;
  picker.classList.add('open');
  picker.innerHTML = movePickerHtml(serverId, name);
  applyMoveArmedState();
}
async function toggleMovePicker(btn, serverId, name) {
  // v6.2.49 (item 6): the picker is found from the CARD, not from
  // the button's next sibling — the v6.2.26 card redesign put the
  // solid-red Delete button between the Change Server button and
  // its picker <div>, so btn.nextElementSibling was the Delete
  // button, the .move-picker guard failed and the handler returned
  // silently (no picker, no fetch, no toast, no error). The
  // card-scoped query survives any future button reordering.
  const card = btn.closest ? btn.closest('.card.client') : null;
  let picker = card ? card.querySelector('.move-picker') : null;
  if (!picker && btn.nextElementSibling &&
      btn.nextElementSibling.classList &&
      btn.nextElementSibling.classList.contains('move-picker')) {
    // Fallback for a bare button handed to us outside a card
    // (the v6.2.22 move harness mocks exactly that: btn =
    // {nextElementSibling: picker}). The card query above is the
    // real path — in the live card the picker is always found
    // there; this only fires when there is no card to scope
    // from, and only when the sibling really is the picker.
    picker = btn.nextElementSibling;
  }
  if (!picker) return;
  const openKey = serverId + '|' + name;
  // v6.2.62 (W2, item 3): opening a DIFFERENT key's picker drops
  // any arm on the old one (its rows are about to be emptied).
  if (MOVE_OPEN_KEY && MOVE_OPEN_KEY !== openKey) disarmMovePicker();
  // Close any other open picker first (one picker at a time).
  document.querySelectorAll('.move-picker.open').forEach(d => {
    if (d !== picker) { d.classList.remove('open'); d.innerHTML = ''; }
  });
  if (picker.classList.contains('open')) {
    picker.classList.remove('open'); picker.innerHTML = '';
    MOVE_OPEN_KEY = null; disarmMovePicker(); return;
  }
  picker.classList.add('open');
  MOVE_OPEN_KEY = openKey;
  picker.innerHTML = '<div class="move-pick-loading">Loading servers…</div>';
  try {
    if (!MOVE_SERVERS) {
      const j = await api('/api/servers');
      MOVE_SERVERS = j.servers || [];
    }
    picker.innerHTML = movePickerHtml(serverId, name);
    applyMoveArmedState();
  } catch (e) {
    picker.innerHTML = '<div class="move-pick-loading">Could not load servers: ' +
      esc(e.message) + '</div>';
  }
}
function movePickerHtml(serverId, name) {
  // The caller's OWN servers (the /api/servers list is already
  // scoped server-side: admin sees all, a reseller only theirs).
  // v6.2.24 (item 1): only the SOURCE server's owner's servers —
  // a move never crosses owners. If the source owner cannot be
  // determined (lookup miss), leave the list unfiltered: the
  // backend still enforces the same-owner rule, so a move is
  // never broken entirely by a frontend lookup miss.
  const src = (MOVE_SERVERS || []).find(s => s.id === serverId);
  const srcOwner = src ? src.owner : undefined;
  const servers = srcOwner === undefined ? (MOVE_SERVERS || [])
    : (MOVE_SERVERS || []).filter(s => s.owner === srcOwner);
  // v6.2.61 (item 2): the FULL server name rides FIRST and bold
  // (flag + name + country muted, like MY SERVERS) — before, the
  // name sat in small muted parentheses AFTER the country and
  // the one-line ellipsis cut it off ("SG — Singapo…"), so an
  // owner could not tell their servers apart. The idle
  // "Tap to move here" hint is GONE (user: remove it if space is
  // needed) — the hint span stays empty until a tap arms the row
  // ("Tap again to move"). The current server is greyed out and
  // disabled ("Current server").
  const rows = servers.map(s => {
    const cur = s.id === serverId;
    const n = esc(name).replace(/'/g, "\\'");
    // v6.2.62 (W2, item 3): data-move-key identifies the row by its
    // key string, so the armed state survives a re-render (the row
    // element itself does not). event.stopPropagation() keeps the
    // tap off the card's own tap handler (bindClientListTap already
    // ignores .move-picker clicks; this is the explicit guard).
    const moveKey = serverId + '|' + name + '|' + s.id;
    return '<button type="button" class="move-pick' + (cur ? ' current' : '') + '" data-move-key="' + moveKey + '"' +
      (cur ? ' disabled' : ' onclick="event.stopPropagation();movePickTap(' + serverId + ', \'' + n + '\', ' + s.id + ', this)"') + '>' +
      '<span class="move-pick-name"><span class="move-pick-flag">' + flagFor(s.country) + '</span><b>' + esc(s.name) + '</b>' +
      ' <span class="muted small">— ' + esc(countryName(s.country)) + '</span></span>' +
      '<span class="move-hint">' + (cur ? 'Current server' : '') + '</span></button>';
  }).join('');
  return '<div class="move-pick-title">Change server to:</div>' + rows +
    '<div class="move-pick-note">Old key is deleted, new key created with the same name + date, remaining GB.</div>';
}
function movePickTap(serverId, name, targetId, el) {
  // Two-tap confirm, like Swap/Delete (destructive): the first tap
  // arms the row ("Tap again to move"), the second moves.
  // v6.2.62 (W2, item 3): NO 4s disarm timer any more — the arm
  // persists while the picker is open, so a slow second tap still
  // moves. The arm is keyed by the 'serverId|name|targetId' STRING
  // (MOVE_ARMED_KEY), never by the row element: a quiet re-render
  // between the taps rebuilds the rows, and the second tap lands
  // on a NEW element for the SAME key — which must still count as
  // the confirming tap. The armed look is (re-)applied by
  // applyMoveArmedState() from the key, never from a stale element.
  if (typeof event !== 'undefined' && event && event.stopPropagation) event.stopPropagation();
  const key = serverId + '|' + name + '|' + targetId;
  if (MOVE_ARMED_KEY === key) {
    MOVE_ARMED_KEY = null;
    doMoveKey(serverId, name, targetId, el);
    return;
  }
  // Disarm whatever was armed before (by key lookup — the old row
  // may already have been rebuilt, so never trust MOVE_ARMED_EL).
  if (MOVE_ARMED_KEY) {
    const prev = moveArmedRow();
    if (prev) {
      const h = prev.querySelector('.move-hint');
      if (h) h.textContent = '';
      prev.classList.remove('armed');
    }
  }
  MOVE_ARMED_KEY = key;
  const row = moveArmedRow() || el;
  const hint = row ? row.querySelector('.move-hint') : null;
  if (hint) hint.textContent = 'Tap again to move';
  if (row) row.classList.add('armed');
}
async function doMoveKey(serverId, name, targetId, el) {
  clearQuietSync();
  if (el) el.disabled = true;
  try {
    const j = await api('/api/server/' + serverId + '/clients/' +
      encodeURIComponent(name) + '/move',
      {method: 'POST', headers: {'Content-Type': 'application/json'},
       body: JSON.stringify({target_server_id: targetId})});
    // v6.2.62 (W2, item 3): the move already happened server-side
    // when the POST returns ok — never report "Move failed" for a
    // malformed response. j.to_server SHOULD carry the destination,
    // but if it is missing, fall back to the targetId this tap
    // already knows (the POST went to that server) and navigate
    // there; only if even that is gone, say the move worked and
    // point at the destination by name instead of failing.
    const destId = (j && j.to_server && j.to_server.id) || targetId;
    const destName = (j && j.to_server && j.to_server.name) || '';
    if (!destId) {
      toast('Moved ' + name + (destName ? ' to ' + destName : '') +
        ' — open the destination server to see it');
      return;
    }
    // v6.2.51 (item 4): the key goes DIRECTLY to the destination
    // server — and so does the person. The destination page (a
    // full load) shows the moved key at the TOP of its list
    // (item 6: the move stamps created_at = now, and the server
    // page sorts Newest first), with the violet ?key= highlight
    // — the new link is copied from the top card's Outline
    // button there. The old stay-on-the-source-page behaviour
    // (showActionResult + drop the card + quiet-sync) is gone:
    // the full load discards the action modal and the source
    // page's client list, so patching them is moot.
    location.href = '/server/' + destId + '?key=' +
      encodeURIComponent((j && j.name) || name);
  } catch (e) { toast('Move failed: ' + e.message); if (el) el.disabled = false; }
}
/* Shared action buttons for a key row on the dashboard (Outline /
   GB Reset / Sub-info / Edit). v6.1.10: the link button is labelled
   "Outline" (was "Copy link") and comes first, matching the
   server-page key card's 3-column grid order. Names are escaped
   for the inline onclick. */
function keyRowActions(c) {
  // v6.2.96: a grace old key has NO action buttons.
  if (movedOldOf(c)) return '';
  // v6.2.97 (item 11): the SBH view is read-only — no Edit / GB
  // Reset / copy actions on SBH's keys from WWW's session.
  if (VIEW_AS) return '';
  const n = esc(c.name).replace(/'/g, "\\'");
  const proto = c.protocol || 'outline';
  return '<button class="btn ghost sm" onclick="copyLink(' + c.server_id + ', \'' + n + '\', this, \'' + proto + '\', ' + Math.round((c.limit || 0) / 1073741824) + ')">Outline</button>' +
    '<button class="btn ghost sm" onclick="event.stopPropagation();confirmGbReset(' + c.server_id + ', \'' + n + '\', this, \'' + proto + '\')">GB Reset</button>' +
    '<button class="btn ghost sm" onclick="openSubInfo(' + c.server_id + ', \'' + n + '\', \'' + proto + '\', ' + Math.round((c.limit || 0) / 1073741824) + ')">Sub-info</button>' +
    '<button class="btn ghost sm" onclick="openEditModal(' + c.server_id + ', \'' + n + '\', ' + Math.round((c.limit || 0) / 1073741824) + ', \'' + nameDateISO(c.name) + '\', \'' + proto + '\')">Edit</button>';
}
function expiringRowHtml(c) {
  // v6.1.3: bulk-renew checkbox — same row, first child of .row.
  // The selection lives in REN_SEL (server|proto|name), so a key
  // checked in its owner's section is checked in Total too.
  // v6.3.18 items 4+7: display as-is is enough, tapping the key
  // ENTERS it (goSoldKey, Back box-highlights this row via
  // data-check-*), and Show is included Gold under the Active
  // badge, same style as EXPIRED KEY — actions open under Show.
  const proto = c.protocol || 'outline';
  const checked = REN_SEL.has(renSelKey(c.server_id, proto, c.name)) ? ' checked' : '';
  const expKey = 'exp3|' + expSelKey(c.server_id, proto, c.name);
  const expOpen = EXP_OPEN.has(expKey);
  const n = esc(c.name).replace(/'/g, "\\'");
  return '<div class="card client exp-half' + frameClass(c) + (expOpen ? ' exp-open' : '') +
    '" data-check-server="' + c.server_id + '" data-check-key="' + esc(c.name) + '"><div class="row">' +
    (movedOldOf(c) ? '' :
    '<input type="checkbox" class="key-check ren-sel" data-server="' + c.server_id +
    '" data-proto="' + proto + '" data-name="' + esc(c.name) + '"' + checked +
    ' onchange="toggleRenSel(this)">') +
    '<div class="grow" style="cursor:pointer" title="Open this key" onclick="goSoldKey(' +
    c.server_id + ', \'' + n + '\', event)">' +
    '<div class="name"><span class="name-text">' + esc(c.name) + '</span></div>' +
    '<div class="muted small">' + esc(labelForServerId(c.server_id, c.server_name)) + ' • expires ' + esc(c.expiry_h) +
    ' • ' + c.days_left + ' day' + (c.days_left === 1 ? '' : 's') + ' left</div></div>' +
    '<div class="badges">' + (movedOldOf(c)
      ? movedGraceBadgeHtml(c) + onlinePillHtml(c)
      : '<span class="status ' + c.status + '">' + statusText(c.status) + '</span>' +
        newBadgeHtml(c) + fromBadgeHtml(c) +
        (VIEW_AS ? '' :
        '<button type="button" class="btn sm exp-show-btn" onclick="event.stopPropagation();toggleExpOpen(this, \'' +
        esc(expKey).replace(/'/g, "\\'") + '\')">' + (expOpen ? '▲ Hide' : '▼ Show') + '</button>')) +
    '</div></div>' +
    graceCountdownHtml(c) +
    (movedOldOf(c) || VIEW_AS || !expOpen ? ''
      : '<div class="actions">' + keyRowActions(c) + '</div>') + '</div>';
}
function lowGbRowHtml(c) {
  const proto = c.protocol || 'outline';
  return '<div class="card client' + frameClass(c) + '"><div class="row"><div class="grow">' +
    '<div class="name"><span class="name-text">' + esc(c.name) + '</span></div>' +
    '<div class="muted small">' + esc(labelForServerId(c.server_id, c.server_name)) + ' • ' + esc(c.remaining_h) + ' left of ' + esc(c.limit_h) +
    ' • exp ' + esc(c.expiry_h) + '</div></div>' +
    '<div class="badges">' + (movedOldOf(c)
      ? movedGraceBadgeHtml(c) + onlinePillHtml(c)
      : '<span class="status ' + c.status + '">' + statusText(c.status) + '</span>' +
        newBadgeHtml(c) + fromBadgeHtml(c)) + '</div></div>' +
    '<div class="bar"><i style="width:' + c.pct + '%"></i></div>' +
    graceCountdownHtml(c) +
    (movedOldOf(c) ? '' : '<div class="actions">' + keyRowActions(c) + '</div>') + '</div>';
}
function expiredRowHtml(c) {
  const reason = c.expired_reason === 'gb'
    ? 'GB used up (' + esc(c.used_h) + ' / ' + esc(c.limit_h) + ')'
    : 'expired ' + esc(c.expiry_h);
  // v6.1.2: bulk-delete checkbox — same row, first child of .row.
  // The selection lives in EXP_SEL (server|proto|name), so a key
  // checked in its owner's section is checked in Total too.
  const proto = c.protocol || 'outline';
  const checked = EXP_SEL.has(expSelKey(c.server_id, proto, c.name)) ? ' checked' : '';
  // v6.2.62 (W2, item 8): a key whose bulk delete FAILED keeps a
  // red edge and its reason on the row — it stays selected, so the
  // next Delete tap retries exactly the survivors.
  const delFail = EXP_DEL_FAILED[expSelKey(c.server_id, proto, c.name)];
  const expKey = expSelKey(c.server_id, proto, c.name);
  const expOpen = EXP_OPEN.has(expKey);
  // v6.3.18 item 6: Show is GOLD (like the server-card Show) and
  // sits under the Expired badge on the right, not bottom-left.
  // v6.3.33: tap ANYWHERE on expired card -> its server/key
  // (checkbox + Show + action buttons stopPropagation).
  return '<div class="card client exp-half' + frameClass(c) + (delFail ? ' exp-del-failed' : '') + (expOpen ? ' exp-open' : '') +
    '" style="cursor:pointer" onclick="goSoldKey(' + c.server_id + ', \'' + esc(c.name).replace(/'/g, "\\'") + '\', event)" data-check-server="' + c.server_id + '" data-check-key="' + esc(c.name) + '"><div class="row">' +
    (movedOldOf(c) ? '' :
    '<input type="checkbox" class="key-check exp-sel" data-server="' + c.server_id +
    '" data-proto="' + proto + '" data-name="' + esc(c.name) + '"' + checked +
    ' onclick="event.stopPropagation()" onchange="toggleExpSel(this)">') +
    // v6.2.15 (item 8): the expired key's NAME is tappable — it jumps
    // straight to that key (server page ?key= search highlight, same as
    // the sold-box buyer rows). The checkbox and buttons are untouched.
    '<div class="grow"><div class="name" style="cursor:pointer" title="Open this key" onclick="goSoldKey(' + c.server_id + ', \'' + esc(c.name).replace(/'/g, "\\'") + '\', event)"><span class="name-text">' + esc(c.name) + '</span></div>' +
    '<div class="muted small">' + esc(labelForServerId(c.server_id, c.server_name)) + ' • ' + reason + '</div>' +
    (delFail ? '<div class="exp-del-fail">Delete failed: ' + esc(delFail) + ' — still selected, try again</div>' : '') + '</div>' +
    '<div class="badges">' + (movedOldOf(c)
      ? movedGraceBadgeHtml(c) + onlinePillHtml(c)
      : '<span class="status expired">Expired</span>' + fromBadgeHtml(c) +
        (VIEW_AS ? '' :
        '<button type="button" class="btn sm exp-show-btn" onclick="event.stopPropagation();toggleExpOpen(this, \'' +
        esc(expKey).replace(/'/g, "\\'") + '\')">' + (expOpen ? '▲ Hide' : '▼ Show') + '</button>')) +
    '</div></div>' +
    graceCountdownHtml(c) +
    (movedOldOf(c) || VIEW_AS || !expOpen ? '' :
    '<div class="actions">' +
    '<button class="btn ghost sm" onclick="event.stopPropagation();copyLink(' + c.server_id + ', \'' + esc(c.name).replace(/'/g, "\\'") + '\', this, \'' + proto + '\', ' + Math.round((c.limit || 0) / 1073741824) + ')">Outline</button>' +
    '<button class="btn ghost sm" onclick="event.stopPropagation();confirmGbReset(' + c.server_id + ', \'' + esc(c.name).replace(/'/g, "\\'") + '\', this, \'' + proto + '\')">GB Reset</button>' +
    '<button class="btn ghost sm" onclick="event.stopPropagation();openEditModal(' + c.server_id + ', \'' + esc(c.name).replace(/'/g, "\\'") + '\', ' + Math.round((c.limit || 0) / 1073741824) + ', \'' + nameDateISO(c.name) + '\', \'' + proto + '\')">Edit</button>' +
    '<button class="btn ghost sm red" onclick="event.stopPropagation();deleteKey(' + c.server_id + ', \'' + esc(c.name).replace(/'/g, "\\'") + '\', this, \'' + proto + '\')">Delete</button>' +
    '</div>') + '</div>';
}
let EXP_OPEN = new Set();
function toggleExpOpen(btn, key) {
  if (EXP_OPEN.has(key)) EXP_OPEN.delete(key); else EXP_OPEN.add(key);
  renderServers();
}
/* v6.1.2: bulk delete in EXPIRED sections (Total Expired, MY
   SERVERS' Expired, each channel's Expired, each reseller's own
   Expired). Selection is "serverId|proto|name" — the same key checked
   in two sections is ONE selection; deleting removes it from every
   list at once (applyKeyPatch). Select all takes the section's whole
   LISTED set (capped at 100 in the payload) and expands the section
   so every selected row is visible. Deletion reuses the existing
   per-server /bulk-delete-key endpoint, grouped by server. */
let EXP_SEL = new Set();
let EXP_DEL_FAILED = {}; // v6.2.62 (W2, item 8): keys whose bulk
// delete FAILED, by the same 'serverId|proto|name' key as EXP_SEL
// -> the reason the panel gave. A failed key stays selected AND
// stays visible with its reason (expiredRowHtml renders it) —
// never silently dropped.
function expSelKey(serverId, proto, name) { return serverId + '|' + proto + '|' + name; }
function expSectionList(owner) {
  // v6.2.34 (W2, item 3): the fetched full list when cached, else
  // the slimmed preview — the bulk actions fetch first (see
  // toggleExpSelAll / deleteExpiredSelected), so this is the full
  // list by the time anything acts on it.
  return secRows(owner, 'expired');
}
function expSelBarHtml(owner, list, total) {
  const n = list.filter(c => EXP_SEL.has(expSelKey(c.server_id, c.protocol || 'outline', c.name))).length;
  const allChecked = list.length > 0 && n === list.length;
  return '<div class="sel-bar exp-sel-bar" data-owner="' + esc(owner) + '">' +
    '<label class="sel-all"><input type="checkbox"' + (allChecked ? ' checked' : '') +
    ' onchange="toggleExpSelAll(\'' + esc(owner) + '\', this.checked)"> <span>Select all (' + (total || list.length) + ')</span></label>' +
    '<button class="btn danger sm" style="display:' + (n ? '' : 'none') + '" onclick="deleteExpiredSelected(\'' + esc(owner) + '\', this)">Delete selected (' + n + ')</button></div>';
}
function toggleExpSel(cb) {
  const k = expSelKey(cb.dataset.server, cb.dataset.proto, cb.dataset.name);
  if (cb.checked) EXP_SEL.add(k); else { EXP_SEL.delete(k); delete EXP_DEL_FAILED[k]; }
  updateExpSelBars();
}
async function toggleExpSelAll(owner, checked) {
  // v6.2.34 (W2, item 3): "Select all" means ALL keys — fetch the
  // full list FIRST, then select from it (never just the preview 5).
  await ensureFullSecList(owner, 'expired');
  const list = expSectionList(owner);
  // selecting all also expands the section, so every selected row is
  // visible (the preview shows only 5).
  SEC_ALL.add(secKey(owner, 'expired'));
  list.forEach(c => {
    const k = expSelKey(c.server_id, c.protocol || 'outline', c.name);
    if (checked) EXP_SEL.add(k); else { EXP_SEL.delete(k); delete EXP_DEL_FAILED[k]; }
  });
  // v6.3.13 item 3: in-place only — full re-render of 45+ cards
  // was the hang. Expand preview via class, tick boxes directly.
  document.querySelectorAll('.owner-sec-list[data-which="expired"]')
    .forEach(div => div.classList.add('sec-all'));
  updateExpSelBars();
}
function updateExpSelBars() {
  // in-place refresh of every expired-section bar (no full re-render):
  // Select-all checkbox state, Delete button visibility + count — and
  // every expired-row checkbox, so a key checked in Total is checked
  // in its owner's section too (same EXP_SEL entry).
  document.querySelectorAll('.exp-sel').forEach(cb => {
    cb.checked = EXP_SEL.has(expSelKey(cb.dataset.server, cb.dataset.proto, cb.dataset.name));
  });
  document.querySelectorAll('.owner-sec-list[data-which="expired"]').forEach(div => {
    const owner = div.dataset.owner;
    const list = expSectionList(owner);
    const n = list.filter(c => EXP_SEL.has(expSelKey(c.server_id, c.protocol || 'outline', c.name))).length;
    const bar = div.querySelector('.exp-sel-bar');
    if (!bar) return;
    const cb = bar.querySelector('input[type="checkbox"]');
    if (cb) cb.checked = list.length > 0 && n === list.length;
    const btn = bar.querySelector('button');
    if (btn) {
      btn.style.display = n ? '' : 'none';
      btn.textContent = 'Delete selected (' + n + ')';
    }
  });
}
async function deleteExpiredSelected(owner, btn) {
  // v6.2.34 (W2, item 3): fetch the full list FIRST — the delete set
  // is every selected key, never just the preview rows.
  await ensureFullSecList(owner, 'expired');
  const list = expSectionList(owner);
  const items = list.filter(c => EXP_SEL.has(expSelKey(c.server_id, c.protocol || 'outline', c.name)));
  if (!items.length) return;
  const byServer = {};
  items.forEach(c => {
    (byServer[c.server_id] = byServer[c.server_id] || []).push(
      {name: c.name, protocol: c.protocol || 'outline'});
  });
  // two-click confirm showing the count — never delete without it
  // (same pattern as the server-page bulk delete).
  armOrRun('exp-del:' + owner + ':' + items.length, btn, 'Delete ' + items.length + '?', async () => {
    let deleted = 0; const failed = [];
    // v6.2.62 (W2, item 8): the 100-items-per-request cap is kept —
    // a server with more than 100 selected keys is deleted in
    // chunks of 100, never in one oversized request.
    const chunk = (arr, n) => { const out = []; for (let i = 0; i < arr.length; i += n) out.push(arr.slice(i, i + n)); return out; };
    const confirmed = []; // {serverId, name, proto} — verified gone
    toast('Deleting ' + items.length + ' keys…');
    for (const serverId of Object.keys(byServer)) {
      for (const part of chunk(byServer[serverId], 100)) {
        try {
          const j = await api('/api/server/' + serverId + '/bulk-delete-key', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({items: part})});
          (j.deleted || []).forEach(name => {
            const proto = (part.find(i => i.name === name) || {}).protocol || 'outline';
            confirmed.push({serverId: parseInt(serverId, 10), name, proto});
            deleted++;
          });
          (j.failed || []).forEach(f => failed.push({
            serverId: parseInt(serverId, 10),
            name: f.name, error: f.error || 'delete failed'}));
        } catch (e) {
          // whole-server failure (panel down / 502): every key in
          // this chunk failed, and the reason rides along — never a
          // bare count.
          part.forEach(i => failed.push({
            serverId: parseInt(serverId, 10),
            name: i.name, error: e.message || 'server error'}));
        }
      }
    }
    // v6.2.62 (W2, item 8): VERIFY the delete actually took — the
    // backend already re-checks the panel per key, but the list
    // below is the second witness: any name the bulk call claimed
    // deleted that is STILL on the server's live list is a
    // survivor, not a delete. Survivors go back to `failed` (with
    // the reason) and stay selected + visibly marked; only
    // confirmed-gone keys leave the list. A failed re-check fetch
    // trusts the backend's own verification and invents no failure.
    for (const serverId of []) { // v6.3.13: backend verifies; extra full clients fetch per server was the hang
      const mine = confirmed.filter(x => x.serverId === parseInt(serverId, 10));
      if (!mine.length) continue;
      let live = null;
      try {
        const j = await api('/api/server/' + serverId + '/clients');
        live = new Set((j.clients || []).map(c => c.name));
      } catch (e) { live = null; }
      if (!live) continue;
      mine.slice().forEach(x => {
        if (live.has(x.name)) {
          deleted--;
          const ix = confirmed.indexOf(x);
          if (ix >= 0) confirmed.splice(ix, 1);
          failed.push({serverId: x.serverId, name: x.name,
            error: 'still on server after delete'});
        }
      });
    }
    confirmed.forEach(x => {
      EXP_SEL.delete(expSelKey(x.serverId, x.proto, x.name));
      applyKeyPatch(x.serverId, x.name, {remove: true}, true);
    });
    failed.forEach(f => {
      // the failed key's protocol may be vless/both — mark it under
      // every protocol spelling so the mark shows whichever row the
      // list renders (applyKeyPatch clears all three on a later
      // successful delete).
      ['outline', 'vless', 'both'].forEach(p => {
        EXP_DEL_FAILED[expSelKey(f.serverId, p, f.name)] = f.error;
      });
    });
    // one re-render for the whole batch (applyKeyPatch was deferred)
    renderServers();
    updateExpSelBars();
    // v6.2.62 (W2, item 8): a failure names the exact key AND the
    // reason (first 3 in the toast; every failure also stays marked
    // on its row, so nothing is lost when the toast fades).
    toast('Deleted ' + deleted + ' expired keys' + (failed.length
      ? ' • Failed: ' + failed.slice(0, 3).map(f => f.name + ' — ' + f.error).join('; ') +
        (failed.length > 3 ? ' • +' + (failed.length - 3) + ' more' : '')
      : ''));
  });
}
/* v6.1.3: bulk renew in EXPIRING sections (Total Expiring, MY
   SERVERS' Expiring, each channel's Expiring, each reseller's own
   Expiring). Same selection model as the expired-section bulk delete:
   "serverId|proto|name" in REN_SEL, shared across sections; Select
   all takes the section's whole LISTED set (capped at 100) and
   expands the section so every selected row is visible. v6.1.14:
   the month picker is gone (user: remove the +1M/+2M/+3M dropdown)
   so bulk renew always adds 1 month; the two-click confirm shows
   the count AND the months. Renewal reuses the existing per-server
   /bulk-renew-key endpoint, grouped by server. Only expiring keys
   get this — expired / low-GB keys never do. */
let REN_SEL = new Set();
function renSelKey(serverId, proto, name) { return serverId + '|' + proto + '|' + name; }
function expiringSectionList(owner) {
  // v6.2.34 (W2, item 3): the fetched full list when cached, else
  // the slimmed preview — the bulk actions fetch first (see
  // toggleRenSelAll / renewExpiringSelected), so this is the full
  // list by the time anything acts on it.
  return secRows(owner, 'exp3');
}
function renSelBarHtml(owner, list, total) {
  const n = list.filter(c => REN_SEL.has(renSelKey(c.server_id, c.protocol || 'outline', c.name))).length;
  const allChecked = list.length > 0 && n === list.length;
  return '<div class="sel-bar ren-sel-bar" data-owner="' + esc(owner) + '">' +
    '<label class="sel-all"><input type="checkbox"' + (allChecked ? ' checked' : '') +
    ' onchange="toggleRenSelAll(\'' + esc(owner) + '\', this.checked)"> <span>Select all (' + (total || list.length) + ')</span></label>' +
    '<button class="btn sm" style="display:' + (n ? '' : 'none') + '" onclick="renewExpiringSelected(\'' + esc(owner) + '\', this)">Renew selected (' + n + ')</button></div>';
}
function toggleRenSel(cb) {
  const k = renSelKey(cb.dataset.server, cb.dataset.proto, cb.dataset.name);
  if (cb.checked) REN_SEL.add(k); else REN_SEL.delete(k);
  updateRenSelBars();
}
async function toggleRenSelAll(owner, checked) {
  // v6.2.34 (W2, item 3): "Select all" means ALL keys — fetch the
  // full list FIRST, then select from it (never just the preview 5).
  await ensureFullSecList(owner, 'exp3');
  const list = expiringSectionList(owner);
  // selecting all also expands the section, so every selected row is
  // visible (the preview shows only 5).
  SEC_ALL.add(secKey(owner, 'exp3'));
  list.forEach(c => {
    const k = renSelKey(c.server_id, c.protocol || 'outline', c.name);
    if (checked) REN_SEL.add(k); else REN_SEL.delete(k);
  });
  renderServers();
  updateRenSelBars();
}
function updateRenSelBars() {
  // in-place refresh of every expiring-section bar (no full re-render):
  // Select-all checkbox state, Renew button visibility + count — and
  // every expiring-row checkbox, so a key checked in Total is checked
  // in its owner's section too (same REN_SEL entry).
  document.querySelectorAll('.ren-sel').forEach(cb => {
    cb.checked = REN_SEL.has(renSelKey(cb.dataset.server, cb.dataset.proto, cb.dataset.name));
  });
  document.querySelectorAll('.owner-sec-list[data-which="exp3"]').forEach(div => {
    const owner = div.dataset.owner;
    const list = expiringSectionList(owner);
    const n = list.filter(c => REN_SEL.has(renSelKey(c.server_id, c.protocol || 'outline', c.name))).length;
    const bar = div.querySelector('.ren-sel-bar');
    if (!bar) return;
    const cb = bar.querySelector('input[type="checkbox"]');
    if (cb) cb.checked = list.length > 0 && n === list.length;
    const btn = bar.querySelector('button');
    if (btn) {
      btn.style.display = n ? '' : 'none';
      btn.textContent = 'Renew selected (' + n + ')';
    }
  });
}
async function renewExpiringSelected(owner, btn) {
  // v6.2.34 (W2, item 3): fetch the full list FIRST — the renew set
  // is every selected key, never just the preview rows.
  await ensureFullSecList(owner, 'exp3');
  const list = expiringSectionList(owner);
  const items = list.filter(c => REN_SEL.has(renSelKey(c.server_id, c.protocol || 'outline', c.name)));
  if (!items.length) return;
  const months = 1; // v6.1.14: month picker removed — bulk renew is always +1M.
  const byServer = {};
  items.forEach(c => {
    (byServer[c.server_id] = byServer[c.server_id] || []).push(
      {name: c.name, protocol: c.protocol || 'outline'});
  });
  // two-click confirm showing the count AND the months — never renew
  // without it (same pattern as the server-page bulk delete).
  armOrRun('exp-ren:' + owner + ':' + items.length + ':' + months, btn,
    'Renew ' + items.length + ' keys +' + months + 'M?', async () => {
    let renewed = 0; const failed = [];
    for (const serverId of Object.keys(byServer)) {
      try {
        const j = await api('/api/server/' + serverId + '/bulk-renew-key', {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({items: byServer[serverId], months})});
        (j.renewed || []).forEach(r => {
          const proto = (byServer[serverId].find(i => i.name === r.old_name) || {}).protocol || 'outline';
          REN_SEL.delete(renSelKey(serverId, proto, r.old_name));
          // the key is RENAMED to the new date and its expiry moves
          // out of the 3-day window, so applyKeyPatch drops the row
          // from the expiring lists and decrements the totals.
          applyKeyPatch(parseInt(serverId, 10), r.old_name,
            {name: r.name, expiry: r.expiry, expiry_h: r.expiry_h,
             limit: (r.gb || 0) * 1073741824, is_new: true}, true);
          renewed++;
        });
        (j.failed || []).forEach(f => failed.push(f.name));
      } catch (e) { byServer[serverId].forEach(i => failed.push(i.name)); }
    }
    // one re-render for the whole batch (applyKeyPatch was deferred)
    renderServers();
    updateRenSelBars();
    toast('Renewed ' + renewed + ' keys +' + months + 'M' + (failed.length ? ' • ' + failed.length + ' failed' : ''));
  });
}
function exportServerKeys() {
  // v6.1.3: CSV backup of ALL keys on this server — a plain GET
  // download (the endpoint enforces ownership server-side).
  window.location.href = '/api/server/' + SERVER_ID + '/export';
}
let LAST_SEARCH = [];
let SEARCH_PENDING = false; // v6.2.85: live pass still running
function renderSearchResults() {
  const el = document.getElementById('search-results');
  if (!LAST_SEARCH.length) {
    el.innerHTML = SEARCH_PENDING
      ? '<div class="spin">Searching all servers…</div>' : '';
    return;
  }
  el.innerHTML = pagerSlice('search', LAST_SEARCH).rows.map(c => {
      const n = esc(c.name).replace(/'/g, "\\'");
      const proto = c.protocol || 'outline';
      return '<div class="card client' + frameClass(c) + '" data-server="' + c.server_id + '" data-name="' + esc(c.name) +
      // v6.2.5 (item 2, v6.2.29 W3 item 1): the key rides along
      // in ?key=, so the server page shows it as a solid Violet
      // card in its original place.
      '" onclick="openServerFromSearch(' + c.server_id + ', \'' + n + '\')">' +
      '<div class="row"><div class="grow"><div class="name"><span class="name-text">' + esc(c.name) + '</span></div>' +
      '<div class="muted small">' + esc(labelForServerId(c.server_id, c.server_name)) + ' • ' + esc(c.used_h) + ' / ' + esc(c.limit_h) +
      ' • exp ' + esc(c.expiry_h) + '</div></div>' +
      // v6.2.7: the three pills stack vertically in ONE tidy column
      // (Active / Online / protocol) — the old layout had the Outline
      // copy button sitting beside the two pills, scattered. The
      // protocol pill IS the copy button (same copyLink + stopPropagation
      // as before, so a tap copies and never navigates); its label is
      // the key's real protocol (a VLESS-only key used to say "Outline").
      // Compact sizing (see style.css .badges.compact) keeps the stack
      // inside the row height the name + 2-line meta already sets, so
      // the card does NOT grow.
      '<div class="badges compact">' + (movedOldOf(c)
        ? movedGraceBadgeHtml(c) + onlinePillHtml(c) + '</div></div>' + graceCountdownHtml(c) + '</div>'
        : '<span class="status ' + c.status + '">' + statusText(c.status) + '</span>' +
      onlinePillHtml(c) + newBadgeHtml(c) + fromBadgeHtml(c) +
      // v6.2.8: the protocol pill is a solid box too — Outline blue,
      // VLESS purple (pill-proto-outline / pill-proto-vless).
      '<button class="pill-proto ' + (proto === 'vless' ? 'pill-proto-vless' : 'pill-proto-outline') + '" onclick="event.stopPropagation();copyLink(' + c.server_id + ', \'' + n + '\', this, \'' + proto + '\', ' + Math.round((c.limit || 0) / 1073741824) + ')">' + (proto === 'vless' ? 'VLESS' : 'Outline') + '</button></div></div></div>');
    }).join('') +
    // v6.2.85: cached hits are on screen while the live pass
    // finishes — say so, never present a partial list as final.
    pagerHtml('search', LAST_SEARCH.length) +
    (SEARCH_PENDING
      ? '<div class="spin">Searching all servers…</div>' : '');
  fitKeyNames(el); // v6.2.12: key names shrink to fit, never "…"
}
/* v6.2.28 (W2, item 2): one-shot skip for the debounced echo of an
   auto-paste removed v6.3.41. */
let AUTO_SEARCH_SKIP = null;
let SEARCH_SEQ = 0;
async function globalSearch() {
  const q = document.getElementById('q').value.trim();
  // v6.2.28 (W2, item 2): the auto-paste already searched this exact
  // query immediately — the debounced input event it dispatched must
  // not run the same search a second time (spinner flash + a wasted
  // full scan). Any other query clears the skip, so manual typing is
  // never affected.
  if (AUTO_SEARCH_SKIP !== null) {
    if (q === AUTO_SEARCH_SKIP) { AUTO_SEARCH_SKIP = null; return; }
    AUTO_SEARCH_SKIP = null;
  }
  const el = document.getElementById('search-results');
  if (q.length < 2) {
    SEARCH_SEQ++; SEARCH_PENDING = false;
    LAST_SEARCH = []; el.innerHTML = ''; return;
  }
  // v6.2.85: instant search — known-data hits (?cached=1, warmed
  // by the dashboard scan / server pages) paint at once; the live
  // scan streams in behind and replaces them with the identical
  // complete result. Sequence guard: a stale answer for an older
  // query never overwrites a newer one.
  const seq = ++SEARCH_SEQ;
  PAGER['search'] = 1;
  SEARCH_PENDING = true;
  let liveDone = false;
  el.innerHTML = '<div class="spin">Searching all servers…</div>';
  api('/api/search?cached=1&q=' + encodeURIComponent(q)).then(j => {
    if (seq !== SEARCH_SEQ || liveDone) return;
    if (j.results && j.results.length) {
      LAST_SEARCH = j.results;
      renderSearchResults();
    }
  }).catch(() => {});
  try {
    const j = await api('/api/search?q=' + encodeURIComponent(q));
    if (seq !== SEARCH_SEQ) return;
    liveDone = true; SEARCH_PENDING = false;
    if (!j.results.length) { LAST_SEARCH = []; el.innerHTML = '<div class="empty">No key found for “' + esc(q) + '” on any server.</div>'; return; }
    LAST_SEARCH = j.results;
    renderSearchResults();
  } catch (e) {
    if (seq !== SEARCH_SEQ) return;
    liveDone = true; SEARCH_PENDING = false;
    if (LAST_SEARCH.length) renderSearchResults();
    else el.innerHTML = '<div class="error">Search failed: ' + esc(e.message) + '</div>';
  }
}

/* ---------------- server page ---------------- */
/* v6.2.25 (item b): sort is Newest / Expiry / Usage ONLY (Name is
   gone) and there is NO filter row any more — the list is always
   All. FILTER_BY stays 'all' internally so nothing else has to
   change; the filter branches in filteredClients are removed. */
let SORT_BY = 'newest'; // v4: newest keys first (was expiry)
let FILTER_BY = 'all';
let EXP_ONLY = false; // v6.3.17 item 10: Exp Keys filter (not sort)
const PAGE_SIZE = 20;
let SHOWN = PAGE_SIZE;
/* v6.2.5 (item 2), v6.2.29 (W3, item 1): a key reached from the
   magnifier search is shown as a whole solid Violet card IN ITS
   ORIGINAL sort position — HIGHLIGHT_NAME is the key,
   HIGHLIGHT_SCROLLED keeps the scroll one-time. Any filter,
   sort or list change clears it. */
let HIGHLIGHT_NAME = null;
let HIGHLIGHT_SCROLLED = false;
function clearHighlight() { HIGHLIGHT_NAME = null; HIGHLIGHT_SCROLLED = false; }
/* v6.2.5 (item 1): a just-created key must be the first row — force
   the list back to Newest / All and clear the find box, and sync the
   chips the template renders (they always start on Newest / All, but
   the module-level sort var used to survive a tab swap). */
function resetListToNewest() {
  SORT_BY = 'newest';
  FILTER_BY = 'all';
  SHOWN = PAGE_SIZE;
  PAGER['clients'] = 1;
  clearHighlight();
  PASTED_MATCH = null; // v6.2.25 (item i): drop any pasted-link match
  EXP_ONLY = false; // v6.3.17: new key -> full list again
  document.querySelectorAll('#sort-chips .chip-btn').forEach(x => x.classList.toggle('sel', x.dataset.sort === 'newest'));
}
/* v4 SPEED: after a key action, update ONLY that key's row from the
   action's own response — no full /clients re-fetch, no health re-check
   of all 12 servers, no spinner. The list is then quietly re-synced
   with the panel in the background a couple of seconds later. */
let QUIET_SYNC_TIMER = null;
function scheduleQuietSync(serverId) {
  if (QUIET_SYNC_TIMER) clearTimeout(QUIET_SYNC_TIMER);
  QUIET_SYNC_TIMER = setTimeout(() => silentReloadServer(serverId), 2500);
}
/* v4: an action starting cancels any pending quiet sync, so no background
   fetch can land in the middle of it (see the race note in
   silentReloadServer). The action schedules a fresh sync when it succeeds. */
function clearQuietSync() {
  if (QUIET_SYNC_TIMER) { clearTimeout(QUIET_SYNC_TIMER); QUIET_SYNC_TIMER = null; }
}
async function silentReloadServer(serverId) {
  // No spinner, no error box: a failed background sync just leaves the
  // (already correct) local rows in place.
  // v4 race fix: never reload while an action modal is open — a background
  // fetch that lands mid-rename sees the NEW name with created_at=0 (the
  // panel_keys row is moved only when the rename request finishes), and
  // overwriting the list with that snapshot drops the NEW badge and makes
  // the follow-up patch miss (it looks the key up by its OLD name).
  // The action's own scheduleQuietSync refreshes after it completes.
  if (document.querySelector('.modal.open')) return;
  try {
    if (document.getElementById('client-list') && serverId === SERVER_ID) {
      const seqAtFetch = CLIENTS_MUTATION_SEQ;
      const j = await api('/api/server/' + serverId + '/clients');
      // v4: a modal may have opened while this fetch was in flight — a
      // snapshot taken mid-rename is stale, so drop it; the action's own
      // quiet sync refreshes once it finishes.
      if (document.querySelector('.modal.open')) return;
      // v6.2.85: a mutation landed mid-fetch — this snapshot
      // predates it; drop it, the mutation's quiet sync refreshes.
      if (!applyLiveClients(j, seqAtFetch)) return;
      renderClients();
      renderServerUsage(); // v6.2.52 (item 7)
      // v6.1.5: the list is MERGED, so one re-fetch covers both
      // protocols — no separate VLESS sync any more.
    } else if (document.getElementById('server-list')) {
      refreshDashboardQuiet();
    }
  } catch (e) { /* ignore — local rows already show the result */ }
}
function applyKeyPatch(serverId, oldName, patch, skipRender) {
  CLIENTS_MUTATION_SEQ++; // v6.2.85: in-flight live fetches go stale
  // patch: {name?, expiry?, expiry_h?, gb?, limit?, used?, enable?, status?, created_at?, channel?, remove?}
  // v6.2.62 (W2, item 8): a removed key drops any bulk-delete
  // failure mark it carried, under every protocol spelling.
  if (patch.remove && typeof EXP_DEL_FAILED !== 'undefined') {
    ['outline', 'vless', 'both'].forEach(p => delete EXP_DEL_FAILED[serverId + '|' + p + '|' + oldName]);
  }
  // skipRender (v6.1.2): the expired-section bulk delete patches many
  // keys at once and re-renders once itself — per-key re-renders would
  // rebuild the whole dashboard list for every deleted key.
  const now = Date.now() / 1000;
  if (typeof ALL_CLIENTS !== 'undefined' && document.getElementById('client-list')) {
    if (patch.remove) {
      ALL_CLIENTS = ALL_CLIENTS.filter(c => c.name !== oldName);
      // v6.2.24 (item 2): a deleted key's expanded state dies
      // with it, so a later key with the same name starts collapsed.
      EXPANDED_CARDS.forEach(k => {
        if (k.startsWith(serverId + '|') && k.endsWith('|' + oldName))
          EXPANDED_CARDS.delete(k);
      });
    } else {
      // v4: match the OLD name first; if the list was already refreshed to
      // the NEW name (rename landed before this patch), update that row
      // instead of silently doing nothing.
      const c = ALL_CLIENTS.find(x => x.name === oldName) ||
        (patch.name ? ALL_CLIENTS.find(x => x.name === patch.name) : undefined);
      if (c) {
        if (patch.name) c.name = patch.name;
        if (patch.expiry != null) { c.expiry = patch.expiry; c.expiry_h = patch.expiry_h || c.expiry_h; }
        if (patch.limit != null) { c.limit = patch.limit; c.limit_h = fmtGB1(patch.limit); c.pct = c.limit ? Math.min(100, Math.round(c.used * 100 / c.limit)) : 0; }
        if (patch.used != null) { c.used = patch.used; c.used_h = fmtGB1(patch.used); c.pct = c.limit ? Math.min(100, Math.round(c.used * 100 / c.limit)) : 0; }
        if (patch.enable != null) c.enable = patch.enable;
        if (patch.status) c.status = patch.status;
        if (patch.created_at != null) c.created_at = patch.created_at;
        // v6.2.59 (item 1): a channel change re-renders the TG/VB
        // pill on the key card at once.
        if (patch.channel != null) c.channel = patch.channel;
        // v6.2.18 (item 1): a renewal lights the New badge at once.
        if (patch.is_new != null) c.is_new = patch.is_new;
      }
    }
    renderClients();
  }
  // v6.1.5: the patch applies to the MERGED row in ALL_CLIENTS
  // above — there is no separate VLESS list any more.
  // dashboard key-overview rows use the same actions: keep them in sync.
  // A patch can move a key OUT of a list (renewed / edited / swapped),
  // never into one — the quiet overview re-fetch corrects any drift.
  if (document.getElementById('server-list') && OVERVIEW_LOADED) {
    const patchOne = (arr) => {
      if (patch.remove) return arr.filter(c => !(c.server_id === serverId && c.name === oldName));
      const c = arr.find(x => x.server_id === serverId && x.name === oldName);
      if (c) {
        if (patch.name) c.name = patch.name;
        if (patch.expiry != null) { c.expiry = patch.expiry; c.expiry_h = patch.expiry_h || c.expiry_h; }
        if (patch.limit != null) { c.limit = patch.limit; c.limit_h = fmtGB1(patch.limit); c.pct = c.limit ? Math.min(100, Math.round(c.used * 100 / c.limit)) : 0; }
        if (patch.used != null) { c.used = patch.used; c.used_h = fmtGB1(patch.used); c.pct = c.limit ? Math.min(100, Math.round(c.used * 100 / c.limit)) : 0; }
        if (patch.enable != null) c.enable = patch.enable;
        if (patch.status) c.status = patch.status;
        // v6.2.18 (item 1): a renewal lights the New badge at once.
        if (patch.is_new != null) c.is_new = patch.is_new;
      }
      return arr;
    };
    const isExpired = (c) => (c.expiry && c.expiry <= now) || (c.limit && c.used >= c.limit);
    // one bucket's three lists: apply the patch, drop rows that no
    // longer belong, and decrement that bucket's TRUE totals by the
    // same counts. Returns [d3, dL, dX] (rows lost per list).
    const patchLists = (o) => {
      const n3 = o.expiring.length, nL = o.low_gb.length, nX = o.expired.length;
      o.expiring = patchOne(o.expiring).filter(c => c.expiry && c.expiry - now <= 3 * 86400 && !isExpired(c));
      o.low_gb = patchOne(o.low_gb).filter(c => c.limit && c.limit - c.used > 0 &&
        c.limit - c.used <= 10 * 1073741824 && !isExpired(c));
      o.expired = patchOne(o.expired).filter(isExpired);
      const d = [n3 - o.expiring.length, nL - o.low_gb.length, nX - o.expired.length];
      if (o.totals) {
        o.totals.expiring_3d = Math.max(0, (o.totals.expiring_3d || 0) - d[0]);
        o.totals.low_gb = Math.max(0, (o.totals.low_gb || 0) - d[1]);
        o.totals.expired = Math.max(0, (o.totals.expired || 0) - d[2]);
      }
      return d;
    };
    let d3 = 0, dL = 0, dX = 0;
    // v6.2.34 (fix): whether THIS key is in an expiring list NOW,
    // captured before patchLists runs — the note only moves when
    // the patched key itself leaves the expiring list.
    const _patchWasExp = OV_EXP_BY_SERVER && Object.values(OV_BY_OWNER).some(o =>
      (o.expiring || []).some(c => c.server_id === serverId && c.name === oldName));
    Object.values(OV_BY_OWNER).forEach(o => {
      const d = patchLists(o);
      d3 += d[0]; dL += d[1]; dX += d[2];
    });
    // v6.1.2: the TOTAL aggregate lists are the merged per-owner lists
    // — patch them the same way so the Total sections stay in sync
    // (their totals decrement by the same rows removed there).
    if (OV_TOTAL) patchLists(OV_TOTAL);
    if (OV_STATS) {
      OV_STATS.expiring_3d = Math.max(0, (OV_STATS.expiring_3d || 0) - d3);
      OV_STATS.low_gb = Math.max(0, (OV_STATS.low_gb || 0) - dL);
      OV_STATS.expired = Math.max(0, (OV_STATS.expired || 0) - dX);
      const setStat = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
      setStat('stat-expiring3', OV_STATS.expiring_3d);
      setStat('stat-expired', OV_STATS.expired);
    }
    // v6.2.34 (fix): with a map in hand, never re-count from the
    // slimmed preview rows — that would drop the note back to the
    // preview counts. The patch touches at most one key, so the
    // note only moves when THAT key leaves the expiring list (a
    // renewal / delete / swap); a rename keeps it (the row stays,
    // under its new name). Without a map, the row count is the
    // fallback, as before. (A key expiring but outside the 5-row
    // preview stays counted until the next overview refresh —
    // the quiet re-fetch corrects that drift, as elsewhere.)
    if (OV_EXP_BY_SERVER) {
      const _afterName = patch.name || oldName;
      const _isExp = Object.values(OV_BY_OWNER).some(o =>
        (o.expiring || []).some(c => c.server_id === serverId && c.name === _afterName));
      if (_patchWasExp && !_isExp) {
        EXP_COUNTS[serverId] = Math.max(0, (EXP_COUNTS[serverId] || 0) - 1);
      }
    } else {
      EXP_COUNTS = expCountsFromRows();
    }
    if (!skipRender) renderServers();
  }
}
/* v6.1.6: per-user presets — the SERVER OWNER's tiers
   (months + GB + price), per protocol. The Add Key / Bulk Create
   month buttons are rendered from here; the static buttons in
   server.html are only the pre-JS fallback. v6.2.45: an admin on a
   reseller's server loads THAT owner's tiers (via the admin-only
   /api/users/<owner>/presets), so the buttons show — and send — the
   reseller's GB/price, not the admin's. On your own server the
   /api/presets path is unchanged. */
let MY_PRESETS = null;
async function loadMyPresets() {
  try {
    const owner = (typeof SERVER_OWNER !== 'undefined' && SERVER_OWNER)
      ? SERVER_OWNER : null;
    const url = (IS_ADMIN && owner && owner !== BODY_USER)
      ? '/api/users/' + encodeURIComponent(owner) + '/presets'
      : '/api/presets';
    const j = await api(url);
    MY_PRESETS = j.presets;
  } catch (e) { MY_PRESETS = null; }
  renderPresetButtons('add-months', currentAddProto());
  renderPresetButtons('bulk-months', currentBulkProto());
}
function fmtKs(n) { return Number(n).toLocaleString('en-US') + ' Ks'; }
function renderPresetButtons(id, protocol) {
  const el = document.getElementById(id);
  if (!el || !MY_PRESETS) return;
  if (protocol === 'both') protocol = 'outline';
  const tiers = MY_PRESETS[protocol] || [];
  if (!tiers.length) return;
  el.innerHTML = tiers.map(t =>
    '<button type="button" data-m="' + t.months + '" data-gb="' + t.gb + '">' +
    t.months + 'M • ' + t.gb + ' GB • ' + fmtKs(t.price) + '</button>').join('');
  el.querySelectorAll('button').forEach(b => b.addEventListener('click', () => {
    el.querySelectorAll('button').forEach(x => x.classList.remove('sel'));
    b.classList.add('sel');
    // v6.2.58 (item 7): a picked tier is the tier to re-light.
    presetRemember(id);
  }));
  el.querySelector('button').classList.add('sel');
  presetRemember(id);
}
function currentAddProto() {
  const b = document.querySelector('#add-proto .sel');
  return b ? b.dataset.p : 'outline';
}
function currentBulkProto() {
  const b = document.querySelector('#bulk-proto .sel');
  return b ? b.dataset.p : 'outline';
}
function selectedTier(containerId) {
  const b = document.querySelector('#' + containerId + ' button.sel');
  return b ? {months: parseInt(b.dataset.m, 10),
              gb: parseFloat(b.dataset.gb)} : null;
}
/* v6.2.58 (item 6): the custom expiry date is typed DAY-FIRST
   (dd / mm / yyyy) — the native date picker renders mm/dd/yyyy
   in this Chromium, so the field is a text input and the date is
   parsed here. parseDMY returns 'YYYY-MM-DD' or '' (invalid);
   isoToDMY is the reverse, for pre-filling the Edit dialog from
   the key name's date. */
function dmyParts(v) {
  let parts = (v || '').split(/\D+/).filter(Boolean);
  if (parts.length === 1 && parts[0].length > 2) {
    const s = parts[0];
    parts = [s.slice(0, 2), s.slice(2, 4), s.slice(4, 8)].filter(Boolean);
  }
  return parts.slice(0, 3).map((p, i) => p.slice(0, i < 2 ? 2 : 4));
}
function parseDMY(s) {
  const parts = dmyParts(s);
  if (parts.length !== 3 || parts[2].length !== 4) return '';
  const d = parseInt(parts[0], 10), m = parseInt(parts[1], 10),
        y = parseInt(parts[2], 10);
  if (!d || !m || !y || m < 1 || m > 12 || d < 1 || d > 31) return '';
  const dt = new Date(y, m - 1, d);
  if (dt.getFullYear() !== y || dt.getMonth() !== m - 1 ||
      dt.getDate() !== d) return '';
  return y + '-' + String(m).padStart(2, '0') + '-' +
         String(d).padStart(2, '0');
}
function isoToDMY(iso) {
  const m = (iso || '').match(/^(\d{4})-(\d{2})-(\d{2})$/);
  if (!m) return '';
  return m[3] + ' / ' + m[2] + ' / ' + m[1];
}
// v6.2.58 (item 6): while the user types digits, group them as
// "DD / MM / YYYY" (slashes they type themselves are kept).
function formatDMYInput(el) {
  if (!el) return;
  const next = dmyParts(el.value).join(' / ');
  if (next !== el.value) el.value = next;
}
function bindDMYInput(el) {
  if (!el) return;
  el.addEventListener('input', () => formatDMYInput(el));
}
/* v6.2.59 (item 3): the calendar is BACK, day-first. A native
   <input type="date"> follows the phone/browser locale and showed
   month-first (that is why v6.2.58 replaced it with a typed box),
   so this is a small custom popup: a plain month grid, the header
   and the filled value always DD / MM / YYYY. Picking a day fills
   the text field ("dd / mm / yyyy") and fires input + change on
   it, so the typed-date path (parseDMY) and the preset-green-off
   wiring (bindPresetCustomFields) see exactly what typing would.
   The time field stays a native <input type="time"> (HH:MM — no
   locale order to get wrong). */
const CAL_MONTHS = ['January', 'February', 'March', 'April', 'May',
  'June', 'July', 'August', 'September', 'October', 'November',
  'December'];
const CAL_DOW = ['Su', 'Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa'];
let CAL_POP = null, CAL_INPUT = null, CAL_VIEW = null,
    CAL_OUTSIDE_BOUND = false;
function calEnsureStyles() {
  if (document.getElementById('cal-pop-css')) return;
  const st = document.createElement('style');
  st.id = 'cal-pop-css';
  st.textContent = [
    '.cal-wrap{position:relative;display:flex;gap:8px}',
    '.cal-wrap>input{flex:1;min-width:0}',
    // v6.2.61 (item 4): the 📅 button is gone — no .cal-btn rule
    // any more; the date field is full width inside the wrap.
    '.cal-pop{position:absolute;top:calc(100% + 6px);left:0;z-index:80;width:308px;max-width:100%;background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:12px;box-shadow:0 10px 28px rgba(0,0,0,.45);box-sizing:border-box}',
    '.cal-head{display:flex;align-items:center;justify-content:space-between;margin-bottom:6px}',
    '.cal-head b{font-size:15px;color:var(--text)}',
    '.cal-nav{background:var(--surface2);border:1px solid var(--border);color:var(--text);border-radius:8px;width:32px;height:32px;font-size:16px;line-height:1;cursor:pointer}',
    '.cal-grid{display:grid;grid-template-columns:repeat(7,1fr);gap:2px}',
    '.cal-dow{font-size:11px;color:var(--muted);text-align:center;padding:4px 0;font-weight:700}',
    '.cal-day{background:transparent;border:1px solid transparent;color:var(--text);border-radius:8px;height:36px;font-size:14px;cursor:pointer;padding:0}',
    '.cal-day.today{border-color:var(--emerald)}',
    '.cal-day.sel{background:var(--emerald);color:#052e12;font-weight:700;border-color:var(--emerald)}',
  ].join('\n');
  document.head.appendChild(st);
}
function calMonthGrid(year, month) {
  // month: 0-based. Weeks start Sunday; a cell is a day number or null.
  const first = new Date(year, month, 1).getDay();
  const days = new Date(year, month + 1, 0).getDate();
  const weeks = [];
  let week = [];
  for (let i = 0; i < first; i++) week.push(null);
  for (let d = 1; d <= days; d++) {
    week.push(d);
    if (week.length === 7) { weeks.push(week); week = []; }
  }
  if (week.length) {
    while (week.length < 7) week.push(null);
    weeks.push(week);
  }
  return weeks;
}
function calSetDate(inputEl, y, m, d) {
  // m: 0-based. Fills "dd / mm / yyyy" (day-first, never mm/dd)
  // and notifies listeners, like typing would.
  if (!inputEl) return;
  const iso = y + '-' + String(m + 1).padStart(2, '0') + '-' +
              String(d).padStart(2, '0');
  inputEl.value = isoToDMY(iso);
  inputEl.dispatchEvent(new Event('input', {bubbles: true}));
  inputEl.dispatchEvent(new Event('change', {bubbles: true}));
}
function calClose() {
  if (CAL_POP) CAL_POP.remove();
  CAL_POP = null; CAL_INPUT = null; CAL_VIEW = null;
}
function calIsOpen() {
  return !!(CAL_POP && CAL_POP.isConnected);
}
function calRender() {
  if (!CAL_POP || !CAL_VIEW) return;
  const y = CAL_VIEW.y, m = CAL_VIEW.m;
  const today = new Date();
  const selIso = CAL_INPUT ? parseDMY(CAL_INPUT.value || '') : '';
  const sel = selIso ? {y: +selIso.slice(0, 4), m: +selIso.slice(5, 7) - 1,
                        d: +selIso.slice(8, 10)} : null;
  let h = '<div class="cal-head">' +
    '<button type="button" class="cal-nav" data-nav="-1" aria-label="Previous month">‹</button>' +
    '<b>' + CAL_MONTHS[m] + ' ' + y + '</b>' +
    '<button type="button" class="cal-nav" data-nav="1" aria-label="Next month">›</button></div>' +
    '<div class="cal-grid">' +
    CAL_DOW.map(d => '<span class="cal-dow">' + d + '</span>').join('');
  calMonthGrid(y, m).forEach(week => {
    week.forEach(d => {
      if (d == null) { h += '<span></span>'; return; }
      const cls = ['cal-day'];
      if (d === today.getDate() && m === today.getMonth() &&
          y === today.getFullYear()) cls.push('today');
      if (sel && sel.y === y && sel.m === m && sel.d === d) cls.push('sel');
      h += '<button type="button" class="' + cls.join(' ') +
           '" data-day="' + d + '">' + d + '</button>';
    });
  });
  h += '</div>';
  CAL_POP.innerHTML = h;
  CAL_POP.querySelectorAll('.cal-nav').forEach(b =>
    b.addEventListener('click', (ev) => {
      ev.stopPropagation();
      const nm = new Date(y, m + parseInt(b.dataset.nav, 10), 1);
      CAL_VIEW = {y: nm.getFullYear(), m: nm.getMonth()};
      calRender();
    }));
  CAL_POP.querySelectorAll('.cal-day').forEach(b =>
    b.addEventListener('click', (ev) => {
      ev.stopPropagation();
      calSetDate(CAL_INPUT, y, m, parseInt(b.dataset.day, 10));
      calClose();
    }));
}
function calOpen(inputEl) {
  calEnsureStyles();
  if (!inputEl) return;
  if (calIsOpen() && CAL_INPUT === inputEl) { calClose(); return; }
  calClose();
  const wrap = (inputEl.closest && inputEl.closest('.cal-wrap')) ||
               inputEl.parentElement;
  const pop = document.createElement('div');
  pop.className = 'cal-pop';
  (wrap || document.body).appendChild(pop);
  CAL_POP = pop; CAL_INPUT = inputEl;
  const iso = parseDMY(inputEl.value || '');
  const base = iso ? new Date(+iso.slice(0, 4), +iso.slice(5, 7) - 1, 1)
                   : new Date();
  CAL_VIEW = {y: base.getFullYear(), m: base.getMonth()};
  calRender();
  if (!CAL_OUTSIDE_BOUND) {
    CAL_OUTSIDE_BOUND = true;
    document.addEventListener('click', (ev) => {
      if (!calIsOpen()) return;
      if (CAL_POP.contains(ev.target)) return;
      const w = CAL_INPUT && CAL_INPUT.closest &&
                CAL_INPUT.closest('.cal-wrap');
      if (w && w.contains(ev.target)) return;
      calClose();
    });
  }
}
function bindCalPicker(inputId) {
  // v6.2.61 (item 4): no 📅 button any more — tapping the date
  // field itself opens the calendar popup (the user asked for
  // exactly this: the field tap is enough). Click only, never
  // focus: focus also fires on keyboard tabbing, and binding
  // both would toggle the popup open-then-closed on one tap.
  // calOpen toggles: a tap while the popup is open closes it.
  const input = document.getElementById(inputId);
  if (!input) return;
  input.addEventListener('click', (ev) => {
    ev.stopPropagation();
    calOpen(input);
  });
}
/* v6.2.58 (item 7): preset green goes OFF when a custom field is
   touched. Focus/tap on ANY custom field (price / GB / date)
   clears the green from ALL preset boxes in that dialog at once;
   green returns only when every custom field is back at its preset
   value (price = tier price, GB empty, date empty — in Edit, the
   values the dialog opened with count as preset too). The
   remembered tier is the months+GB of the box that was green, so
   the same tier re-lights. UI state only — the preset/custom
   precedence in the request bodies is unchanged. */
const PRESET_STATE = {}; // containerId -> {months, gb, openPrice, openGb, openDate}
function presetRemember(containerId) {
  const el = document.getElementById(containerId);
  if (!el) return;
  const b = el.querySelector('button.sel');
  if (!b) return;
  const st = PRESET_STATE[containerId] || (PRESET_STATE[containerId] = {});
  st.months = b.dataset.m; st.gb = b.dataset.gb;
}
function presetCaptureOpen(containerId, fieldIds) {
  const st = PRESET_STATE[containerId] || (PRESET_STATE[containerId] = {});
  const v = (id) => { const e = document.getElementById(id);
    return e ? (e.value || '').trim() : ''; };
  st.openPrice = v(fieldIds.price);
  st.openGb = v(fieldIds.gb);
  st.openDate = v(fieldIds.date);
}
function presetOff(containerId) {
  const el = document.getElementById(containerId);
  if (!el) return;
  presetRemember(containerId);
  el.querySelectorAll('button').forEach(b => b.classList.remove('sel'));
}
function presetRestore(containerId) {
  const el = document.getElementById(containerId);
  if (!el) return;
  const st = PRESET_STATE[containerId];
  if (!st || st.months == null) return;
  let found = null;
  el.querySelectorAll('button').forEach(b => {
    if (b.dataset.m === String(st.months) &&
        b.dataset.gb === String(st.gb)) found = b;
  });
  if (!found) return;
  el.querySelectorAll('button').forEach(b => b.classList.remove('sel'));
  found.classList.add('sel');
}
function customsAtPreset(containerId, fieldIds, proto) {
  const st = PRESET_STATE[containerId];
  if (!st || st.months == null) return false;
  const tiers = (MY_PRESETS && MY_PRESETS[proto]) || [];
  const t = tiers.find(x => String(x.months) === String(st.months) &&
                            String(x.gb) === String(st.gb));
  const v = (id) => { const e = document.getElementById(id);
    return e ? (e.value || '').trim() : ''; };
  const price = v(fieldIds.price), gb = v(fieldIds.gb),
        date = v(fieldIds.date);
  const priceOk = price === '' || (t && price === String(t.price)) ||
                  price === (st.openPrice || '');
  const gbOk = gb === '' || (t && Number(gb) === Number(t.gb)) ||
               gb === (st.openGb || '');
  const dateOk = date === '' || date === (st.openDate || '');
  return priceOk && gbOk && dateOk;
}
function presetSync(containerId, fieldIds, proto) {
  if (customsAtPreset(containerId, fieldIds, proto))
    presetRestore(containerId);
  else presetOff(containerId);
}
function bindPresetCustomFields(containerId, fieldIds, protoFn) {
  ['price', 'gb', 'date'].forEach(k => {
    const el = document.getElementById(fieldIds[k]);
    if (!el) return;
    el.addEventListener('focus', () => presetOff(containerId));
    el.addEventListener('input', () =>
      presetSync(containerId, fieldIds, protoFn()));
    el.addEventListener('change', () =>
      presetSync(containerId, fieldIds, protoFn()));
    el.addEventListener('blur', () =>
      presetSync(containerId, fieldIds, protoFn()));
  });
}
/* v6.2.52 (item 7): the "Server Usage" line on the server page
   header — "Server Usage: <used> / <limits>", right-aligned under
   the "SG • 3X-UI • N clients" line. The numbers are the SAME
   sums the health scan reports (used vs sum of clients' GB
   limits — see panels.py health(): sum of merged clients'
   used/limit), computed here from the clients payload the page
   already fetched, so no extra scan runs. No clients, or no
   usage and no limits at all: the line is hidden, never a fake
   number. Works for 3X-UI and Marzban alike (both payloads
   carry used/limit per client). */
function renderServerUsage() {
  const el = document.getElementById('srv-usage');
  if (!el) return;
  const clients = (typeof ALL_CLIENTS !== 'undefined' && ALL_CLIENTS) || [];
  let used = 0, limit = 0;
  clients.forEach(c => { used += (c.used || 0); limit += (c.limit || 0); });
  if (!clients.length || (!used && !limit)) {
    el.style.display = 'none';
    el.textContent = '';
    return;
  }
  el.textContent = 'Server Usage: ' + fmtGBBig(used) + ' / ' + fmtGBBig(limit);
  el.style.display = '';
}
/* v6.2.62 (item 1): TOTAL_CLIENTS — every key on this backend
   (all owners), from /api/server/<id>/clients total_clients.
   ALL_CLIENTS holds only this entry owner's keys now. The header
   status ("N clients") still shows the backend TOTAL; the list
   itself + page-info show the owner's own keys, with the total
   beside them when it differs. */
let TOTAL_CLIENTS = 0;
let SHARED_ACTIVE = null; // v6.3.26 shared-backend header counts
function stampClientCounts() {
  const ca = document.getElementById('count-all');
  if (ca) ca.textContent = ALL_CLIENTS.length;
  const ss = document.getElementById('srv-status');
  if (ss) ss.textContent = (TOTAL_CLIENTS || ALL_CLIENTS.length) + ' clients';
  const sa = document.getElementById('srv-active');
  if (sa) {
    // v6.3.48: Active No. = bought keys only (trial/test/free/
    // gift/dont_count excluded; server payload carries is_bought,
    // name check is the fallback for a cached old payload).
    const n = ALL_CLIENTS.filter(c => c.status === 'active' &&
      (typeof c.is_bought === 'boolean' ? c.is_bought
        : !c.dont_count && !/(^|[^A-Za-z0-9])(TEST|TRIAL)/i.test(c.name || '') &&
          !/(^|[^A-Za-z0-9])(FREE|GIFT)([^A-Za-z0-9]|$)/i.test(c.name || ''))).length;
    sa.textContent = SHARED_ACTIVE
      ? SHARED_ACTIVE.label + ' = ' + SHARED_ACTIVE.own +
        ' keys / Active ' + SHARED_ACTIVE.total + ' keys'
      : 'Active ' + n + ' keys';
    sa.style.display = '';
  }
}
function applyClientsPayload(j) {
  ALL_CLIENTS = j.clients;
  TOTAL_CLIENTS = (j.total_clients != null) ? j.total_clients : j.clients.length;
  SHARED_ACTIVE = j.shared_active || null;
  stampClientCounts();
}
/* v6.2.85: mutation sequence — every local key mutation bumps it.
   A live /clients fetch that STARTED before a mutation must never
   land after it (it would resurrect a deleted key / drop a new
   one); applyLiveClients drops such a payload and the caller
   quiet-syncs instead. This is what makes the instant last-known
   paint safe: acting on a stale card can never be overwritten. */
let CLIENTS_MUTATION_SEQ = 0;
function applyLiveClients(j, seqAtFetch) {
  if (seqAtFetch !== CLIENTS_MUTATION_SEQ) return false;
  applyClientsPayload(j);
  return true;
}
async function loadServerPage() {
  bindServerPtr(); // v6.2.20 (item e): pull-to-refresh, in place
  bindClientListTap(); // v6.2.49 (items 3 + 8): instant 1-tap Show/Hide
  bindFloatingRefresh(); // v6.2.49 (item 8): lime refresh button
  bindScrollArrows(); bindLongPressMyServers(); // v6.3.15 items 6+13
  // v6.2.60 (item 2): the Actual price pre-fill is GONE — a
  // Preset pick leaves ALL custom fields empty (blank = the
  // preset's values, see submitAddKey). No listener refills the
  // price on a tier/protocol change any more.
  // v6.2.58 (item 6): the custom date is typed day-first.
  bindDMYInput(document.getElementById('add-date'));
  // v6.2.59 (item 3) + v6.2.61 (item 4): the calendar popup on
  // the date field — opened by tapping the field itself now.
  bindCalPicker('add-date');
  // v6.2.58 (item 7): focus on any custom field turns the preset
  // green off; green returns when all customs are back at preset.
  bindPresetCustomFields('add-months',
    {price: 'add-price', gb: 'add-gb', date: 'add-date'},
    () => currentAddProto());
  loadMyPresets();
  // v6.2.25 (W4, k): the caller's own server label replaces
  // the page header name in THEIR panel only (admin keeps the
  // canonical name).
  // (v6.2.26 item 5: the per-user note card is gone — no
  // loadServerNote() any more; the endpoint stays, dormant.)
  loadMyLabelsAndNotes().then(() => {
    const h = document.getElementById('srv-name');
    if (h && !IS_ADMIN && MY_LABELS.servers && MY_LABELS.servers[SERVER_ID]) {
      const first = h.firstChild;
      if (first) first.textContent = MY_LABELS.servers[SERVER_ID];
    }
  }).catch(() => {});
  // v6.2.22 (W3, K1): NO /api/health scan on the server page any
  // more — it scanned ALL servers (up to ~8s cold) on every visit
  // just for this page's header, and held a second gunicorn worker
  // the whole time. A successful /clients fetch IS proof this
  // server is online, and its length IS the client count; on
  // failure the header shows offline and the error box shows why.
  // v6.2.85: instant paint — the persisted last-known list (DB
  // read, no backend wait) renders at once, labelled updating;
  // the live fetch below replaces it. A mutation on the stale
  // paint bumps CLIENTS_MUTATION_SEQ, which makes both the
  // cached paint (if it lands late) and this live payload drop
  // instead of overwriting the mutation.
  const seqAtLoad = CLIENTS_MUTATION_SEQ;
  let liveDone = false, cachedPainted = false;
  let paintedOnce = false;
  const paintClients = (j) => {
    if (!paintedOnce) { // live replace must not reset a typed filter
      paintedOnce = true;
      resetListToNewest();
      const hk = new URLSearchParams(location.search).get('key');
      if (hk) { HIGHLIGHT_NAME = hk; HIGHLIGHT_SCROLLED = false; }
    }
    renderClients();
    renderServerUsage();
    if (j.vless && j.vless.length) {
      HAS_VLESS = true;
      const pw = document.getElementById('add-proto-wrap');
      if (pw) pw.style.display = '';
    }
  };
  api('/api/server/' + SERVER_ID + '/clients?cached=1').then(j => {
    if (liveDone || seqAtLoad !== CLIENTS_MUTATION_SEQ) return;
    if (!j || !j.clients) return;
    cachedPainted = true;
    applyClientsPayload(j);
    paintClients(j);
    const ss = document.getElementById('srv-status');
    if (ss) ss.textContent += ' • updating…';
  }).catch(() => {});
  bindLoadMoreObserver(); // v6.2.85: chunk auto-load on scroll
  try {
    const j = await api('/api/server/' + SERVER_ID + '/clients');
    liveDone = true;
    if (!applyLiveClients(j, seqAtLoad)) { scheduleQuietSync(SERVER_ID); return; }
    document.getElementById('srv-dot').className = 'dot on';
    // v6.2.5 (item 1): sort/filter start on Newest / All; a ?key=
    // highlight stays IN PLACE (paintClients, v6.2.85). VLESS
    // switch shows when the server has a VLESS inbound; the list
    // itself is MERGED (one row per customer).
    paintClients(j);
  } catch (e) {
    liveDone = true;
    if (cachedPainted) {
      // v6.2.85: live failed but last-known keys are on screen —
      // keep them, say so truthfully, never blank the list.
      document.getElementById('srv-status').textContent =
        (TOTAL_CLIENTS || ALL_CLIENTS.length) +
        ' clients • could not update — ' + e.message;
      document.getElementById('srv-dot').className = 'dot off';
      return;
    }
    document.getElementById('srv-status').textContent = 'offline — ' + e.message;
    document.getElementById('srv-dot').className = 'dot off';
    // v6.2.52 (item 7): no client data — the usage line is
    // hidden, never a stale or fake number.
    const su = document.getElementById('srv-usage');
    if (su) { su.style.display = 'none'; su.textContent = ''; }
    document.getElementById('client-list').innerHTML =
      '<div class="error">Could not load keys: ' + esc(e.message) + '</div>';
  }
}
/* v6.1.5: the VLESS list is gone — the key list is MERGED
   (one row per customer); see renderClients(). */
/* v6.2.7: status text is capitalised wherever it shows ("Active",
   "Expired", "Disabled", "Over-limit") — the pill class stays the
   lowercase status, only the displayed text changes. */
function statusText(s) {
  return s ? s.charAt(0).toUpperCase() + s.slice(1) : s;
}
/* v6.1: Online / Offline pill. "online" is present only when the panel
   actually supplied it — absent means unknown, and no pill is shown
   (never "everyone Offline" on a failed read). Online is NOT the same
   as Active: a disabled key can still be online, an enabled key offline. */
function onlinePillHtml(c) {
  // v6.2.29 (W3, item 6): data-* stamps let the server-page tap
  // handler find the key without a name lookup; the pill is still
  // a span, not a button.
  if (c.online === true) return '<span class="pill-online" data-server="' + c.server_id + '" data-name="' + esc(c.name) + '" data-online="online">● Online</span>';
  if (c.online === false) return '<span class="pill-offline" data-server="' + c.server_id + '" data-name="' + esc(c.name) + '" data-online="offline">● Offline</span>';
  return '';
}
/* v6.1: bulk selection — "proto:name" keys, kept across re-renders. */
let SEL = new Set();
function toggleSelect(cb) {
  const k = cb.dataset.proto + ':' + cb.dataset.name;
  if (cb.checked) SEL.add(k); else SEL.delete(k);
  updateSelBar();
}
function selFiltered() {
  // every currently-filtered key on this server page, both protocols
  const out = [];
  if (typeof ALL_CLIENTS !== 'undefined')
    filteredClients().forEach(c => out.push({name: c.name, protocol: c.protocol || 'outline'}));
  return out;
}
function toggleSelectAll(checked) {
  const items = selFiltered();
  if (checked) items.forEach(it => SEL.add(it.protocol + ':' + it.name));
  else items.forEach(it => SEL.delete(it.protocol + ':' + it.name));
  renderClients();
  updateSelBar();
}
function updateSelBar() {
  const bar = document.getElementById('sel-bar');
  if (!bar) return; // not on a server page
  const items = selFiltered();
  const total = items.length;
  const n = [...SEL].filter(k => items.some(it => it.protocol + ':' + it.name === k)).length;
  document.getElementById('sel-all-label').textContent = 'Select all (' + total + ')';
  const allCb = document.getElementById('sel-all');
  allCb.checked = total > 0 && n === total;
  const expBtn = document.getElementById('exp-keys-btn');
  if (expBtn) {
    expBtn.textContent = 'Exp Keys (' + expKeyCount() + ')';
    expBtn.classList.toggle('sel', EXP_ONLY);
  }
  bar.classList.toggle('has-sel', SEL.size > 0);
  const btn = document.getElementById('del-sel-btn');
  btn.style.display = SEL.size ? '' : 'none';
  btn.textContent = 'Delete selected (' + SEL.size + ')';
  const bm = document.getElementById('bulk-move-btn');
  if (bm) { bm.style.display = SEL.size ? '' : 'none';
    bm.textContent = 'Change in Bulk (' + SEL.size + ')'; }
}
async function deleteSelected() {
  const btn = document.getElementById('del-sel-btn');
  const items = [...SEL].map(k => {
    const i = k.indexOf(':');
    return {protocol: k.slice(0, i), name: k.slice(i + 1)};
  });
  if (!items.length) return;
  // two-click confirm showing the count — never delete without it.
  armOrRun('bulk-del:' + items.length, btn, 'Delete ' + items.length + '?', async () => {
    clearQuietSync();
    try {
      const j = await api('/api/server/' + SERVER_ID + '/bulk-delete-key', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({items})});
      (j.deleted || []).forEach(name => {
        applyKeyPatch(SERVER_ID, name, {remove: true});
      });
      SEL.clear();
      updateSelBar();
      toast('Deleted ' + (j.deleted || []).length + ' keys' +
        (j.failed && j.failed.length ? ' • ' + j.failed.length + ' failed' : ''));
      scheduleQuietSync(SERVER_ID);
    } catch (e) { toast('Bulk delete failed: ' + e.message); }
  });
}

/* v6.3.33: Change Servers in Bulk — up to 100, background job,
   progress, all-or-nothing (backend). Button near Select all,
   appears after selection. Light: one poll/sec while running. */
let BULK_MOVE_POLL = null;
function bulkMoveNames() {
  const seen = new Set(), out = [];
  SEL.forEach(k => { const n = k.slice(k.indexOf(':') + 1);
    if (!seen.has(n)) { seen.add(n); out.push(n); } });
  return out;
}
async function openBulkMove() {
  const names = bulkMoveNames();
  const box = document.getElementById('bulk-move-box');
  if (!box || !names.length) return;
  if (names.length > 100) { toast('Max 100 keys at a time'); return; }
  box.innerHTML = '<div class="bulk-move-progress">Loading servers…</div>';
  try {
    if (!MOVE_SERVERS) {
      const j = await api('/api/servers'); MOVE_SERVERS = j.servers || [];
    }
    const src = (MOVE_SERVERS || []).find(x => x.id === SERVER_ID);
    const rows = (MOVE_SERVERS || [])
      .filter(x => !src || x.owner === src.owner)
      .map(x => x.id === SERVER_ID
        ? '<button type="button" class="move-pick current" disabled><span class="move-pick-name"><b>' + esc(x.name) + '</b></span><span class="move-hint">Current server</span></button>'
        : '<button type="button" class="move-pick" onclick="startBulkMove(' + x.id + ', this)"><span class="move-pick-name"><span class="move-pick-flag">' + flagFor(x.country) + '</span><b>' + esc(x.name) + '</b> <span class="muted small">— ' + esc(countryName(x.country)) + '</span></span><span class="move-hint">Move ' + names.length + ' keys here</span></button>')
      .join('');
    box.innerHTML = '<div class="bulk-move-progress"><div>Change ' +
      names.length + ' keys to:</div>' + rows +
      '<div class="muted small">Same name, password, GB, expiry. ' +
      'All move, or none move.</div></div>';
    box.scrollIntoView({behavior: 'smooth', block: 'center'});
  } catch (e) { box.innerHTML = ''; toast('Could not load servers: ' + e.message); }
}
async function startBulkMove(targetId, el) {
  const names = bulkMoveNames();
  const box = document.getElementById('bulk-move-box');
  if (el) el.disabled = true;
  try {
    const j = await api('/api/server/' + SERVER_ID + '/bulk-move-key', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({target_server_id: targetId, names})});
    pollBulkMove(j.job_id, targetId, names.length);
  } catch (e) {
    toast('Bulk change failed: ' + e.message);
    if (el) el.disabled = false;
  }
}
function pollBulkMove(jobId, targetId, total) {
  const box = document.getElementById('bulk-move-box');
  if (BULK_MOVE_POLL) clearInterval(BULK_MOVE_POLL);
  const tick = async () => {
    try {
      const j = await api('/api/bulk-move-job/' + jobId);
      const pct = j.total ? Math.round(100 * (j.done || 0) / j.total) : 0;
      if (box) box.innerHTML = '<div class="bulk-move-progress">' +
        esc(j.phase || j.status || 'Working') + ' — ' + (j.done || 0) +
        ' / ' + (j.total || total) +
        '<div class="bar"><i style="width:' + pct + '%"></i></div></div>';
      if (j.status === 'done') {
        clearInterval(BULK_MOVE_POLL); BULK_MOVE_POLL = null;
        toast('Moved ' + (j.moved || total) + ' keys');
        location.href = '/server/' + targetId;
      } else if (j.status === 'failed' || j.status === 'error') {
        clearInterval(BULK_MOVE_POLL); BULK_MOVE_POLL = null;
        if (box) box.innerHTML = '<div class="bulk-move-progress">' +
          'Bulk change stopped — no keys moved. ' +
          esc(j.error || '') + '</div>';
        toast('Bulk change failed — no keys moved');
      }
    } catch (e) { /* keep polling, light */ }
  };
  tick();
  BULK_MOVE_POLL = setInterval(tick, 1000);
}
/* v6.1: bulk create modal. */
let BULK_LAST_LINKS = [];
function openBulkCreate() {
  renderPresetButtons('bulk-months', currentBulkProto());
  document.getElementById('bulk-form').style.display = '';
  document.getElementById('bulk-result').style.display = 'none';
  document.getElementById('bulk-result').innerHTML = '';
  const pw = document.getElementById('bulk-proto-wrap');
  if (pw) pw.style.display = HAS_VLESS ? '' : 'none';
  document.getElementById('bulk-modal').classList.add('open');
  document.getElementById('bulk-base').focus();
}
function closeBulkCreate() {
  document.getElementById('bulk-modal').classList.remove('open');
}
async function submitBulkCreate() {
  clearQuietSync();
  const base = document.getElementById('bulk-base').value.trim();
  const count = parseInt(document.getElementById('bulk-count').value, 10);
  const gbRaw = (document.getElementById('bulk-gb').value || '').trim();
  const dateRaw = (document.getElementById('bulk-date').value || '').trim();
  const timeRaw = (document.getElementById('bulk-time').value || '').trim();
  const bulkTier = selectedTier('bulk-months');
  const months = bulkTier ? bulkTier.months : 1;
  const protoBtn = document.querySelector('#bulk-proto .sel');
  const proto = protoBtn ? protoBtn.dataset.p : 'outline';
  const btn = document.getElementById('bulk-submit');
  if (!base) { toast('Enter a base name'); return; }
  if (!count || count < 1 || count > 50) { toast('Count must be 1–50'); return; }
  if (gbRaw !== '') {
    const gb = parseFloat(gbRaw);
    if (isNaN(gb) || gb <= 0) { toast('Custom GB must be a positive number'); return; }
  }
  if (dateRaw !== '') {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(dateRaw)) { toast('Pick a valid date'); return; }
    const picked = new Date(dateRaw + 'T00:00:00');
    const today = new Date(); today.setHours(0, 0, 0, 0);
    if (picked < today) { toast('Expiry date is in the past'); return; }
  } else if (timeRaw !== '') {
    toast('Pick a custom date to go with the time'); return;
  }
  const body = {base_name: base, count, months, protocol: proto};
  if (gbRaw !== '') body.gb = parseFloat(gbRaw);
  else if (bulkTier) body.gb = bulkTier.gb; // v6.1.6: preset tier GB
  if (dateRaw !== '') body.expiry_date = dateRaw;
  // v6.2.5: an exact hour applies only with a custom date.
  if (dateRaw !== '' && timeRaw !== '') {
    if (!/^\d{2}:\d{2}$/.test(timeRaw)) { toast('Pick a valid time'); return; }
    body.expiry_time = timeRaw;
  }
  btn.disabled = true; btn.textContent = 'Creating…';
  try {
    const j = await api('/api/server/' + SERVER_ID + '/bulk-add-key', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body)});
    BULK_LAST_LINKS = j.created.map(k => withGbFragment(k.link, SERVER_ID, k.name, j.gb));
    document.getElementById('bulk-form').style.display = 'none';
    const res = document.getElementById('bulk-result');
    res.style.display = '';
    res.innerHTML =
      '<p class="muted">Created <b style="color:var(--text)">' + j.created_count +
      ' keys</b> • ' + esc(String(j.gb)) + ' GB • exp ' + esc(j.expiry_h) + '</p>' +
      j.created.map(k =>
        '<div class="linkbox" style="margin:6px 0">' + esc(k.name) +
        '<br><span class="muted small">' +
        esc(withGbFragment(k.link, SERVER_ID, k.name, j.gb)) + '</span></div>'
      ).join('') +
      '<button class="btn block" onclick="copyBulkLinks()">Copy all links</button>' +
      '<div style="height:10px"></div>' +
      '<button class="btn ghost block" onclick="closeBulkCreate()">Done</button>';
    toast('Created ' + j.created_count + ' keys');
    // the new keys appear at the top at once (Newest sort + NEW badge)
    // — unshifted in reverse so BulkA-1 (not the last one) is first.
    const now = Math.floor(Date.now() / 1000);
    CLIENTS_MUTATION_SEQ++; // v6.2.85
    j.created.slice().reverse().forEach(k => {
      const c = {name: k.name, server_id: SERVER_ID, status: 'active', enable: true,
        used: 0, used_h: '0.0 GB', limit: j.limit, limit_h: fmtGB1(j.limit),
        expiry: 0, expiry_h: j.expiry_h, pct: 0, created_at: now,
        is_new: true, protocol: k.protocol};
      if (typeof ALL_CLIENTS !== 'undefined') ALL_CLIENTS.unshift(c);
    });
    if (typeof ALL_CLIENTS !== 'undefined') {
      document.getElementById('count-all').textContent = ALL_CLIENTS.length;
      // v6.2.62 (item 1): the new keys are this entry owner's, so
      // the backend TOTAL grows by the same count.
      if (typeof TOTAL_CLIENTS !== 'undefined') TOTAL_CLIENTS += j.created_count;
      stampClientCounts();
      resetListToNewest();
      renderClients();
    }
    scheduleQuietSync(SERVER_ID);
  } catch (e) { toast('Bulk create failed: ' + e.message); }
  btn.disabled = false; btn.textContent = 'Create keys';
}
function copyBulkLinks() {
  if (!BULK_LAST_LINKS.length) return;
  copyText(BULK_LAST_LINKS.join('\n'), BULK_LAST_LINKS.length + ' links copied');
}
function nameFromPastedKey(text) {
  // A pasted ss:// or vless:// link -> the key name from its #fragment,
  // or null. Handles this panel's `#<name>` and the 3X-UI panel's
  // `#Outline-<name>-<GB>GB...` style. Lets the server-page filter find
  // a key from a pasted link, just like the dashboard search does.
  const s = (text || '').trim();
  const low = s.toLowerCase();
  if (low.indexOf('ss://') === -1 && low.indexOf('vless://') === -1) return null;
  const hash = s.indexOf('#');
  if (hash === -1) return null;
  let frag = s.slice(hash + 1).trim();
  if (!frag) return null;
  try { frag = decodeURIComponent(frag); } catch (e) { /* keep raw */ }
  const m = frag.match(/^Outline-(.+)-\d+GB/);
  if (m) return m[1];
  // v6.2.97 (item 10): this panel's GB fragment
  // (#Name_200GB_D_M_YYYY) maps back to the real key name
  // (Name__D_M_YYYY) so a pasted copied link still finds its key.
  const g = frag.match(/^(.+?)_\d+GB_(\d{1,2})_(\d{1,2})_(\d{4})$/);
  if (g) return g[1] + '__' + g[2] + '_' + g[3] + '_' + g[4];
  const g2 = frag.match(/^(.+?)_\d+GB$/);
  if (g2) return g2[1];
  return frag;
}
/* v6.2.25 (item i): the result of a pasted WHOLE key link, matched
   server-side (see onClientFilterInput + /api/server/<id>/match-link
   — the browser payload carries no passwords, so the match cannot
   happen here). null = no pasted link active (plain name search);
   a string = the exact matched client name; false = the link
   matched NOTHING on this server (the list shows empty, not a
   wrong key). */
let PASTED_MATCH = null;
let PASTED_MATCH_SEQ = 0;
async function onClientFilterInput() {
  clearHighlight();
  SHOWN = PAGE_SIZE;
  PAGER['clients'] = 1;
  const inp = document.getElementById('client-filter');
  const raw = (inp ? inp.value : '').trim();
  const low = raw.toLowerCase();
  if (low.indexOf('ss://') === -1 && low.indexOf('vless://') === -1) {
    PASTED_MATCH = null;
    renderClients();
    return;
  }
  // A pasted whole link: ask the panel to match it by name OR
  // password/UUID, exactly like the dashboard /api/search does.
  // No render until it answers — rendering first would flash
  // "No keys found" on the raw link text. A stale answer (the
  // user kept typing) is dropped by the sequence guard; a failed
  // request falls back to the fragment-name match below.
  const seq = ++PASTED_MATCH_SEQ;
  try {
    const j = await api('/api/server/' + SERVER_ID + '/match-link', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({link: raw})});
    if (seq !== PASTED_MATCH_SEQ) return;
    PASTED_MATCH = j.name || false;
  } catch (e) {
    if (seq !== PASTED_MATCH_SEQ) return;
    PASTED_MATCH = null;
  }
  renderClients();
}
function expKeyCount() {
  return (typeof ALL_CLIENTS !== 'undefined' ? ALL_CLIENTS : [])
    .filter(c => !movedOldOf(c) && isExpiredKey(c)).length;
}
function toggleExpKeys(btn) {
  EXP_ONLY = !EXP_ONLY;
  SEL.clear(); // never bulk-delete hidden non-expired picks
  PAGER['clients'] = 1;
  clearHighlight();
  renderClients();
}
function filteredClients() {
  // v6.3.41: per-server search box is BACK (under the server
  // card, approved sample) — name or pasted link, this server
  // only. Exp Keys filter still applies on top.
  const _inp = document.getElementById('client-filter');
  const raw = (_inp ? _inp.value : '').trim();
  const now = Date.now() / 1000;
  let list;
  if (PASTED_MATCH === false) list = [];
  else if (typeof PASTED_MATCH === 'string')
    list = ALL_CLIENTS.filter(c => c.name === PASTED_MATCH);
  else {
    const pasted = nameFromPastedKey(raw);
    const f = (pasted !== null ? pasted : raw).toLowerCase();
    list = ALL_CLIENTS.filter(c => c.name.toLowerCase().includes(f));
  }
  if (EXP_ONLY)
    list = list.filter(c => !movedOldOf(c) && isExpiredKey(c));
  if (SORT_BY === 'newest') {
    // v6.2.8 (item 4): STRICT creation-time order, newest first. Keys
    // this panel created carry created_at (newest first). Keys with no
    // recorded time (created elsewhere / before v4) keep the panel's
    // own list order — 3X-UI settings and Marzban both list oldest
    // first — so they run newest-first by their position in the list.
    // The old expiry-ascending fallback scattered them: a key made at
    // 8:03 with a late expiry sorted BELOW a key made at 8:01.
    // v6.2.10 (item 1): the server stamps first-sight times into
    // panel_keys (api_clients), so almost every key now HAS a time —
    // but a whole migration batch shares one second. Equal timestamps
    // fall back to reversed raw position, so the batch still reads
    // newest-first instead of landing in arbitrary order.
    const pos = new Map();
    ALL_CLIENTS.forEach((c, i) => pos.set(c, i));
    list.sort((a, b) => {
      const ca = a.created_at || 0, cb = b.created_at || 0;
      if (ca > 0 && cb > 0) return (cb - ca) || (pos.get(b) - pos.get(a));
      if (ca > 0) return -1;
      if (cb > 0) return 1;
      return (pos.get(b) || 0) - (pos.get(a) || 0);
    });
  } else if (SORT_BY === 'expiry')
    list.sort((a, b) => (a.expiry || 1e15) - (b.expiry || 1e15));
  else if (SORT_BY === 'usage')
    list.sort((a, b) => (b.used || 0) - (a.used || 0));
  // v6.2.25 (item b): Name sort is gone — SORT_BY is only ever
  // newest / expiry / usage now, so there is no fallback branch.
  // v6.2.29 (W3, item 1): the key reached from the magnifier
  // search stays in its ORIGINAL sort position — it is NEVER
  // moved to the front. HIGHLIGHT_NAME only marks it for the
  // solid Violet card + the scroll-into-view in renderClients.
  return list;
}
/* v6.2.12: the NEW badge is GONE (user order 2026-11-30 — it took
   space, confused everyone, and showed on keys that were not
   today's, because the v6.2.10 first-sight stamps made old keys look
   new for 24h). isNewKey + the badge are removed, not just hidden.
   v6.2.21 (item 7b): a badge DOES come back — but as the LIFECYCLE
   badge (lifecycleBadgeHtml), which replaces newBadgeHtml in the
   server-page card only, in the same spot, with plan/countdown
   states instead of a bare "New". The search + dashboard rows keep
   newBadgeHtml (their .badges columns already carry a protocol pill
   or a 2-line meta, so a usually-on lifecycle badge would grow
   them); the server-page card is the redesigned one. */
/* v6.2.8: frame rule — RED only when the key is EXPIRED (date passed
   or GB used up, the panel's own expired set); GOLD when it expires
   within 3 days. The old isExpiringToday (24h) painted still-valid
   keys red — e.g. Nov29-TEST-KEY, exp 30 Nov 2026, showed a red frame
   while it was still valid. frameClass() is used by every key-card
   render (server page, search results, dashboard rows). */
function isExpiredKey(c) {
  const now = Date.now() / 1000;
  return c.status === 'expired' || (c.expiry && c.expiry <= now) ||
    (c.limit && c.used >= c.limit);
}
function frameClass(c) {
  const now = Date.now() / 1000;
  // v6.2.96: grace old key = orange frame; arrived key = teal
  // frame (red expired still wins over teal).
  if (movedOldOf(c)) return ' frame-moved-old';
  if (isExpiredKey(c)) return ' frame-expired';
  if (fromCountryOf(c)) return ' frame-from';
  if (c.expiry && c.expiry - now <= 3 * 86400) return ' frame-expiring';
  return '';
}
/* v6.2.85: one key card's HTML — extracted from renderClients
   so chunk appends build ONLY the new rows. */
function fmtKeyTime(ts) {
  return new Date(ts * 1000).toLocaleString('en-GB',
    {day: '2-digit', month: 'short', year: 'numeric',
     hour: 'numeric', minute: '2-digit', hour12: true});
}
function showKeyTimes(serverId, name, ev) {
  // v6.3.38: exp-date tap shows Created / Updated / Moved with
  // their source (3X-UI native both, Marzban Created only,
  // Panel for the rest / Panel-issued keys). One read on tap.
  if (ev) ev.stopPropagation();
  api('/api/server/' + serverId + '/key-times/' +
      encodeURIComponent(name)).then(j => {
    if (!j || !j.ok || !j.lines) {
      toast('\u2715 Created: Unknown'); return;
    }
    toast(j.lines.map(l => l.ts
      ? '\u2713 ' + l.label + ': ' + fmtKeyTime(l.ts) +
        (l.source ? ' (' + l.source + ')' : '')
      : '\u2715 ' + l.label + ': Unknown').join('\n'));
  }).catch(() => toast('\u2715 Created: Unknown'));
}
function clientCardHtml(c) {
    const n = esc(c.name).replace(/'/g, "\\'");
    const toggleLabel = c.enable ? 'Disable' : 'Enable';
    // v6.1.5: one row per customer — the row's protocol is
    // 'both' (Outline + VLESS), 'outline' or 'vless'; the checkbox
    // and every action carry it, so bulk delete/renew and the
    // sharing badge all key off the same value.
    const proto = c.protocol || 'outline';
    const checked = SEL.has(proto + ':' + c.name) ? ' checked' : '';
    // v4 cleaner card: name (+ NEW badge) and status on one row,
    // usage line below, slim full-width bar, then the buttons.
    // v6.1.5: copy buttons per side — Outline link and/or WS +
    // XHTTP links; actions run on BOTH sides of a dual customer.
    // v6.1.10: link buttons are labelled Outline / Vless-WS /
    // Vless-XHTTP (user's exact words) and sit in the 3-column
    // .actions grid: row 1 links, row 2 GB Reset/Swap/Disable,
    // row 3 Edit/Delete. Behaviour unchanged.
    // v6.1.12: Vless-XHTTP renamed Vless-X (user: the long label
    // truncated to "Vless-XH…" in narrow cards) — same button,
    // same XHTTP link, only the label is shorter.
    // v6.2.26 (items 12/13/14): the OPEN card's header is the SAME
    // compact 2-column .cc-grid as the collapsed card v2 — row 1
    // name | Active, row 2 GB | Online, row 3 exp | 1Month, row 4
    // bar | Hide (gold, in Show's exact spot) — then the actions
    // grid follows at once, nothing empty. The exp line is the
    // same 15px bold muted grey as the GB line (never white).
    // The actions grid is FIXED 2 rows x 3, same for every
    // protocol: row 1 Outline | Vless | Sub-info, row 2
    // GB Reset | Edit | Disable. Delete is OUT of the grid:
    // full-width solid red under Change Server (two-tap
    // armOrRun confirm kept). The Vless button is ALWAYS
    // present — handleVlessBtn() reads the WS + XHTTP links
    // from the panel and shows Vless-W / Vless-X copy buttons
    // when there are two, copies directly when there is one,
    // toasts when there are none. No Diagnose button (item 7).
    const collapsed =
      !EXPANDED_CARDS.has(cardCollapseKey(c.server_id, proto, c.name));
    // v6.2.29 (W3, item 1): at search time ONLY, the searched
    // card is a whole solid Violet box (class
    // search-highlight, #8B5CF6 — his colour pick is still
    // pending; Blue was explicitly NOT chosen). data-* stamps
    // identify the card for the tap gestures (item 4).
    // solid while HIGHLIGHT_NAME is set (scroll happens only
    // once, via HIGHLIGHT_SCROLLED); a later re-render must
    // NOT drop the solid box before he has seen it.
    const isSearchHit = HIGHLIGHT_NAME && c.name === HIGHLIGHT_NAME;
    const cardOpen = '<div class="card client' + frameClass(c) + (collapsed ? ' collapsed' : '') + (isSearchHit ? ' search-highlight' : '') + '" data-server="' + c.server_id + '" data-name="' + esc(c.name) + '" data-proto="' + proto + '">';
    // v6.2.49 (item 3): the GB cell shows used/total ONLY — the
    // v6.2.29 GB tap-cycle is removed (see bindClientListTap).
    // v6.2.96 (item 3): one-decimal GB (1500.0 GB) — backend
    // _h strings win; fmtGB1 (bytes / 1073741824) is the fallback.
    const gbHtml = '<span class="used-big">' + esc(c.used_h || fmtGB1(c.used || 0)) + '</span> ' +
      '<span class="muted">/ ' + esc(c.limit_h || fmtGB1(c.limit || 0)) + '</span>';
    // v6.2.96 (items 6+8): grace old key vs arrived key header.
    const grace = movedOldOf(c);
    const statusHtml = grace ? movedGraceBadgeHtml(c)
      : '<span class="status ' + c.status + '">' + statusText(c.status) + '</span>';
    // v6.2.97 (item 6): the grace card's empty slot under
    // Online/Offline carries the same month badge as a normal
    // card (New-6M / 1Month / Nd-left, lifecycleBadgeHtml).
    const lifeHtml = grace ? lifecycleBadgeHtml(c)
      : lifecycleBadgeHtml(c) + referralPillHtml(c) +
        (fromCountryOf(c) ? fromBadgeHtml(c) : movedTagHtml(c));
    const checkHtml = grace ? ''
      : '<input type="checkbox" class="key-check" data-proto="' + proto + '" data-name="' + esc(c.name) + '"' + checked + ' onchange="toggleSelect(this)">';
    const srcHtml = grace ? '' : srcPillHtml(c);
    // v6.2.49 (item 5): the yellow warning strip — name date vs
    // expiry, term vs tier, missing expiry / GB (see
    // key_warnings server-side). Full-width, between the exp
    // row and the usage bar, exactly like the sample.
    const warnHtml = (!grace && c.warnings && c.warnings.length)
      ? '<div class="cc-warn">' +
        c.warnings.map(w => esc(w)).join(' • ') + '</div>' : '';
    // v6.2.25 (item a) — collapsed card v2 (smallest box, per the
    // sample): a 2-column grid, 4 rows. Left: name / GB / exp /
    // usage bar. Right: Active / Offline / 1Month / Show — so the
    // GB row sits on the SAME line as Offline, expiry on the SAME
    // line as the lifecycle badge, and the bar shares its row
    // with Show. The expanded card below is untouched.
    if (collapsed) {
      return cardOpen +
      '<div class="cc-grid">' +
      '<div class="cc-name">' + checkHtml +
      '<div class="name"><span class="name-text">' + esc(c.display_name || c.name) + '</span></div></div>' +
      '<div class="cc-status">' + statusHtml + '</div>' +
      '<div class="cc-gb">' + gbHtml + '</div>' +
      '<div class="cc-online">' + onlinePillHtml(c) + '</div>' +
      '<div class="cc-exp muted small"><span class="date-tap" onclick="showKeyTimes(' + c.server_id + ', \'' + n + '\', event)">exp ' + esc(c.expiry_h) + '</span></div>' +
      '<div class="cc-life">' + lifeHtml + '</div>' +
      warnHtml + graceCountdownHtml(c) +
      '<div class="cc-bar"><div class="bar"><i style="width:' + c.pct + '%"></i></div></div>' +
      '<div class="cc-show">' + srcHtml + '<button class="btn ghost sm show-strip" onclick="event.stopPropagation();toggleCardCollapse(this, ' + c.server_id + ', \'' + n + '\', \'' + proto + '\')">▼ Show</button></div>' +
      '</div></div>';
    }
    // v6.2.26 (item 14): OPEN card header — the same compact
    // .cc-grid as the collapsed card (name | Active / GB | Online
    // / exp | 1Month / bar | Hide). The exp line carries .exp-big:
    // 15px bold muted grey, exactly the GB line's size and colour.
    return cardOpen +
    '<div class="cc-grid open-grid">' +
    '<div class="cc-name">' + checkHtml +
    '<div class="name"><span class="name-text">' + esc(c.display_name || c.name) + '</span></div></div>' +
    '<div class="cc-status">' + statusHtml + '</div>' +
    '<div class="cc-gb">' + gbHtml + '</div>' +
    '<div class="cc-online">' + onlinePillHtml(c) + '</div>' +
    '<div class="cc-exp exp-big"><span class="date-tap" onclick="showKeyTimes(' + c.server_id + ', \'' + n + '\', event)">exp ' + esc(c.expiry_h) + '</span></div>' +
    '<div class="cc-life">' + lifeHtml + '</div>' +
    warnHtml + graceCountdownHtml(c) +
    '<div class="cc-bar"><div class="bar"><i style="width:' + c.pct + '%"></i></div></div>' +
    '<div class="cc-hide">' + srcHtml + '<button class="btn sm hide-btn" onclick="event.stopPropagation();toggleCardCollapse(this, ' + c.server_id + ', \'' + n + '\', \'' + proto + '\')">▲ Hide</button></div>' +
    '</div>' +
    // v6.2.97 (item 5): expanded grace card — copy buttons
    // (Outline / Vless / Sub-info) + Delete (deleteKey's two-tap
    // confirm, the existing delete endpoint). Still NO Edit /
    // GB Reset / Disable / Change Server on the grace card.
    (grace ?
    '<div class="actions">' +
    '<button class="btn ghost sm" onclick="copyLink(' + c.server_id + ', \'' + n + '\', this, \'' + proto + '\', ' + Math.round((c.limit || 0) / 1073741824) + ')">Outline</button>' +
    '<button class="btn ghost sm" onclick="event.stopPropagation();handleVlessBtn(' + c.server_id + ', \'' + n + '\', this, ' + Math.round((c.limit || 0) / 1073741824) + ')">Vless</button>' +
    '<button class="btn ghost sm" onclick="openSubInfo(' + c.server_id + ', \'' + n + '\', \'' + proto + '\', ' + Math.round((c.limit || 0) / 1073741824) + ')">Sub-info</button>' +
    '</div>' +
    '<div class="vless-row" style="display:none"></div>' +
    '<button class="btn delete-btn" onclick="deleteKey(' + c.server_id + ', \'' + n + '\', this, \'' + proto + '\')">Delete</button>' +
    '</div>' :
    // v6.2.26 (item 13): FIXED 2-row grid — same order for every
    // protocol. Row 1: Outline | Vless | Sub-info. Row 2:
    // GB Reset | Edit | Disable. The Vless row (Vless-W / Vless-X
    // copy buttons) drops in under the grid when handleVlessBtn
    // finds two links; it starts empty and hidden.
    '<div class="actions">' +
    '<button class="btn ghost sm" onclick="copyLink(' + c.server_id + ', \'' + n + '\', this, \'' + proto + '\', ' + Math.round((c.limit || 0) / 1073741824) + ')">Outline</button>' +
    '<button class="btn ghost sm" onclick="event.stopPropagation();handleVlessBtn(' + c.server_id + ', \'' + n + '\', this, ' + Math.round((c.limit || 0) / 1073741824) + ')">Vless</button>' +
    '<button class="btn ghost sm" onclick="openSubInfo(' + c.server_id + ', \'' + n + '\', \'' + proto + '\', ' + Math.round((c.limit || 0) / 1073741824) + ')">Sub-info</button>' +
    '<button class="btn ghost sm" onclick="event.stopPropagation();confirmGbReset(' + c.server_id + ', \'' + n + '\', this, \'' + proto + '\')">GB Reset</button>' +
    '<button class="btn ghost sm" onclick="openEditModal(' + c.server_id + ', \'' + n + '\', null, \'\', \'' + proto + '\')">Edit</button>' +
    '<button class="btn ghost sm" onclick="toggleKey(' + c.server_id + ', \'' + n + '\', ' + (!c.enable) + ', this, \'' + proto + '\')">' + toggleLabel + '</button>' +
    '</div>' +
    '<div class="vless-row" style="display:none"></div>' +
    // v6.2.22 (W2, item 2): Change Server — full-width blue button,
    // under the .actions grid; the picker drops in below it.
    // Hidden with the grid when the card is collapsed (CSS).
    '<button class="btn move-btn" onclick="event.stopPropagation();toggleMovePicker(this, ' + c.server_id + ', \'' + n + '\')">Change Server</button>' +
    // v6.2.26 (item 13): Delete — full-width SOLID red (#EF4444,
    // white text) directly under Change Server, so its spot never
    // moves when the picker opens. The two-tap confirm lives in
    // deleteKey() via armOrRun (first tap arms: "Sure?", 4s
    // window; second tap deletes) — unchanged, no window.confirm().
    '<button class="btn delete-btn" onclick="deleteKey(' + c.server_id + ', \'' + n + '\', this, \'' + proto + '\')">Delete</button>' +
    '<div class="move-picker" onclick="event.stopPropagation()"></div></div>');
}
function renderClients() {
  const el = document.getElementById('client-list');
  // v6.2.50 (item 4): no key list on this page (dashboard /
  // settings) — nothing to render, never crash on null.
  if (!el) return;
  const list = filteredClients();
  // v6.3.15 item 16: 20 keys per page (sample pager below).
  // A searched key jumps to ITS page, in its original position.
  if (HIGHLIGHT_NAME && !HIGHLIGHT_SCROLLED) {
    const hi = list.findIndex(c => c.name === HIGHLIGHT_NAME);
    if (hi >= 0) PAGER['clients'] = Math.floor(hi / PAGER_SIZE) + 1;
  }
  const pg = pagerSlice('clients', list);
  SHOWN = pg.start + pg.rows.length;
  if (!list.length) { el.innerHTML = '<div class="empty">' +
    (EXP_ONLY ? 'No expired keys on this server.' : 'No keys found.') + '</div>'; }
  else {
    el.innerHTML = pg.rows.map(clientCardHtml).join('');
  }
  // v6.2.29 (W3, item 1): the searched key's solid Violet card
  // scrolls into view once (it may sit far down its original
  // sort position); the highlight clears on the next
  // filter/sort/list change.
  if (HIGHLIGHT_NAME && !HIGHLIGHT_SCROLLED) {
    const hit = el.querySelector('.card.client.search-highlight');
    if (hit) {
      hit.scrollIntoView({ block: 'center' });
      HIGHLIGHT_SCROLLED = true;
      setTimeout(clearHighlight, 60000);
    }
  }
  updateClientListFooter(list);
  updateSelBar();
  fitKeyNames(); // v6.2.12: key names shrink to fit, never "…"
  try { bindScrollArrows(); } catch (e) {}
  restoreMovePicker(); // v6.2.62 (W2, item 3): a quiet re-render must
  // not silently drop an open picker (with its armed row).
}
function updateClientListFooter(list) {
  // v6.3.15 item 16: sample pager — Showing 1-20 of N keys +
  // < 1 2 3 > (current page lime). Backend total note kept.
  const info = document.getElementById('page-info');
  const totalNote = ((typeof TOTAL_CLIENTS !== 'undefined' &&
    typeof ALL_CLIENTS !== 'undefined' &&
    TOTAL_CLIENTS > ALL_CLIENTS.length) ?
    '<div class="pager-info">' + TOTAL_CLIENTS +
    ' total on server</div>' : '');
  info.innerHTML = pagerHtml('clients', list.length) + totalNote;
  const lm = document.getElementById('load-more');
  if (lm) lm.style.display = 'none';
}
/* v6.2.85: chunk append — Load more / scroll builds ONLY the next
   PAGE_SIZE cards and appends them; the rows already on screen
   (expanded cards, checkbox state, scroll) are never rebuilt.
   Filter/sort/search still run over ALL_CLIENTS in
   filteredClients(), so counts and matches cover every key. */
function loadMoreClients() {
  // v6.3.15 item 16: pagination replaces Load-more/infinite.
  PAGER['clients'] = (PAGER['clients'] || 1) + 1;
  renderClients();
}
let LOAD_MORE_OBSERVER = null;
function bindLoadMoreObserver() {
  // v6.3.15 item 16: no infinite scroll — pages only.
}
function filterClients() { SHOWN = PAGE_SIZE; PAGER['clients'] = 1; renderClients(); }
/* v6.2.97 (item 10): every copied link's fragment carries the
   GB — #Name_200GB_D_M_YYYY. Name + date come from the REAL key
   name (strip its __D_M_YYYY suffix, re-add it after the GB);
   the real key name itself never changes. A name without a date
   suffix gets #Name_200GB; an unknown/zero limit gets the name
   (and date) with no GB segment — never a fake 0GB. */
function keyFragment(name, gbInt) {
  const raw = String(name || '');
  const m = raw.match(/^(.*?)__(\d{1,2})[_-](\d{1,2})[_-](\d{4})$/);
  const base = m ? m[1] : raw;
  const gb = Math.round(Number(gbInt) || 0);
  let frag = base + (gb > 0 ? '_' + gb + 'GB' : '');
  if (m) frag += '_' + m[2] + '_' + m[3] + '_' + m[4];
  return frag;
}
function resolveGbInt(serverId, name, gb) {
  // Explicit GB from the render site / result payload wins; else
  // the key record this page already holds (server list, overview
  // buckets, search hits — findClientRecord).
  const g = Math.round(Number(gb) || 0);
  if (g > 0) return g;
  try {
    const c = findClientRecord(serverId, name);
    if (c && c.limit) return Math.round(c.limit / 1073741824);
    if (c && c.limit_h) {
      const n = parseFloat(String(c.limit_h).replace(/[^0-9.]/g, ''));
      if (n > 0) return Math.round(n);
    }
  } catch (e) { /* no record: fragment without GB */ }
  return 0;
}
function withGbFragment(link, serverId, name, gb) {
  if (!link || !name) return link;
  const frag = keyFragment(name, resolveGbInt(serverId, name, gb));
  return String(link).split('#')[0] + '#' + encodeURIComponent(frag);
}
async function copyLink(serverId, name, btn, proto, gb, msg, card) {
  card = card || (btn && btn.closest ? btn.closest('.card') : null);
  if (btn) btn.disabled = true;
  try {
    /* v6.3.41: fetch runs inside the clipboard-write promise so
       the write itself starts in the tap/slide gesture — no
       permission prompt. */
    const textPromise = (async () => {
      if (proto === 'vless') {
        const j = await api('/api/server/' + serverId +
          '/vless-link/' + encodeURIComponent(name));
        return withGbFragment(j.links.ws || j.link, serverId,
          name, gb);
      }
      const j = await api('/api/server/' + serverId + '/link/' +
        encodeURIComponent(name));
      return withGbFragment(j.link, serverId, name, gb);
    })();
    await copyTextPromise(textPromise,
      msg || copiedToast(name,
        proto === 'vless' ? 'Vless' : 'Outline'), card);
  } catch (e) { toast('Failed: ' + e.message); }
  if (btn) btn.disabled = false;
}
async function copyVlessLink(serverId, name, which, btn, gb, msg, card) {
  card = card || (btn && btn.closest ? btn.closest('.card') : null);
  if (btn) btn.disabled = true;
  try {
    const textPromise = (async () => {
      const j = await api('/api/server/' + serverId +
        '/vless-link/' + encodeURIComponent(name));
      const link = j.links[which];
      if (!link) throw new Error('no ' + which.toUpperCase() +
        ' link on this server');
      return withGbFragment(link, serverId, name, gb);
    })();
    await copyTextPromise(textPromise,
      msg || copiedToast(name, 'Vless'), card);
  } catch (e) { toast('Failed: ' + e.message); }
  if (btn) btn.disabled = false;
}
/* v6.2.26 (item 13): the ALWAYS-present Vless button. The WS and
   XHTTP links are read separately from the panel's own
   /vless-link response (j.links.ws / j.links.xhttp) — never
   inferred from a host. 2 links -> the Vless-W / Vless-X copy
   buttons appear in the .vless-row under the grid (each copies
   its own link via copyVlessLink). 1 link -> copied directly
   (covers a future Marzban plain-TCP VLESS single link, which
   lands under its own network key in j.links). 0 links, or the
   panel saying the server has no VLESS at all -> the toast.
   The row is transient DOM: the next renderClients() wipes it. */
async function handleVlessBtn(serverId, name, btn, gb) {
  const card = btn.closest ? btn.closest('.card') : null;
  const row = card ? card.querySelector('.vless-row') : null;
  const n = esc(name).replace(/'/g, "\\'");
  const noVless = 'This server has no Vless key';
  btn.disabled = true;
  try {
    const j = await api('/api/server/' + serverId + '/vless-link/' + encodeURIComponent(name));
    const links = j.links || {};
    const ws = links.ws || null;
    const xh = links.xhttp || null;
    const all = [];
    [ws, xh].forEach(l => { if (l && all.indexOf(l) < 0) all.push(l); });
    Object.keys(links).forEach(k => {
      if (k !== 'ws' && k !== 'xhttp' && k !== 'primary' &&
          links[k] && all.indexOf(links[k]) < 0) all.push(links[k]);
    });
    if (ws && xh) {
      if (row) {
        row.innerHTML =
          '<button class="btn ghost sm" onclick="copyVlessLink(' + serverId + ', \'' + n + '\', \'ws\', this, ' + resolveGbInt(serverId, name, gb) + ')">Vless-W</button>' +
          '<button class="btn ghost sm" onclick="copyVlessLink(' + serverId + ', \'' + n + '\', \'xhttp\', this, ' + resolveGbInt(serverId, name, gb) + ')">Vless-X</button>';
        row.style.display = '';
      }
    } else if (all.length === 1) {
      await copyText(withGbFragment(all[0], serverId, name, gb), copiedToast(name, 'Vless'), card);
    } else if (all.length > 1) {
      if (row) {
        row.innerHTML = all.map(l =>
          '<button class="btn ghost sm" onclick="copyText(\'' +
          esc(withGbFragment(l, serverId, name, gb)) + '\', \'Vless link copied\')">Vless</button>').join('');
        row.style.display = '';
      }
    } else {
      toast(noVless);
    }
  } catch (e) {
    // "no VLESS on this server" (Marzban / no inbound / unknown
    // client) is the same 0-link case, not a failure to report.
    if (/client not found|no VLESS inbound|VLESS is 3X-UI only/i.test(e.message || '')) toast(noVless);
    else toast('Failed: ' + e.message);
  }
  btn.disabled = false;
}
/* v6.2.25 (item bb1) Key Doctor: one tap diagnoses a key — server
   up? key enabled? GB left? expiry? The verdict is one plain line
   plus the individual checks. v6.2.66: the panel DOES test-connect
   the key itself now (panel-side probe in ssprobe.py, shown in the
   test-connect check); the probe only proves this key's tunnel
   works from the panel, not the customer's network. */
async function diagnoseKey(serverId, name, btn) {
  btn.disabled = true;
  const card = btn.closest('.card');
  let box = card ? card.querySelector('.diag-box') : null;
  if (!box && card) {
    box = document.createElement('div');
    box.className = 'diag-box';
    btn.insertAdjacentElement('afterend', box);
  }
  if (box) box.innerHTML = '<div class="spin">Diagnosing…</div>';
  try {
    const j = await api('/api/server/' + serverId + '/clients/' +
      encodeURIComponent(name) + '/diagnose', {method: 'POST'});
    if (box) {
      box.innerHTML = '<div class="diag-verdict">' + esc(j.verdict) + '</div>' +
        j.checks.map(c =>
          '<div class="diag-check"><span class="diag-mark ' +
          (c.ok === true ? 'ok' : c.ok === false ? 'bad' : 'na') + '">' +
          (c.ok === true ? '✓' : c.ok === false ? '✗' : '?') + '</span>' +
          '<span><b>' + esc(c.label) + '</b>' +
          (c.detail ? ' — ' + esc(c.detail) : '') + '</span></div>').join('') +
        (j.action ? '<div class="muted small" style="margin-top:6px">' + esc(j.action) + '</div>' : '');
    }
  } catch (e) {
    if (box) box.innerHTML = '<div class="error">Diagnose failed: ' + esc(e.message) + '</div>';
  }
  btn.disabled = false;
}
// Two-click arm: first click arms the button ("Sure?"), second click
// runs the destructive action. No window.confirm() — automated browsers
// auto-dismiss those dialogs.
// v6.2.62 (W2, item 3 — the same fix as the Change Server arm): NO 4s
// expiry any more. The old timer disarmed between slow taps, so the
// second tap silently re-armed instead of running ("nothing
// happened"). The arm now persists until the second tap, and it is
// bound to the BUTTON ELEMENT that was armed: a re-render replaces
// the button, so a tap on the NEW button re-arms (never runs
// unconfirmed), while the same button's second tap — however late —
// still runs.
const ARMED = {}; // two-click confirm state: key -> {btn, orig label}
function armOrRun(key, btn, armLabel, run) {
  const cur = ARMED[key];
  if (cur && cur.btn === btn) {
    delete ARMED[key];
    btn.textContent = cur.orig;
    run();
    return;
  }
  if (cur && cur.btn && cur.btn.isConnected) cur.btn.textContent = cur.orig;
  ARMED[key] = {btn: btn, orig: btn.textContent};
  btn.textContent = armLabel;
}
async function deleteKey(serverId, name, btn, proto) {
  armOrRun('del:' + (proto || 'outline') + ':' + name, btn, 'Sure?', async () => {
    clearQuietSync();
    try {
      const url = proto === 'vless'
        ? '/api/server/' + serverId + '/delete-vless-key'
        : '/api/server/' + serverId + '/delete-key';
      await api(url, {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({name})});
      toast('Deleted ' + name);
      // v6.3.14 item 1: gone from KEYS TO CHECK at once.
      try {
        const drop = rows => (rows || []).filter(r =>
          !(r.server_id === serverId && (r.key || r.name) === name));
        if (OV_CHECK_KEYS) OV_CHECK_KEYS.keys = drop(OV_CHECK_KEYS.keys);
        if (OV_CHECK_KEYS_BY_OWNER) Object.values(OV_CHECK_KEYS_BY_OWNER)
          .forEach(b => { if (b) b.keys = drop(b.keys); });
      } catch (e) {}
      applyKeyPatch(serverId, name, {remove: true});
      scheduleQuietSync(serverId);
    } catch (e) { toast('Delete failed: ' + e.message); }
  });
}
/* v6.2.96 (item 4): GB Reset — takes Renew's spot on every key
   card (same ghost sm style, no gold). Confirm dialog first,
   then the proto-aware gb-reset endpoint; the card's used GB
   drops to 0 at once (applyKeyPatch) and a quiet sync follows. */
function confirmGbReset(serverId, name, btn, proto) {
  const n = esc(name).replace(/'/g, "\\'");
  openActionModal('GB Reset — ' + name,
    '<p class="muted">Reset used GB to 0? The key, its expiry ' +
    'and its GB limit stay the same.</p>' +
    '<div style="height:12px"></div>' +
    '<div class="row"><button class="btn" style="flex:1" onclick="submitGbReset(' +
    serverId + ', \'' + n + '\', this, \'' + (proto || 'outline') +
    '\')">Reset GB</button>' +
    '<button class="btn ghost" style="flex:1" onclick="closeActionModal()">Cancel</button></div>');
}
async function submitGbReset(serverId, name, btn, proto) {
  clearQuietSync();
  if (btn) btn.disabled = true;
  try {
    const base = proto === 'vless'
      ? '/api/server/' + serverId + '/vless-clients/' + encodeURIComponent(name)
      : '/api/server/' + serverId + '/clients/' + encodeURIComponent(name);
    const j = await api(base + '/gb-reset',
      {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
    if (j && j.ok === false) throw new Error(j.error || 'failed');
    closeActionModal();
    toast('GB reset — ' + name + ' used 0.0 GB');
    const rec = findClientRecord(serverId, name);
    const patch = {used: 0};
    // A GB-exhausted key is Active again once used is 0 (unless
    // disabled or date-expired — those keep their status).
    if (rec && rec.enable !== false && rec.status !== 'disabled' &&
        (!rec.expiry || rec.expiry > Date.now() / 1000)) patch.status = 'active';
    applyKeyPatch(serverId, name, patch);
    scheduleQuietSync(serverId);
  } catch (e) {
    toast('GB Reset failed: ' + e.message);
    if (btn) btn.disabled = false;
  }
}
/* v6.2.4: Sub-info — the dialog that replaced the Swap button on
   every key card (dashboard rows + server-page cards). It shows the
   subscription info the card already holds: customer name, status,
   traffic used vs total GB with a progress bar, expiry + days left
   (or "never"), and protocol. The record is looked up in the lists
   the page already has (ALL_CLIENTS on the server page, the overview
   buckets on the dashboard) — no extra request. */
function findClientRecord(serverId, name) {
  if (typeof ALL_CLIENTS !== 'undefined' && ALL_CLIENTS) {
    const c = ALL_CLIENTS.find(x => x.name === name);
    if (c) return c;
  }
  const buckets = [];
  if (typeof OV_BY_OWNER !== 'undefined' && OV_BY_OWNER) {
    Object.values(OV_BY_OWNER).forEach(o => {
      ['expiring', 'low_gb', 'expired'].forEach(k =>
        (o[k] || []).forEach(c => buckets.push(c)));
    });
  }
  if (typeof OV_TOTAL !== 'undefined' && OV_TOTAL) {
    ['expiring', 'low_gb', 'expired'].forEach(k =>
      (OV_TOTAL[k] || []).forEach(c => buckets.push(c)));
  }
  const hit = buckets.find(c => c.server_id === serverId && c.name === name);
  if (hit) return hit;
  // v6.2.97 (item 10): dashboard search hits carry the limit too —
  // a copy from a search row resolves its GB from here.
  try {
    if (typeof LAST_SEARCH !== 'undefined' && LAST_SEARCH) {
      return LAST_SEARCH.find(c => c.server_id === serverId &&
        c.name === name) || null;
    }
  } catch (e) { /* no search state on this page */ }
  return null;
}
function openSubInfo(serverId, name, proto, gb) {
  const c = findClientRecord(serverId, name);
  if (!c) { toast('Could not load this key — refresh the page and try again'); return; }
  const exp = c.expiry || 0;
  let days = 'never';
  if (exp) {
    const left = Math.floor((exp - Date.now() / 1000) / 86400);
    days = left > 0 ? left + ' day' + (left === 1 ? '' : 's') + ' left'
      : left === 0 ? 'expires today' : 'expired';
  }
  const protoLabel = c.protocol === 'both' ? 'Outline + VLESS'
    : c.protocol === 'vless' ? 'VLESS' : 'Outline';
  openActionModal('Subscription info — ' + c.name,
    '<div class="subinfo">' +
    '<div class="subinfo-row"><span class="muted">Customer</span><b>' + esc(c.name) + '</b></div>' +
    '<div class="subinfo-row"><span class="muted">Status</span><span class="status ' + c.status + '">' + esc(statusText(c.status)) + '</span></div>' +
    '<div class="subinfo-row"><span class="muted">Traffic</span><b>' + esc(c.used_h) + ' / ' + esc(c.limit_h) + '</b></div>' +
    '<div class="bar" style="margin:2px 0 8px"><i style="width:' + (c.pct || 0) + '%"></i></div>' +
    '<div class="subinfo-row"><span class="muted">Expiry</span><b>' + esc(c.expiry_h) + '</b></div>' +
    '<div class="subinfo-row"><span class="muted">Days left</span><b>' + days + '</b></div>' +
    '<div class="subinfo-row"><span class="muted">Protocol</span><b>' + protoLabel + '</b></div>' +
    '</div>' +
    '<div id="subinfo-links"><div class="muted small">Loading link…</div></div>' +
    '<div style="height:14px"></div>' +
    '<button class="btn ghost block" onclick="closeActionModal()">Close</button>');
  // v6.2.6: the client's SUBSCRIPTION link only — what 3xui shows in
  // Sub-info. The ss:// / vless:// key links already have their own
  // copy buttons on the key card, so they do NOT belong here.
  loadSubInfoLinks(serverId, name, resolveGbInt(serverId, name, gb));
}
/* v6.2.6: fetch the client's subscription link for the Sub-info
   dialog — one link, one Copy button. When the server has no
   subscription link for this key, say so plainly (never a guessed
   or broken link). */
async function loadSubInfoLinks(serverId, name, gb) {
  const box = document.getElementById('subinfo-links');
  if (!box) return;
  try {
    const j = await api('/api/server/' + serverId + '/subscription-link/' + encodeURIComponent(name));
    if (!j.url) throw new Error(j.error || 'No subscription link for this key');
    box.innerHTML =
      '<div class="muted small" style="margin-top:10px">Subscription link:</div>' +
      '<div class="linkbox" id="subinfo-link">' +
      esc(withGbFragment(j.url, serverId, name, gb)) + '</div>' +
      '<button class="btn block" onclick="copyText(document.getElementById(\'subinfo-link\').textContent, \'Subscription link copied\')">Copy subscription link</button>';
  } catch (e) {
    box.innerHTML = '<div class="muted small" style="margin-top:10px">No subscription link available for this key.</div>';
  }
}
// v6.2.4: no UI button calls swapKey any more (Sub-info replaced Swap
// on every key card); the function stays for the retained /swap
// endpoint (the backend swap is fixed for dual customers in 6.2.4).
async function swapKey(serverId, name, btn, proto) {
  clearQuietSync();
  armOrRun('swap:' + (proto || 'outline') + ':' + name, btn, 'Swap?', async () => {
    btn.disabled = true;
    try {
      const base = proto === 'vless'
        ? '/api/server/' + serverId + '/vless-clients/' + encodeURIComponent(name)
        : '/api/server/' + serverId + '/clients/' + encodeURIComponent(name);
      const j = await api(base + '/swap',
        {method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'});
      if (proto === 'vless') {
        showActionResult(j.name, j.links.ws || j.link,
          'Swapped — new UUID, same name / expiry / GB', j.links.xhttp,
          j.gb || Math.round((j.limit || 0) / 1073741824));
      } else {
        // v6.1.5: a dual customer also swapped its VLESS side (new
        // UUID) — show its XHTTP link as the second link.
        showActionResult(j.name, j.link,
          j.links ? 'Swapped — new password + new UUID, same name / expiry / GB'
                  : 'Swapped — new password, same name / expiry / GB',
          j.links ? j.links.xhttp : undefined,
          j.gb || Math.round((j.limit || 0) / 1073741824));
      }
      toast('Swapped ' + name);
      // fresh password/UUID => used traffic resets to 0; it is a new key now
      applyKeyPatch(serverId, name, {used: 0, limit: j.limit || undefined,
        created_at: j.created_at || undefined});
      scheduleQuietSync(serverId);
    } catch (e) { toast('Swap failed: ' + e.message); }
    btn.disabled = false;
  });
}
async function toggleKey(serverId, name, enable, btn, proto) {
  clearQuietSync();
  btn.disabled = true;
  try {
    const base = proto === 'vless'
      ? '/api/server/' + serverId + '/vless-clients/' + encodeURIComponent(name)
      : '/api/server/' + serverId + '/clients/' + encodeURIComponent(name);
    const j = await api(base + '/toggle',
      {method: 'POST', headers: {'Content-Type': 'application/json'},
       body: JSON.stringify({enable})});
    toast((j.enable ? 'Enabled ' : 'Disabled ') + name);
    applyKeyPatch(serverId, name, {enable: j.enable, status: j.status});
    scheduleQuietSync(serverId);
  } catch (e) { toast('Failed: ' + e.message); }
  btn.disabled = false;
}
/* ---- shared Renew / Edit-GB modal (base.html #action-modal) ---- */
function openActionModal(title, bodyHtml) {
  // v6.2.98 (item 2): a fresh modal never inherits the From
  // popup's tap-anywhere jump or countdown timer.
  clearFromInfoState();
  document.getElementById('action-title').textContent = title;
  document.getElementById('action-body').innerHTML = bodyHtml;
  document.getElementById('action-body').style.display = '';
  document.getElementById('action-result').style.display = 'none';
  document.getElementById('action-modal').classList.add('open');
}
function closeActionModal() {
  clearFromInfoState();
  document.getElementById('action-modal').classList.remove('open');
}
function showActionResult(name, link, note, link2, gb) {
  // v6.2.97 (item 10): the displayed (and copied) links carry
  // the GB fragment, like every other copy path.
  link = withGbFragment(link, null, name, gb);
  link2 = withGbFragment(link2, null, name, gb);
  document.getElementById('action-result-name').textContent =
    name + (note ? '  •  ' + note : '');
  const lb = document.getElementById('action-result-link');
  const cb = document.getElementById('action-copy-btn');
  if (link) {
    lb.textContent = link; lb.style.display = '';
    cb.style.display = '';
  } else {
    lb.style.display = 'none'; cb.style.display = 'none';
  }
  // v6: VLESS results carry a second link (XHTTP) with its own copy button.
  const wrap2 = document.getElementById('action-result-link2-wrap');
  const lb2 = document.getElementById('action-result-link2');
  if (link2) {
    lb2.textContent = link2; wrap2.style.display = '';
  } else if (wrap2) {
    wrap2.style.display = 'none';
  }
  document.getElementById('action-body').style.display = 'none';
  document.getElementById('action-result').style.display = '';
}
/* v6.2.4: the +1M/+2M/+3M buttons SELECT the duration (highlighted,
   default +1M) and do NOT submit any more — the SAVE button performs
   the renew with the selected months. (Before, each button submitted
   at once; on a dual customer the renew 502'd — the panel's update
   renamed both sides, so the second update failed — and the user saw
   only Error 502 with a Cancel button. The backend fix is in
   panels.py renew_merged_client.) */
let RENEW_MONTHS = 1;
function selectRenewMonths(btn, months) {
  RENEW_MONTHS = months;
  const seg = btn.parentElement;
  if (seg) seg.querySelectorAll('button').forEach(b =>
    b.classList.toggle('sel', b === btn));
}
function openRenewModal(serverId, name, proto) {
  RENEW_MONTHS = 1;
  openActionModal('Renew key — ' + name,
    '<p class="muted">Pick a duration, then tap Save. New expiry = old expiry + 30 / 60 / 90 days. ' +
    'The key is renamed to the new date. GB stays the same.</p>' +
    '<div style="height:12px"></div>' +
    '<div class="seg">' +
    '<button type="button" class="sel" onclick="selectRenewMonths(this, 1)">+1M</button>' +
    '<button type="button" onclick="selectRenewMonths(this, 2)">+2M</button>' +
    '<button type="button" onclick="selectRenewMonths(this, 3)">+3M</button>' +
    '</div><div style="height:10px"></div>' +
    '<div class="row"><button class="btn" style="flex:1" onclick="submitRenew(' + serverId + ', \'' + esc(name).replace(/'/g, "\\'") + '\', RENEW_MONTHS, this, \'' + (proto || 'outline') + '\')">Save</button>' +
    '<button class="btn ghost" style="flex:1" onclick="closeActionModal()">Cancel</button></div>');
}
async function submitRenew(serverId, name, months, btn, proto) {
  clearQuietSync();
  btn.disabled = true;
  try {
    const base = proto === 'vless'
      ? '/api/server/' + serverId + '/vless-clients/' + encodeURIComponent(name)
      : '/api/server/' + serverId + '/clients/' + encodeURIComponent(name);
    const j = await api(base + '/renew',
      {method: 'POST', headers: {'Content-Type': 'application/json'},
       body: JSON.stringify({months})});
    if (proto === 'vless') {
      showActionResult(j.name, j.links.ws || j.link,
        'renewed +' + months + 'M • ' + j.gb + ' GB • exp ' + j.expiry_h, j.links.xhttp, j.gb);
    } else {
      // v6.1.5: a dual customer also renewed its VLESS side — show
      // its XHTTP link as the second link.
      showActionResult(j.name, j.link,
        'renewed +' + months + 'M • ' + j.gb + ' GB • exp ' + j.expiry_h,
        j.links ? j.links.xhttp : undefined, j.gb);
    }
    toast('Renewed → ' + j.name);
    applyKeyPatch(serverId, name, {name: j.name, expiry: j.expiry,
      expiry_h: j.expiry_h, limit: j.gb * 1073741824, is_new: true});
    scheduleQuietSync(serverId);
  } catch (e) { toast('Renew failed: ' + e.message); }
  btn.disabled = false;
}
/* ---------- Edit key (v3): custom GB + custom expiry date ---------- */
function nameDateISO(name) {
  // Name__D_M_YYYY -> YYYY-MM-DD for the date input.
  const m = (name || '').match(/__(\d{1,2})[_-](\d{1,2})[_-](\d{4})$/);
  if (!m) return '';
  return m[3] + '-' + m[2].padStart(2, '0') + '-' + m[1].padStart(2, '0');
}
function baseNameOf(name) {
  // v6.2.4: the customer name = the part before the __D_M_YYYY date
  // suffix (a dateless name is its own base name).
  return (name || '').replace(/__\d{1,2}[_-]\d{1,2}[-_]\d{4}$/, '');
}
let EDIT_PRESET_TAPPED = false; // v6.2.96: user tapped a preset in Edit = extension
function openEditModal(serverId, name, gbPrefill, datePrefill, proto) {
  calClose();
  EDIT_PRESET_TAPPED = false;
  let gbVal = gbPrefill, dateVal = datePrefill;
  // v6.2.5: the Edit box holds the FULL key name (item 7) — it
  // needs the record, so look it up whenever it is around.
  const list = (typeof ALL_CLIENTS !== 'undefined' ? ALL_CLIENTS : []);
  const c = list.find(x => x.name === name) || findClientRecord(serverId, name);
  if (c) {
    if (gbVal == null) gbVal = Math.round((c.limit || 0) / 1073741824) || 400;
    if (!dateVal) dateVal = nameDateISO(name);
  }
  if (gbVal == null) gbVal = 400;
  if (!dateVal) dateVal = '';
  openActionModal('Edit key — ' + name,
    '<label>Customer name</label>' +
    '<input id="edit-name" type="text" value="' + esc(name) + '">' +
    '<div style="height:12px"></div>' +
    // v6.2.53 (item 1): Preset / Actual price / Credit — the same
    // fields as Add Key, pre-filled with the key's CURRENT values
    // (see the population code after openActionModal). An edited
    // key is treated as a NEW key under the EDITOR, in the final
    // edited state — so every field here is editable.
    '<label>Preset</label>' +
    '<div class="seg" id="edit-months"></div>' +
    '<div class="muted small" style="margin:4px 0 10px">Preset term counts from today (the edit day).</div>' +
    '<label>Actual price (Ks)</label>' +
    '<input id="edit-price" type="number" min="1" step="1" placeholder="Preset price">' +
    '<label>GB limit</label>' +
    '<input id="edit-gb" type="number" min="1" step="1" value="' + gbVal + '">' +
    '<div class="seg" style="margin:8px 0 14px">' +
    [400, 500, 1000, 1500].map(gb =>
      '<button type="button" onclick="document.getElementById(\'edit-gb\').value=' + gb + '">' + gb + ' GB</button>'
    ).join('') + '</div>' +
    '<label>Custom expiry date</label>' +
    // v6.2.59 (item 3): the calendar is back, day-first — same
    // custom popup as Add Key (see calOpen); typing still works.
    '<div class="cal-wrap">' +
    '<input id="edit-date" type="text" inputmode="numeric" placeholder="dd / mm / yyyy" autocomplete="off" value="' + isoToDMY(dateVal) + '">' +
    '</div>' +
    '<label>Custom expiry time</label>' +
    '<input id="edit-time" type="time">' +
    '<div style="height:12px"></div>' +
    '<label class="credit-check"><input type="checkbox" id="edit-credit">' +
    '<span><b>Credit — customer pays later</b><br>' +
    '<span class="muted small">Not counted as a sale until Paid.</span></span></label>' +
    '<label class="credit-check" style="margin-top:10px"><input type="checkbox" id="edit-dont-count">' +
    '<span><b>Don\'t count this key as a sale</b><br>' +
    '<span class="muted small">It won\'t appear in any sales list.</span></span></label>' +
    // v6.2.59 (item 1): TG / VIBER, same as Add Key — below
    // Don't count, mutually exclusive, pre-filled from the
    // stored channel (nothing ticked = Facebook).
    '<div class="src-row">' +
    '<label class="credit-check src-check"><input type="checkbox" id="edit-src-tg">' +
    '<span><b>TG</b></span></label>' +
    '<label class="credit-check src-check"><input type="checkbox" id="edit-src-viber">' +
    '<span><b>VIBER</b></span></label>' +
    '</div>' +
    '<div style="height:12px"></div>' +
    '<div class="row"><button class="btn" id="edit-save" style="flex:1" onclick="submitEdit(' + serverId + ', \'' + esc(name).replace(/'/g, "\\'") + '\', this, \'' + (proto || 'outline') + '\')">Save changes</button>' +
    '<button class="btn ghost" style="flex:1" onclick="closeActionModal()">Cancel</button></div>');
  // v6.2.53 (item 1): pre-fill the new fields with the key's
  // CURRENT values. The preset tier matching the key's current
  // (months, GB) is pre-selected; a custom key (no tier matches)
  // leaves no tier selected, and the server then recomputes the
  // term from the edit day. The months come from created_at +
  // expiry — the same rule the scan uses for a sale's months.
  EDIT_PROTO = (proto === 'both' || !proto) ? 'outline' : proto;
  renderPresetButtons('edit-months', EDIT_PROTO);
  const nowSec = Math.floor(Date.now() / 1000);
  const curMonths = c ? monthsForDuration(c.created_at || nowSec, c.expiry || 0) : 0;
  const em = document.getElementById('edit-months');
  if (em) {
    em.querySelectorAll('button').forEach(b => b.classList.remove('sel'));
    const tiers = (MY_PRESETS && MY_PRESETS[EDIT_PROTO]) || [];
    const idx = tiers.findIndex(t => t.months === curMonths && t.gb === gbVal);
    if (idx >= 0) {
      const btns = em.querySelectorAll('button');
      if (btns[idx]) btns[idx].classList.add('sel');
    }
    // v6.2.58 (item 7): remember the tier that is green NOW, so
    // presetRestore re-lights this tier (not a stale one from a
    // previous Edit); a custom key (no tier) remembers none.
    presetRemember('edit-months');
    if (idx < 0 && PRESET_STATE['edit-months']) {
      PRESET_STATE['edit-months'].months = null;
      PRESET_STATE['edit-months'].gb = null;
    }
    em.addEventListener('click', (ev) => {
      // v6.2.96: tapping a preset tier (even the same tier) is an
      // EXTENSION from the edit day; merely opening Edit with the
      // current tier pre-selected is not. GB follows the tier.
      if (ev.target && ev.target.closest && ev.target.closest('button')) {
        EDIT_PRESET_TAPPED = true;
        const t = selectedTier('edit-months');
        const gbEl = document.getElementById('edit-gb');
        if (t && gbEl && t.gb) gbEl.value = t.gb;
      }
      prefillEditPrice();
    });
  }
  // Actual price: the recorded price wins; else the tier price.
  // A recorded price that IS the pre-selected tier's price is a
  // tier price, not a custom one — a tier change may refill it.
  const ep = document.getElementById('edit-price');
  EDIT_PRICE_PREFILLED = null;
  if (ep) {
    const recPrice = (c && c.actual_price_ks) ? c.actual_price_ks : 0;
    if (recPrice > 0) {
      ep.value = recPrice;
      const tp = presetPriceForEdit();
      if (tp !== null && tp === recPrice) EDIT_PRICE_PREFILLED = recPrice;
    } else {
      prefillEditPrice();
    }
  }
  // Credit: the key's current credit state.
  const ec = document.getElementById('edit-credit');
  if (ec) ec.checked = !!(c && c.is_credit);
  // v6.2.58 (item 4): Don't count — the key's stored value.
  const dc = document.getElementById('edit-dont-count');
  if (dc) dc.checked = !!(c && c.dont_count);
  // v6.2.59 (item 1): TG / VIBER — the key's stored channel.
  const tgE = document.getElementById('edit-src-tg');
  const vbE = document.getElementById('edit-src-viber');
  if (tgE) tgE.checked = !!(c && c.channel === 'tg');
  if (vbE) vbE.checked = !!(c && c.channel === 'viber');
  // Mutually exclusive, like Add (server.html): ticking one
  // unticks the other; unticking both = Facebook.
  if (tgE) tgE.addEventListener('change', () => {
    if (tgE.checked && vbE) vbE.checked = false;
  });
  if (vbE) vbE.addEventListener('change', () => {
    if (vbE.checked && tgE) tgE.checked = false;
  });
  // v6.2.58 (items 6+7): day-first date typing; focus on any
  // custom field turns the preset green off, green returns when
  // all customs are back at the values the dialog opened with.
  bindDMYInput(document.getElementById('edit-date'));
  // v6.2.59 (item 3) + v6.2.61 (item 4): the calendar popup on
  // the date field — opened by tapping the field itself now.
  bindCalPicker('edit-date');
  bindPresetCustomFields('edit-months',
    {price: 'edit-price', gb: 'edit-gb', date: 'edit-date'},
    () => EDIT_PROTO);
  presetCaptureOpen('edit-months',
    {price: 'edit-price', gb: 'edit-gb', date: 'edit-date'});
}
async function submitEdit(serverId, name, btn, proto) {
  clearQuietSync();
  const gbRaw = document.getElementById('edit-gb').value;
  const dateRaw = (document.getElementById('edit-date').value || '').trim();
  const gb = parseFloat(gbRaw);
  const body = {};
  if (gbRaw !== '' && !isNaN(gb) && gb > 0) body.gb = gb;
  // v6.2.5 (item 7): the box holds the FULL name — what is typed is
  // the new name, verbatim. The date field is only sent when it
  // differs from the name's own date (a date-only change renames the
  // key to that date); when the typed name carries a date that
  // disagrees with the field, the typed name wins.
  const nameRaw = (document.getElementById('edit-name').value || '').trim();
  if (nameRaw && nameRaw !== name) body.full_name = nameRaw;
  // v6.2.58 (item 6): the date is typed day-first (dd / mm / yyyy).
  if (dateRaw !== '') {
    const isoDate = parseDMY(dateRaw);
    if (!isoDate) { toast('Pick a valid date'); return; }
    if (isoDate !== nameDateISO(name)) body.expiry_date = isoDate;
  }
  // v6.2.59 (item 3): the custom expiry time is back — same rule
  // as Bulk Create: it only applies with a custom date. The field
  // opens BLANK on purpose (the stored expiry keeps the panel
  // default when untouched — a 3X-UI key's stored time is the
  // midnight AFTER its date, so pre-filling it would shorten the
  // key by a day); a time-only change moves the expiry without
  // renaming (see _edit_target_and_expiry in panels.py).
  const timeRaw = (document.getElementById('edit-time').value || '').trim();
  if (timeRaw !== '' && dateRaw === '') {
    toast('Pick a custom date to go with the time'); return;
  }
  if (timeRaw !== '') {
    if (!/^\d{2}:\d{2}$/.test(timeRaw)) { toast('Pick a valid time'); return; }
    body.expiry_time = timeRaw;
  }
  // v6.2.53 (items 1+2): the Preset / Actual Price / Credit fields.
  // months = the picked preset tier (the server recomputes the term
  // from the edit day when no tier is picked); actual_price = the
  // typed price; credit = the checkbox state, always sent — an edit
  // refreshes the sale/credit record under the EDITOR.
  const tier = selectedTier('edit-months');
  if (tier) body.months = tier.months;
  // v6.2.96: explicit preset extension (term from edit day, sale
  // on edit day). A custom expiry date / typed full name wins
  // instead (custom added-days bucketing on the server).
  if (tier && EDIT_PRESET_TAPPED && !body.expiry_date && !body.full_name) {
    body.extend_months = tier.months;
    if (tier.gb) body.gb = tier.gb;
  }
  const priceRaw = (document.getElementById('edit-price').value || '').trim();
  if (priceRaw !== '') {
    const price = parseInt(priceRaw, 10);
    if (!isNaN(price) && price > 0) body.actual_price = price;
  }
  const creditEl = document.getElementById('edit-credit');
  if (creditEl) body.credit = creditEl.checked;
  // v6.2.58 (item 4): Don't count — always sent, like credit, so
  // unticking re-includes the key in the sales lists.
  const dcEl = document.getElementById('edit-dont-count');
  if (dcEl) body.dont_count = dcEl.checked;
  // v6.2.59 (item 1): source — ALWAYS sent, like Credit /
  // dont_count, so switching back to Facebook (both unticked)
  // sticks. TG wins if both are somehow ticked.
  try {
    if (sessionStorage.getItem('khp_from_check') === serverId + '|' + name)
      body.from_check_keys = true;
  } catch (e) {}
  const tgEl = document.getElementById('edit-src-tg');
  const vbEl = document.getElementById('edit-src-viber');
  body.channel = (tgEl && tgEl.checked) ? 'tg'
    : (vbEl && vbEl.checked) ? 'viber' : '';
  if (!body.gb && !body.expiry_date && !body.full_name && !body.months && !body.actual_price && body.credit === undefined && body.dont_count === undefined) { toast('Change the name, GB, date, preset, price, credit or don\'t-count first'); return; }
  btn.disabled = true; btn.textContent = 'Saving…';
  try {
    const base = proto === 'vless'
      ? '/api/server/' + serverId + '/vless-clients/' + encodeURIComponent(name)
      : '/api/server/' + serverId + '/clients/' + encodeURIComponent(name);
    const j = await api(base + '/edit',
      {method: 'POST', headers: {'Content-Type': 'application/json'},
       body: JSON.stringify(body)});
    if (j.name && j.name !== name) {
      if (proto === 'vless') {
        showActionResult(j.name, j.links.ws || j.link,
          'edited • ' + j.gb + ' GB • exp ' + j.expiry_h +
          (j.credit ? ' • Credit — not counted as a sale until Paid' : ''), j.links.xhttp, j.gb);
      } else {
        // v6.1.5: a dual customer also edited its VLESS side.
        showActionResult(j.name, j.link, 'edited • ' + j.gb + ' GB • exp ' + j.expiry_h +
          (j.credit ? ' • Credit — not counted as a sale until Paid' : ''),
          j.links ? j.links.xhttp : undefined, j.gb);
      }
    } else {
      toast('Updated • ' + j.gb + ' GB • exp ' + j.expiry_h + (j.credit ? ' • Credit' : ''));
      closeActionModal();
    }
    // v6.2.24 (item 2): an EDITED key renders EXPANDED — its new
    // name carries the state, the old name's entry dies with the
    // rename (a rename is still the same key, so it stays open).
    EXPANDED_CARDS.delete(cardCollapseKey(serverId, proto, name));
    markCardExpanded(serverId, proto, j.name);
    // v6.2.18 (item 1): an Edit that EXTENDS the expiry is a
    // renewal — the server stamps renewed_at, and the badge lights
    // here at once. Compare the name-encoded dates (ISO sorts).
    const _ext = nameDateISO(j.name) && nameDateISO(name) &&
      nameDateISO(j.name) > nameDateISO(name);
    applyKeyPatch(serverId, name, {name: j.name, expiry: j.expiry,
      expiry_h: j.expiry_h, limit: j.gb * 1073741824,
      channel: body.channel,
      is_new: _ext ? true : undefined});
    scheduleQuietSync(serverId);
    try { sessionStorage.removeItem('khp_from_check'); } catch (e) {}
  } catch (e) { toast('Failed: ' + e.message); }
  btn.disabled = false; btn.textContent = 'Save changes';
}
function openAddKey() {
  calClose();
  renderPresetButtons('add-months', currentAddProto());
  document.getElementById('add-form').style.display = '';
  document.getElementById('add-result').style.display = 'none';
  const xw = document.getElementById('add-result-xhttp-wrap');
  if (xw) xw.style.display = 'none';
  // v6.2.49 (items 4 + 10): fresh form — credit off, guard dialog
  // hidden. v6.2.60 (item 2): the Actual price box is left EMPTY
  // (blank = the preset price — the sale still records it); the
  // v6.2.49 pre-fill is gone, so nothing refills it here.
  const gd = document.getElementById('add-guard');
  if (gd) gd.style.display = 'none';
  const cb = document.getElementById('add-credit');
  if (cb) cb.checked = false;
  // v6.2.58 (item 4): fresh form — Don't-count off.
  const dcb = document.getElementById('add-dont-count');
  if (dcb) dcb.checked = false;
  // v6.2.57 (item 2): fresh form — source boxes off (Facebook).
  const tg = document.getElementById('add-src-tg');
  if (tg) tg.checked = false;
  const vb = document.getElementById('add-src-viber');
  if (vb) vb.checked = false;
  // v6.2.59 (item 3): fresh form — the custom time off too.
  const tm = document.getElementById('add-time');
  if (tm) tm.value = '';
  const pe = document.getElementById('add-price');
  if (pe) pe.value = '';
  document.getElementById('add-modal').classList.add('open');
  document.getElementById('add-name').focus();
}
function closeAddKey() {
  calClose();
  document.getElementById('add-modal').classList.remove('open');
}
/* v6.2.60 (item 2): the v6.2.49 (item 9) Actual price pre-fill
   is REMOVED — presetPriceForAdd / prefillAddPrice /
   ADD_PRICE_PREFILLED are gone. A Preset pick leaves the Actual
   price box EMPTY (blank = the preset price, the backend falls
   back to the tier price — see api_add_key); the field becomes
   "active" only when the user types a price. The Edit dialog's
   own pre-fill (prefillEditPrice — the key's EXISTING values) is
   untouched. */
/* v6.2.53 (item 1): the Edit dialog's Actual price pre-fill —
   the selected tier's preset price, refilled on a tier change
   only while the user has not typed their own price. (The Add
   dialog's equivalent was removed in v6.2.60 item 2; Edit keeps
   it because Edit shows the key's EXISTING values.)
   EDIT_PROTO is the dialog's protocol (outline/vless),
   set by openEditModal. */
let EDIT_PRICE_PREFILLED = null;
let EDIT_PROTO = 'outline';
function presetPriceForEdit() {
  const tier = selectedTier('edit-months');
  if (!tier || !MY_PRESETS) return null;
  const tiers = MY_PRESETS[EDIT_PROTO] || [];
  const t = tiers.find(x => x.months === tier.months && x.gb === tier.gb);
  return t ? t.price : null;
}
function prefillEditPrice() {
  const el = document.getElementById('edit-price');
  if (!el) return;
  const price = presetPriceForEdit();
  if (price === null) return;
  const cur = (el.value || '').trim();
  if (cur === '' || cur === String(EDIT_PRICE_PREFILLED)) {
    el.value = price;
    EDIT_PRICE_PREFILLED = price;
  }
}
/* v6.2.49 (item 11): the customer name without its date suffix
   (mirrors the server's strip_key_date) — the duplicate check
   compares RAW names, so the same customer with a different
   expiry date still matches. */
function stripKeyDateName(name) {
  const s = (name || '')
    .replace(/[_\-]+\d{1,2}[_\-]\d{1,2}[_\-]\d{4}(end)?$/, '')
    .replace(/^(\d{1,2})[_\-](\d{1,2})[_\-](\d{4})(end)?[_\-]*/, '')
    .replace(/\(\d{1,2}\.\d{1,2}\.\d{4}\)ထိ?$/, '')
    .replace(/[_\-]\d{1,2}\.\d{1,2}\.\d{4}ထိ?$/, '');
  return s || name;
}
/* v6.2.49 (item 10): the create-time guard — problems found in
   the form BEFORE creating, as Burmese lines for the dialog.
   Preset covers BLANK GB/date (blank = preset values); the guard
   catches EXPLICIT wrong typed values: GB typed 0 (unlimited),
   GB very different from the tier (outside half..double — a
   750 GB custom on a 400 GB tier is fine, a 40 GB typo is not),
   expiry uncomputable (no tier, no custom date), and the
   duplicate name (item 11). Empty = all correct, create normally. */
function addKeyGuardProblems() {
  const problems = [];
  const tier = selectedTier('add-months');
  const gbRaw = (document.getElementById('add-gb').value || '').trim();
  const dateRaw = (document.getElementById('add-date').value || '').trim();
  const gb = gbRaw !== '' ? parseFloat(gbRaw) : null;
  const tierNote = (tier && tier.gb)
    ? tier.months + 'M ကီးက ' + tier.gb + ' GB ဖြစ်ရမယ်။' : '';
  if (gb !== null && !isNaN(gb) && gb <= 0) {
    problems.push('GB မထည့်ထားဘူး — ဒီကီးက Unlimited ဖြစ်သွားမယ်။ ' + tierNote);
  } else if (gbRaw === '' && !tier) {
    problems.push('GB မထည့်ထားဘူး — ဒီကီးက Unlimited ဖြစ်သွားမယ်။');
  } else if (gb !== null && !isNaN(gb) && gb > 0 && tier && tier.gb) {
    if (gb < tier.gb * 0.5 || gb > tier.gb * 2) {
      problems.push('GB က ' + gb + ' ပဲ ထည့်ထားတယ် — ' + tierNote);
    }
  }
  if (dateRaw === '' && !tier) {
    problems.push('Expiry date မထည့်ထားဘူး — ဒီကီးက ဘယ်တော့မှ မကုန်ဘူး ဖြစ်သွားမယ်။');
  }
  const raw = (document.getElementById('add-name').value || '').trim();
  if (raw && typeof ALL_CLIENTS !== 'undefined') {
    const hit = ALL_CLIENTS.find(c =>
      stripKeyDateName(c.name).toLowerCase() === raw.toLowerCase());
    if (hit) {
      problems.push(raw + ' ဆိုတဲ့ ကီးက ဒီ server မှာ ရှိနေပြီးသား — နောက်တစ်ကီး ထပ်လုပ်မှာလား။');
    }
  }
  return problems;
}
function closeAddGuard() {
  // "ပြင်မယ်" — back to the form, everything still typed.
  const gd = document.getElementById('add-guard');
  if (gd) gd.style.display = 'none';
  document.getElementById('add-form').style.display = '';
}
/* v6.2.49 (item 10): the guard's "ဒီတိုင်းလုပ်မယ်" button calls
   this, not submitAddKey with an argument — submitAddKey keeps
   its exact signature (the v6.2.27 merged test extracts it by
   that exact string). The flag is consumed by the one create it
   authorises, then reset. */
let ADD_GUARD_OK = false;
function submitAddKeyConfirmed() {
  ADD_GUARD_OK = true;
  submitAddKey();
}
async function submitAddKey() {
  clearQuietSync();
  // v6.2.49 (item 10): the guard runs BEFORE creating (unless
  // the user already chose "ဒီတိုင်းလုပ်မယ်" in the dialog).
  if (!ADD_GUARD_OK) {
    const problems = addKeyGuardProblems();
    if (problems.length) {
      document.getElementById('add-guard-body').innerHTML =
        problems.map(p => esc(p)).join('<br>');
      document.getElementById('add-form').style.display = 'none';
      document.getElementById('add-guard').style.display = '';
      return;
    }
  } else {
    ADD_GUARD_OK = false;
    const gd = document.getElementById('add-guard');
    if (gd) gd.style.display = 'none';
    document.getElementById('add-form').style.display = '';
  }
  const name = document.getElementById('add-name').value.trim();
  const tier = selectedTier('add-months');
  const months = tier ? tier.months : 1;
  const btn = document.getElementById('add-submit');
  if (!name) { toast('Enter a customer name'); return; }
  // v4: optional custom GB / custom expiry date override the preset.
  const gbRaw = (document.getElementById('add-gb').value || '').trim();
  const dateRaw = (document.getElementById('add-date').value || '').trim();
  const timeRaw = (document.getElementById('add-time').value || '').trim();
  const body = {name, months};
  if (gbRaw !== '') {
    const gb = parseFloat(gbRaw);
    // v6.2.49 (item 10): a 0/negative GB was already warned by
    // the guard — "ဒီတိုင်းလုပ်မယ်" creates with the PRESET GB
    // (the server cannot create an unlimited key here); a
    // non-number is still a plain error.
    if (isNaN(gb)) { toast('Custom GB must be a positive number'); return; }
    if (gb > 0) body.gb = gb;
  } else if (tier) {
    // v6.1.6: the picked preset tier's GB — the server matches it
    // back to the tier (so MK's three 1M VLESS tiers stay distinct).
    body.gb = tier.gb;
  }
  if (dateRaw !== '') {
    // v6.2.58 (item 6): typed day-first (dd / mm / yyyy) — or
    // picked from the calendar, which fills the same format.
    const isoDate = parseDMY(dateRaw);
    if (!isoDate) { toast('Pick a valid date'); return; }
    const picked = new Date(isoDate + 'T00:00:00');
    const today = new Date(); today.setHours(0, 0, 0, 0);
    if (picked < today) { toast('Expiry date is in the past'); return; }
    body.expiry_date = isoDate;
  }
  // v6.2.59 (item 3): the custom expiry time is back — same rule
  // as Bulk Create: it only applies with a custom date.
  if (timeRaw !== '' && dateRaw === '') {
    toast('Pick a custom date to go with the time'); return;
  }
  if (dateRaw !== '' && timeRaw !== '') {
    if (!/^\d{2}:\d{2}$/.test(timeRaw)) { toast('Pick a valid time'); return; }
    body.expiry_time = timeRaw;
  }
  // v6.2.49 (item 9): the ACTUAL price paid — the pre-filled preset
  // price unless the reseller changed it (empty = preset).
  const priceRaw = (document.getElementById('add-price').value || '').trim();
  if (priceRaw !== '') {
    const price = parseInt(priceRaw, 10);
    if (!isNaN(price) && price > 0) body.actual_price = price;
  }
  // v6.2.49 (item 4): Credit — the key is created on the server
  // but recorded as credit, NOT staged as a sale.
  const creditEl = document.getElementById('add-credit');
  if (creditEl && creditEl.checked) body.credit = true;
  // v6.2.58 (item 4): Don't count — never appears in any sales list.
  const dcEl = document.getElementById('add-dont-count');
  if (dcEl && dcEl.checked) body.dont_count = true;
  // v6.2.57 (item 2): the customer source — TG / VIBER for the
  // minority; nothing ticked = Facebook (the server default).
  // Mutual exclusion is enforced by the checkbox wiring in
  // server.html, so TG wins if both are somehow ticked.
  const tgEl = document.getElementById('add-src-tg');
  const vbEl = document.getElementById('add-src-viber');
  if (tgEl && tgEl.checked) body.channel = 'tg';
  else if (vbEl && vbEl.checked) body.channel = 'viber';
  const protoBtn = document.querySelector('#add-proto .sel');
  const proto = protoBtn ? protoBtn.dataset.p : 'outline';
  btn.disabled = true; btn.textContent = 'Creating…';
  // v6.2.57 (item 1): the small top Create button is the SAME
  // action — it disables and restores with the big button.
  const btnTop = document.getElementById('add-submit-top');
  if (btnTop) { btnTop.disabled = true; btnTop.textContent = 'Creating…'; }
  try {
    // v6: VLESS keys go to the vless endpoint (same UUID on every
    // VLESS inbound); Outline keys keep the v5.1 endpoint.
    const url = proto === 'vless'
      ? '/api/server/' + SERVER_ID + '/add-vless-key'
      : '/api/server/' + SERVER_ID + '/add-key';
    const j = await api(url, {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body)});
    document.getElementById('add-result-name').textContent =
      j.name + '  •  ' + j.summary +
      (j.credit ? '  •  Credit — not counted as a sale until Paid' : '');
    const _addGb = j.gb || Math.round((j.limit || 0) / 1073741824);
    const link = withGbFragment(
      proto === 'vless' ? (j.links.ws || j.link) : j.link,
      SERVER_ID, j.name, _addGb);
    document.getElementById('add-result-link').textContent = link;
    const xw = document.getElementById('add-result-xhttp-wrap');
    if (proto === 'vless' && j.links && j.links.xhttp) {
      document.getElementById('add-result-xhttp').textContent =
        withGbFragment(j.links.xhttp, SERVER_ID, j.name, _addGb);
      xw.style.display = '';
    } else if (xw) {
      xw.style.display = 'none';
    }
    document.getElementById('add-form').style.display = 'none';
    document.getElementById('add-result').style.display = '';
    // v6.2.26 (item 13): NO auto-copy on create — the create
    // button is just Create; the link stays on the result screen
    // with its own Copy button (templates/server.html #add-result).
    // v6.2.27 (item 2): clear the form on SUCCESS only, so the next
    // Add Key starts empty — a stale name/GB/date/time would leak
    // into the next key. (Item 4: the old 'Key created' toast is
    // gone; the result dialog itself is the confirmation.)
    // Months tier selection is left as-is (a visible choice, not a
    // hidden stale value). Failed creates never reach here, so the
    // user keeps what they typed to fix and retry.
    document.getElementById('add-name').value = '';
    document.getElementById('add-gb').value = '';
    document.getElementById('add-date').value = '';
    document.getElementById('add-time').value = '';
    // v6.2.49 (items 4 + 9): the price + credit are NOT cleared
    // here — openAddKey resets them on the next open (price
    // re-prefills, credit unchecks), so the success path keeps
    // exactly the four clears the v6.2.27 test counts (name, GB,
    // date, time).
    // v4: the new key appears at the top AT ONCE (Newest sort + NEW badge)
    // — no waiting for a full list re-fetch.
    // v6.1.5: new keys (either protocol) join the MERGED list.
    // v6.2.24 (item 2): a JUST-CREATED key renders EXPANDED — every
    // other card stays collapsed (the default).
    if (typeof ALL_CLIENTS !== 'undefined') {
      CLIENTS_MUTATION_SEQ++; // v6.2.85
      ALL_CLIENTS.unshift({
        name: j.name, server_id: SERVER_ID, status: 'active', enable: true,
        used: 0, used_h: '0.0 GB', limit: j.limit, limit_h: fmtGB1(j.limit),
        expiry: j.expiry_ts, expiry_h: j.expiry_h, pct: 0,
        created_at: j.created_at || Math.floor(Date.now() / 1000),
        is_new: true, protocol: proto,
        // v6.2.57 (item 2): the server echoes the channel — the
        // new card renders its TG/VB pill at once.
        channel: j.channel || '',
        // v6.2.58 (item 4): the server echoes dont_count.
        dont_count: !!(j && j.dont_count),
      });
      markCardExpanded(SERVER_ID, proto, j.name);
      document.getElementById('count-all').textContent = ALL_CLIENTS.length;
      // v6.2.62 (item 1): the new key is this entry owner's, so
      // the backend TOTAL grows by one too.
      if (typeof TOTAL_CLIENTS !== 'undefined') TOTAL_CLIENTS += 1;
      stampClientCounts();
      resetListToNewest();
      renderClients();
    }
    scheduleQuietSync(SERVER_ID);
  } catch (e) { toast('Create failed: ' + e.message); }
  btn.disabled = false; btn.textContent = 'Create key';
  if (btnTop) { btnTop.disabled = false; btnTop.textContent = 'Create'; }
}

/* ---------------- instant bottom-nav tabs (v4) ----------------
   The three tabs (Servers / Search / Settings) switch WITHOUT a full
   page reload: the target page's <main> is fetched (or taken from a
   prefetch cache) and swapped in, then the page's init runs. Data still
   comes from the 60s cache with a quiet background refresh — so a tab
   switch is instant. Any fetch failure falls back to a normal load. */
function prefetchTab(url) {
  if (NAV_CACHE[url]) return;
  fetch(url, {credentials: 'same-origin'}).then(r => {
    if (!r.ok) throw new Error('HTTP ' + r.status);
    return r.text();
  }).then(html => {
    const doc = new DOMParser().parseFromString(html, 'text/html');
    const main = doc.querySelector('main');
    if (main) NAV_CACHE[url] = {title: doc.title, html: main.innerHTML};
  }).catch(() => { /* prefetch is best-effort; the click will fetch */ });
}
/* v4.1: snapshot the POPULATED tab HTML after a successful load, so a
   later tab switch restores live numbers instead of the template's
   "Loading servers…" spinners. The template HTML in NAV_CACHE is only
   a first-visit fallback; the snapshot replaces it. */
function snapshotTab(url) {
  // v6.2.97 (item 11): same guard as persistTabCache — the SBH
  // view's HTML never becomes the dashboard snapshot.
  if (VIEW_AS) return;
  const main = document.querySelector('main');
  if (!main) return;
  // v6.2.18 (item 2): never snapshot while the Messages view is
  // open — the snapshot would freeze the inbox as the dashboard's
  // restored state (stats hidden, msg-view visible), and a later
  // tab restore would resurrect it without the #messages hash.
  const mv = document.getElementById('msg-view');
  if (mv && !mv.hidden) return;
  // v5: never overwrite a good dashboard snapshot with one whose stats
  // are still "–" (a slow/failed health fetch on first load) — that is
  // how the stat boxes once showed blank after a restore.
  if (url === '/dashboard') {
    const s = document.getElementById('stat-servers');
    if (s && s.textContent.trim() === '–' && NAV_CACHE['/dashboard'] && NAV_CACHE['/dashboard'].populated) return;
    // v6.2.28 (W1, item 1): same idea for the TODAY bar — re-render
    // it (and the SOLD box) from last-known state BEFORE capturing
    // the HTML, so the snapshot can never freeze a missing bar /
    // missing badges; and never overwrite a populated snapshot with
    // one whose bar is missing while the data is in memory.
    try { renderAdminDashRows(); } catch (e) {}
    try { renderSoldKeyBox(); } catch (e) {}
    const bar = document.getElementById('dash-admin-rows');
    if (OVERVIEW_LOADED && bar && !bar.innerHTML.trim() &&
        NAV_CACHE['/dashboard'] && NAV_CACHE['/dashboard'].populated) return;
  }
  const q = document.getElementById('q');
  NAV_CACHE[url] = {title: document.title, html: main.innerHTML, populated: true,
    q: q ? q.value : ''};
  // v6.2.34 (W2, item 1): DEFERRED — the write lands ~250 ms later
  // (trailing, coalesced); a tap never waits on the ~340 KB write.
  // pagehide / visibilitychange hidden flushes it at once.
  scheduleTabCacheWrite();
}
/* v6.1.15: FIND A KEY is a box with a magnifier — tapping it turns
   THAT box itself into the search field. The input keeps its id
   (#q), so the search handler, snapshot restore and the Search tab
   all work exactly as before. Closing clears the query first, so no
   stale search survives the box closing.
   v6.2.9: FIND A SERVER is gone (replaced by TODAY'S SOLD KEY) —
   the server filter, its input handler and its snapshot bits are
   removed with it. */
function openFindBox(which, doFocus) {
  const box = document.getElementById('find-' + which + '-box');
  if (!box) return;
  box.classList.add('open');
  if (doFocus !== false) {
    const inp = box.querySelector('input');
    if (inp) inp.focus();
  }
  // v6.3.41: FIND A KEY autofill/auto-paste is OFF (user order
  // 2026-12-19) — Copy Paste by hand only. The box opens empty.
}
function closeFindBox(which) {
  const box = document.getElementById('find-' + which + '-box');
  if (!box) return;
  const inp = box.querySelector('input');
  if (inp && inp.value) {
    inp.value = '';
    inp.dispatchEvent(new Event('input', {bubbles: true}));
  }
  box.classList.remove('open');
}
function bindDashboardInputs() {
  updateSbhBanner(); // v6.2.97 (item 11): tile + banner per view
  const q = document.getElementById('q');
  if (q) q.addEventListener('input', debounce(globalSearch, 200));
  if (location.hash === '#search') {
    // v6.1.15: the search field lives inside the box now — open it
    // first, otherwise focusing a hidden input does nothing.
    openFindBox('key');
    const q2 = document.getElementById('q');
    if (q2) q2.focus();
  }
  // v6.2.15 (item 13): /dashboard#messages opens the inbox (the
  // Messages pill links here, and a reload keeps it open).
  // v6.2.19 (item 2): a reload mid-thread reopens the thread
  // itself, not just the list (restoreMsgThread reads the stored
  // thread; a load with no stored thread just shows the list).
  if (location.hash === '#messages') {
    openMessages();
    if (typeof restoreMsgThread === 'function') restoreMsgThread();
  }
}
/* Quiet re-init used when a tab is restored from a populated snapshot:
   no full load, no spinner — just restart the 60s timer and refresh
   silently in the background. */
function initDashboardQuiet() {
  if (document.body && document.body.classList) {
    document.body.classList.add('dashboard-page');
    document.body.classList.remove('settings-page');
  }
  bindScrollArrows(); bindLongPressMyServers(); // v6.3.32 arrows back
  if (DASH_TIMER) { clearInterval(DASH_TIMER); DASH_TIMER = null; }
  DASH_TIMER = setInterval(refreshDashboardQuiet, 60000);
  // v6.2.28 (W1, item 1): a snapshot saved before the overview
  // landed has no bar HTML in it — re-render the bar from the
  // restored state at once (last-known values, or the loading shell
  // when there genuinely are none yet). renderServers() below does
  // the same for the SOLD box; the bar has no such caller on this
  // path, which is how it stayed missing until the slow scan landed.
  renderAdminDashRows();
  // v6.2.62 (W4, items 5 + 6): a re-entry re-fetches the three FAST
  // bar feeds at once — even when the snapshot is fresh (a fresh
  // snapshot gets NO overview refresh by design, so without this
  // a credit moved to another server would keep showing under its
  // ORIGINAL server until the 60s timer fired). The feeds are DB
  // reads / a warm cache, so this costs nothing, and each one
  // re-renders its bar the moment it lands.
  refreshFastBars();
  bindDashboardInputs();
  bindDashPtr(); // v6.2.20 (item e): pull-to-refresh, in place
  startMsgTimer(); // v6.2.15 (item 13): unread badge + inbox refresh
  fillLastChecked(); // v6.2.49 (item 2): the restored CHECKED_AT
  // fills the header at once — a snapshot restore never re-ran
  // the health fill, so the line sat empty until the next tick.
  // v6.2.29 (W2, item 2 — ★ MOST IMPORTANT): NO immediate full
  // re-fetch on entry. The snapshot is shown as-is; a background
  // refresh runs only when the snapshot is stale (see
  // maybeBackgroundRefresh). The 60s timer above still runs.
  // v6.2.97 (item 11): a tab-swap return while viewing SBH must
  // NOT paint the restored WWW snapshot under the SBH banner —
  // reload scoped at once instead of the quiet stale check.
  if (VIEW_AS) loadDashboard(true);
  else maybeBackgroundRefresh();
  setTimeout(() => prefetchTab('/settings'), 800);
  // v6.2.26 (W5, item 16): snapshot-restore arrival from the
  // Settings ‹ Back button lands at the dashboard BOTTOM.
  maybeScrollSettingsBack();
}
/* v6.2.29 (W2, item 2): STALENESS THRESHOLD — a snapshot is stale
   when its health check is older than the 60s refresh interval
   (SUMMARY_STALE_SECS = 60s), or when no overview has ever loaded.
   A fresh snapshot gets NO refresh at all on entry (not even a
   background one) until the 60s timer fires; a stale one gets ONE
   background refresh ~1.5s after entry — never a synchronous,
   blocking fetch, so entry always paints instantly. His explicit
   refresh (pull-to-refresh) still refreshes at once. */
const SUMMARY_STALE_SECS = 60;
function snapshotAgeSecs() {
  try {
    if (CHECKED_AT) return Math.max(0, Date.now() / 1000 - CHECKED_AT);
  } catch (e) {}
  return Infinity;
}
function maybeBackgroundRefresh() {
  if (OVERVIEW_LOADED && snapshotAgeSecs() <= SUMMARY_STALE_SECS) return;
  setTimeout(function () {
    try { refreshDashboardQuiet(); } catch (e) { /* quiet: next tick retries */ }
  }, 1500);
}
/* v4.3: on a fresh dashboard load, restore the last populated snapshot
   instantly (no "–" stats, no spinner) and refresh quietly behind it. */
function initDashboardSmart() {
  const snap = NAV_CACHE['/dashboard'];
  if (snap && snap.populated) {
    const main = document.querySelector('main');
    if (main) {
      lastServersHtml = null;
      main.innerHTML = snap.html;
      const q = document.getElementById('q');
      if (q && snap.q) q.value = snap.q;
      // v6.1.15: a restored query must be VISIBLE — reopen the box
      // it lives in (no focus: this is a background restore).
      if (q && snap.q) openFindBox('key', false);
      // v5.1: re-render the restored view from the restored state at once
      // — a snapshot saved by older code shows expanded groups, while the
      // restored EXPANDED set says collapsed; without this the old view
      // flashed for a second until the quiet refresh re-rendered it.
      // v6.1.1: IS_ADMIN is already correct here — it comes from the
      // page's data-role at script load, not from a fetch — so the
      // restored render keeps the owner grouping after a fresh login.
      renderServers();
    }
    initDashboardQuiet();
    fillLastChecked(); // v6.2.49 (item 2): snapshot-restore entry
    adminReorderDashboard(); // v6.2.38 (item C1): admin FIND A KEY above the summary bar
    // v6.3.04: back landing B exact wins (full-reload return).
    const _backB = typeof maybeRestoreBackB === 'function' &&
      maybeRestoreBackB(false);
    if (!_backB) {
      if (typeof maybeReturnToServerGroup === 'function') maybeReturnToServerGroup();
      if (typeof maybeOpenServersCard === 'function') maybeOpenServersCard(true);
    }
  } else {
    initDashboard();
    fillLastChecked(); // v6.2.49 (item 2): fresh-load entry
    adminReorderDashboard(); // v6.2.38 (item C1)
  }
}
/* v6.1.1: one helper owns the nav ring — the active tab is the one
   with the white ring. swapMain sets it from the URL; navTab sets it
   for Search too (Search is the same page as Servers, so the URL
   alone can never make it "active"). */
function setActiveTab(tab) {
  document.querySelectorAll('nav.bottom a[data-tab]').forEach(a => {
    a.classList.toggle('on', a.dataset.tab === tab);
  });
}
function swapMain(url, data, push) {
  const main = document.querySelector('main');
  if (!main) return false;
  // v6.2.18 (item 5): a tab swap leaves the Messages view — the
  // pills come back with the new page (openMessages re-hides them
  // if the new view IS Messages, via the #messages hash).
  if (document.body && document.body.classList) {
    document.body.classList.remove('msg-open');
    // v6.2.26 (W5, item 16): the Settings page hides the bottom
    // pills and shows its single ‹ Back button instead (CSS:
    // body.settings-page). A tab swap never re-renders <body>, so
    // the class is toggled here; direct loads get it from the
    // template's body_class block, initSettings /
    // initResellerSettings re-assert it.
    document.body.classList.toggle('settings-page', url === '/settings');
    /* v6.3.32: dashboard-page too — returning from Settings/
       server left it off and CSS hid Settings/Messages. */
    document.body.classList.toggle('dashboard-page',
      url === '/dashboard');
  }
  // v4: the renderers skip DOM writes when the HTML is unchanged — but a
  // tab swap replaces the DOM with the template's spinner HTML, so the
  // "unchanged" cache is stale here and must be reset.
  lastServersHtml = null;
  main.innerHTML = data.html;
  // v6.2.50 (item 4): the floating lime Refresh button is
  // server-page-only — it is appended to <body> once and would
  // otherwise survive a tab swap onto the dashboard/settings,
  // where tapping it crashes (no #client-list there). A server
  // page re-creates it via loadServerPage -> bindFloatingRefresh
  // (full page load, fresh body).
  if (!document.getElementById('client-list')) {
    const fr = document.getElementById('float-refresh');
    if (fr) fr.remove();
    const ka = document.getElementById('key-up-arrow');
    if (ka) ka.remove();
  }
  if (!document.getElementById('server-list')) {
    const da = document.getElementById('dash-arrow');
    if (da) da.remove();
  }
  adminReorderDashboard(); // v6.2.38 (item C1): admin FIND A KEY above the summary bar
  if (data.populated) { // restore what the user had typed before the switch
    const q = document.getElementById('q');
    if (q && data.q) q.value = data.q;
    // v6.1.15: reopen a box holding a restored query (no focus).
    if (q && data.q) openFindBox('key', false);
  }
  if (url === '/settings' && SERVERS.length) {
    // v4.2: the dashboard already fetched the server list — show real
    // rows at once instead of the template's "Loading…" placeholder.
    const sl = document.getElementById('settings-list');
    if (sl) sl.innerHTML = settingsListHtml(SERVERS);
  }
  document.title = data.title;
  const tab = url === '/settings' ? 'settings' : 'servers';
  setActiveTab(tab);
  if (push) history.pushState({tab: url}, '', url);
  // v6.2.15 (item 12): /settings serves two pages — the admin's
  // (initSettings) and the reseller's (initResellerSettings). The
  // template's own <script> only runs on a direct load; a tab swap
  // injects via innerHTML, so the swap must pick the init by which
  // page actually arrived.
  if (url === '/settings') {
    if (document.getElementById('rs-presets')) initResellerSettings();
    else initSettings();
  } else if (data.populated) initDashboardQuiet();
  else initDashboard();
  if (url === '/dashboard') fillLastChecked(); // v6.2.49 (item 2)
  window.scrollTo(0, 0);
  // v6.2.18 (item 6): every in-app navigation re-arms the back
  // guard on top of the new entry (forced: the swap itself pushed
  // a {tab} entry, and the guard must sit ABOVE it, never below).
  BACK_GUARD = false;
  armBackGuard();
  // v6.3.04: a back landing restores B exactly and wins over
  // every older landing (group / collapse-all / servers card).
  const _backB = url === '/dashboard' &&
    typeof maybeRestoreBackB === 'function' && maybeRestoreBackB(false);
  if (!_backB) {
    // v6.2.20 (item f): a return from a SALE server lands on the
    // Todays Sales card, not the dashboard top.
    if (url === '/dashboard' && typeof maybeReturnToServerGroup === 'function') maybeReturnToServerGroup();
    // v6.2.26 (item 4): a Main Back landing collapses every dashboard
    // section (consumes the one-shot flag set by mainBackFromServer);
    // a normal arrival finds no flag and this is a no-op.
    if (url === '/dashboard' && typeof maybeCollapseAllDashboard === 'function') maybeCollapseAllDashboard(false);
    // v6.2.51 (item 9): a Back-to-Servers landing opens the SERVERS
    // card (consumes the one-shot flag set by backToServersFromServer);
    // a normal arrival finds no flag and this is a no-op.
    if (url === '/dashboard' && typeof maybeOpenServersCard === 'function') maybeOpenServersCard(false);
  }
  return true;
}
async function goTab(url, push) {
  // v6.3.04: dashboard -> settings captures A place for back;
  // server -> settings remembers the server for its back.
  if (url === '/settings' &&
      (location.pathname === '/dashboard' ||
       location.pathname === '/')) {
    captureBackB('place');
    try { sessionStorage.removeItem('khp_settings_return'); }
    catch (e) {}
  } else if (url === '/settings' &&
             location.pathname.indexOf('/server/') === 0) {
    try {
      sessionStorage.setItem('khp_settings_return', location.href);
    } catch (e) {}
  }
  if (NAV_CACHE[url]) { swapMain(url, NAV_CACHE[url], push !== false); return; }
  try {
    const r = await fetch(url, {credentials: 'same-origin'});
    if (!r.ok) throw new Error('HTTP ' + r.status);
    const doc = new DOMParser().parseFromString(await r.text(), 'text/html');
    const main = doc.querySelector('main');
    if (!main) throw new Error('no main');
    NAV_CACHE[url] = {title: doc.title, html: main.innerHTML};
    swapMain(url, NAV_CACHE[url], push !== false);
  } catch (e) { location.href = url; }
}
/* v6.2.26 (W5, item 16): the Settings page's single ‹ Back button
   (the pills are hidden there) — back to the dashboard BOTTOM, the
   Settings pill spot (CBA, like item 15). The flag rides in
   sessionStorage so a full reload on the way still lands at the
   bottom; maybeScrollSettingsBack() spends it on arrival (deferred
   50ms so swapMain's scrollTo(0, 0) does not undo it). */
function settingsBackToDashboard() {
  // v6.3.04: settings opened from a server page goes back
  // to that server (C), not past it to the dashboard.
  try {
    const ret = sessionStorage.getItem('khp_settings_return');
    if (ret) {
      sessionStorage.removeItem('khp_settings_return');
      location.href = ret;
      return;
    }
  } catch (e) {}
  // Back to the exact dashboard place; the old bottom
  // landing only when nothing was captured.
  if (!(typeof armBackBReturn === 'function' && armBackBReturn())) {
    try { sessionStorage.setItem('khp_back_bottom', '1'); } catch (e) {}
  }
  goTab('/dashboard');
}
function maybeScrollSettingsBack() {
  let want = false;
  try {
    want = sessionStorage.getItem('khp_back_bottom') === '1';
    if (want) sessionStorage.removeItem('khp_back_bottom');
  } catch (e) {}
  if (!want) return;
  setTimeout(() => window.scrollTo(0, document.body.scrollHeight), 50);
}
function navTab(link, ev) {
  ev.preventDefault();
  const href = link.getAttribute('href');
  if (href.indexOf('#search') !== -1) {
    if (typeof clearBackB === 'function') clearBackB(); // v6.3.04
    // Search tab: focus the dashboard search box (load the dashboard
    // first if we are on another tab).
    setActiveTab('search');
    const q = document.getElementById('q');
    if (q) {
      // v6.1.15: the search field lives inside the box now — open it
      // first, otherwise focusing a hidden input does nothing.
      openFindBox('key');
      q.focus();
      q.scrollIntoView({behavior: 'smooth', block: 'start'});
      history.replaceState((typeof history.state !== 'undefined' && history.state) || null, '', '/dashboard#search');
    } else {
      goTab('/dashboard').then(() => {
        // swapMain rings Servers from the URL — re-ring Search, since
        // the user tapped the Search tab.
        setActiveTab('search');
        const q2 = document.getElementById('q');
        if (q2) { openFindBox('key'); q2.focus(); q2.scrollIntoView({behavior: 'smooth'}); }
      });
    }
    return false;
  }
  const path = href.split('#')[0] || '/dashboard';
  if (location.pathname === path || (path === '/dashboard' && location.pathname === '/')) {
    // v6.3.04: Servers pill while on B is the B -> A step.
    if (typeof BACK_B_AT !== 'undefined' && BACK_B_AT) {
      backBToA();
      setActiveTab('servers');
      return false;
    }
    setActiveTab('servers');
    window.scrollTo({top: 0, behavior: 'smooth'});
    return false;
  }
  // v6.3.04: Servers pill from a server/settings page steps
  // back to B exactly, like any other back.
  if (path === '/dashboard' &&
      typeof armBackBReturn === 'function') armBackBReturn();
  goTab(path);
  return false;
}
/* v6.2.18 (item 6): the Android SYSTEM back button never leaves
   the app while the session is alive. Each press pops the guard
   entry; the handler takes ONE in-app back step and re-pushes the
   guard, so the history stack can never drain past the dashboard
   to the login page — however fast or often back is pressed.
   (The old handler just re-ran goTab for dashboard/settings and
   let any other pop — e.g. server page -> dashboard -> login —
   walk straight through the history.) */
window.addEventListener('popstate', () => {
  BACK_GUARD = false; // the guard entry was just consumed
  onSystemBack();
});
armBackGuard(); // first guard entry, on top of the loaded page

/* v6.2.10 (item 6): Settings opens on BUTTONS first — six menu
   buttons, one section at a time; the Back arrow on every section
   returns to the menu. */
const SET_SECTIONS = ['servers', 'add-server', 'users', 'add-reseller', 'backup', 'import', 'security', 'notice', 'update', 'stats', 'bot', 'reseller-tokens']; // v6.2.25 (W3 security; W4 r: notice; W5 p: update); v6.2.27 (item 9b): stats; v6.2.48: 'auto-lock' removed with auto-lock; v6.2.74: 'bot' (Telegram Admin Bot); v6.3.43: 'reseller-tokens'
function showSettingsMenu() {
  SET_SECTIONS.forEach(n => {
    const s = document.getElementById('set-sec-' + n);
    if (s) s.style.display = 'none';
  });
  const m = document.getElementById('settings-menu');
  if (m) m.style.display = '';
  window.scrollTo({top: 0});
}
function openSettingsSection(name) {
  const m = document.getElementById('settings-menu');
  if (m) m.style.display = 'none';
  SET_SECTIONS.forEach(n => {
    const s = document.getElementById('set-sec-' + n);
    if (s) s.style.display = (n === name ? '' : 'none');
  });
  // v6.2.25 (W3): the Security section loads its lists when opened.
  if (name === 'security' && typeof loadSecurity === 'function') loadSecurity();
  // v6.2.27 (item 9b): the STATS section loads its rows when opened.
  if (name === 'stats' && typeof renderStatsSection === 'function') renderStatsSection();
  // v6.2.74: the Telegram Bot section loads its token + links when opened.
  if (name === 'bot' && typeof loadBotSection === 'function') loadBotSection();
  // v6.3.43: the Reseller API Tokens section loads its list when opened.
  if (name === 'reseller-tokens' && typeof loadResellerTokens === 'function') loadResellerTokens();
  window.scrollTo({top: 0});
}
/* v6.2.27 (item 9b): Settings > STATS — the Resellers online row
   and the Keys over 90% used strip, moved off the dashboard. Both
   rows read the SAME /api/key-overview payload the dashboard uses
   (admin-only, read-only, no new endpoint); the fetch runs only
   when the section is opened and the data is not already loaded.
   The 90% strip keeps its tap behaviour: toggleOver90() opens the
   same over-90% list as before, rendered into #stats-over90-wrap. */
async function renderStatsSection() {
  const ro = document.getElementById('stats-resellers-online');
  const wrap = document.getElementById('stats-over90-wrap');
  if (!ro && !wrap) return;
  if (ro) ro.innerHTML = '<div class="spin">Loading…</div>';
  if (wrap && !OV_OVER90) wrap.innerHTML = '<div class="spin">Loading…</div>';
  if (!OV_OVER90 || !OV_RESELLERS_ONLINE) {
    try {
      const j = await api('/api/key-overview');
      if (j.over90) OV_OVER90 = j.over90;
      if (j.resellers_online) OV_RESELLERS_ONLINE = j.resellers_online;
      if (j.today_vs_yesterday) OV_TVY = j.today_vs_yesterday;
      if (j.today_money) OV_TODAY_MONEY = j.today_money;
    } catch (e) { /* rows render whatever is already loaded */ }
  }
  renderStatsRows();
}
function renderStatsRows() {
  const ro = document.getElementById('stats-resellers-online');
  if (ro) {
    if (OV_RESELLERS_ONLINE) {
      const names = OV_RESELLERS_ONLINE.online || [];
      ro.innerHTML = '<div class="resellers-online-box"><span class="ro-label">Resellers online</span>' +
        '<span class="ro-val">' + OV_RESELLERS_ONLINE.online_count + ' / ' +
        OV_RESELLERS_ONLINE.total + (names.length ? ' — ' + esc(names.join(', ')) : '') + '</span></div>';
    } else {
      ro.innerHTML = '<div class="muted small">Resellers online unavailable.</div>';
    }
  }
  const wrap = document.getElementById('stats-over90-wrap');
  if (wrap && OV_OVER90 && !(OV_OVER90.count || 0)) {
    wrap.innerHTML = '<div class="muted small">Keys over 90% used: 0</div>';
    return;
  }
  renderOver90Strip();
}
/* v6.2.10 (item 6): short owner labels for the SERVERS groups — the
   user's own words (KHP / STH / SBH / WWW / DOLLY / MT / X). A
   future reseller falls back to their username. */
const OWNER_SHORT = {admin: 'KHP', sth28: 'STH', sbh04: 'SBH', www93: 'WWW', mk10: 'DOLLY', mt95: 'MT', xxx09: 'X'};
function ownerShort(owner) {
  return OWNER_SHORT[owner] || (owner || 'admin').toUpperCase();
}
function toggleSettingsOwner(owner, head) {
  const body = document.getElementById('set-owner-' + owner);
  if (!body) return;
  const open = body.style.display === 'none';
  body.style.display = open ? '' : 'none';
  if (head) head.classList.toggle('is-open', open);
}
function toggleSettingsUser(username, head) {
  const body = document.getElementById('set-user-' + username);
  if (!body) return;
  const open = body.style.display === 'none';
  body.style.display = open ? '' : 'none';
  if (head) head.classList.toggle('is-open', open);
}

/* ---------------- settings ---------------- */
/* v4.2: settings row HTML, shared by loadSettings() and the tab-switch
   pre-render in swapMain() (the dashboard already holds SERVERS, so the
   first Settings switch shows real rows instantly instead of "Loading…"). */
function settingsListHtml(servers) {
  if (!servers.length) return '<div class="empty">No servers yet.</div>';
  // v6.2.10 (item 6): SERVERS is grouped by owner — KHP first
  // (open), then each reseller (collapsed). Tap a group to open it.
  const groups = {};
  const order = [];
  servers.forEach(s => {
    const o = s.owner || 'admin';
    if (!groups[o]) { groups[o] = []; order.push(o); }
    groups[o].push(s);
  });
  order.sort((a, b) => {
    if (a === 'admin') return -1;
    if (b === 'admin') return 1;
    return ownerShort(a).localeCompare(ownerShort(b));
  });
  const serverCard = s =>
    // v4: flag tile + FREE/SALES badges on every row, cleaner layout
    '<div class="card"><div class="row">' +
    '<span class="flag-sm">' + flagSVG(s.country) + '</span>' +
    '<div class="grow">' +
    '<b style="font-size:17px">' + esc(s.name) + '</b>' +
    (s.is_free ? '<span class="badge-free">FREE</span>' : '') +
    (s.is_sales ? '<span class="badge-sales">SALES</span>' : '') +
    '<div class="muted small">' + esc(s.type === 'xui' ? '3X-UI' : 'Marzban') + ' • ' + esc(countryName(s.country)) + '</div>' +
    '<div class="muted small">' + esc(s.base_url) + '</div>' +
    '<div class="muted small">Owner: ' + esc(s.owner || 'admin') + '</div></div></div>' +
    '<div class="row" style="margin-top:12px">' +
    '<button class="btn ghost" onclick="editServer(' + s.id + ')">Edit</button>' +
    '<button class="btn ghost" onclick="testServer(' + s.id + ', this)">Test connection</button>' +
    '<button class="btn ghost" style="color:var(--red);border-color:rgba(239,68,68,.5)" onclick="removeServer(' + s.id + ', \'' + esc(s.name) + '\', this)">Remove</button>' +
    '</div><div class="muted small" id="test-' + s.id + '" style="margin-top:8px"></div></div>';
  return order.map(o => {
    const items = groups[o];
    const open = o === 'admin';
    return '<div class="set-owner-group">' +
      '<div class="set-owner-head' + (open ? ' is-open' : '') +
      '" onclick="toggleSettingsOwner(\'' + esc(o).replace(/'/g, "\\'") + '\', this)">' +
      '<span class="set-owner-name">' + esc(ownerShort(o)) + ' Servers</span>' +
      '<span class="set-owner-count">' + items.length + ' server' + (items.length === 1 ? '' : 's') + '</span>' +
      '<span class="set-owner-chev">›</span></div>' +
      '<div class="set-owner-servers" id="set-owner-' + esc(o) + '"' +
      (open ? '' : ' style="display:none"') + '>' +
      items.map(serverCard).join('') + '</div></div>';
  }).join('');
}
async function loadSettings() {
  // v6.2.25 (W4, r): the admin notice editor loads with the
  // Settings page (admin-only section). v6.2.48: auto-lock is
  // removed, so no auto-lock pills load here any more.
  loadNoticeAdmin();
  try {
    const j = await api('/api/servers');
    // v4.3: if the server list itself changed (add/remove), the cached
    // dashboard snapshot is stale — drop it so the next dashboard visit
    // loads fresh instead of showing a removed server.
    const prevIds = SERVERS.map(s => s.id).join(',');
    SERVERS = j.servers; // editServer() reads from this global
    if (SERVERS.map(s => s.id).join(',') !== prevIds) delete NAV_CACHE['/dashboard'];
    const el = document.getElementById('settings-list');
    el.innerHTML = settingsListHtml(j.servers);
    snapshotTab('/settings');
  } catch (e) {
    document.getElementById('settings-list').innerHTML =
      '<div class="error">Could not load servers: ' + esc(e.message) + '</div>';
  }
  // v6: the reseller list (owner dropdown + Users section) loads too.
  loadUsers();
}
async function testServer(id, btn) {
  btn.disabled = true;
  const out = document.getElementById('test-' + id);
  out.textContent = 'Testing…';
  try {
    const j = await api('/api/server/' + id + '/test', {method: 'POST'});
    out.textContent = 'Online — ' + j.clients + ' clients, ' + j.used_h + ' used.';
    out.style.color = 'var(--emerald)';
  } catch (e) {
    out.textContent = 'Failed: ' + e.message;
    out.style.color = 'var(--red)';
  }
  btn.disabled = false;
}
// Two-click remove: window.confirm() dialogs are auto-dismissed by automated
// browsers (and by some mobile browsers), so the first click only arms the
// button and the second click (within 4s) actually removes. Removing a server
// only deletes this panel's own record — the real server is untouched.
const ARMED_REMOVE = {};
async function removeServer(id, name, btn) {
  if (!ARMED_REMOVE[id]) {
    ARMED_REMOVE[id] = true;
    btn.textContent = 'Click again to remove';
    setTimeout(() => {
      ARMED_REMOVE[id] = false;
      if (btn.isConnected) btn.textContent = 'Remove';
    }, 4000);
    return;
  }
  ARMED_REMOVE[id] = false;
  try {
    await api('/api/servers/' + id, {method: 'DELETE'});
    toast('Removed ' + name);
  } catch (e) {
    toast('Remove failed: ' + e.message);
  }
  loadSettings();
}
/* v6.1.10: dashboard Edit button (server rows) — the Settings form
   only exists on the Settings tab, so go there first, then fill the
   form with the existing editServer() flow. editServer() reads the
   server from the SERVERS global, which for a reseller holds only
   their own servers, and the API enforces ownership server-side. */
function editServerFromDashboard(id) {
  goTab('/settings').then(() => {
    if (document.getElementById('f-name')) editServer(id);
  });
}
/* v6.1.10: "+" on a country-group header (admin only) — open the
   Settings add-server form with that country pre-filled. The raw
   country value (e.g. 'SG') is used so the new server joins the
   same group instead of a duplicate display-name group. */
function addServerFromGroup(country) {
  goTab('/settings').then(() => {
    const f = document.getElementById('f-country');
    if (!f) return;
    // v6.2.10 (item 6): the form lives in its own section now.
    openSettingsSection('add-server');
    cancelEdit();
    f.value = country;
    window.scrollTo({top: document.getElementById('form-title').offsetTop - 10, behavior: 'smooth'});
    const name = document.getElementById('f-name');
    if (name) name.focus();
  });
}
/* v6.1.17: "+" on a reseller owner-group header (admin only) — open
   the Settings add-server form with that reseller pre-filled as the
   Owner. ensureOwnerOption() FIRST (v6.1.12 fix): the Owner select's
   reseller options arrive asynchronously via loadUsers() ->
   populateOwnerDropdown(), so setting the value before the option
   exists silently fails and Save would send owner='' (which the API
   turns into 'admin'). populateOwnerDropdown() preserves sel.value,
   so this composes in either order. */
function addServerForOwner(owner) {
  goTab('/settings').then(() => {
    const f = document.getElementById('f-owner');
    if (!f) return;
    // v6.2.10 (item 6): the form lives in its own section now.
    openSettingsSection('add-server');
    cancelEdit();
    ensureOwnerOption(owner);
    f.value = owner;
    window.scrollTo({top: document.getElementById('form-title').offsetTop - 10, behavior: 'smooth'});
    const name = document.getElementById('f-name');
    if (name) name.focus();
  });
}
let EDITING_ID = null;
/* v6.1.12: OWNER-EDIT BUG — editing a reseller server (STH-TH45-241)
   in Settings + Save silently reassigned it to admin (STH 13→12).
   Root cause: the Owner <select> starts with only the "admin (me)"
   option (templates/settings.html); its reseller options are added
   asynchronously by loadUsers() -> populateOwnerDropdown(). If
   editServer() ran before that fetch returned, setting
   f-owner.value = 'sth28' silently failed (no matching option ->
   value ''), the form showed "admin (me)", and Save sent owner=''
   which the API turns into 'admin'. Fix: make sure the server's
   owner exists as an option BEFORE setting the value, using the
   USERS list for the display name when known. populateOwnerDropdown()
   rebuilds the options later but preserves sel.value, so this
   composes with it in either order. */
function ensureOwnerOption(username) {
  const sel = document.getElementById('f-owner');
  if (!sel || !username) return;
  if ([...sel.options].some(o => o.value === username)) return;
  const users = (typeof USERS !== 'undefined' && USERS) ? USERS : [];
  const u = users.find(x => x.username === username);
  const opt = document.createElement('option');
  opt.value = username;
  opt.textContent = u ? username + ' — ' + (u.display_name || '') : username;
  sel.appendChild(opt);
}
function editServer(id) {
  const s = SERVERS.find(x => x.id === id);
  if (!s) return;
  // v6.2.10 (item 6): the form lives in its own section now — open
  // it first, or the filled form stays hidden behind the menu.
  openSettingsSection('add-server');
  EDITING_ID = id;
  document.getElementById('f-name').value = s.name || '';
  document.getElementById('f-country').value = s.country || '';
  ensureOwnerOption(s.owner || 'admin');
  document.getElementById('f-owner').value = s.owner || 'admin';
  document.getElementById('f-type').value = s.type || 'xui';
  document.getElementById('f-base').value = s.base_url || '';
  document.getElementById('f-path').value = s.panel_path || '';
  document.getElementById('f-user').value = s.admin_user || 'kohein';
  document.getElementById('f-pw').value = '';
  document.getElementById('f-pw').placeholder = 'Leave blank to keep the current password';
  document.getElementById('f-host').value = s.share_host || '';
  document.getElementById('f-port').value = s.share_port || 1080;
  document.getElementById('f-free').checked = !!s.is_free;
  document.getElementById('f-sales').checked = !!s.is_sales;
  document.getElementById('form-title').textContent = 'Edit server: ' + s.name;
  document.getElementById('save-btn').textContent = 'Save changes';
  document.getElementById('cancel-edit').style.display = '';
  document.getElementById('form-error').innerHTML = '';
  window.scrollTo({top: document.getElementById('form-title').offsetTop - 10, behavior: 'smooth'});
}
function cancelEdit() {
  EDITING_ID = null;
  ['f-name', 'f-country', 'f-base', 'f-path', 'f-pw', 'f-host'].forEach(i => document.getElementById(i).value = '');
  document.getElementById('f-type').value = 'xui';
  document.getElementById('f-owner').value = 'admin';
  document.getElementById('f-user').value = 'kohein';
  document.getElementById('f-pw').placeholder = 'Panel admin password';
  document.getElementById('f-port').value = 1080;
  document.getElementById('f-free').checked = false;
  document.getElementById('f-sales').checked = false;
  document.getElementById('form-title').textContent = 'Add a server';
  document.getElementById('save-btn').textContent = 'Save server';
  document.getElementById('cancel-edit').style.display = 'none';
  document.getElementById('form-error').innerHTML = '';
}
async function addServer() {
  const body = {
    name: document.getElementById('f-name').value.trim(),
    country: document.getElementById('f-country').value.trim(),
    owner: document.getElementById('f-owner').value,
    type: document.getElementById('f-type').value,
    base_url: document.getElementById('f-base').value.trim(),
    panel_path: document.getElementById('f-path').value.trim(),
    admin_user: document.getElementById('f-user').value.trim() || 'kohein',
    admin_pw: document.getElementById('f-pw').value,
    share_host: document.getElementById('f-host').value.trim(),
    share_port: parseInt(document.getElementById('f-port').value, 10) || 1080,
    is_free: document.getElementById('f-free').checked,
    is_sales: document.getElementById('f-sales').checked,
  };
  const err = document.getElementById('form-error');
  try {
    if (EDITING_ID) {
      // Blank password in edit mode keeps the stored one (server ignores it).
      await api('/api/servers/' + EDITING_ID, {
        method: 'PUT', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(body)});
      toast('Server updated');
    } else {
      await api('/api/servers', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(body)});
      toast('Server saved');
    }
    cancelEdit();
    loadSettings();
  } catch (e) {
    err.innerHTML = '<div class="error">' + esc(e.message) + '</div>';
  }
}

/* ---------------- v6: reseller accounts + bulk import ----------------
   Users are Super Admin only. A reseller logs in with their own
   username + password and sees only their own servers; their channel
   name (display_name) shows in the panel header. Passwords are never
   returned by the API and never rendered here. */
let USERS = [];
function usersListHtml(users) {
  if (!users.length) return '<div class="empty">No resellers yet.</div>';
  // v6.2.10 (item 6): USERS is one row per reseller — tap a row to
  // open that reseller's template (display name / password / presets
  // / delete). All start collapsed.
  return users.map(u => {
    const n = esc(u.username).replace(/'/g, "\\'");
    const isAdmin = u.role === 'admin';
    const body = isAdmin
      ? '<div class="muted small" style="margin-top:8px">The Super Admin can never be deleted.</div>' +
        '<div style="margin-top:10px"><button class="btn ghost" onclick="togglePresetsEditor(\'' + n + '\', this)">Presets</button></div>' +
        '<div id="presets-ed-' + esc(u.username) + '"></div>'
      : '<div style="margin-top:10px">' +
        '<label>Display name (channel name)</label>' +
        '<input id="u-disp-' + esc(u.username) + '" value="' + esc(u.display_name || '') + '">' +
        '<label>New password (blank = keep current)</label>' +
        '<input id="u-pw-' + esc(u.username) + '" type="password" placeholder="At least 6 characters" autocomplete="new-password">' +
        '<div class="row" style="margin-top:10px">' +
        '<button class="btn ghost" onclick="saveUser(\'' + n + '\', this)">Save</button>' +
        '<button class="btn ghost" onclick="togglePresetsEditor(\'' + n + '\', this)">Presets</button>' +
        '<button class="btn ghost" onclick="adminResetTfa(\'' + n + '\', this)">Reset 2FA</button>' +
        '<button class="btn ghost" style="color:var(--red);border-color:rgba(239,68,68,.5)" onclick="deleteUser(\'' + n + '\', this)">Delete</button>' +
        '</div></div>' +
        '<div id="presets-ed-' + esc(u.username) + '"></div>';
    return '<div class="set-user-group">' +
      '<div class="set-user-head" onclick="toggleSettingsUser(\'' + n + '\', this)">' +
      '<span class="set-user-name">' + esc(u.username) + '</span> ' +
      '<span class="badge-' + (isAdmin ? 'outline' : 'vless') + '">' +
      (isAdmin ? 'ADMIN' : 'RESELLER') + '</span>' +
      '<span class="muted small set-user-disp">' + esc(u.display_name || '') +
      (u.created_at ? ' • since ' + esc(u.created_at) : '') + '</span>' +
      '<span class="set-owner-chev">›</span></div>' +
      '<div class="set-user-body" id="set-user-' + esc(u.username) +
      '" style="display:none">' + body + '</div></div>';
  }).join('');
}
function populateOwnerDropdown(users) {
  const sel = document.getElementById('f-owner');
  if (!sel) return;
  const cur = sel.value || 'admin';
  let opts = '<option value="admin">admin (me)</option>';
  users.forEach(u => {
    if (u.role === 'reseller') {
      opts += '<option value="' + esc(u.username) + '">' + esc(u.username) + ' — ' + esc(u.display_name || '') + '</option>';
    }
  });
  sel.innerHTML = opts;
  sel.value = cur;
  if (sel.value !== cur) sel.value = 'admin';
}
/* v6.1.6: per-user preset editor (Settings → Users, Super Admin
   only). Each user has Outline + VLESS tiers; the admin edits GB and
   price per tier, adds/removes tiers, any months 1–12. Saved via
   PUT /api/users/<username>/presets — applies at once, no rebuild. */
function presetRowHtml(t) {
  return '<div class="preset-row">' +
    '<input type="number" class="pm" min="1" max="12" value="' + t.months + '" title="Months">' +
    '<span class="muted small">M</span>' +
    '<input type="number" class="pg" min="1" value="' + t.gb + '" title="GB">' +
    '<span class="muted small">GB</span>' +
    '<input type="number" class="pp" min="0" value="' + t.price + '" title="Price (Ks)">' +
    '<span class="muted small">Ks</span>' +
    '<button type="button" class="btn ghost sm" onclick="this.parentElement.remove()">✕</button></div>';
}
function presetEditorHtml(username, presets) {
  const n = esc(username).replace(/'/g, "\\'");
  const sec = proto => {
    const rows = (presets[proto] || []).map(presetRowHtml).join('');
    return '<label style="margin-top:10px">' + (proto === 'outline' ? 'Outline' : 'VLESS') + ' presets</label>' +
      '<div class="preset-rows" data-proto="' + proto + '">' + rows + '</div>' +
      '<button type="button" class="btn ghost sm" onclick="addPresetRow(\'' + n + '\', \'' + proto + '\')">+ Add tier</button>';
  };
  return '<div class="preset-ed">' + sec('outline') + sec('vless') +
    '<div class="row" style="margin-top:12px">' +
    '<button class="btn" onclick="savePresets(\'' + n + '\', this)">Save presets</button></div>' +
    '<p class="muted small">Each user sees only their own tiers. Months 1–12, 1–6 tiers per type. Changes apply at once — no reinstall needed.</p></div>';
}
async function togglePresetsEditor(username, btn) {
  const wrap = document.getElementById('presets-ed-' + username);
  if (!wrap) return;
  if (wrap.innerHTML) { wrap.innerHTML = ''; btn.textContent = 'Presets'; return; }
  btn.textContent = '…';
  try {
    const j = await api('/api/users/' + encodeURIComponent(username) + '/presets');
    wrap.innerHTML = presetEditorHtml(username, j.presets);
    btn.textContent = 'Hide presets';
  } catch (e) { toast('Could not load presets: ' + e.message); btn.textContent = 'Presets'; }
}
function addPresetRow(username, proto) {
  const wrap = document.getElementById('presets-ed-' + username);
  if (!wrap) return;
  const box = wrap.querySelector('.preset-rows[data-proto="' + proto + '"]');
  if (!box) return;
  const tmp = document.createElement('div');
  tmp.innerHTML = presetRowHtml({months: 1, gb: 400, price: 4000});
  box.appendChild(tmp.firstElementChild);
}
async function savePresets(username, btn) {
  const wrap = document.getElementById('presets-ed-' + username);
  if (!wrap) return;
  const collect = proto => [...wrap.querySelectorAll('.preset-rows[data-proto="' + proto + '"] .preset-row')].map(r => ({
    months: parseInt(r.querySelector('.pm').value, 10),
    gb: parseInt(r.querySelector('.pg').value, 10),
    price: parseInt(r.querySelector('.pp').value, 10)}));
  btn.disabled = true;
  try {
    await api('/api/users/' + encodeURIComponent(username) + '/presets', {
      method: 'PUT', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({outline: collect('outline'), vless: collect('vless')})});
    toast('Presets saved for ' + username);
  } catch (e) { toast('Save failed: ' + e.message); }
  btn.disabled = false;
}
async function loadUsers() {
  try {
    const j = await api('/api/users');
    USERS = j.users;
    const el = document.getElementById('users-list');
    if (el) el.innerHTML = usersListHtml(j.users);
    populateOwnerDropdown(j.users);
  } catch (e) {
    const el = document.getElementById('users-list');
    if (el) el.innerHTML = '<div class="error">Could not load users: ' + esc(e.message) + '</div>';
  }
}
async function addUser() {
  const err = document.getElementById('user-form-error');
  const body = {
    username: document.getElementById('u-name').value.trim(),
    display_name: document.getElementById('u-display').value.trim(),
    password: document.getElementById('u-pw').value,
  };
  try {
    await api('/api/users', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body)});
    toast('Reseller added: ' + body.username);
    document.getElementById('u-name').value = '';
    document.getElementById('u-display').value = '';
    document.getElementById('u-pw').value = '';
    err.innerHTML = '';
    loadUsers();
  } catch (e) {
    err.innerHTML = '<div class="error">' + esc(e.message) + '</div>';
  }
}
async function saveUser(username, btn) {
  const disp = document.getElementById('u-disp-' + username).value.trim();
  const pw = document.getElementById('u-pw-' + username).value;
  btn.disabled = true;
  try {
    if (disp) {
      await api('/api/users/' + encodeURIComponent(username), {
        method: 'PUT', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({display_name: disp})});
    }
    if (pw) {
      await api('/api/users/' + encodeURIComponent(username), {
        method: 'PUT', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({password: pw})});
    }
    toast('Saved ' + username);
    loadUsers();
  } catch (e) { toast('Save failed: ' + e.message); }
  btn.disabled = false;
}
const ARMED_USER_DEL = {};
async function deleteUser(username, btn) {
  if (!ARMED_USER_DEL[username]) {
    ARMED_USER_DEL[username] = true;
    btn.textContent = 'Click again to delete';
    setTimeout(() => {
      ARMED_USER_DEL[username] = false;
      if (btn.isConnected) btn.textContent = 'Delete';
    }, 4000);
    return;
  }
  ARMED_USER_DEL[username] = false;
  try {
    await api('/api/users/' + encodeURIComponent(username), {method: 'DELETE'});
    toast('Deleted ' + username);
  } catch (e) {
    toast('Delete failed: ' + e.message);
  }
  loadUsers();
}
async function importServers() {
  const out = document.getElementById('import-result');
  const raw = document.getElementById('import-json').value.trim();
  if (!raw) { toast('Paste a JSON array of servers first'); return; }
  let arr;
  try {
    arr = JSON.parse(raw);
  } catch (e) {
    out.innerHTML = '<div class="error">Not valid JSON: ' + esc(e.message) + '</div>';
    return;
  }
  out.innerHTML = '<div class="spin">Importing…</div>';
  try {
    const j = await api('/api/servers/import', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(arr)});
    let html = '<div class="card" style="margin-top:0"><b>Imported ' + j.added + '</b>' +
      ' • skipped ' + j.skipped + ' duplicate' + (j.skipped === 1 ? '' : 's') + '.';
    if (j.errors && j.errors.length) {
      html += '<div class="muted small" style="margin-top:6px">Problems:</div><ul class="muted small">' +
        j.errors.map(e => '<li>' + esc(e) + '</li>').join('') + '</ul>';
    }
    html += '</div>';
    out.innerHTML = html;
    toast('Import done: ' + j.added + ' added');
    loadSettings();
  } catch (e) {
    out.innerHTML = '<div class="error">Import failed: ' + esc(e.message) + '</div>';
  }
}

/* v6.2.0: backup & cleanup — Settings section. Shows the last
nightly backup + last cleanup, the backups kept on this server
(last 7), a download link, and the recent cleanup log. */
async function loadBackupStatus() {
  const el = document.getElementById('backup-status');
  if (!el) return;
  try {
    const j = await api('/api/backup/status');
    const last = j.last_backup_at ? new Date(j.last_backup_at * 1000).toLocaleString() : 'never';
    let html = '<div><b>Last backup:</b> ' + esc(last) +
      (j.last_backup_file ? ' • ' + esc(j.last_backup_file) : '') + ' — ' +
      (j.last_backup_ok ? '<b style="color:#00c853">OK</b>' :
        '<b style="color:#ef4444">FAILED</b>' + (j.last_backup_error ? ' (' + esc(j.last_backup_error) + ')' : '')) + '</div>';
    html += '<div class="muted small" style="margin-top:4px">Backups kept on this server: ' + j.backups.length + ' (last 7 nights). ' +
      (j.backups.length ? '<a href="/api/backup/download/' + esc(j.backups[0].file) + '">Download latest backup</a>' : '') + '</div>';
    html += '<div style="margin-top:8px"><b>Last cleanup:</b> ' +
      (j.cleanup_last_at ? new Date(j.cleanup_last_at * 1000).toLocaleString() : 'never run') +
      ' — checked ' + j.cleanup_last_checked + ' keys, deleted ' + j.cleanup_last_deleted +
      (j.cleanup_last_failed ? ', failed ' + j.cleanup_last_failed : '') +
      (j.cleanup_running ? ' • <b>running…</b>' : '') + '</div>';
    el.innerHTML = html;
    const tok = document.getElementById('backup-token');
    if (tok) tok.value = j.token || '';
    // v6.2.62 (item 4): the panel API token lives in its own
    // session-admin-only endpoint (never in the backup status, so
    // the backup token cannot read it). A failed fetch leaves the
    // field blank — the backup status above still shows.
    try {
      const tj = await api('/api/api-token');
      const atok = document.getElementById('api-token');
      if (atok) atok.value = tj.token || '';
    } catch (e) { /* token field stays blank */ }
    const log = document.getElementById('cleanup-log');
    if (log) {
      const dels = (j.cleanup_log || []).filter(r => r.status === 'deleted').slice(0, 10);
      log.innerHTML = dels.length ? '<div class="muted small">Recently deleted by cleanup:</div><ul class="muted small">' +
        dels.map(r => '<li>' + esc(r.key_name) + ' — ' + esc(r.server_name) +
          ' (expired ' + new Date(r.expiry * 1000).toLocaleDateString() + ')</li>').join('') + '</ul>' : '';
    }
  } catch (e) {
    el.innerHTML = '<div class="error">Could not load backup status: ' + esc(e.message) + '</div>';
  }
}
async function runBackupNow(btn) {
  btn.disabled = true;
  const out = document.getElementById('backup-result');
  out.innerHTML = '<div class="spin">Backing up…</div>';
  try {
    const j = await api('/api/backup/run', {method: 'POST'});
    out.innerHTML = '<div class="card" style="margin-top:0">Backup done: <b>' + esc(j.file) + '</b> (' +
      j.servers + ' servers, ' + j.users + ' users).</div>';
    toast('Backup done');
  } catch (e) {
    out.innerHTML = '<div class="error">Backup failed: ' + esc(e.message) + '</div>';
  }
  btn.disabled = false;
  loadBackupStatus();
}
/* v6.2.25 (item p) in-panel update: the server backs up FIRST,
   then runs the installer detached — this call returns at once
   and the version is polled until it changes, then the page
   reloads. A failed fetch while the service restarts is expected
   and just keeps polling (up to ~5 minutes). */
let PANEL_UPDATE_TIMER = null;
async function runPanelUpdate(btn) {
  if (!confirm('Update the panel to the latest version? A backup is made first. The panel will restart — this takes a minute or two.')) return;
  btn.disabled = true;
  const out = document.getElementById('update-result');
  const cur = document.getElementById('update-current');
  const fromVersion = cur ? cur.textContent.trim() : '';
  out.innerHTML = '<div class="spin">Backing up…</div>';
  try {
    const j = await api('/api/panel/update', {method: 'POST'});
    out.innerHTML = '<div class="card" style="margin-top:0">Backup <b>' + esc(j.backup) + '</b> saved. Updating to the latest version for ' + esc(j.domains.join(' ')) + ' — the panel will restart…</div>';
    let tries = 0;
    PANEL_UPDATE_TIMER = setInterval(async () => {
      tries++;
      try {
        const v = await api('/api/version');
        if (v.version && v.version !== fromVersion) {
          clearInterval(PANEL_UPDATE_TIMER); PANEL_UPDATE_TIMER = null;
          out.innerHTML = '<div class="card" style="margin-top:0">Updated to v' + esc(v.version) + ' — reloading…</div>';
          setTimeout(() => location.reload(), 1200);
        }
      } catch (e) { /* restarting — keep polling */ }
      if (tries > 100) {  // ~5 minutes
        clearInterval(PANEL_UPDATE_TIMER); PANEL_UPDATE_TIMER = null;
        out.innerHTML = '<div class="error">Still updating after 5 minutes — reload this page to check, or look at backups/panel-update.log on the server.</div>';
        btn.disabled = false;
      }
    }, 3000);
  } catch (e) {
    out.innerHTML = '<div class="error">Update did not start: ' + esc(e.message) + '</div>';
    btn.disabled = false;
  }
}
async function previewCleanup(btn) {
  btn.disabled = true;
  const out = document.getElementById('backup-result');
  out.innerHTML = '<div class="spin">Scanning all servers…</div>';
  try {
    const j = await api('/api/backup/cleanup', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({dry_run: true})});
    out.innerHTML = '<div class="card" style="margin-top:0">Cleanup preview: <b>' + j.would_delete +
      '</b> key' + (j.would_delete === 1 ? '' : 's') + ' due for cleanup — bought expired 7+ days, others 1+ day, used-up bought kept (checked ' +
      j.checked + ' keys on ' + j.servers + ' servers).</div>';
  } catch (e) {
    out.innerHTML = '<div class="error">Preview failed: ' + esc(e.message) + '</div>';
  }
  btn.disabled = false;
}
async function runCleanupNow(btn) {
  if (!confirm('Delete expired keys now? Bought: 7+ days past expiry (used-up bought keys are never deleted). Others incl. trial: 1+ day past expiry. A backup is required first.')) return;
  btn.disabled = true;
  const out = document.getElementById('backup-result');
  out.innerHTML = '<div class="spin">Cleanup running in the background…</div>';
  try {
    const j = await api('/api/backup/cleanup', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({})});
    out.innerHTML = j.started ? '<div class="card" style="margin-top:0">Cleanup started — the result shows below when it finishes. Reload this page in a minute to see it.</div>'
      : '<div class="error">' + esc(j.error || 'could not start') + '</div>';
  } catch (e) {
    out.innerHTML = '<div class="error">Cleanup failed to start: ' + esc(e.message) + '</div>';
  }
  btn.disabled = false;
  setTimeout(loadBackupStatus, 30000);
}
async function regenBackupToken(btn) {
  if (!confirm('Make a new backup token? The nightly Drive upload must use the new one.')) return;
  btn.disabled = true;
  try {
    const j = await api('/api/backup/regenerate-token', {method: 'POST'});
    document.getElementById('backup-token').value = j.token;
    toast('New token — copy it to the Drive upload job');
  } catch (e) {
    toast('Could not make a new token: ' + e.message);
  }
  btn.disabled = false;
}
/* v6.2.62 (item 4): rotate the panel API token — mirrors
regenBackupToken. The old token stops working at once, so the
headless job using it must be updated with the new one. */
async function regenApiToken(btn) {
  if (!confirm('Make a new API token? Headless key work using the old token stops at once — update the sales loop with the new one.')) return;
  btn.disabled = true;
  try {
    const j = await api('/api/api-token/regenerate', {method: 'POST'});
    document.getElementById('api-token').value = j.token;
    toast('New API token — copy it to the sales loop');
  } catch (e) {
    toast('Could not make a new token: ' + e.message);
  }
  btn.disabled = false;
}
/* v6.3.43: Reseller API Tokens section (admin only). The list
   carries status + created date only — a token value is fetched
   on demand by Show/Copy and held in that row's input. Rows are
   cached in RES_TOK_ROWS so buttons pass only the numeric index
   (no username quoting in onclick, same as TG_MAPPING_ROWS). */
let RES_TOK_ROWS = [];
async function loadResellerTokens() {
  const el = document.getElementById('reseller-tokens-list');
  if (!el) return;
  el.innerHTML = '<div class="spin">Loading…</div>';
  try {
    const j = await api('/api/settings/reseller-api-tokens');
    RES_TOK_ROWS = j.resellers || [];
    if (!RES_TOK_ROWS.length) {
      el.innerHTML = '<div class="muted small">No resellers yet.</div>';
      return;
    }
    el.innerHTML = RES_TOK_ROWS.map(function (r, i) {
      const status = r.has_token
        ? '<b style="color:#00c853">Active</b> • created ' +
          esc(new Date(r.created_at * 1000).toLocaleDateString())
        : '<b style="color:#ef4444">No token</b>';
      return '<div class="restok-row">' +
        '<div><b>' + esc(r.display_name) + '</b> ' +
        '<span class="muted small">(' + esc(r.username) + ')</span></div>' +
        '<div class="muted small" style="margin-top:2px">' + status + '</div>' +
        '<div class="row restok-val" id="restok-val-' + i + '" style="display:none">' +
        '<input id="restok-input-' + i + '" readonly style="flex:1;min-width:0">' +
        '<button type="button" class="btn ghost" onclick="copyResellerToken(' + i + ')">Copy</button></div>' +
        '<div class="restok-btns">' +
        (r.has_token
          ? '<button type="button" class="btn ghost" onclick="showResellerToken(' + i + ', this)">Show</button>' +
            '<button type="button" class="btn ghost" onclick="copyResellerToken(' + i + ')">Copy</button>'
          : '') +
        '<button type="button" class="btn ghost" onclick="regenResellerToken(' + i + ', this)">' +
        (r.has_token ? 'Regenerate' : 'Create token') + '</button>' +
        (r.has_token
          ? '<button type="button" class="btn ghost" onclick="revokeResellerToken(' + i + ', this)">Revoke</button>'
          : '') +
        '</div></div>';
    }).join('');
  } catch (e) {
    el.innerHTML = '<div class="error">Could not load reseller tokens: ' + esc(e.message) + '</div>';
  }
}
async function fetchResellerToken(i) {
  const r = RES_TOK_ROWS[i];
  const j = await api('/api/settings/reseller-api-tokens/' +
    encodeURIComponent(r.username));
  const box = document.getElementById('restok-val-' + i);
  const input = document.getElementById('restok-input-' + i);
  if (input) input.value = j.token || '';
  if (box) box.style.display = '';
  return j.token || '';
}
async function showResellerToken(i, btn) {
  btn.disabled = true;
  try { await fetchResellerToken(i); }
  catch (e) { toast('Could not show token: ' + e.message); }
  btn.disabled = false;
}
async function copyResellerToken(i) {
  const input = document.getElementById('restok-input-' + i);
  if (input && input.value) { copyText(input.value, 'Token copied'); return; }
  try {
    const tok = await fetchResellerToken(i);
    if (tok) copyText(tok, 'Token copied');
  } catch (e) { toast('Could not copy token: ' + e.message); }
}
async function regenResellerToken(i, btn) {
  const r = RES_TOK_ROWS[i];
  if (!confirm('Make a new API token for ' + r.display_name +
      ' (' + r.username + ')? The old token stops working at once.')) return;
  btn.disabled = true;
  try {
    const j = await api('/api/settings/reseller-api-tokens/' +
      encodeURIComponent(r.username) + '/regenerate', {method: 'POST'});
    await loadResellerTokens();
    const idx = RES_TOK_ROWS.findIndex(x => x.username === r.username);
    if (idx >= 0) {
      const box = document.getElementById('restok-val-' + idx);
      const input = document.getElementById('restok-input-' + idx);
      if (input) input.value = j.token || '';
      if (box) box.style.display = '';
    }
    toast('New token for ' + r.username + ' — copy it now');
  } catch (e) {
    toast('Could not make a new token: ' + e.message);
    btn.disabled = false;
  }
}
async function revokeResellerToken(i, btn) {
  const r = RES_TOK_ROWS[i];
  if (!confirm('Revoke the API token for ' + r.display_name +
      ' (' + r.username + ')? It stops working at once.')) return;
  btn.disabled = true;
  try {
    await api('/api/settings/reseller-api-tokens/' +
      encodeURIComponent(r.username) + '/revoke', {method: 'POST'});
    toast('Token revoked for ' + r.username);
    loadResellerTokens();
  } catch (e) {
    toast('Could not revoke token: ' + e.message);
    btn.disabled = false;
  }
}
/* v6.2.74: Telegram Admin Bot — Settings section. The bot token
   (own token, never the panel API token) + the Telegram ->
   panel-user links. Pending rows are highlighted with an amber
   border and Approve / Reject; active rows get Edit / Delete.
   Rows are cached in TG_MAPPING_ROWS so the buttons only need
   the numeric id (no username quoting in onclick). */
let TG_MAPPING_ROWS = [];
async function loadBotSection() {
  try {
    const tj = await api('/api/settings/bot-token');
    const btok = document.getElementById('bot-token');
    if (btok) btok.value = tj.bot_token || '';
  } catch (e) { /* token field stays blank */ }
  loadTgMapping();
}
async function regenBotToken(btn) {
  if (!confirm('Make a new bot token? The Telegram bot using the old token stops at once — copy the new one into the bot settings.')) return;
  btn.disabled = true;
  try {
    const j = await api('/api/settings/bot-token/regenerate', {method: 'POST'});
    document.getElementById('bot-token').value = j.bot_token;
    toast('New bot token — copy it to the bot');
  } catch (e) {
    toast('Could not make a new token: ' + e.message);
  }
  btn.disabled = false;
}
async function loadTgMapping() {
  const el = document.getElementById('tg-mapping-list');
  if (!el) return;
  try {
    const j = await api('/api/settings/telegram-mapping');
    TG_MAPPING_ROWS = j.mapping || [];
    if (!TG_MAPPING_ROWS.length) {
      el.innerHTML = '<div class="muted small">No Telegram users linked yet.</div>';
      return;
    }
    el.innerHTML = TG_MAPPING_ROWS.map(r => {
      const pend = r.status !== 'active';
      const uname = r.telegram_username ? '@' + esc(r.telegram_username) : '(no username)';
      const tid = r.telegram_id ? ' • ' + esc(String(r.telegram_id)) : '';
      const panel = r.panel_username ? esc(r.panel_username) : '— not assigned —';
      const badge = pend
        ? '<span style="color:var(--amber)"><b>PENDING</b></span>'
        : '<span style="color:var(--emerald)"><b>ACTIVE</b></span>';
      return '<div class="card" style="margin-top:0' + (pend ? ';border-color:var(--amber)' : '') + '">' +
        '<div>' + badge + ' <b>' + uname + '</b><span class="muted small">' + tid + '</span> → <b>' + panel + '</b></div>' +
        '<div class="row" style="margin-top:8px">' +
        (pend
          ? '<button class="btn ghost" onclick="approveTgMapping(' + r.id + ')">Approve</button>' +
            '<button class="btn ghost" style="color:var(--red);border-color:rgba(239,68,68,.5)" onclick="deleteTgMapping(' + r.id + ')">Reject</button>'
          : '<button class="btn ghost" onclick="editTgMapping(' + r.id + ')">Edit</button>' +
            '<button class="btn ghost" style="color:var(--red);border-color:rgba(239,68,68,.5)" onclick="deleteTgMapping(' + r.id + ')">Delete</button>') +
        '</div></div>';
    }).join('');
  } catch (e) {
    el.innerHTML = '<div class="error">Could not load Telegram users: ' + esc(e.message) + '</div>';
  }
}
async function addTgMapping() {
  const msg = document.getElementById('tg-map-msg');
  const username = (document.getElementById('tg-map-username').value || '').trim();
  const idRaw = (document.getElementById('tg-map-id').value || '').trim();
  const panelUser = (document.getElementById('tg-map-panel').value || '').trim();
  const body = {telegram_username: username, panel_username: panelUser};
  if (idRaw) body.telegram_id = parseInt(idRaw, 10);
  try {
    const j = await api('/api/settings/telegram-mapping', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
    document.getElementById('tg-map-username').value = '';
    document.getElementById('tg-map-id').value = '';
    document.getElementById('tg-map-panel').value = '';
    if (msg) msg.textContent = '';
    toast('Telegram user linked to ' + j.row.panel_username);
    loadTgMapping();
  } catch (e) {
    if (msg) msg.textContent = e.message;
  }
}
async function approveTgMapping(id) {
  const row = TG_MAPPING_ROWS.find(r => r.id === id);
  const who = row && row.telegram_username ? '@' + row.telegram_username : ('Telegram user ' + id);
  const panelUser = prompt('Panel user for ' + who + ' (e.g. www93):', '');
  if (panelUser === null) return;
  try {
    await api('/api/settings/telegram-mapping/' + id, {method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({panel_username: panelUser.trim(), status: 'active'})});
    toast(who + ' approved');
    loadTgMapping();
  } catch (e) {
    toast('Could not approve: ' + e.message);
  }
}
async function editTgMapping(id) {
  const row = TG_MAPPING_ROWS.find(r => r.id === id);
  const panelUser = prompt('Panel user for this Telegram link:', row && row.panel_username ? row.panel_username : '');
  if (panelUser === null) return;
  try {
    await api('/api/settings/telegram-mapping/' + id, {method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({panel_username: panelUser.trim()})});
    toast('Link updated');
    loadTgMapping();
  } catch (e) {
    toast('Could not update: ' + e.message);
  }
}
async function deleteTgMapping(id) {
  if (!confirm('Remove this Telegram link? The user loses bot access at once.')) return;
  try {
    await api('/api/settings/telegram-mapping/' + id, {method: 'DELETE'});
    toast('Link removed');
    loadTgMapping();
  } catch (e) {
    toast('Could not remove: ' + e.message);
  }
}

/* v6.1.11: PWA — register the service worker (static assets only;
/api/ is network-only, see sw.js). No custom install banner: the
browser shows its natural install prompt. A failed registration
(offline, first-run setup, old browser) is silent — the panel
works exactly as before without it. */
if ('serviceWorker' in navigator) {
  window.addEventListener('load', () => {
    navigator.serviceWorker.register('/sw.js', {updateViaCache: 'none'}).catch(() => {}); // v6.2.84
  });
}

/* v6.2.22 (W1): in-panel voice calls — WebRTC, like FB Messenger.
   NOT a SIM/dialer call: the panel stores NO phone numbers, a call
   is always between two panel usernames (the peer comes from the
   open message thread). Signalling is REST polling on /api/calls/*
   (same 3s pattern as the thread poll); the media is peer-to-peer
   via RTCPeerConnection with the public Google STUN server only —
   there is NO TURN server, so a call between two symmetric-NAT
   peers may fail to connect (the common case, reseller on mobile
   data <-> admin, should work). One call at a time per user (the
   server enforces it); no recording; no call history beyond the
   call record itself. The poller starts once, on the dashboard
   (the only page with #msg-view), and keeps running while the page
   is open so an incoming call shows even from the thread list; it
   skips ticks while the tab is hidden. */
const CALL_STUN_URL = 'stun:stun.l.google.com:19302';
let CALL = {id: null, peer: null, peerName: '', state: 'idle', pc: null, stream: null, timer: null, startedAt: 0, lastSignalId: 0, muted: false};
let CALL_POLL_TIMER = null;
let CALL_INCOMING = null; // {id, caller, callerName} while ringing for me
function fmtCallTime(ms) {
  const s = Math.floor(ms / 1000);
  return Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
}
function callAvatarLetter(n) {
  const s = (n || '').trim();
  return s ? s.charAt(0).toUpperCase() : '?';
}
function hideCallOverlay() {
  const ov = document.getElementById('call-overlay');
  if (ov) { ov.hidden = true; ov.innerHTML = ''; }
}
function renderCallOverlay() {
  const ov = document.getElementById('call-overlay');
  if (!ov) return;
  if (CALL.state === 'incoming' && CALL_INCOMING) {
    ov.hidden = false;
    ov.innerHTML = '<div class="call-card"><div class="call-avatar">' +
      esc(callAvatarLetter(CALL_INCOMING.callerName || CALL_INCOMING.caller)) +
      '</div><div class="call-name">' + esc(CALL_INCOMING.callerName || CALL_INCOMING.caller) +
      '</div><div class="call-status">Incoming call…</div>' +
      '<audio id="call-remote-audio" autoplay playsinline></audio>' +
      '<div class="call-actions"><button type="button" class="call-btn call-decline" onclick="declineCall()">Decline</button>' +
      '<button type="button" class="call-btn call-accept" onclick="acceptCall()">Accept</button></div></div>';
  } else if (CALL.state === 'outgoing') {
    ov.hidden = false;
    ov.innerHTML = '<div class="call-card"><div class="call-avatar">' +
      esc(callAvatarLetter(CALL.peerName || CALL.peer)) +
      '</div><div class="call-name">' + esc(CALL.peerName || CALL.peer) +
      '</div><div class="call-status">Calling…</div>' +
      '<audio id="call-remote-audio" autoplay playsinline></audio>' +
      '<div class="call-actions"><button type="button" class="call-btn call-decline" onclick="endCall()">End</button></div></div>';
  } else if (CALL.state === 'incall') {
    ov.hidden = false;
    ov.innerHTML = '<div class="call-card"><div class="call-avatar">' +
      esc(callAvatarLetter(CALL.peerName || CALL.peer)) +
      '</div><div class="call-name">' + esc(CALL.peerName || CALL.peer) +
      '</div><div class="call-status"><span id="call-timer">0:00</span></div>' +
      '<audio id="call-remote-audio" autoplay playsinline></audio>' +
      '<div class="call-actions"><button type="button" class="call-btn call-mute" id="call-mute-btn" onclick="toggleCallMute()">Mute</button>' +
      '<button type="button" class="call-btn call-decline" onclick="endCall()">End</button></div></div>';
    updateCallTimer();
  } else {
    hideCallOverlay();
  }
}
function _callStopStream() {
  try {
    if (CALL.stream && CALL.stream.getTracks) {
      CALL.stream.getTracks().forEach(function (tr) { try { tr.stop(); } catch (e) {} });
    }
  } catch (e) { /* stopping tracks is best-effort */ }
  CALL.stream = null;
}
function _callTeardown() {
  stopCallTimer();
  try { if (CALL.pc) CALL.pc.close(); } catch (e) {}
  CALL.pc = null;
  _callStopStream();
  CALL.id = null; CALL.peer = null; CALL.peerName = '';
  CALL.state = 'idle'; CALL.startedAt = 0; CALL.lastSignalId = 0;
  CALL.muted = false;
  hideCallOverlay();
}
function stopCallTimer() {
  if (CALL.timer) { clearInterval(CALL.timer); CALL.timer = null; }
}
function startCallTimer() {
  stopCallTimer();
  CALL.timer = setInterval(updateCallTimer, 500);
  updateCallTimer();
}
function updateCallTimer() {
  const t = document.getElementById('call-timer');
  if (t && CALL.startedAt) t.textContent = fmtCallTime(Date.now() - CALL.startedAt);
}
function _callGetMic() {
  const md = (typeof navigator !== 'undefined') ? navigator.mediaDevices : null;
  if (!md || !md.getUserMedia) {
    toast('Voice calls are not supported in this browser');
    return Promise.resolve(null);
  }
  return md.getUserMedia({audio: true}).catch(function () {
    // Same toast style as the voice-message mic error (app.js ~1756).
    toast('Microphone is not available — allow mic access to make a call');
    return null;
  });
}
function _callMakePeerConnection() {
  const PC = (typeof RTCPeerConnection !== 'undefined') ? RTCPeerConnection : null;
  if (!PC) {
    toast('Voice calls are not supported in this browser');
    return null;
  }
  const pc = new PC({iceServers: [{urls: CALL_STUN_URL}]});
  CALL.pc = pc;
  if (CALL.stream) {
    CALL.stream.getTracks().forEach(function (tr) {
      try { pc.addTrack(tr, CALL.stream); } catch (e) {}
    });
  }
  pc.ontrack = function (ev) {
    const a = document.getElementById('call-remote-audio');
    if (a && ev.streams && ev.streams[0]) {
      try { a.srcObject = ev.streams[0]; } catch (e) {}
    }
  };
  pc.onicecandidate = function (ev) {
    if (ev.candidate && CALL.id) {
      const cand = (ev.candidate.toJSON ? ev.candidate.toJSON() : ev.candidate);
      api('/api/calls/' + CALL.id + '/signal', {method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({kind: 'ice', payload: cand})}).catch(function () {});
    }
  };
  return pc;
}
async function onCallSignal(sig) {
  if (!CALL.pc) return;
  try {
    if (sig.kind === 'answer') {
      await CALL.pc.setRemoteDescription(new RTCSessionDescription(sig.payload));
    } else if (sig.kind === 'offer') {
      await CALL.pc.setRemoteDescription(new RTCSessionDescription(sig.payload));
      const ans = await CALL.pc.createAnswer();
      await CALL.pc.setLocalDescription(ans);
      await api('/api/calls/' + CALL.id + '/signal', {method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({kind: 'answer', payload: ans})});
    } else if (sig.kind === 'ice') {
      if (sig.payload && sig.payload.candidate) {
        await CALL.pc.addIceCandidate(new RTCIceCandidate(sig.payload));
      }
    } else if (sig.kind === 'end') {
      _callTeardown();
      toast('Call ended');
    }
  } catch (e) { /* a bad signal must never kill the call UI */ }
}
async function pollCalls() {
  if (typeof document !== 'undefined' && document.hidden) return;
  try {
    let path = '/api/calls/poll';
    if (CALL.id) path += '?call_id=' + CALL.id + '&since=' + CALL.lastSignalId;
    const j = await api(path);
    // Incoming ringing call for me (never the one I am already in).
    const inc = (j.incoming || []).filter(function (c) { return c.id !== CALL.id; });
    if (inc.length && !CALL_INCOMING && CALL.state === 'idle') {
      CALL_INCOMING = inc[0];
      // The API sends caller_name (snake_case); normalise it once,
      // so renderCallOverlay / acceptCall can read callerName.
      CALL_INCOMING.callerName = CALL_INCOMING.caller_name ||
        CALL_INCOMING.callerName || CALL_INCOMING.caller;
      CALL.state = 'incoming';
      renderCallOverlay();
    } else if (!inc.length && CALL.state === 'incoming' && CALL_INCOMING) {
      // Caller hung up (or the 60s ring expired) while I stared at it.
      CALL_INCOMING = null;
      CALL.state = 'idle';
      hideCallOverlay();
      toast('Missed call');
    }
    if (CALL.id && j.call) {
      const st = j.call.state;
      if (st === 'declined' && CALL.state === 'outgoing') {
        // Read the name BEFORE teardown — it clears peerName.
        const _name = CALL.peerName || 'Peer';
        _callTeardown();
        toast(_name + ' declined the call');
        return;
      }
      if (st === 'ended') {
        // v6.2.24 (item 11): the call ended while still ringing
        // (never accepted) — that is a missed call, not a plain
        // "Call ended". An in-call hang-up keeps "Call ended".
        const wasRinging = CALL.state === 'outgoing';
        const wasLive = CALL.state === 'incall';
        _callTeardown();
        if (wasRinging) toast('Missed call');
        else if (wasLive) toast('Call ended');
        return;
      }
      if (st === 'accepted' && CALL.state === 'outgoing') {
        CALL.state = 'incall';
        CALL.startedAt = Date.now();
        renderCallOverlay();
        startCallTimer();
      }
      (j.signals || []).forEach(function (sig) {
        if (sig.id > CALL.lastSignalId) CALL.lastSignalId = sig.id;
        onCallSignal(sig);
      });
    }
  } catch (e) { /* a failed tick just tries again in 3s */ }
}
function startCallPoll() {
  if (CALL_POLL_TIMER) return;
  CALL_POLL_TIMER = setInterval(pollCalls, 3000);
}
function stopCallPoll() {
  if (CALL_POLL_TIMER) { clearInterval(CALL_POLL_TIMER); CALL_POLL_TIMER = null; }
}
function showNotOnlinePill(name) {
  // v6.2.25 (item j): "STH is not online" as a centred pill IN
  // the thread (sample khp-panel-call-not-online-sample.png).
  // Transient DOM only — the next full thread render wipes it,
  // like a notice. Falls back to a toast when the list is gone.
  const list = document.getElementById('msg-list');
  if (!list) { toast(name + ' is not online'); return; }
  const div = document.createElement('div');
  div.className = 'msg-not-online';
  div.innerHTML = '<span>' + esc(name) + ' is not online</span>';
  list.appendChild(div);
  try { list.scrollTop = list.scrollHeight; } catch (e) {}
}
async function startCallFromThread() {
  const peer = (typeof MSG_STATE !== 'undefined' && MSG_STATE) ? MSG_STATE.peer : null;
  if (!peer) { toast('Open a chat first to call'); return; }
  if (CALL.state !== 'idle') { toast('Already in a call'); return; }
  const title = (typeof MSG_STATE !== 'undefined' && MSG_STATE.title) || peer;
  const stream = await _callGetMic();
  if (!stream) return; // _callGetMic already toasted
  try {
    const j = await api('/api/calls/start', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({peer: peer})});
    // v6.2.25 (item j): the callee is NOT online — NO call row,
    // NO missed-call row (the server inserts nothing now). Stop
    // the mic we just opened and show "X is not online" as a
    // pill in the thread (sample). The `missed` branch below
    // stays as a fallback for an older server.
    if (j.not_online) {
      // CALL.stream was never assigned (the call never started)
      // — hand the mic to _callStopStream so it is really closed.
      CALL.stream = stream;
      _callStopStream();
      CALL.id = null; CALL.state = 'idle';
      hideCallOverlay();
      showNotOnlinePill(title);
      return;
    }
    // v6.2.24 (item 11): the callee is offline — the server ended
    // the call at once and left a missed-call row in the thread.
    // No overlay, no offer: stop the mic we just opened and say so.
    if (j.missed) {
      try {
        if (stream && stream.getTracks) {
          stream.getTracks().forEach(function (tr) { try { tr.stop(); } catch (e) {} });
        }
      } catch (e) {}
      CALL.id = null; CALL.state = 'idle';
      hideCallOverlay();
      toast('Missed call');
      return;
    }
    CALL.id = j.call.id; CALL.peer = peer; CALL.peerName = title;
    CALL.stream = stream; CALL.state = 'outgoing';
    CALL.lastSignalId = 0; CALL.muted = false;
    renderCallOverlay();
    _callMakePeerConnection();
    const offer = await CALL.pc.createOffer();
    await CALL.pc.setLocalDescription(offer);
    await api('/api/calls/' + CALL.id + '/signal', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({kind: 'offer', payload: offer})});
    startCallPoll();
  } catch (e) {
    _callStopStream();
    CALL.id = null; CALL.state = 'idle';
    hideCallOverlay();
    toast('Could not start the call: ' + e.message);
  }
}
async function acceptCall() {
  if (!CALL_INCOMING) return;
  const inc = CALL_INCOMING;
  CALL_INCOMING = null;
  const stream = await _callGetMic();
  if (!stream) {
    // No mic, no call: decline so the caller is not left ringing.
    CALL.state = 'idle';
    hideCallOverlay();
    try { await api('/api/calls/' + inc.id + '/decline', {method: 'POST'}); } catch (e) {}
    return;
  }
  try {
    await api('/api/calls/' + inc.id + '/accept', {method: 'POST'});
    CALL.id = inc.id; CALL.peer = inc.caller;
    CALL.peerName = inc.callerName || inc.caller;
    CALL.stream = stream; CALL.state = 'incall';
    CALL.lastSignalId = 0; CALL.muted = false;
    CALL.startedAt = Date.now();
    renderCallOverlay();
    startCallTimer();
    _callMakePeerConnection();
    startCallPoll();
  } catch (e) {
    _callStopStream();
    CALL.state = 'idle';
    hideCallOverlay();
    toast('Could not answer the call: ' + e.message);
  }
}
async function declineCall() {
  if (!CALL_INCOMING) return;
  const id = CALL_INCOMING.id;
  CALL_INCOMING = null;
  CALL.state = 'idle';
  hideCallOverlay();
  try { await api('/api/calls/' + id + '/decline', {method: 'POST'}); } catch (e) {}
}
async function endCall() {
  const id = CALL.id;
  _callTeardown();
  if (id) {
    try { await api('/api/calls/' + id + '/end', {method: 'POST'}); } catch (e) {}
  }
}
function toggleCallMute() {
  CALL.muted = !CALL.muted;
  if (CALL.stream) {
    CALL.stream.getTracks().forEach(function (tr) {
      try { tr.enabled = !CALL.muted; } catch (e) {}
    });
  }
  const b = document.getElementById('call-mute-btn');
  if (b) {
    b.textContent = CALL.muted ? 'Unmute' : 'Mute';
    b.classList.toggle('muted', CALL.muted);
  }
}
// The dashboard is the only page with #msg-view; start the call
// poller once, here, so an incoming call is seen from the thread
// list too — not only inside a thread.
if (typeof document !== 'undefined' && document.getElementById &&
    document.getElementById('msg-view')) {
  startCallPoll();
}


/* ------------------------------------------------------------------
   v6.2.25 (W3, items s/t/v/aa): Security — My password, two-factor
   auth, login history, active sessions, audit log.
   --- W3-SECURITY-START ---
   Shared by the admin Security section (settings.html) and the
   reseller Settings page (reseller_settings.html): the same element
   IDs exist on both, only one page loads at a time, and every
   function below guards for a missing element. */
function fmtDateTime(ts) {
  if (!ts) return 'never';
  return new Date(ts * 1000).toLocaleString([], {day: 'numeric', month: 'short', hour: 'numeric', minute: '2-digit'});
}
function loadSecurity() {
  loadTfaStatus();
  loadLoginHistory();
  loadSessions();
  loadAuditLog();
}
async function loadTfaStatus() {
  const el = document.getElementById('tfa-status');
  if (!el) return;
  try {
    const j = await api('/api/me/tfa/status');
    el.innerHTML = j.enabled
      ? '<b style="color:var(--emerald-ink)">Two-factor is ON.</b> <span class="muted small">Recovery codes left: ' + j.recovery_codes_left + '.</span>'
      : '<b>Two-factor is OFF.</b> <span class="muted small">Log in with password only.</span>';
  } catch (e) { el.innerHTML = '<div class="error">Could not load two-factor status: ' + esc(e.message) + '</div>'; }
}
async function setupTfa() {
  const msg = document.getElementById('tfa-msg');
  try {
    const j = await api('/api/me/tfa/setup', {method: 'POST'});
    const sec = document.getElementById('tfa-secret');
    if (sec) sec.value = j.secret;
    const url = document.getElementById('tfa-otpauth');
    if (url) url.textContent = j.otpauth_url;
    const box = document.getElementById('tfa-setup-box');
    if (box) box.style.display = '';
    if (msg) msg.textContent = 'Secret ready — add it to your Authenticator app, then enter the code below.';
  } catch (e) { if (msg) msg.textContent = 'Set-up failed: ' + e.message; }
}
function showRecoveryCodes(codes) {
  const box = document.getElementById('tfa-codes-box');
  const el = document.getElementById('tfa-codes');
  if (box) box.style.display = '';
  if (el) el.textContent = (codes || []).join('\n');
}
async function enableTfa() {
  const msg = document.getElementById('tfa-msg');
  const codeEl = document.getElementById('tfa-enable-code');
  const code = codeEl ? codeEl.value.trim() : '';
  if (!code) { if (msg) msg.textContent = 'Enter the 6-digit code from the app first.'; return; }
  try {
    const j = await api('/api/me/tfa/enable', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({code: code})});
    showRecoveryCodes(j.recovery_codes);
    const box = document.getElementById('tfa-setup-box');
    if (box) box.style.display = 'none';
    if (msg) msg.textContent = 'Two-factor is ON. Save the recovery codes above — they are shown only once.';
    toast('Two-factor turned on');
    loadTfaStatus();
  } catch (e) { if (msg) msg.textContent = 'Could not turn on: ' + e.message; }
}
async function disableTfa() {
  const msg = document.getElementById('tfa-msg');
  const pwEl = document.getElementById('tfa-pw');
  const pw = pwEl ? pwEl.value : '';
  if (!pw) { if (msg) msg.textContent = 'Enter your password first (in the field above).'; return; }
  try {
    await api('/api/me/tfa/disable', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({password: pw})});
    if (pwEl) pwEl.value = '';
    if (msg) msg.textContent = 'Two-factor is OFF.';
    toast('Two-factor turned off');
    loadTfaStatus();
  } catch (e) { if (msg) msg.textContent = 'Could not turn off: ' + e.message; }
}
async function regenRecoveryCodes() {
  const msg = document.getElementById('tfa-msg');
  const pwEl = document.getElementById('tfa-pw');
  const pw = pwEl ? pwEl.value : '';
  if (!pw) { if (msg) msg.textContent = 'Enter your password first (in the field above).'; return; }
  try {
    const j = await api('/api/me/tfa/recovery-codes', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({password: pw})});
    if (pwEl) pwEl.value = '';
    showRecoveryCodes(j.recovery_codes);
    if (msg) msg.textContent = 'New recovery codes — the old ones no longer work. Save these now.';
    loadTfaStatus();
  } catch (e) { if (msg) msg.textContent = 'Could not make new codes: ' + e.message; }
}
async function adminResetTfa(username, btn) {
  if (!btn) return;
  if (!btn.dataset.armed) {
    btn.dataset.armed = '1';
    btn.textContent = 'Click again to reset 2FA';
    setTimeout(() => { delete btn.dataset.armed; if (btn.isConnected) btn.textContent = 'Reset 2FA'; }, 4000);
    return;
  }
  delete btn.dataset.armed;
  btn.textContent = 'Reset 2FA';
  try {
    await api('/api/users/' + encodeURIComponent(username) + '/tfa/reset', {method: 'POST'});
    toast('Two-factor reset for ' + username);
  } catch (e) { toast('Reset failed: ' + e.message); }
}
async function changeMyPassword() {
  const msg = document.getElementById('my-pw-msg');
  const curEl = document.getElementById('my-pw-current');
  const newEl = document.getElementById('my-pw-new');
  const cur = curEl ? curEl.value : '';
  const nw = newEl ? newEl.value : '';
  if (!cur || !nw) { if (msg) msg.textContent = 'Enter your current password and a new one.'; return; }
  try {
    await api('/api/me/password', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({current_password: cur, new_password: nw})});
    if (curEl) curEl.value = '';
    if (newEl) newEl.value = '';
    if (msg) msg.textContent = 'Password changed.';
    toast('Password changed');
  } catch (e) { if (msg) msg.textContent = 'Change failed: ' + e.message; }
}
async function loadLoginHistory() {
  const el = document.getElementById('login-history-list');
  if (!el) return;
  const filterEl = document.getElementById('lh-filter');
  const who = filterEl ? filterEl.value.trim() : '';
  try {
    const j = await api('/api/login-history' + (who ? '?username=' + encodeURIComponent(who) : ''));
    if (!j.logins.length) { el.innerHTML = '<div class="muted">No logins recorded yet.</div>'; return; }
    el.innerHTML = j.logins.map(l =>
      '<div class="row" style="padding:8px 0;border-bottom:1px solid var(--border)">' +
      '<div class="grow"><b>' + esc(l.username) + '</b> <span class="muted small">' + esc(l.method || '') + '</span>' +
      '<div class="muted small">' + esc(l.ip || '') + ' • ' + esc((l.user_agent || '').slice(0, 60)) + '</div></div>' +
      '<div class="muted small" style="text-align:right">' + fmtDateTime(l.created_at) + '<br>' +
      (l.success ? '<span style="color:var(--emerald-ink)">OK</span>' : '<span style="color:var(--red)">Failed</span>') +
      (l.detail ? ' • ' + esc(l.detail) : '') + '</div></div>').join('');
  } catch (e) { el.innerHTML = '<div class="error">Could not load login history: ' + esc(e.message) + '</div>'; }
}
async function loadSessions() {
  const el = document.getElementById('sessions-list');
  if (!el) return;
  try {
    const j = await api('/api/sessions');
    const live = j.sessions.filter(s => !s.revoked);
    if (!live.length) { el.innerHTML = '<div class="muted">No active sessions.</div>'; return; }
    el.innerHTML = live.map(s =>
      '<div class="row" style="padding:8px 0;border-bottom:1px solid var(--border)">' +
      '<div class="grow"><b>' + esc(s.username) + '</b>' + (s.current ? ' <span class="badge-outline">THIS SESSION</span>' : '') +
      '<div class="muted small">' + esc(s.ip || '') + ' • ' + esc((s.user_agent || '').slice(0, 60)) + '</div>' +
      '<div class="muted small">Last seen ' + fmtDateTime(s.last_seen) + '</div></div>' +
      (s.current ? '' : '<button class="btn ghost sm" onclick="kickSession(\'' + esc(s.token) + '\', this)">Kick</button>') +
      '</div>').join('');
  } catch (e) { el.innerHTML = '<div class="error">Could not load sessions: ' + esc(e.message) + '</div>'; }
}
async function kickSession(prefix, btn) {
  if (!btn) return;
  btn.disabled = true;
  try {
    await api('/api/sessions/' + encodeURIComponent(prefix) + '/kick', {method: 'POST'});
    toast('Session kicked');
    loadSessions();
  } catch (e) { toast('Kick failed: ' + e.message); btn.disabled = false; }
}
let _auditSearchTimer = null;
function clearAuditSearch() {
  const inp = document.getElementById('audit-search');
  if (inp) inp.value = '';
  loadAuditLog();
}
async function loadAuditLog() {
  const el = document.getElementById('audit-log-list');
  if (!el) return;
  const inp = document.getElementById('audit-search');
  const q = inp ? inp.value.trim() : '';
  const clr = document.getElementById('audit-search-clear');
  if (clr) clr.style.display = q ? '' : 'none';
  try {
    const j = await api('/api/audit-log' + (q ? '?q=' + encodeURIComponent(q) : '?limit=100'));
    if (!j.audit.length) {
      el.innerHTML = '<div class="muted">' + (q
        ? '“' + esc(q) + '” နဲ့ ကိုက်တာ မတွေ့ဘူး။'
        : 'No actions recorded yet.') + '</div>';
      return;
    }
    el.innerHTML = j.audit.map(a =>
      '<div class="row" style="padding:8px 0;border-bottom:1px solid var(--border)">' +
      '<div class="grow"><b>' + esc(a.username) + '</b> ' + esc(a.action) +
      '<div class="muted small">' + esc(a.detail || '') + (a.target ? ' • ' + esc(a.target) : '') + '</div></div>' +
      '<div class="muted small" style="text-align:right">' + fmtDateTime(a.created_at) + '</div></div>').join('');
  } catch (e) { el.innerHTML = '<div class="error">Could not load audit log: ' + esc(e.message) + '</div>'; }
}
/* v6.2.89: audit search — debounce typing, results below the box. */
(function () {
  const inp = typeof document !== 'undefined' &&
    document.getElementById && document.getElementById('audit-search');
  if (!inp || inp._auditWired) return;
  inp._auditWired = true;
  inp.addEventListener('input', function () {
    clearTimeout(_auditSearchTimer);
    _auditSearchTimer = setTimeout(loadAuditLog, 300);
  });
})();
/* --- W3-SECURITY-END --- */

/* v6.2.29 (W2, item 9): the login page itself resets the collapse
   state — a fresh login starts all-closed even if the logout link
   was never tapped (session expiry, closed tab, plain POST login).
   app.js loads on every page including /login, so this runs before
   the dashboard ever loads after a login. */
try {
  if (typeof location !== 'undefined' &&
      (location.pathname === '/login' || location.pathname === '/logout')) {
    resetDashboardCollapseState();
  }
} catch (e) { /* login must never break over this */ }
