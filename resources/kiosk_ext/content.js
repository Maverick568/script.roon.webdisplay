// Inject into Roon Web Display page: allow closing kiosk with TV remote Back / Esc / Q
// and hide mouse cursor when idle.
(function () {
  "use strict";

  const EXIT_KEYS = new Set([
    "Escape",
    "Backspace",
    "BrowserBack",
    "GoBack",
    "MediaStop",
    "q",
    "Q"
  ]);

  window.addEventListener(
    "keydown",
    (ev) => {
      if (EXIT_KEYS.has(ev.key) || ev.keyCode === 27 || ev.keyCode === 8 || ev.keyCode === 166) {
        ev.preventDefault();
        ev.stopPropagation();
        try {
          chrome.runtime.sendMessage({ action: "close_kiosk" });
        } catch (_err) {
          window.close();
        }
      }
    },
    true
  );

  // Keep cursor hidden on kiosk screens
  const style = document.createElement("style");
  style.textContent = "html, body, * { cursor: none !important; }";
  (document.head || document.documentElement).appendChild(style);
})();
