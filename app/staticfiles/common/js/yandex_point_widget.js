(function () {
  "use strict";

  const SRID = 4326;

  function parsePoint(value) {
    const match = String(value || "").match(
      /POINT\s*\(\s*(-?\d+(?:\.\d+)?)\s+(-?\d+(?:\.\d+)?)\s*\)/i,
    );
    if (!match) return null;
    return { lon: parseFloat(match[1]), lat: parseFloat(match[2]) };
  }

  function formatPoint(lon, lat) {
    return "POINT (" + lon.toFixed(6) + " " + lat.toFixed(6) + ")";
  }

  function loadYandexMaps(apiKey) {
    if (window.ymaps) return Promise.resolve(window.ymaps);
    if (window.__dvigYandexMapsPromise) return window.__dvigYandexMapsPromise;

    window.__dvigYandexMapsPromise = new Promise(function (resolve, reject) {
      const script = document.createElement("script");
      script.src =
        "https://api-maps.yandex.ru/2.1/?apikey=" +
        encodeURIComponent(apiKey || "") +
        "&lang=ru_RU";
      script.async = true;
      script.onload = function () {
        window.ymaps.ready(function () {
          resolve(window.ymaps);
        });
      };
      script.onerror = reject;
      document.head.appendChild(script);
    });

    return window.__dvigYandexMapsPromise;
  }

  function initWidget(widget) {
    if (widget.dataset.yandexReady === "1") return;
    widget.dataset.yandexReady = "1";

    const input = widget.querySelector(".yandex-point-widget__input");
    const mapNode = widget.querySelector(".yandex-point-widget__map");
    if (!input || !mapNode) return;
    const readOnly = widget.dataset.readonly === "true";

    const defaultLat = parseFloat(widget.dataset.defaultLat || "56.8389");
    const defaultLon = parseFloat(widget.dataset.defaultLon || "60.6057");
    const initialPoint = parsePoint(input.value) || {
      lat: defaultLat,
      lon: defaultLon,
    };

    loadYandexMaps(widget.dataset.apiKey)
      .then(function (ymaps) {
        const map = new ymaps.Map(mapNode, {
          center: [initialPoint.lat, initialPoint.lon],
          controls: ["zoomControl", "searchControl"],
          zoom: parsePoint(input.value) ? 15 : 11,
        });
        const placemark = new ymaps.Placemark(
          [initialPoint.lat, initialPoint.lon],
          {},
          { draggable: !readOnly },
        );

        map.geoObjects.add(placemark);

        function setPoint(lon, lat, moveMap, emitChange) {
          input.value = formatPoint(lon, lat);
          if (emitChange)
            input.dispatchEvent(new Event("change", { bubbles: true }));
          placemark.geometry.setCoordinates([lat, lon]);
          if (moveMap) map.setCenter([lat, lon], 15);
        }

        if (!readOnly) {
          map.events.add("click", function (event) {
            const coords = event.get("coords");
            setPoint(coords[1], coords[0], false, true);
          });

          placemark.events.add("dragend", function () {
            const coords = placemark.geometry.getCoordinates();
            setPoint(coords[1], coords[0], false, true);
          });
        }

        input.addEventListener("change", function () {
          const point = parsePoint(input.value);
          if (point) setPoint(point.lon, point.lat, true, false);
        });

        input.addEventListener("geo:point-changed", function (event) {
          if (!event.detail) return;
          setPoint(
            parseFloat(event.detail.lon),
            parseFloat(event.detail.lat),
            true,
            false,
          );
        });
      })
      .catch(function () {
        mapNode.textContent = "Не удалось загрузить Яндекс Карты.";
      });
  }

  function initAll() {
    document.querySelectorAll("[data-yandex-point-widget]").forEach(initWidget);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initAll);
  } else {
    initAll();
  }
})();
