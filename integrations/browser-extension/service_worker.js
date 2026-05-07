const DEFAULT_SETTINGS = {
  daemonUrl: "http://127.0.0.1:8765",
  enabled: true,
  productModel: "turbo"
};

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

async function getSettings() {
  return chrome.storage.local.get(DEFAULT_SETTINGS);
}

async function fetchWithTimeout(url, options = {}, timeoutMs = 5000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    return await fetch(url, { ...options, signal: controller.signal });
  } finally {
    clearTimeout(timer);
  }
}

function outputForItem(item) {
  return item.filename && item.filename.trim() ? item.filename : null;
}

async function handoffToSlipstream(item) {
  const settings = await getSettings();
  if (!settings.enabled || !item.url || !/^https?:\/\//i.test(item.url)) {
    return false;
  }

  const url = item.finalUrl || item.url;
  const daemonUrl = String(settings.daemonUrl || DEFAULT_SETTINGS.daemonUrl).replace(/\/+$/, "");
  const response = await fetchWithTimeout(`${daemonUrl}/downloads`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      url,
      output: outputForItem(item),
      force: false,
      mode: "auto",
      planner: true,
      product_model: settings.productModel || DEFAULT_SETTINGS.productModel
    })
  });
  if (!response.ok) {
    throw new Error(`daemon rejected handoff: HTTP ${response.status}`);
  }
  return true;
}

chrome.storage.local.get(DEFAULT_SETTINGS, async (items) => {
  enabled = Boolean(items.enabled);
  await refreshBadge();
});

chrome.runtime.onInstalled.addListener(async () => {
  const settings = await getSettings();
  await chrome.storage.local.set({ ...DEFAULT_SETTINGS, ...settings });
});

chrome.downloads.onCreated.addListener(async (item) => {
  try {
    const accepted = await handoffToSlipstream(item);
    if (accepted) {
      await chromeCall(chrome.downloads.cancel, item.id);
      await chromeCall(chrome.downloads.erase, { id: item.id });
    }
  } catch (error) {
    console.error("Slipstream handoff failed; leaving browser download running", error);
  }
});

chrome.storage.onChanged.addListener(async (changes, area) => {
  if (area !== "local" || !changes.enabled) {
    return;
  }
  enabled = Boolean(changes.enabled.newValue);
  await refreshBadge();
});
