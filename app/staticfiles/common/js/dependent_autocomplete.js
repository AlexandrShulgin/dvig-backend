"use strict";
(function () {
  function init() {
    if (typeof django === "undefined" || !django.jQuery) {
      setTimeout(init, 20);
      return;
    }

    var $ = django.jQuery;

    /* Возвращает текущее значение поля (select2 или обычного) */
    function getFieldValue($field) {
      if (!$field.length) return null;
      if ($field.hasClass("select2-hidden-accessible")) {
        var val = $field.select2("val");
        if (val) return val;
      }
      return $field.val() || null;
    }

    /* Возвращает jQuery-объект родительского поля для dependentEl */
    function getParentField(dependentEl) {
      var dependsOn = dependentEl.dataset.dependsOn;
      if (!dependsOn) return $();

      var $el = $(dependentEl);
      var $row = $el.closest(
        ".form-row, .dynamic-form, fieldset.module, .form-group",
      );
      if ($row.length) {
        var $parent = $row
          .find('[name$="-' + dependsOn + '"], [name="' + dependsOn + '"]')
          .first();
        if ($parent.length) return $parent;
      }
      var $global = $("#id_" + dependsOn);
      if ($global.length) return $global;
      return $();
    }

    /**
     * Перехватываем autocomplete-запросы и добавляем forward.
     * Определяем целевой select2 по открытому дропдауну (.select2-container--open).
     * В каждый момент открыт только один select2 — никаких коллизий между строками.
     */
    $.ajaxPrefilter(function (options) {
      if (!options.url || options.url.indexOf("/autocomplete/") === -1) return;

      // Находим оригинальный <select> того select2, чей дропдаун сейчас открыт
      var $originalSelect = $(".select2-container--open").prev("select");
      if (!$originalSelect.is("[data-depends-on]")) return;

      var el = $originalSelect[0];
      var $parent = getParentField(el);
      var parentValue = getFieldValue($parent);
      if (!parentValue) return;

      var fieldName = el.dataset.forwardField || el.dataset.dependsOn;
      var sep = options.url.indexOf("?") >= 0 ? "&" : "?";
      options.url +=
        sep +
        "forward=" +
        encodeURIComponent(
          JSON.stringify(
            (function () {
              var o = {};
              o[fieldName] = parentValue;
              return o;
            })(),
          ),
        );
    });

    // --- Сброс дочернего поля при изменении родительского ---

    function resetDependentFields(parentField) {
      var parentName = parentField.name;
      var fieldName = parentName.includes("-")
        ? parentName.substring(parentName.lastIndexOf("-") + 1)
        : parentName;

      var $row = $(parentField).closest(
        ".form-row, .dynamic-form, fieldset.module, .form-group",
      );
      $row.find('[data-depends-on="' + fieldName + '"]').each(function () {
        var $child = $(this);
        if ($child.hasClass("select2-hidden-accessible")) {
          $child.select2("val", null);
        } else {
          $child.val(null);
        }
        $child.trigger("change");
      });
    }

    function bindParentChangeHandlers() {
      $("[data-depends-on]").each(function () {
        var $parent = getParentField(this);
        if (!$parent.length) return;
        $parent.off("change.dependentAutocomplete");
        $parent.on("change.dependentAutocomplete", function () {
          resetDependentFields(this);
        });
      });
    }

    $(function () {
      bindParentChangeHandlers();
    });

    $(document).on("formset:added", function () {
      setTimeout(bindParentChangeHandlers, 100);
    });
  }

  init();
})();
