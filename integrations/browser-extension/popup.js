const DEFAULT_SETTINGS = {
  daemonUrl: "http://127.0.0.1:8765",
  enabled: true,
  productModel: "turbo"
};

const enabled = document.getElementById("enabled");
const model = document.getElementById("model");
const daemon = document.getElementById("daemon");
const status = document.getElementById("status");
const openDashboard = document.getElementById("open");
const testDaemon = document.getElementById("test");

function setStatus(message) {
  status.textContent = message || "";
}

async function load() {
  const settings = await chrome.storage.local.get(DEFAULT_SETTINGS);
  enabled.checked = Boolean(settings.enabled);
  model.value = settings.productModel || DEFAULT_SETTINGS.productModel;
  daemon.value = settings.daemonUrl || DEFAULT_SETTINGS.daemonUrl;
  setStatus(enabled.checked ? "Hook is ON." : "Hook is OFF.");
}

async function save() {
  const next = {
    enabled: enabled.checked,
    productModel: model.value,
    daemonUrl: daemon.value.trim() || DEFAULT_SETTINGS.daemonUrl
  };
  await chrome.storage.local.set(next);
  setStatus(next.enabled ? `Saved. Model: ${next.productModel}.` : "Saved. Hook is OFF.");
}

enabled.addEventListener("change", save);
model.addEventListener("change", save);
daemon.addEventListener("change", save);

openDashboard.addEventListener("click", async () => {
  const settings = await chrome.storage.local.get(DEFAULT_SETTINGS);
  await chrome.tabs.create({ url: `${settings.daemonUrl || DEFAULT_SETTINGS.daemonUrl}/ui` });
});

testDaemon.addEventListener("click", async () => {
  await save();
  const settings = await chrome.storage.local.get(DEFAULT_SETTINGS);
  const baseUrl = String(settings.daemonUrl || DEFAULT_SETTINGS.daemonUrl).replace(/\/+$/, "");
  try {
    const resp = await fetch(`${baseUrl}/health`, { cache: "no-store" });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const health = await resp.json();
    setStatus(`Daemon online. Downloads: ${health.download_dir || "default"}.`);
  } catch (error) {
    setStatus(`Daemon unreachable: ${error.message || error}`);
  }
});

load().catch((error) => setStatus(`Error: ${error.message || error}`));
