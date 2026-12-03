{% load static %}/* EMS service worker: makes the app installable, shows an offline page, and shows complaint alerts
   pushed by the server even with no EMS window open. */
const EMS_ICON = '{% static "index/images/fulllogo_transparent_nobuffer.png" %}';

const OFFLINE_CACHE = 'ems-offline-v1';
const OFFLINE_URL = '{% url "notifications:offline" %}';

self.addEventListener('install', (event) => {
    event.waitUntil(
        caches.open(OFFLINE_CACHE)
            .then((cache) => cache.add(new Request(OFFLINE_URL, { cache: 'reload' })))
            .then(() => self.skipWaiting())
    );
});

self.addEventListener('activate', (event) => {
    event.waitUntil(
        caches.keys()
            .then((keys) => Promise.all(keys.filter((k) => k.startsWith('ems-') && k !== OFFLINE_CACHE)
                                            .map((k) => caches.delete(k))))
            .then(() => self.clients.claim())
    );
});

// Pages always come from the server (no stale data); only when the server can't be reached
// (e.g. the phone is off the plant network) show the offline page instead of a browser error.
self.addEventListener('fetch', (event) => {
    const req = event.request;
    if (req.mode !== 'navigate' || req.method !== 'GET') return;
    event.respondWith(fetch(req).catch(() => caches.match(OFFLINE_URL)));
});

self.addEventListener('push', (event) => {
    let data = {};
    try { data = event.data ? event.data.json() : {}; } catch (e) { data = { title: 'EMS', body: event.data && event.data.text() }; }
    const title = data.title || 'EMS - new alert';
    event.waitUntil(Promise.all([
        self.registration.showNotification(title, {
            body: data.body || '',
            icon: EMS_ICON,
            badge: EMS_ICON,
            tag: data.tag || undefined,
            renotify: !!data.tag,
            requireInteraction: true,
            data: { url: data.url || '/complain-view/' },
        }),
        // Tell open EMS tabs to refresh the bell and counts right away
        self.clients.matchAll({ type: 'window', includeUncontrolled: true })
            .then((tabs) => tabs.forEach((tab) => tab.postMessage({ type: 'ems-push' }))),
    ]));
});

self.addEventListener('notificationclick', (event) => {
    event.notification.close();
    const url = new URL((event.notification.data && event.notification.data.url) || '/', self.location.origin).href;
    event.waitUntil(
        self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((tabs) => {
            for (const tab of tabs) {
                if (new URL(tab.url).origin === self.location.origin && 'focus' in tab) {
                    return tab.focus().then((t) => (t || tab).navigate(url));
                }
            }
            return self.clients.openWindow(url);
        })
    );
});
