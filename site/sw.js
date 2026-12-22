/* Recipe Book Service Worker — offline-first split caching & eager WebP precaching */
'use strict';

const SHELL_CACHE = 'recipebook-shell-v2';
const DATA_CACHE = 'recipebook-data-v1';
const IMG_CACHE = 'recipebook-img-v1';
const ACTIVE_CACHES = new Set([SHELL_CACHE, DATA_CACHE, IMG_CACHE]);

const SHELL_ASSETS = [
  './',
  './index.html',
  './manifest.json',
  './icons/icon-192.png',
  './icons/icon-512.png',
  './icons/apple-touch-icon.png',
];

function resolveUrl(relPath) {
  return new URL(relPath, self.registration.scope).href;
}

// iOS Safari rejects cached responses with `redirected: true` for navigations
async function cleanResponse(response) {
  if (!response.redirected) return response;
  const body = await response.clone().arrayBuffer();
  return new Response(body, {
    status: response.status,
    statusText: response.statusText,
    headers: response.headers,
  });
}

async function broadcast(message) {
  const clients = await self.clients.matchAll({ includeUncontrolled: true, type: 'window' });
  for (const client of clients) {
    client.postMessage(message);
  }
}

async function syncThumbnails(recipes) {
  if (!Array.isArray(recipes)) return 0;

  const expectedUrls = new Set();
  for (const recipe of recipes) {
    if (recipe && typeof recipe.thumbnail === 'string' && recipe.thumbnail.trim()) {
      expectedUrls.add(resolveUrl(recipe.thumbnail.trim()));
    }
  }

  const cache = await caches.open(IMG_CACHE);

  // Prune thumbnails belonging to deleted recipes
  const existingRequests = await cache.keys();
  await Promise.all(
    existingRequests.map((req) => {
      if (!expectedUrls.has(req.url)) {
        return cache.delete(req);
      }
      return null;
    })
  );

  // Eagerly fetch and cache any thumbnails not yet stored locally
  const missingUrls = [];
  for (const url of expectedUrls) {
    const match = await cache.match(url);
    if (!match) missingUrls.push(url);
  }

  let fetchedCount = 0;
  await Promise.allSettled(
    missingUrls.map(async (url) => {
      const response = await fetch(url, { cache: 'no-cache' });
      if (response.ok) {
        await cache.put(url, response.clone());
        fetchedCount += 1;
      }
    })
  );

  await broadcast({
    type: 'THUMBNAILS_SYNCED',
    count: expectedUrls.size,
    fetched: fetchedCount,
  });

  return expectedUrls.size;
}

async function refreshCatalog(options = { notifyUnchanged: false }) {
  const catalogUrl = resolveUrl('./recipes.json');
  const dataCache = await caches.open(DATA_CACHE);
  const previousResp = await dataCache.match(catalogUrl);
  const previousText = previousResp ? await previousResp.text() : null;

  const networkResp = await fetch(catalogUrl, { cache: 'no-cache' });
  if (!networkResp.ok) {
    throw new Error(`HTTP ${networkResp.status}`);
  }

  const freshText = await networkResp.clone().text();
  let parsed = [];
  try {
    parsed = JSON.parse(freshText);
  } catch (err) {
    // Do not corrupt cached catalog with invalid JSON
    throw new Error(`Invalid recipes.json: ${err.message}`);
  }

  await dataCache.put(catalogUrl, networkResp.clone());
  await syncThumbnails(parsed);

  if (previousText !== null && previousText !== freshText) {
    await broadcast({ type: 'CATALOG_UPDATED', count: Array.isArray(parsed) ? parsed.length : 0 });
  } else if (options.notifyUnchanged) {
    await broadcast({ type: 'OFFLINE_READY', count: Array.isArray(parsed) ? parsed.length : 0 });
  }

  return networkResp;
}

self.addEventListener('install', (event) => {
  event.waitUntil(
    (async () => {
      const shellCache = await caches.open(SHELL_CACHE);
      await Promise.all(
        SHELL_ASSETS.map(async (asset) => {
          const url = resolveUrl(asset);
          const response = await fetch(url, { cache: 'no-cache' });
          if (response.ok) {
            await shellCache.put(url, await cleanResponse(response));
          } else {
            throw new Error(`Failed to cache shell asset ${asset}: HTTP ${response.status}`);
          }
        })
      );

      try {
        await refreshCatalog({ notifyUnchanged: false });
      } catch (_err) {
        // Offline during install: shell is cached, catalog will sync once online
      }

      await self.skipWaiting();
    })()
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    (async () => {
      const names = await caches.keys();
      await Promise.all(
        names.map((name) => {
          if (!ACTIVE_CACHES.has(name)) {
            return caches.delete(name);
          }
          return null;
        })
      );
      await self.clients.claim();
      await broadcast({ type: 'OFFLINE_READY' });
    })()
  );
});

