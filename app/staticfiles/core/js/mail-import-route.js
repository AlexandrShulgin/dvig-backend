document.addEventListener("DOMContentLoaded", () => {
    const processor = document.getElementById("id_processor");
    const warehouse = document.getElementById("id_supplier_warehouse");
    const refresh = document.getElementById("warehouse-refresh-link");
    if (!processor || !warehouse) return;

    let pending;
    async function loadWarehouses(keepSelection = false) {
        pending?.abort();
        const controller = new AbortController();
        pending = controller;
        const previous = keepSelection ? warehouse.value : "";
        warehouse.disabled = true;
        try {
            const url = new URL(warehouse.dataset.choicesUrl, window.location.origin);
            url.searchParams.set("processor", processor.value);
            const response = await fetch(url, {signal: controller.signal});
            if (!response.ok) throw new Error("Не удалось загрузить склады");
            const data = await response.json();
            warehouse.replaceChildren(new Option("Выберите склад", ""));
            for (const choice of data.choices) {
                warehouse.add(new Option(choice.text, choice.id));
            }
            warehouse.value = previous;
            if (window.django?.jQuery) {
                window.django.jQuery(warehouse).trigger("change");
            }
            refresh.href = data.refresh_url;
            refresh.hidden = !data.refresh_url;
            warehouse.setCustomValidity("");
        } catch (error) {
            if (error.name === "AbortError") return;
            warehouse.replaceChildren(new Option("Ошибка загрузки. Выберите обработчик повторно", ""));
            warehouse.setCustomValidity("Не удалось загрузить склады поставщика");
        } finally {
            if (pending === controller) warehouse.disabled = false;
        }
    }
    processor.addEventListener("change", () => loadWarehouses());
    window.addEventListener("focus", () => loadWarehouses(true));
    loadWarehouses(true);
});
