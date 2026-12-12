"use strict";

function initCarrierPickupMap() {
  const element = document.getElementById("carrier-points-map");
  const status = document.getElementById("carrier-map-status");
  const carrier = document.getElementById("carrier-filter");
  const radiusKm = Number(element.dataset.radiusKm);

  ymaps.ready(function () {
    const map = new ymaps.Map(element, {
      center: [56.8389, 60.6057],
      zoom: 10,
      controls: ["zoomControl", "fullscreenControl", "searchControl", "geolocationControl"],
    });
    const circle = new ymaps.Circle(
      [map.getCenter(), radiusKm * 1000],
      {},
      { fillColor: "#2563eb18", strokeColor: "#2563eb", strokeWidth: 2, geodesic: true, interactivityModel: "default#transparent" },
    );
    const points = new ymaps.GeoObjectCollection();
    map.geoObjects.add(circle).add(points);
    let pending;
    let timer;

    async function loadPoints(controller) {
      const center = map.getCenter();
      circle.geometry.setCoordinates(center);
      points.removeAll();
      status.textContent = "Загрузка ПВЗ…";
      const params = new URLSearchParams({ latitude: center[0], longitude: center[1], limit: 500 });
      if (carrier.value) params.set("carrier_code", carrier.value);
      let count = 0;
      try {
        while (!controller.signal.aborted) {
          const response = await fetch(element.dataset.apiUrl + "?" + params, {
            signal: controller.signal,
            credentials: "same-origin",
          });
          if (!response.ok) throw new Error("API " + response.status);
          const page = await response.json();
          if (controller.signal.aborted) return;
          page.forEach(function (point) {
            const marker = new ymaps.Placemark(
              [point.location.latitude, point.location.longitude],
              {},
              { preset: "islands#blueCircleDotIcon" },
            );
            // Imported names and addresses are text, never balloon HTML.
            marker.properties.set("hintContent", escapeHtml(point.name + " — " + point.address));
            marker.events.add("click", function () {
              window.location.href = element.dataset.changeUrl.replace("/0/", "/" + point.id + "/");
            });
            points.add(marker);
          });
          count += page.length;
          if (page.length < 500) break;
          params.set("after_id", page[page.length - 1].id);
        }
        status.textContent = count ? `ПВЗ в радиусе ${radiusKm} км: ${count}` : `В радиусе ${radiusKm} км пунктов выдачи нет.`;
      } catch (error) {
        if (controller.signal.aborted) return;
        points.removeAll();
        status.textContent = "Не удалось загрузить ПВЗ. Переместите карту или смените перевозчика, чтобы повторить.";
      }
    }

    function refresh() {
      if (pending) pending.abort();
      clearTimeout(timer);
      circle.geometry.setCoordinates(map.getCenter());
      points.removeAll();
      pending = new AbortController();
      const controller = pending;
      timer = setTimeout(function () { loadPoints(controller); }, 300);
    }

    map.events.add("boundschange", refresh);
    carrier.addEventListener("change", refresh);
    refresh();
  });
}

function escapeHtml(value) {
  const span = document.createElement("span");
  span.textContent = value;
  return span.innerHTML;
}
