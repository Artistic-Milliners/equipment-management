{% load static %}/* EMS service worker: shows complaint alerts pushed by the server, even with no EMS tab open. */
const EMS_ICON = '{% static "index/images/fulllogo_transparent_nobuffer.png" %}';

self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (event) => event.waitUntil(self.clients.claim()));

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
