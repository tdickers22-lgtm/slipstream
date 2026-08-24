"""Self-contained local dashboard served by ``slipstream-daemon``."""

from __future__ import annotations


def dashboard_html() -> str:
    """Return dependency-free daemon UI HTML."""
    return """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Slipstream</title>
  <style>
    :root {
      --bg: #f6f8f7;
      --surface: #ffffff;
      --surface-muted: #eef3f1;
      --ink: #15201d;
      --muted: #65716d;
      --line: #d8e0dd;
      --green: #0b8068;
      --green-soft: #e3f4ef;
      --blue: #245f9e;
      --red: #b42318;
      --amber: #946200;
      --shadow: 0 10px 28px rgba(20, 32, 29, 0.08);
    }
    * { box-sizing: border-box; }
    [hidden] { display: none !important; }
    body {
      margin: 0;
      min-height: 100vh;
      color: var(--ink);
      background: var(--bg);
      font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      letter-spacing: 0;
    }
    button, input, select { font: inherit; }
    button {
      border: 1px solid transparent;
      border-radius: 6px;
      padding: 9px 12px;
      background: var(--ink);
      color: #fff;
      font-weight: 700;
      cursor: pointer;
      min-height: 38px;
    }
    button.secondary { background: var(--surface); color: var(--ink); border-color: var(--line); }
    button.danger { background: var(--red); color: #fff; }
    button:disabled { opacity: 0.52; cursor: not-allowed; }
    input, select {
      width: 100%;
      min-height: 40px;
      border: 1px solid var(--line);
      border-radius: 6px;
      background: #fff;
      color: var(--ink);
      padding: 9px 10px;
      outline: none;
    }
    input:focus, select:focus {
      border-color: var(--green);
      box-shadow: 0 0 0 3px rgba(11, 128, 104, 0.12);
    }
    label {
      display: block;
      margin: 0 0 6px;
      color: var(--muted);
      font-size: 12px;
      font-weight: 700;
      text-transform: uppercase;
    }
    main {
      width: min(1280px, calc(100% - 28px));
      margin: 0 auto;
      padding: 20px 0 36px;
    }
    header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
      margin-bottom: 16px;
    }
    h1 {
      margin: 0;
      font-size: 30px;
      line-height: 1;
      font-weight: 820;
    }
    .subhead {
      margin-top: 6px;
      color: var(--muted);
      font-size: 14px;
    }
    .status {
      display: flex;
      align-items: center;
      gap: 8px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: var(--surface);
      padding: 8px 12px;
      color: var(--muted);
      font-size: 13px;
      font-weight: 700;
      white-space: nowrap;
    }
    .dot {
      width: 8px;
      height: 8px;
      border-radius: 6px;
      background: var(--amber);
    }
    .dot.online { background: var(--green); }
    .dot.offline { background: var(--red); }
    .layout {
      display: grid;
      grid-template-columns: minmax(360px, 0.9fr) minmax(0, 1.35fr);
      gap: 14px;
      align-items: start;
    }
    section {
      background: var(--surface);
      border: 1px solid var(--line);
      border-radius: 8px;
      box-shadow: var(--shadow);
    }
    .section-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 14px 16px;
      border-bottom: 1px solid var(--line);
    }
    h2 {
      margin: 0;
      font-size: 16px;
      line-height: 1.2;
    }
    .body { padding: 16px; }
    .stack { display: grid; gap: 12px; }
    .grid-2 {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 10px;
    }
    .tabs {
      display: inline-flex;
      border: 1px solid var(--line);
      border-radius: 8px;
      overflow: hidden;
      background: var(--surface-muted);
    }
    .tab {
      border: 0;
      border-radius: 0;
      background: transparent;
      color: var(--muted);
      min-height: 34px;
      padding: 7px 12px;
    }
    .tab.active { background: var(--surface); color: var(--ink); }
    .models {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 8px;
    }
    .model {
      min-height: 86px;
      text-align: left;
      border: 1px solid var(--line);
      background: var(--surface);
      color: var(--ink);
      padding: 10px;
    }
    .model.active {
      border-color: rgba(11, 128, 104, 0.72);
      background: var(--green-soft);
    }
    .model strong {
      display: flex;
      justify-content: space-between;
      gap: 8px;
      font-size: 13px;
    }
    .model small {
      display: block;
      margin-top: 6px;
      color: var(--muted);
      line-height: 1.35;
      font-weight: 500;
    }
    .badge {
      display: inline-block;
      border-radius: 4px;
      background: rgba(21, 32, 29, 0.08);
      color: var(--muted);
      padding: 2px 6px;
      font-size: 10px;
      font-weight: 800;
      text-transform: uppercase;
      white-space: nowrap;
    }
    .row {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }
    .check {
      display: flex;
      align-items: center;
      gap: 8px;
      margin: 0;
      color: var(--ink);
      font-size: 13px;
      text-transform: none;
    }
    .check input { width: auto; min-height: auto; }
    .toast {
      min-height: 20px;
      color: var(--muted);
      font-size: 13px;
      font-weight: 650;
    }
    .table {
      display: grid;
      gap: 0;
    }
    .job, .peer {
      display: grid;
      gap: 8px;
      padding: 13px 16px;
      border-top: 1px solid var(--line);
    }
    .job:first-child, .peer:first-child { border-top: 0; }
    .job-head, .peer-head {
      display: flex;
      justify-content: space-between;
      gap: 12px;
      align-items: center;
    }
    .title {
      min-width: 0;
      font-weight: 800;
      overflow-wrap: anywhere;
    }
    .meta {
      color: var(--muted);
      font-size: 12px;
      overflow-wrap: anywhere;
    }
    .bar {
      height: 7px;
      border-radius: 6px;
      overflow: hidden;
      background: var(--surface-muted);
    }
    .bar > span {
      display: block;
      height: 100%;
      width: 0%;
      background: var(--green);
      transition: width 220ms ease;
    }
    .status-badge {
      border-radius: 999px;
      background: var(--surface-muted);
      color: var(--muted);
      padding: 4px 8px;
      font-size: 11px;
      font-weight: 800;
      text-transform: uppercase;
      white-space: nowrap;
    }
    .status-badge.running { background: var(--green-soft); color: var(--green); }
    .status-badge.failed, .status-badge.cancelled { background: #fae8e6; color: var(--red); }
    .status-badge.paused { background: #fff4d6; color: var(--amber); }
    .status-badge.reserved { background: #e8eefb; color: #315ea8; }
    .empty {
      margin: 16px;
      border: 1px dashed var(--line);
      border-radius: 8px;
      padding: 18px;
      color: var(--muted);
      text-align: center;
      font-size: 13px;
    }
    .split {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 14px;
      margin-top: 14px;
    }
    @media (max-width: 920px) {
      header, .layout, .split { grid-template-columns: 1fr; }
      header { align-items: flex-start; flex-direction: column; }
      .status { white-space: normal; }
      .models, .grid-2 { grid-template-columns: 1fr; }
    }
  </style>
</head>
<body>
  <main>
    <header>
      <div>
        <h1>Slipstream</h1>
        <div class="subhead">Local transfer control for downloads, uploads, peers, and planner presets.</div>
      </div>
      <div id="health" class="status"><span id="health-dot" class="dot"></span><span id="health-text">daemon: checking</span></div>
    </header>

    <div class="layout">
      <section>
        <div class="section-head">
          <h2>Queue Transfer</h2>
          <div class="tabs" role="tablist">
            <button id="download-tab" class="tab active" type="button">Download</button>
            <button id="upload-tab" class="tab" type="button">Upload</button>
          </div>
        </div>
        <div class="body">
          <form id="download-form" class="stack">
            <div>
              <label for="download-url">Source URL</label>
              <input id="download-url" type="url" placeholder="https://example.com/large-file.bin" required>
            </div>
            <div>
              <label for="download-output">Save as</label>
              <input id="download-output" type="text" placeholder="Optional filename or absolute path">
            </div>
            <div>
              <label>Product Model</label>
              <div id="models" class="models"></div>
            </div>
            <div class="row">
              <label class="check"><input id="download-force" type="checkbox"> Overwrite existing file</label>
              <label class="check"><input id="download-receipt" type="checkbox"> Write receipt</label>
            </div>
            <button id="download-submit" type="submit">Start Download</button>
          </form>

          <form id="upload-form" class="stack" hidden>
            <div>
              <label for="upload-file">Local file path</label>
              <input id="upload-file" type="text" placeholder="/Users/me/Downloads/file.bin" required>
            </div>
            <div>
              <label for="upload-url">Target URL</label>
              <input id="upload-url" type="url" placeholder="https://receiver.example/upload/file.bin" required>
            </div>
            <div class="grid-2">
              <div>
                <label for="upload-mode">Lane mode</label>
                <select id="upload-mode">
                  <option value="auto">Auto</option>
                  <option value="direct">Direct</option>
                  <option value="hybrid">Hybrid</option>
                  <option value="helpers">Helpers</option>
                </select>
              </div>
              <div>
                <label for="upload-protocol">Protocol</label>
                <select id="upload-protocol">
                  <option value="auto">Auto</option>
                  <option value="content-range">Content-Range</option>
                  <option value="single-put">Single PUT</option>
                </select>
              </div>
            </div>
            <div>
              <label for="upload-content-type">Content-Type</label>
              <input id="upload-content-type" type="text" value="application/octet-stream">
            </div>
            <div class="row">
              <label class="check"><input id="upload-force" type="checkbox"> Ignore upload manifest</label>
              <label class="check"><input id="upload-receipt" type="checkbox"> Write receipt</label>
            </div>
            <button id="upload-submit" type="submit">Start Upload</button>
          </form>
          <div id="toast" class="toast"></div>
        </div>
      </section>

      <section>
        <div class="section-head">
          <h2>Transfers</h2>
          <button id="refresh-jobs" class="secondary" type="button">Refresh</button>
        </div>
        <div id="jobs" class="table"></div>
      </section>
    </div>

    <div class="split">
      <section>
        <div class="section-head">
          <h2>Configured Peers</h2>
          <button id="refresh-peers" class="secondary" type="button">Refresh</button>
        </div>
        <div class="body stack">
          <div>
            <label for="peer-url">Peer URL</label>
            <input id="peer-url" type="url" placeholder="http://192.168.1.42:8001">
          </div>
          <div class="grid-2">
            <div>
              <label for="peer-name">Name</label>
              <input id="peer-name" type="text" placeholder="office-desktop">
            </div>
            <div>
              <label for="peer-secret">Secret</label>
              <input id="peer-secret" type="password" placeholder="Optional">
            </div>
          </div>
          <button id="add-peer" type="button">Add Peer</button>
        </div>
        <div id="peers" class="table"></div>
      </section>

      <section>
        <div class="section-head">
          <h2>LAN Discovery</h2>
          <button id="discover-peers" class="secondary" type="button">Discover</button>
        </div>
        <div id="discovered" class="table"></div>
      </section>
    </div>
  </main>

  <script>
    function bootstrapToken() {
      const fragment = new URLSearchParams(window.location.hash.slice(1));
      const supplied = (fragment.get("token") || "").trim();
      if (supplied) {
        window.sessionStorage.setItem("slipstreamDaemonToken", supplied);
        window.history.replaceState(null, "", `${window.location.pathname}${window.location.search}`);
        return supplied;
      }
      return (window.sessionStorage.getItem("slipstreamDaemonToken") || "").trim();
    }

    const state = { model: "balanced", models: [], tab: "download", token: bootstrapToken() };
    const $ = (id) => document.getElementById(id);

    function setToast(message) {
      $("toast").textContent = message || "";
    }

    function clear(target) {
      while (target.firstChild) target.removeChild(target.firstChild);
    }

    function el(tag, className, text) {
      const node = document.createElement(tag);
      if (className) node.className = className;
      if (text !== undefined && text !== null) node.textContent = String(text);
      return node;
    }

    function nameFromPath(path) {
      if (!path) return "(unknown)";
      return String(path).split(/[\\\\/]/).pop() || path;
    }

    function formatBytes(value) {
      const n = Number(value || 0);
      if (n <= 0) return "0 B";
      const units = ["B", "KB", "MB", "GB", "TB"];
      const i = Math.min(units.length - 1, Math.floor(Math.log(n) / Math.log(1024)));
      return `${(n / (1024 ** i)).toFixed(i === 0 ? 0 : 1)} ${units[i]}`;
    }

    function formatSeconds(value) {
      const n = Math.max(0, Number(value || 0));
      if (n < 60) return `${n.toFixed(0)}s`;
      if (n < 3600) return `${Math.floor(n / 60)}m ${Math.floor(n % 60)}s`;
      return `${Math.floor(n / 3600)}h ${Math.floor((n % 3600) / 60)}m`;
    }

    async function api(path, options = {}) {
      const headers = new Headers(options.headers || {});
      if (state.token) headers.set("Authorization", `Bearer ${state.token}`);
      const resp = await fetch(path, { ...options, headers });
      if (!resp.ok) {
        let message = await resp.text();
        try {
          const parsed = JSON.parse(message);
          message = parsed.detail || message;
        } catch (_err) {
          // Keep the raw response body.
        }
        throw new Error(message || `HTTP ${resp.status}`);
      }
      return resp.json();
    }

    function setTab(tab) {
      state.tab = tab;
      $("download-tab").classList.toggle("active", tab === "download");
      $("upload-tab").classList.toggle("active", tab === "upload");
      $("download-form").hidden = tab !== "download";
      $("upload-form").hidden = tab !== "upload";
      setToast("");
    }

    function renderModels() {
      const root = $("models");
      clear(root);
      for (const model of state.models) {
        const button = el("button", `model${model.id === state.model ? " active" : ""}`);
        button.type = "button";
        button.setAttribute("aria-pressed", model.id === state.model ? "true" : "false");
        const title = el("strong");
        title.appendChild(el("span", "", model.name));
        title.appendChild(el("span", "badge", model.badge || model.mode));
        button.appendChild(title);
        button.appendChild(el("small", "", model.summary));
        button.addEventListener("click", () => {
          state.model = model.id;
          renderModels();
        });
        root.appendChild(button);
      }
    }

    function renderJobs(jobs) {
      const root = $("jobs");
      clear(root);
      if (!jobs.length) {
        root.appendChild(el("div", "empty", "No transfers yet."));
        return;
      }
      for (const job of jobs.slice().reverse()) {
        const progress = job.progress || {};
        const percent = Math.max(0, Math.min(1, Number(progress.percent || 0)));
        const item = el("div", "job");
        const head = el("div", "job-head");
        const left = el("div", "title", nameFromPath(job.output));
        const badge = el("span", `status-badge ${job.status || ""}`, job.status || "?");
        head.appendChild(left);
        head.appendChild(badge);
        item.appendChild(head);

        const bar = el("div", "bar");
        const fill = el("span");
        fill.style.width = `${Math.round(percent * 100)}%`;
        bar.appendChild(fill);
        item.appendChild(bar);

        const details = [
          job.operation || "transfer",
          `${formatBytes(progress.bytes_done)} / ${formatBytes(progress.bytes_total)}`,
          `${Math.round(percent * 100)}%`,
          formatSeconds(job.duration_s)
        ];
        if (progress.chunks_total) {
          details.push(`${progress.chunks_done || 0}/${progress.chunks_total} chunks`);
        }
        item.appendChild(el("div", "meta", details.join(" | ")));
        item.appendChild(el("div", "meta", job.url || ""));
        item.appendChild(el("div", "meta", job.output || ""));
        if (job.error) item.appendChild(el("div", "meta", `error: ${job.error}`));

        const actions = el("div", "row");
        if (job.status === "running" || job.status === "paused") {
          const action = job.status === "running" ? "pause" : "resume";
          const button = el("button", "secondary", action === "pause" ? "Pause" : "Resume");
          button.type = "button";
          button.addEventListener("click", async () => {
            await api(`/downloads/${job.id}/${action}`, { method: "POST" });
            await refreshJobs();
          });
          actions.appendChild(button);
        }
        if (job.status === "running" || job.status === "paused") {
          const cancel = el("button", "danger", "Cancel");
          cancel.type = "button";
          cancel.addEventListener("click", async () => {
            await api(`/downloads/${job.id}/cancel`, { method: "POST" });
            await refreshJobs();
          });
          actions.appendChild(cancel);
        }
        if (job.status === "reserved") {
          const commit = el("button", "secondary", "Commit");
          commit.type = "button";
          commit.addEventListener("click", async () => {
            await api(`/downloads/${job.id}/commit`, { method: "POST" });
            await refreshJobs();
          });
          actions.appendChild(commit);
          const abort = el("button", "danger", "Cancel reservation");
          abort.type = "button";
          abort.addEventListener("click", async () => {
            await api(`/downloads/${job.id}/reservation`, { method: "DELETE" });
            await refreshJobs();
          });
          actions.appendChild(abort);
        }
        if (actions.childNodes.length) item.appendChild(actions);
        root.appendChild(item);
      }
    }

    function renderPeers(peers, rootId, discovered = false) {
      const root = $(rootId);
      clear(root);
      if (!peers.length) {
        root.appendChild(el("div", "empty", discovered ? "No LAN helpers discovered." : "No configured peers."));
        return;
      }
      for (const peer of peers) {
        const item = el("div", "peer");
        const head = el("div", "peer-head");
        head.appendChild(el("div", "title", peer.name || peer.url));
        const actions = el("div", "row");
        if (discovered) {
          const pair = el("button", "secondary", "Pair");
          pair.type = "button";
          pair.addEventListener("click", () => pairPeer(peer));
          actions.appendChild(pair);
        } else {
          const remove = el("button", "secondary", "Remove");
          remove.type = "button";
          remove.addEventListener("click", async () => {
            await api(`/peers?url=${encodeURIComponent(peer.url)}`, { method: "DELETE" });
            await refreshPeers();
          });
          actions.appendChild(remove);
        }
        head.appendChild(actions);
        item.appendChild(head);
        item.appendChild(el("div", "meta", peer.url || ""));
        if (peer.source) item.appendChild(el("div", "meta", `source: ${peer.source}`));
        root.appendChild(item);
      }
    }

    async function refreshHealth() {
      try {
        const health = await api("/health");
        $("health-dot").className = "dot online";
        $("health-text").textContent = `daemon online | ${health.jobs} jobs | ${health.download_dir}`;
      } catch (_err) {
        $("health-dot").className = "dot offline";
        $("health-text").textContent = "daemon offline";
      }
    }

    async function refreshJobs() {
      const data = await api("/downloads");
      renderJobs(Array.isArray(data.downloads) ? data.downloads : []);
    }

    async function refreshPeers() {
      const data = await api("/peers");
      renderPeers(Array.isArray(data.peers) ? data.peers : [], "peers", false);
    }

    async function discoverPeers() {
      $("discover-peers").disabled = true;
      renderPeers([], "discovered", true);
      $("discovered").firstChild.textContent = "Discovering LAN helpers...";
      try {
        const data = await api("/peers/discover?timeout_s=2");
        renderPeers(Array.isArray(data.peers) ? data.peers : [], "discovered", true);
      } catch (err) {
        clear($("discovered"));
        $("discovered").appendChild(el("div", "empty", `Discovery failed: ${err.message || err}`));
      } finally {
        $("discover-peers").disabled = false;
      }
    }

    async function pairPeer(peer) {
      const secret = window.prompt("Peer secret, blank if none:", "") || "";
      const suggested = peer.name || nameFromPath(peer.url) || "LAN helper";
      const name = window.prompt("Peer name:", suggested) || suggested;
      await api("/peers/pair", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url: peer.url, secret, name })
      });
      await refreshPeers();
      setToast(`Paired ${name}.`);
    }

    $("download-tab").addEventListener("click", () => setTab("download"));
    $("upload-tab").addEventListener("click", () => setTab("upload"));
    $("refresh-jobs").addEventListener("click", refreshJobs);
    $("refresh-peers").addEventListener("click", refreshPeers);
    $("discover-peers").addEventListener("click", discoverPeers);

    $("download-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      $("download-submit").disabled = true;
      setToast("Queueing download...");
      try {
        const job = await api("/downloads", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            url: $("download-url").value.trim(),
            output: $("download-output").value.trim() || null,
            product_model: state.model,
            force: $("download-force").checked,
            receipt: $("download-receipt").checked,
            planner: true,
            mode: "auto"
          })
        });
        $("download-url").value = "";
        setToast(`Queued download: ${nameFromPath(job.output)}.`);
        await Promise.all([refreshHealth(), refreshJobs()]);
      } catch (err) {
        setToast(`Download error: ${err.message || err}`);
      } finally {
        $("download-submit").disabled = false;
      }
    });

    $("upload-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      $("upload-submit").disabled = true;
      setToast("Queueing upload...");
      try {
        const job = await api("/uploads", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            file: $("upload-file").value.trim(),
            url: $("upload-url").value.trim(),
            mode: $("upload-mode").value,
            upload_protocol: $("upload-protocol").value,
            content_type: $("upload-content-type").value.trim() || "application/octet-stream",
            force: $("upload-force").checked,
            receipt: $("upload-receipt").checked,
            planner: true
          })
        });
        setToast(`Queued upload: ${nameFromPath(job.output)}.`);
        await Promise.all([refreshHealth(), refreshJobs()]);
      } catch (err) {
        setToast(`Upload error: ${err.message || err}`);
      } finally {
        $("upload-submit").disabled = false;
      }
    });

    $("add-peer").addEventListener("click", async () => {
      const url = $("peer-url").value.trim();
      if (!url) {
        setToast("Peer URL is required.");
        return;
      }
      try {
        await api("/peers", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            url,
            name: $("peer-name").value.trim(),
            secret: $("peer-secret").value.trim()
          })
        });
        $("peer-url").value = "";
        $("peer-name").value = "";
        $("peer-secret").value = "";
        await refreshPeers();
        setToast("Peer saved.");
      } catch (err) {
        setToast(`Peer error: ${err.message || err}`);
      }
    });

    async function boot() {
      if (!state.token) {
        state.token = (window.prompt(
          "Slipstream daemon token (see ~/.slipstream/daemon.token):",
          ""
        ) || "").trim();
        if (state.token) {
          window.sessionStorage.setItem("slipstreamDaemonToken", state.token);
        }
      }
      const modelData = await api("/models");
      state.models = modelData.models || [];
      state.model = modelData.default || "balanced";
      renderModels();
      await Promise.all([refreshHealth(), refreshJobs(), refreshPeers()]);
      renderPeers([], "discovered", true);
      setInterval(() => { refreshHealth(); refreshJobs(); }, 2500);
    }

    boot().catch((err) => setToast(`Dashboard failed: ${err.message || err}`));
  </script>
</body>
</html>"""
