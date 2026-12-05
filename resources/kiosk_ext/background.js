// Manifest V3 service worker: closes all Chromium kiosk windows on remote Back/Esc.
chrome.runtime.onMessage.addListener((msg) => {
  if (!msg || msg.action !== "close_kiosk") {
    return;
  }
  chrome.windows.getAll({}, (windows) => {
    for (const win of windows) {
      chrome.windows.remove(win.id);
    }
  });
});
