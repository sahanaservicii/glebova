/* Офлайн-реплика: кэширование отключено, чтобы данные всегда брались с локального сервера. */
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (event) => event.waitUntil(self.clients.claim()));
