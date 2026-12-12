/* KHP Panel v{{ version }} — service worker.
   Cache STATIC ASSETS ONLY (app shell: CSS / JS / logo / icons).
   NEVER cache API responses: every /api/ request is network-only,
   so key / server / online data is always live. Pages (HTML) are
   network-only too, so a new deploy is picked up on the next load.
   v6.2.84: shell URLs are versioned (?v=<release>) and served
   cache-first — immutable, 0 bytes on repeat loads. A new release
   changes the URLs in the (network-fetched) HTML, so the new
   app.js is a cache MISS and downloads at once; the old release's
   cache is deleted on activate. This kills the old stale-app.js
   first load. Unversioned /static/ (fonts from CSS) is
   network-first with cache fallback, never stale. */
const CACHE = 'khp-panel-v{{ version }}';
const SHELL = [
  '/static/style.css?v={{ version }}',
  '/static/app.js?v={{ version }}',
  '/static/logo.png?v={{ version }}',
  '/static/icon-192.png?v={{ version }}',
  '/static/icon-512.png?v={{ version }}',
  '/static/manifest.json?v={{ version }}',
];

self.addEventListener('install', (e) => {
  e.waitUntil(
    caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (e) => {
  if (e.request.method !== 'GET') return;
  const url = new URL(e.request.url);
  if (url.origin !== self.location.origin) return;
  if (url.pathname.startsWith('/api/')) return; // network-only: live data
  if (!url.pathname.startsWith('/static/')) return; // pages: network
  if (url.searchParams.get('v') === '{{ version }}') {
    // versioned = immutable: cache-first, fill on miss
    e.respondWith(
      caches.match(e.request).then((hit) => hit || fetch(e.request).then((res) => {
        if (res && res.ok) {
          const copy = res.clone();
          caches.open(CACHE).then((c) => c.put(e.request, copy));
        }
        return res;
      }))
    );
    return;
  }
  // unversioned static: network-first, cache only as offline fallback
  e.respondWith(
    fetch(e.request).then((res) => {
      if (res && res.ok) {
        const copy = res.clone();
        caches.open(CACHE).then((c) => c.put(e.request, copy));
      }
      return res;
    }).catch(() => caches.match(e.request))
  );
});
