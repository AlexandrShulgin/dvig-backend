document.addEventListener("DOMContentLoaded", function() {
  const maxChars = 500;
  const logFields = document.querySelectorAll(".field-log p, .field-formatted_log pre");

  Array.prototype.forEach.call(logFields, function(logField) {
    const fullText = logField.textContent;

    if (fullText.length > maxChars) {
      const truncatedText = fullText.substring(0, maxChars) + " (click to see)";

      logField.textContent = truncatedText;
      logField.setAttribute("data-opened", "false");
      logField.style.cursor = "pointer";

      logField.addEventListener("click", function () {
        if (logField.getAttribute("data-opened") === "true") {
          logField.textContent = truncatedText;
          logField.setAttribute("data-opened", "false");
        } else {
          logField.textContent = fullText;
          logField.setAttribute("data-opened", "true");
        }
      });
    }
  });
});
