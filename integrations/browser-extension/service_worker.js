let enabled = true;

function chromeCall(fn, ...args) {
  return new Promise((resolve) => {
    fn(...args, (result) => resolve(result));
  });
}

async function refreshBadge() {
  await chrome.action.setBadgeText({ text: enabled ? "ON" : "" });
  await chrome.action.setBadgeBackgroundColor({ color: "#1f8f4d" });
}

chrome.storage.local.get({ enabled: true }, async (items) => {
  enabled = Boolean(items.enabled);
  await refreshBadge();
});

chrome.action.onClicked.addListener(async () => {
  enabled = !enabled;
  await chrome.storage.local.set({ enabled });
  await refreshBadge();
});

chrome.downloads.onCreated.addListener(async (item) => {
  if (!enabled || !item.url || !/^https?:\/\//i.test(item.url)) {
    return;
  }

  const url = item.finalUrl || item.url;
  try {
    await chromeCall(chrome.downloads.cancel, item.id);
    await chromeCall(chrome.downloads.erase, { id: item.id });
    await fetch("http://127.0.0.1:8765/downloads", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        url,
        output: item.filename || null,
        force: false,
        mode: "auto"
      })
    });
  } catch (error) {
    console.error("Slipstream handoff failed", error);
  }
});
