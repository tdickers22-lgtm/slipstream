const DEFAULT_SETTINGS = {
  daemonUrl: "http://127.0.0.1:8765",
  daemonToken: "",
  enabled: false,
  productModel: "balanced"
};

const MONITORED_JOBS_KEY = "monitoredJobs";
const MONITOR_ALARM = "slipstream-job-monitor";
const MAX_MONITORED_JOBS = 100;
const MAX_MONITOR_AGE_MS = 7 * 24 * 60 * 60 * 1000;
let enabled = false;

function chromeCall(fn, ...args) {
  return new Promise((resolve, reject) => {
    try {
      fn(...args, (result) => {
        const runtimeError = chrome.runtime.lastError;
        if (runtimeError) {
          reject(new Error(runtimeError.message || String(runtimeError)));
          return;
        }
        resolve(result);
      });
    } catch (error) {
      reject(error);
    }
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

function canIntercept(item, settings) {
  const url = item.finalUrl || item.url || "";
  return Boolean(settings.enabled && /^https?:\/\//i.test(url));
}

function daemonBase(settings) {
  const raw = String(settings.daemonUrl || DEFAULT_SETTINGS.daemonUrl);
  let parsed;
  try {
    parsed = new URL(raw);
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

function daemonHeaders(settings) {
  return {
    "Content-Type": "application/json",
    "Authorization": `Bearer ${settings.daemonToken || ""}`
  };
}

function downloadRequest(item, settings) {
  return {
    url: item.finalUrl || item.url,
    output: outputForItem(item),
    force: false,
    mode: "auto",
    planner: true,
    product_model: settings.productModel || DEFAULT_SETTINGS.productModel
  };
}

async function daemonRequest(settings, path, options = {}) {
  const response = await fetchWithTimeout(`${daemonBase(settings)}${path}`, {
    ...options,
    cache: "no-store",
    headers: { ...daemonHeaders(settings), ...(options.headers || {}) }
  });
  if (!response.ok) {
    let detail = "";
    try {
      const payload = await response.json();
      detail = payload.detail ? `: ${payload.detail}` : "";
    } catch (_error) {
      // The status is still useful when the daemon did not return JSON.
    }
    const error = new Error(`daemon request failed: HTTP ${response.status}${detail}`);
    error.status = response.status;
    throw error;
  }
  return response.json();
}

async function prepareReservation(item, settings) {
  return daemonRequest(settings, "/downloads/prepare", {
    method: "POST",
    body: JSON.stringify(downloadRequest(item, settings))
  });
}

async function commitReservation(reservation, settings) {
  let lastError;
  for (let attempt = 0; attempt < 2; attempt += 1) {
    try {
      return await daemonRequest(
        settings,
        `/downloads/${encodeURIComponent(reservation.id)}/commit`,
        { method: "POST" }
      );
    } catch (error) {
      lastError = error;
      if (attempt === 0) {
        await new Promise((resolve) => setTimeout(resolve, 250));
      }
    }
  }
  try {
    const job = await daemonRequest(
      settings,
      `/jobs/${encodeURIComponent(reservation.id)}`
    );
    if (!["reserved", "cancelled"].includes(job.status)) {
      return job;
    }
  } catch (_error) {
    // Preserve the original commit failure below; it has the useful context.
  }
  throw lastError;
}

async function abortReservation(reservation, settings) {
  return daemonRequest(
    settings,
    `/downloads/${encodeURIComponent(reservation.id)}/reservation`,
    { method: "DELETE" }
  );
}

async function cancelNativeDownload(item) {
  const matches = await chromeCall(chrome.downloads.search, { id: item.id });
  const current = Array.isArray(matches) ? matches[0] : null;
  if (!current || current.state !== "in_progress") {
    throw new Error("native browser download is no longer in progress");
  }
  await chromeCall(chrome.downloads.cancel, item.id);
}

async function runHandoffTransaction({ prepare, cancelNative, commit, abort }) {
  const reservation = await prepare();
  try {
    await cancelNative();
  } catch (error) {
    try {
      await abort(reservation);
    } catch (abortError) {
      console.error("Slipstream reservation cleanup failed", abortError);
    }
    throw error;
  }
  try {
    return await commit(reservation);
  } catch (error) {
    error.nativeCancelled = true;
    throw error;
  }
}

async function trackJob(job, item) {
  const stored = await chrome.storage.local.get({ [MONITORED_JOBS_KEY]: {} });
  const monitored = { ...(stored[MONITORED_JOBS_KEY] || {}) };
  monitored[job.id] = {
    filename: outputForItem(item) || item.filename || "download",
    createdAt: Date.now()
  };
  const retained = Object.fromEntries(
    Object.entries(monitored)
      .sort((left, right) => Number(right[1].createdAt || 0) - Number(left[1].createdAt || 0))
      .slice(0, MAX_MONITORED_JOBS)
  );
  await chrome.storage.local.set({ [MONITORED_JOBS_KEY]: retained });
  ensureMonitorAlarm();
}

async function notifyJobFailure(jobId, tracked, message) {
  await chromeCall(chrome.notifications.create, `slipstream-${jobId}`, {
    type: "basic",
    iconUrl: chrome.runtime.getURL("icon.svg"),
    title: "Slipstream download failed",
    message: `${tracked.filename || "Download"}: ${message || "the daemon reported a failure"}`,
    priority: 2
  });
}

async function notifyCommitFailure(item, error) {
  await chromeCall(chrome.notifications.create, `slipstream-handoff-${item.id}`, {
    type: "basic",
    iconUrl: chrome.runtime.getURL("icon.svg"),
    title: "Slipstream handoff failed",
    message: `${outputForItem(item) || "Download"}: ${error.message || error}`,
    priority: 2
  });
}

async function monitorJobs() {
  const stored = await chrome.storage.local.get({ [MONITORED_JOBS_KEY]: {} });
  const monitored = { ...(stored[MONITORED_JOBS_KEY] || {}) };
  const ids = Object.keys(monitored);
  if (!ids.length) {
    return;
  }
  const settings = await getSettings();
  let changed = false;
  for (const jobId of ids) {
    const tracked = monitored[jobId];
    if (Date.now() - Number(tracked.createdAt || 0) > MAX_MONITOR_AGE_MS) {
      await notifyJobFailure(jobId, tracked, "job monitoring expired before completion");
      delete monitored[jobId];
      changed = true;
      continue;
    }
    try {
      const job = await daemonRequest(settings, `/jobs/${encodeURIComponent(jobId)}`);
      if (job.status === "done" || job.status === "cancelled") {
        delete monitored[jobId];
        changed = true;
      } else if (job.status === "failed") {
        await notifyJobFailure(jobId, monitored[jobId], job.error);
        delete monitored[jobId];
        changed = true;
      }
    } catch (error) {
      if (error.status === 404) {
        await notifyJobFailure(jobId, tracked, "daemon job state was lost");
        delete monitored[jobId];
        changed = true;
      } else {
        // Keep monitoring through a transient daemon restart or network failure.
        console.warn(`Slipstream could not poll job ${jobId}`, error);
      }
    }
  }
  if (changed) {
    await chrome.storage.local.set({ [MONITORED_JOBS_KEY]: monitored });
  }
}

function ensureMonitorAlarm() {
  chrome.alarms.create(MONITOR_ALARM, { periodInMinutes: 0.5 });
}

async function handoffToSlipstream(item) {
  const settings = await getSettings();
  if (!canIntercept(item, settings)) {
    return false;
  }

  const job = await runHandoffTransaction({
    prepare: () => prepareReservation(item, settings),
    cancelNative: () => cancelNativeDownload(item),
    commit: (reservation) => commitReservation(reservation, settings),
    abort: (reservation) => abortReservation(reservation, settings)
  });
  await trackJob(job, item);
  try {
    await chromeCall(chrome.downloads.erase, { id: item.id });
  } catch (error) {
    // The native transfer is already cancelled and Slipstream is committed;
    // a history cleanup failure must not trigger a second transfer.
    console.warn("Slipstream could not erase cancelled browser history", error);
  }
  return true;
}

function registerListeners() {
  chrome.storage.local.get(DEFAULT_SETTINGS, async (items) => {
    const runtimeError = chrome.runtime.lastError;
    if (runtimeError) {
      console.error("Slipstream could not load extension settings", runtimeError);
      return;
    }
    enabled = Boolean(items.enabled);
    await refreshBadge();
    ensureMonitorAlarm();
  });

  chrome.runtime.onInstalled.addListener(async () => {
    const settings = await getSettings();
    await chrome.storage.local.set({ ...DEFAULT_SETTINGS, ...settings });
    ensureMonitorAlarm();
  });

  chrome.downloads.onCreated.addListener(async (item) => {
    try {
      await handoffToSlipstream(item);
    } catch (error) {
      console.error("Slipstream handoff failed; preserving the native download when possible", error);
      if (error.nativeCancelled) {
        try {
          await notifyCommitFailure(item, error);
        } catch (notificationError) {
          console.error("Slipstream could not show the handoff failure", notificationError);
        }
      }
    }
  });

  chrome.alarms.onAlarm.addListener((alarm) => {
    if (alarm.name === MONITOR_ALARM) {
      monitorJobs().catch((error) => console.error("Slipstream job monitor failed", error));
    }
  });

  chrome.storage.onChanged.addListener(async (changes, area) => {
    if (area !== "local" || !changes.enabled) {
      return;
    }
    enabled = Boolean(changes.enabled.newValue);
    await refreshBadge();
  });
}

if (typeof chrome !== "undefined" && chrome.runtime && chrome.runtime.id) {
  registerListeners();
}

if (typeof module !== "undefined") {
  module.exports = {
    DEFAULT_SETTINGS,
    canIntercept,
    chromeCall,
    daemonBase,
    downloadRequest,
    runHandoffTransaction
  };
}
