/* Общий PWA для Django-страниц: манифест отдаёт Django, /sw.js — витрина.
 * Корневой scope '/' покрывает админку, выдачу ПВЗ и публичный заказ.
 */

(function () {
    'use strict';

    if (!document.querySelector('link[rel="manifest"]')) {
        var link = document.createElement('link');
        link.rel = 'manifest';
        link.href = '/manifest.webmanifest';
        link.crossOrigin = 'use-credentials';
        document.head.appendChild(link);
    }

    if (!('serviceWorker' in navigator)) {
        return;
    }

    navigator.serviceWorker.register('/sw.js').catch(function (error) {
        console.warn('Не удалось зарегистрировать service worker:', error);
    });
})();
