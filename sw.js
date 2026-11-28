// Bump VERSION when index.html changes so installed apps pick up the new shell.
const VERSION = "radar-v3";
const SHELL = ["./", "index.html", "manifest.webmanifest", "icon-192.png", "icon-512.png"];

self.addEventListener("install", e => {
  e.waitUntil(caches.open(VERSION).then(c => c.addAll(SHELL)).then(() => self.skipWaiting()));
});
self.addEventListener("activate", e => {
  e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k !== VERSION).map(k => caches.delete(k)))).then(() => clients.claim()));
});
self.addEventListener("fetch", e => {
  const req = e.request;
  if (req.method !== "GET") return;
  const u = new URL(req.url);
  if ((u.pathname.endsWith("/data.json") || u.pathname.endsWith("/data.enc.json"))) {            // fresh data first, cached copy when offline
    const key = u.origin + u.pathname;
    e.respondWith(fetch(req).then(res => { const c = res.clone(); caches.open(VERSION).then(x => x.put(key, c)); return res; })
                            .catch(() => caches.match(key)));
    return;
  }
  e.respondWith(caches.match(req, { ignoreSearch: true }).then(hit => {   // app shell, Chart.js, fonts: cache + refresh
    const net = fetch(req).then(res => {
      if (res.ok || res.type === "opaque") { const c = res.clone(); caches.open(VERSION).then(x => x.put(req, c)); }
      return res;
    }).catch(() => hit);
    return hit || net;
  }));
});
