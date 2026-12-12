/* Плашки непрочитанных новостей для сотрудников в админке.
 *
 * Тянет непрочитанные новости текущего пользователя и показывает их карточками
 * в правом нижнем углу. Новость исчезает только после нажатия «Прочитано»
 * (POST mark-read). Подключается на каждой странице через UNFOLD['SCRIPTS'].
 */

(function () {
    'use strict';

    var UNREAD_URL = '/admin/core/staffnews/unread/';
    var MARK_READ_URL = function (id) { return '/admin/core/staffnews/' + id + '/mark-read/'; };

    function getCookie(name) {
        var match = document.cookie.match(new RegExp('(^|;\\s*)' + name + '=([^;]*)'));
        return match ? decodeURIComponent(match[2]) : '';
    }

    function injectStyles() {
        var style = document.createElement('style');
        style.textContent = [
            '#staff-news-stack{position:fixed;right:16px;bottom:16px;z-index:9999;display:flex;flex-direction:column;gap:12px;max-width:360px;}',
            '.staff-news-card{background:#fff;color:#111827;border:1px solid #e5e7eb;border-radius:12px;box-shadow:0 10px 25px rgba(0,0,0,.15);padding:14px 16px;font-size:14px;line-height:1.45;}',
            '.dark .staff-news-card{background:#1f2937;color:#f9fafb;border-color:#374151;}',
            '.staff-news-card h4{margin:0 0 6px;font-size:15px;font-weight:600;}',
            '.staff-news-card .staff-news-body{margin:0 0 10px;max-height:160px;overflow-y:auto;}',
            '.staff-news-card .staff-news-body>:first-child{margin-top:0;}',
            '.staff-news-card .staff-news-body>:last-child{margin-bottom:0;}',
            '.staff-news-card .staff-news-body a{color:#7c3aed;text-decoration:underline;}',
            '.staff-news-images{display:flex;gap:6px;margin:0 0 10px;flex-wrap:wrap;}',
            '.staff-news-images img{height:56px;border-radius:6px;cursor:zoom-in;object-fit:cover;}',
            '.staff-news-actions{display:flex;gap:8px;justify-content:flex-end;}',
            '.staff-news-actions a,.staff-news-actions button{font-size:13px;border-radius:8px;padding:6px 12px;cursor:pointer;text-decoration:none;}',
            '.staff-news-open{border:1px solid #d1d5db;background:transparent;color:inherit;}',
            '.staff-news-read{border:none;background:#7c3aed;color:#fff;}',
            '.staff-news-read:disabled{opacity:.6;cursor:default;}',
            '.staff-news-all{align-self:flex-end;font-size:12px;opacity:.75;color:inherit;text-decoration:underline;}',
            '#staff-news-lightbox{position:fixed;inset:0;z-index:10000;display:none;align-items:center;justify-content:center;background:rgba(0,0,0,.85);padding:2rem;}',
            '#staff-news-lightbox.is-open{display:flex;}',
            '#staff-news-lightbox img{max-width:80vw;max-height:80vh;object-fit:contain;border-radius:.5rem;box-shadow:0 10px 40px rgba(0,0,0,.5);}',
            '.staff-news-lightbox-close{position:absolute;top:1rem;right:1.25rem;color:#fff;font-size:2rem;line-height:1;cursor:pointer;opacity:.85;}',
            '.staff-news-lightbox-nav{position:absolute;top:50%;transform:translateY(-50%);width:3rem;height:3rem;border:0;border-radius:999px;background:rgba(255,255,255,.14);color:#fff;font-size:1.25rem;cursor:pointer;}',
            '.staff-news-lightbox-prev{left:1rem;}',
            '.staff-news-lightbox-next{right:1rem;}',
            '.staff-news-lightbox-counter{position:absolute;bottom:1.25rem;left:50%;transform:translateX(-50%);color:#fff;font-size:.875rem;opacity:.85;}',
            '#staff-news-lightbox.is-single .staff-news-lightbox-nav,#staff-news-lightbox.is-single .staff-news-lightbox-counter{display:none;}',
        ].join('\n');
        document.head.appendChild(style);
    }

    function ensureLightbox() {
        var box = document.getElementById('staff-news-lightbox');
        if (box) return box;

        box = document.createElement('div');
        box.id = 'staff-news-lightbox';
        box.innerHTML = [
            '<span class="staff-news-lightbox-close" aria-hidden="true">&times;</span>',
            '<button type="button" class="staff-news-lightbox-nav staff-news-lightbox-prev" data-lb-prev aria-label="Предыдущее фото">&#10094;</button>',
            '<img src="" alt="">',
            '<button type="button" class="staff-news-lightbox-nav staff-news-lightbox-next" data-lb-next aria-label="Следующее фото">&#10095;</button>',
            '<span class="staff-news-lightbox-counter"></span>',
        ].join('');
        document.body.appendChild(box);
        return box;
    }

    function openLightbox(sources, start) {
        var box = ensureLightbox();
        var image = box.querySelector('img');
        var counter = box.querySelector('.staff-news-lightbox-counter');
        var index = start;

        function render() {
            image.src = sources[index];
            counter.textContent = (index + 1) + ' / ' + sources.length;
        }

        function step(delta) {
            if (sources.length < 2) return;
            index = (index + delta + sources.length) % sources.length;
            render();
        }

        function close() {
            box.classList.remove('is-open');
            image.src = '';
            document.body.style.overflow = '';
            document.removeEventListener('keydown', onKeydown);
        }

        function onKeydown(event) {
            if (event.key === 'Escape') close();
            else if (event.key === 'ArrowLeft') step(-1);
            else if (event.key === 'ArrowRight') step(1);
        }

        box.onclick = function (event) {
            if (event.target === image) return;
            if (event.target.closest('[data-lb-prev]')) { step(-1); return; }
            if (event.target.closest('[data-lb-next]')) { step(1); return; }
            close();
        };

        box.classList.toggle('is-single', sources.length < 2);
        render();
        box.classList.add('is-open');
        document.body.style.overflow = 'hidden';
        document.addEventListener('keydown', onKeydown);
    }

    function buildCard(item, stack) {
        var card = document.createElement('div');
        card.className = 'staff-news-card';

        var title = document.createElement('h4');
        title.textContent = item.title;
        card.appendChild(title);

        var body = document.createElement('div');
        body.className = 'staff-news-body';
        // body — HTML из редактора новости. Автор — суперпользователь (StaffNewsAdmin),
        // контент доверенный, поэтому рендерим разметку через innerHTML.
        body.innerHTML = item.body;
        card.appendChild(body);

        if (item.images && item.images.length) {
            var imagesRow = document.createElement('div');
            imagesRow.className = 'staff-news-images';
            item.images.forEach(function (src, index) {
                var img = document.createElement('img');
                img.src = src;
                img.alt = '';
                img.addEventListener('click', function () { openLightbox(item.images, index); });
                imagesRow.appendChild(img);
            });
            card.appendChild(imagesRow);
        }

        var actions = document.createElement('div');
        actions.className = 'staff-news-actions';

        if (item.url) {
            var open = document.createElement('a');
            open.className = 'staff-news-open';
            open.textContent = 'Открыть';
            open.href = item.url;
            actions.appendChild(open);
        }

        var readButton = document.createElement('button');
        readButton.className = 'staff-news-read';
        readButton.type = 'button';
        readButton.textContent = 'Прочитано';
        readButton.addEventListener('click', function () {
            readButton.disabled = true;
            fetch(MARK_READ_URL(item.id), {
                method: 'POST',
                credentials: 'same-origin',
                headers: { 'X-CSRFToken': getCookie('csrftoken') },
            })
                .then(function (response) {
                    if (!response.ok) throw new Error('mark-read failed');
                    card.remove();
                    // Прочитана последняя карточка — убираем весь стек (в нём осталась только ссылка)
                    if (!stack.querySelector('.staff-news-card')) stack.remove();
                })
                .catch(function () {
                    readButton.disabled = false;
                });
        });
        actions.appendChild(readButton);

        card.appendChild(actions);
        return card;
    }

    function render(items) {
        if (!items.length) return;
        injectStyles();

        var stack = document.createElement('div');
        stack.id = 'staff-news-stack';
        items.forEach(function (item) {
            stack.appendChild(buildCard(item, stack));
        });

        var allNews = document.createElement('a');
        allNews.className = 'staff-news-all';
        allNews.href = '/admin/staff-news/';
        allNews.textContent = 'Все новости';
        stack.appendChild(allNews);

        document.body.appendChild(stack);
    }

    function init() {
        fetch(UNREAD_URL, { credentials: 'same-origin', headers: { Accept: 'application/json' } })
            .then(function (response) {
                // Редирект на логин / не-JSON — молча выходим (не авторизован и т.п.)
                if (!response.ok || response.redirected) return null;
                var contentType = response.headers.get('content-type') || '';
                if (contentType.indexOf('application/json') === -1) return null;
                return response.json();
            })
            .then(function (data) {
                if (data && data.items) render(data.items);
            })
            .catch(function () { /* сеть/сервер недоступны - плашка не критична */ });
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
