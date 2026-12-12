(function () {
  function setupScrollTopButton() {
    if (document.getElementById("admin-scroll-top")) {
      return;
    }

    const button = document.createElement("button");
    button.id = "admin-scroll-top";
    button.type = "button";
    button.title = "Наверх";
    button.setAttribute("aria-label", "Наверх");
    button.textContent = "↑";
    Object.assign(button.style, {
      position: "fixed",
      right: "24px",
      bottom: "24px",
      zIndex: "1000",
      width: "44px",
      height: "44px",
      border: "0",
      borderRadius: "999px",
      background: "#9333ea",
      color: "#fff",
      cursor: "pointer",
      fontSize: "22px",
      fontWeight: "700",
      lineHeight: "44px",
      opacity: "0",
      pointerEvents: "none",
      transition: "opacity .15s ease",
      boxShadow: "0 8px 24px rgba(15, 23, 42, .25)",
    });

    function toggleButton() {
      const visible = window.scrollY > 400;
      button.style.opacity = visible ? "1" : "0";
      button.style.pointerEvents = visible ? "auto" : "none";
    }

    button.addEventListener("click", function () {
      const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      window.scrollTo({ top: 0, behavior: reducedMotion ? "auto" : "smooth" });
    });

    window.addEventListener("scroll", toggleButton, { passive: true });
    document.body.appendChild(button);
    toggleButton();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", setupScrollTopButton);
  } else {
    setupScrollTopButton();
  }
})();
