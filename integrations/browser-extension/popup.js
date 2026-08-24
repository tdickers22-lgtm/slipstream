const DEFAULT_SETTINGS = {
  daemonUrl: "http://127.0.0.1:8765",
  daemonToken: "",
  enabled: false,
  productModel: "balanced"
};

const enabled = document.getElementById("enabled");
const model = document.getElementById("model");
const daemon = document.getElementById("daemon");
const token = document.getElementById("token");
const status = document.getElementById("status");
const openDashboard = document.getElementById("open");
const testDaemon = document.getElementById("test");

function setStatus(message) {
  status.textContent = message || "";
}

function daemonBase(value) {
  let parsed;
  try {
    parsed = new URL(String(value || DEFAULT_SETTINGS.daemonUrl));
  } catch (_error) {
    throw new Error("daemon URL is invalid");
  }
  if (
    parsed.protocol !== "http:" ||
    !["127.0.0.1", "localhost"].includes(parsed.hostname) ||
    !parsed.port ||
    parsed.username ||
    parsed.password ||
    parsed.search ||
    parsed.hash ||
    !["", "/"].includes(parsed.pathname)
  ) {
    throw new Error("daemon URL must be loopback HTTP with an explicit port");
  }
  return parsed.origin;
}

async function load() {
  const settings = await chrome.storage.local.get(DEFAULT_SETTINGS);
  enabled.checked = Boolean(settings.enabled);
  model.value = settings.productModel || DEFAULT_SETTINGS.productModel;
  daemon.value = settings.daemonUrl || DEFAULT_SETTINGS.daemonUrl;
  token.value = settings.daemonToken || "";
  setStatus(enabled.checked ? "Hook is ON." : "Hook is OFF.");
}

async function save() {
  const next = {
    enabled: enabled.checked,
    productModel: model.value,
    daemonUrl: daemonBase(daemon.value.trim() || DEFAULT_SETTINGS.daemonUrl),
    daemonToken: token.value.trim()
  };
  await chrome.storage.local.set(next);
  setStatus(next.enabled ? `Saved. Model: ${next.productModel}.` : "Saved. Hook is OFF.");
}

function saveFromControl() {
  save().catch((error) => setStatus(`Not saved: ${error.message || error}`));
}

enabled.addEventListener("change", saveFromControl);
model.addEventListener("change", saveFromControl);
daemon.addEventListener("change", saveFromControl);
token.addEventListener("change", saveFromControl);

openDashboard.addEventListener("click", async () => {
  try {
    await save();
    const settings = await chrome.storage.local.get(DEFAULT_SETTINGS);
    const dashboardUrl = `${daemonBase(settings.daemonUrl)}/ui`;
    const fragment = encodeURIComponent(settings.daemonToken || "");
    await chrome.tabs.create({ url: `${dashboardUrl}#token=${fragment}` });
  } catch (error) {
    setStatus(`Could not open dashboard: ${error.message || error}`);
  }
});

testDaemon.addEventListener("click", async () => {
  try {
    await save();
    const settings = await chrome.storage.local.get(DEFAULT_SETTINGS);
    const baseUrl = daemonBase(settings.daemonUrl);
    const resp = await fetch(`${baseUrl}/health`, {
      cache: "no-store",
      headers: { "Authorization": `Bearer ${settings.daemonToken || ""}` }
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const health = await resp.json();
    setStatus(`Daemon online. Downloads: ${health.download_dir || "default"}.`);
  } catch (error) {
    setStatus(`Daemon unreachable: ${error.message || error}`);
  }
});

load().catch((error) => setStatus(`Error: ${error.message || error}`));
