const CACHE_NAME = 'energopochta-static-v8';
const STATIC_ASSETS = ['/static/style.css', '/static/dispatcher.css', '/static/product.css', '/static/interface.js', '/static/icon.svg', '/static/volt.svg', '/manifest.webmanifest'];
self.addEventListener('install', event => { event.waitUntil(caches.open(CACHE_NAME).then(cache => cache.addAll(STATIC_ASSETS))); self.skipWaiting(); });
self.addEventListener('activate', event => { event.waitUntil(caches.keys().then(keys => Promise.all(keys.filter(k => k.startsWith('energopochta-static-') && k !== CACHE_NAME).map(k => caches.delete(k))))); self.clients.claim(); });
self.addEventListener('fetch', event => { const url = new URL(event.request.url); if (event.request.method !== 'GET' || url.origin !== self.location.origin || !url.pathname.startsWith('/static/')) return; event.respondWith(caches.match(event.request).then(hit => hit || fetch(event.request))); });
