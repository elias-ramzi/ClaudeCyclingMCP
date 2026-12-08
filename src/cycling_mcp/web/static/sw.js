// Cuisine's service worker: it caches the app shell, never the data.
// A food log read from a stale cache would show yesterday's remainder as today's,
// so /api and /chat always go to the network, and fail visibly when offline.
const VERSION = "cuisine-v1";
const SHELL = [
  "./",
  "app.css",
  "icon.svg",
  "manifest.webmanifest",
  "js/main.js",
  "js/ui.js",
  "js/chat.js",
  "js/views/today.js",
  "js/views/add.js",
  "js/views/plan.js",
  "js/views/week.js",
  "js/views/foods.js",
];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(VERSION).then((cache) => cache.addAll(SHELL)));
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== VERSION).map((k) => caches.delete(k)))),
  );
  self.clients.claim();
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== "GET" || url.origin !== location.origin) return;
  if (url.pathname.includes("/api/") || url.pathname.endsWith("/chat")) return;
  // Network first, so a new version shows up on the next load; the cache is the
  // fallback that lets the shell open without a connection.
  event.respondWith(
    fetch(event.request)
      .then((response) => {
        if (response.ok) {
          const copy = response.clone();
          caches.open(VERSION).then((cache) => cache.put(event.request, copy));
        }
        return response;
      })
      .catch(() => caches.match(event.request, { ignoreSearch: true })),
  );
});
