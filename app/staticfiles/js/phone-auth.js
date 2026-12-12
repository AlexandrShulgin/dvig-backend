(() => {
    const message = document.getElementById('phone-auth-status');
    const input = document.querySelector('input[name="code"]');
    if (!message || !input) return;
    const form = input.closest('form');
    let stopped = false;
    form.addEventListener('submit', () => { stopped = true; });

    async function poll() {
        if (stopped) return;
        try {
            const response = await fetch(message.dataset.statusUrl, {
                credentials: 'same-origin', cache: 'no-store',
            });
            const data = await response.json();
            if (stopped) return;
            if (data.status === 'verified') {
                stopped = true;
                input.value = '';
                input.required = false;
                form.requestSubmit();
                return;
            }
            if (data.status === 'expired' || data.status === 'failed') {
                message.textContent = 'Проверка завершена или истекла. Запросите новый код.';
                return;
            }
            if (data.status === 'code_required') {
                message.textContent = 'Введите четырёхзначный код из SMS';
                input.required = true;
            } else if (data.status === 'pending') {
                message.textContent = 'Ожидаем подтверждение на телефоне';
            } else {
                message.textContent = 'Сервис временно недоступен. Повторяем проверку.';
            }
        } catch {
            message.textContent = 'Не удалось проверить статус. Повторяем проверку.';
        }
        setTimeout(poll, 3000);
    }
    poll();
})();
