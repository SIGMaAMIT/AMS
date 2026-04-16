const CACHE_NAME = "attendance-pwa-v2";
const APP_SHELL = [
  "/login",
  "/register",
  "/static/manifest.webmanifest",
  "/static/pwa.js",
  "/static/icons/icon-192.svg",
  "/static/icons/icon-512.svg"
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(APP_SHELL))
  );
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(
        keys.map((key) => {
          if (key !== CACHE_NAME) return caches.delete(key);
          return Promise.resolve();
        })
      )
    )
  );
  self.clients.claim();
});

self.addEventListener("fetch", (event) => {
  if (event.request.method !== "GET") return;

  const url = new URL(event.request.url);
  const sameOrigin = url.origin === self.location.origin;
  const isStaticAsset = sameOrigin && url.pathname.startsWith("/static/");
  const isNavigation = event.request.mode === "navigate";

  // Never cache role/session-dependent HTML pages.
  if (isNavigation) {
    event.respondWith(
      fetch(event.request, { cache: "no-store" }).catch(() => caches.match("/login"))
    );
    return;
  }

  // Cache-first only for static files.
  if (isStaticAsset) {
    event.respondWith(
      caches.match(event.request).then((cached) => {
        if (cached) return cached;
        return fetch(event.request).then((response) => {
          if (response && response.status === 200) {
            const copy = response.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(event.request, copy));
          }
          return response;
        });
      })
    );
    return;
  }

  // Default for API/other GETs.
  event.respondWith(fetch(event.request));
});
