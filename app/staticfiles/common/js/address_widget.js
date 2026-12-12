(function () {
  "use strict";

  // Подсказки адреса DaData для любого поля с data-dadata="address".
  // Каждое поле инициализируется независимо и привязывается к своему
  // собственному input (без жёсткой привязки к конкретному id), поэтому
  // виджет работает и для `address`, и для `delivery_address`, и для
  // нескольких полей на одной странице одновременно.

  const SUGGEST_URL = "/api/dadata/suggest/address";
  const DEBOUNCE_MS = 300;
  const MIN_QUERY_LENGTH = 3;
  const SUGGESTION_COUNT = 10;
  const SRID = 4326;
  const COMPANION_KEYS = [
    "fias",
    "postal-code",
    "region",
    "city",
    "street",
    "house",
    "flat",
  ];

  function localityPriority(suggestion) {
    const data = suggestion.data || {};
    const hasLocality = Boolean(data.city_fias_id || data.settlement_fias_id);
    const hasAddressDetails = Boolean(data.street_fias_id || data.house_fias_id);

    if (hasLocality && !hasAddressDetails) return 0;
    if (hasLocality) return 1;
    return 2;
  }

  function prioritizeSuggestions(suggestions) {
    return (suggestions || [])
      .map(function (suggestion, index) {
        return { suggestion: suggestion, index: index };
      })
      .sort(function (left, right) {
        return (
          localityPriority(left.suggestion) - localityPriority(right.suggestion) ||
          left.index - right.index
        );
      })
      .map(function (item) {
        return item.suggestion;
      });
  }

  function initAddressWidget(input) {
    if (input.dataset.dadataReady === "1") return;
    input.dataset.dadataReady = "1";

    const wrapper = document.createElement("div");
    wrapper.className = "dadata-address-wrapper";
    input.parentNode.insertBefore(wrapper, input);
    wrapper.appendChild(input);

    const dropdown = document.createElement("div");
    dropdown.className = "dadata-suggestions";
    dropdown.style.display = "none";
    wrapper.appendChild(dropdown);

    const companionFields = {};
    COMPANION_KEYS.forEach(function (key) {
      const targetId = input.getAttribute("data-dadata-fill-" + key);
      if (targetId) companionFields[key] = document.getElementById(targetId);
    });

    let geoField = null;
    const geoFieldId = input.getAttribute("data-dadata-geo-field");
    if (geoFieldId) {
      const name = geoFieldId.replace("id_", "");
      geoField =
        document.getElementById(geoFieldId) ||
        document.querySelector('textarea[name="' + name + '"]') ||
        document.querySelector('input[name="' + name + '"]');
    }

    let timer = null;
    let activeIndex = -1;
    let currentSuggestions = [];

    function hideDropdown() {
      dropdown.style.display = "none";
      dropdown.innerHTML = "";
      activeIndex = -1;
      currentSuggestions = [];
    }

    function setActive(idx) {
      dropdown
        .querySelectorAll(".dadata-suggestion-item")
        .forEach(function (item, i) {
          item.classList.toggle("dadata-suggestion-item-active", i === idx);
        });
      activeIndex = idx;
    }

    function setGeoCoordinates(lon, lat) {
      if (!geoField || lon == null || lat == null) return;
      geoField.value = "SRID=" + SRID + ";POINT (" + lon + " " + lat + ")";
      geoField.dispatchEvent(new Event("change", { bubbles: true }));  // Для стандартного GIS виджета
      geoField.dispatchEvent(  // Для Yandex GIS виджета
        new CustomEvent("geo:point-changed", {
          bubbles: true,
          detail: { lon: parseFloat(lon), lat: parseFloat(lat) },
        }),
      );

      const mapContainer = document.getElementById(
        geoField.id.replace("id_", "") + "_map",
      );
      if (!mapContainer) return;

      let olMap =
        (window.geodjango_maps && window.geodjango_maps[geoField.id]) ||
        mapContainer._olMap ||
        mapContainer.map;
      if (!olMap) {
        for (const key in mapContainer) {
          if (
            mapContainer[key] &&
            typeof mapContainer[key].getView === "function"
          ) {
            olMap = mapContainer[key];
            break;
          }
        }
      }
      if (!olMap || typeof ol === "undefined") return;

      try {
        const toProj = olMap.getView().getProjection().getCode();
        const point = new ol.geom.Point(
          ol.proj.transform(
            [parseFloat(lon), parseFloat(lat)],
            "EPSG:" + SRID,
            toProj,
          ),
        );
        const feature = new ol.Feature({ geometry: point });
        let vectorLayer = null;
        olMap.getLayers().forEach(function (layer) {
          if (layer instanceof ol.layer.Vector && !vectorLayer)
            vectorLayer = layer;
        });
        if (!vectorLayer) {
          vectorLayer = new ol.layer.Vector({ source: new ol.source.Vector() });
          olMap.addLayer(vectorLayer);
        }
        vectorLayer.getSource().clear();
        vectorLayer.getSource().addFeature(feature);
        olMap
          .getView()
          .fit(feature.getGeometry(), {
            maxZoom: 15,
            padding: [50, 50, 50, 50],
          });
      } catch (_) {}
    }

    function fillCompanionFields(data) {
      const mapping = {
        fias: data.fias_id,
        "postal-code": data.postal_code,
        region: data.region_with_type,
        city: data.city_with_type || data.settlement_with_type,
        street: data.street_with_type,
        house: data.house,
        flat: data.flat,
      };
      Object.keys(mapping).forEach(function (key) {
        if (companionFields[key] && mapping[key] != null)
          companionFields[key].value = mapping[key];
      });
    }

    function selectSuggestion(suggestion) {
      input.value = suggestion.value;
      if (suggestion.data) {
        fillCompanionFields(suggestion.data);
        setGeoCoordinates(suggestion.data.geo_lon, suggestion.data.geo_lat);
      }
      hideDropdown();
    }

    function renderSuggestions(suggestions) {
      currentSuggestions = prioritizeSuggestions(suggestions).slice(0, 5);
      dropdown.innerHTML = "";
      activeIndex = -1;
      if (!currentSuggestions.length) {
        hideDropdown();
        return;
      }
      currentSuggestions.forEach(function (s, idx) {
        const item = document.createElement("div");
        item.className = "dadata-suggestion-item";
        item.textContent = s.value;
        item.addEventListener("mousedown", function (e) {
          e.preventDefault();
          e.stopPropagation();
          selectSuggestion(s);
        });
        item.addEventListener("mouseenter", function () {
          setActive(idx);
        });
        dropdown.appendChild(item);
      });
      dropdown.style.display = "block";
    }

    function fetchSuggestions(query) {
      fetch(SUGGEST_URL, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          query: query,
          count: SUGGESTION_COUNT,
        }),
      })
        .then(function (resp) {
          if (!resp.ok) throw new Error();
          return resp.json();
        })
        .then(function (data) {
          renderSuggestions(
            (data.content && data.content.suggestions) || data.suggestions || [],
          );
        })
        .catch(function () {
          hideDropdown();
        });
    }

    input.addEventListener("input", function () {
      const query = input.value.trim();
      if (query.length < MIN_QUERY_LENGTH) {
        hideDropdown();
        return;
      }
      clearTimeout(timer);
      timer = setTimeout(function () {
        fetchSuggestions(query);
      }, DEBOUNCE_MS);
    });

    input.addEventListener("keydown", function (e) {
      if (!currentSuggestions.length) return;
      if (e.key === "ArrowDown") {
        e.preventDefault();
        setActive((activeIndex + 1) % currentSuggestions.length);
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        setActive(
          (activeIndex - 1 + currentSuggestions.length) %
            currentSuggestions.length,
        );
      } else if (e.key === "Enter" && activeIndex >= 0) {
        e.preventDefault();
        selectSuggestion(currentSuggestions[activeIndex]);
      } else if (e.key === "Escape") {
        hideDropdown();
      }
    });

    document.addEventListener("click", function (e) {
      if (!wrapper.contains(e.target)) hideDropdown();
    });
  }

  function scanAndInit() {
    document
      .querySelectorAll('[data-dadata="address"]')
      .forEach(initAddressWidget);
  }

  function boot() {
    scanAndInit();
    new MutationObserver(scanAndInit).observe(document.body, {
      childList: true,
      subtree: true,
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