self.addEventListener('fetch', (event) => {
  const { request } = event;
  if (request.method !== 'GET') return;

  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;

  const scopeUrl = new URL(self.registration.scope);
  if (!url.href.startsWith(scopeUrl.href)) return;

  const relPath = url.href.slice(scopeUrl.href.length);

  // 1) Catalog: Network-first with immediate cache fallback + thumbnail sync
  if (relPath === 'recipes.json' || relPath.startsWith('recipes.json?')) {
    event.respondWith(
      (async () => {
        const catalogUrl = resolveUrl('./recipes.json');
        const dataCache = await caches.open(DATA_CACHE);
        const cachedResp = await dataCache.match(catalogUrl);
        const cachedText = cachedResp ? await cachedResp.clone().text() : null;

        try {
          const networkResp = await fetch(request, { cache: 'no-cache' });
          if (networkResp.ok) {
            const freshText = await networkResp.clone().text();
            let parsed = null;
            try {
              parsed = JSON.parse(freshText);
            } catch (_parseErr) {
              parsed = null;
            }
            if (Array.isArray(parsed)) {
              await dataCache.put(catalogUrl, networkResp.clone());
              event.waitUntil(
                (async () => {
                  await syncThumbnails(parsed);
                  if (cachedText !== null && cachedText !== freshText) {
                    await broadcast({ type: 'CATALOG_UPDATED', count: parsed.length });
                  } else {
                    await broadcast({ type: 'OFFLINE_READY', count: parsed.length });
                  }
                })()
              );
              return networkResp;
            }
          }
          if (cachedResp) return cachedResp;
          return networkResp;
        } catch (_err) {
          if (cachedResp) return cachedResp;
          return new Response('[]', {
            status: 200,
            headers: { 'Content-Type': 'application/json; charset=utf-8' },
          });
        }
      })()
    );
    return;
  }

  // 2) Thumbnails: Cache-first from IMG_CACHE
  if (relPath.startsWith('img/')) {
    event.respondWith(
      (async () => {
        const imgCache = await caches.open(IMG_CACHE);
        const cached = await imgCache.match(request.url);
        if (cached) return cached;

        try {
          const networkResp = await fetch(request);
          if (networkResp.ok) {
            await imgCache.put(request.url, networkResp.clone());
          }
          return networkResp;
        } catch (_err) {
          return new Response('', { status: 404, statusText: 'Offline' });
        }
      })()
    );
    return;
  }

  // 3) App Shell & Navigations: Cache-first from SHELL_CACHE
  event.respondWith(
    (async () => {
      const shellCache = await caches.open(SHELL_CACHE);

      if (request.mode === 'navigate') {
        const cachedShell =
          (await shellCache.match(resolveUrl('./index.html'))) ||
          (await shellCache.match(resolveUrl('./')));
        if (cachedShell) return cachedShell;
      }

      const cached = await shellCache.match(request.url, { ignoreSearch: true });
      if (cached) return cached;

      try {
        const networkResp = await fetch(request);
        if (networkResp.ok) {
          const cleaned = await cleanResponse(networkResp.clone());
          await shellCache.put(request.url, cleaned);
        }
        return networkResp;
      } catch (_err) {
        if (request.mode === 'navigate') {
          const fallback = await shellCache.match(resolveUrl('./index.html'));
          if (fallback) return fallback;
        }
        return new Response('Offline', { status: 503, statusText: 'Offline' });
      }
    })()
  );
});

self.addEventListener('message', (event) => {
  const data = event.data;
  if (!data || typeof data !== 'object') return;

  if (data.type === 'SKIP_WAITING') {
    self.skipWaiting();
    return;
  }

  if (data.type === 'SYNC_CATALOG') {
    event.waitUntil(
      refreshCatalog({ notifyUnchanged: true }).catch(() => {
        broadcast({ type: 'OFFLINE' });
      })
    );
  }
});
