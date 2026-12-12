(function () {
  "use strict";

  const SUGGEST_URL = "/api/dadata/suggest/address";
  const DEBOUNCE_MS = 300;
  const MIN_QUERY_LENGTH = 2;

  function initLocalityWidget(input) {
    if (input.dataset.dadataLocalityInitialized === "1") return;
    input.dataset.dadataLocalityInitialized = "1";

    let wrapper = document.createElement("div");
    wrapper.className = "dadata-address-wrapper";
    input.parentNode.insertBefore(wrapper, input);
    wrapper.appendChild(input);

    let dropdown = document.createElement("div");
    dropdown.className = "dadata-suggestions";
    dropdown.style.display = "none";
    wrapper.appendChild(dropdown);

    let timer = null;
    let activeIndex = -1;
    let currentSuggestions = [];
    let fiasField = document.getElementById(input.getAttribute("data-dadata-fias-field"));

    input.addEventListener("input", function () {
      if (fiasField) fiasField.value = "";

      let query = input.value.trim();
      if (query.length < MIN_QUERY_LENGTH) {
        hideDropdown();
        return;
      }

      clearTimeout(timer);
      timer = setTimeout(function () {
        fetchSuggestions(query);
      }, DEBOUNCE_MS);
    });

    input.addEventListener("keydown", function (event) {
      if (!currentSuggestions.length) return;

      if (event.key === "ArrowDown") {
        event.preventDefault();
        setActive((activeIndex + 1) % currentSuggestions.length);
      } else if (event.key === "ArrowUp") {
        event.preventDefault();
        setActive((activeIndex - 1 + currentSuggestions.length) % currentSuggestions.length);
      } else if (event.key === "Enter" && activeIndex >= 0 && currentSuggestions[activeIndex]) {
        event.preventDefault();
        selectSuggestion(currentSuggestions[activeIndex]);
      } else if (event.key === "Escape") {
        hideDropdown();
      }
    });

    document.addEventListener("click", function (event) {
      if (!wrapper.contains(event.target)) hideDropdown();
    });

    function hideDropdown() {
      dropdown.style.display = "none";
      dropdown.innerHTML = "";
      activeIndex = -1;
      currentSuggestions = [];
    }

    function isLocalitySuggestion(suggestion) {
      let data = suggestion.data || {};
      return Boolean(data.city_fias_id || data.settlement_fias_id) && !data.street_fias_id && !data.house_fias_id;
    }

    function selectSuggestion(suggestion) {
      input.value = suggestion.value;
      if (fiasField && suggestion.data) {
        fiasField.value = suggestion.data.settlement_fias_id || suggestion.data.city_fias_id || "";
        fiasField.dispatchEvent(new Event("change", { bubbles: true }));
      }
      hideDropdown();
    }

    function renderSuggestions(suggestions) {
      currentSuggestions = (suggestions || []).filter(isLocalitySuggestion);
      dropdown.innerHTML = "";
      activeIndex = -1;

      if (!currentSuggestions.length) {
        hideDropdown();
        return;
      }

      currentSuggestions.forEach(function (suggestion, index) {
        let item = document.createElement("div");
        item.className = "dadata-suggestion-item";
        item.textContent = suggestion.value;
        item.addEventListener("click", function (event) {
          event.preventDefault();
          event.stopPropagation();
          selectSuggestion(suggestion);
        });
        item.addEventListener("mouseenter", function () {
          setActive(index);
        });
        dropdown.appendChild(item);
      });
      dropdown.style.display = "block";
    }

    function setActive(index) {
      dropdown.querySelectorAll(".dadata-suggestion-item").forEach(function (item, itemIndex) {
        item.classList.toggle("dadata-suggestion-item-active", itemIndex === index);
      });
      activeIndex = index;
    }

    function fetchSuggestions(query) {
      fetch(SUGGEST_URL, {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          query: query,
          count: 10,
          from_bound: { value: "city" },
          to_bound: { value: "settlement" },
        }),
      })
        .then(function (response) {
          if (!response.ok) throw new Error();
          return response.json();
        })
        .then(function (data) {
          renderSuggestions((data.content && data.content.suggestions) || data.suggestions || []);
        })
        .catch(function () {
          hideDropdown();
        });
    }
  }

  function scanAndInit() {
    document.querySelectorAll('[data-dadata="locality"]').forEach(function (input) {
      initLocalityWidget(input);
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () {
      scanAndInit();
      new MutationObserver(scanAndInit).observe(document.body, { childList: true, subtree: true });
    });
  } else {
    scanAndInit();
    new MutationObserver(scanAndInit).observe(document.body, { childList: true, subtree: true });
  }
})();
