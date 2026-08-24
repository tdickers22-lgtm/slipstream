const assert = require("node:assert/strict");
const test = require("node:test");

const {
  DEFAULT_SETTINGS,
  canIntercept,
  chromeCall,
  daemonBase,
  downloadRequest,
  runHandoffTransaction
} = require("./service_worker.js");

test("daemon URL cannot exfiltrate the local bearer token", () => {
  assert.equal(
    daemonBase({ daemonUrl: "http://localhost:8765/" }),
    "http://localhost:8765"
  );
  for (const daemonUrl of [
    "https://127.0.0.1:8765",
    "http://127.0.0.1.evil.test:8765",
    "http://user@127.0.0.1:8765",
    "http://127.0.0.1:8765/path",
    "http://127.0.0.1:8765?token=leak"
  ]) {
    assert.throws(() => daemonBase({ daemonUrl }), /loopback HTTP/);
  }
});

test("new installs are opt-in and use the balanced model", () => {
  assert.equal(DEFAULT_SETTINGS.enabled, false);
  assert.equal(DEFAULT_SETTINGS.productModel, "balanced");
  assert.equal(canIntercept({ url: "https://example.test/file" }, DEFAULT_SETTINGS), false);
});

test("download request uses the final URL and balanced model", () => {
  const request = downloadRequest(
    {
      url: "https://example.test/redirect",
      finalUrl: "https://cdn.example.test/file.bin",
      filename: "/tmp/file.bin"
    },
    { ...DEFAULT_SETTINGS, enabled: true }
  );
  assert.equal(request.url, "https://cdn.example.test/file.bin");
  assert.equal(request.output, "/tmp/file.bin");
  assert.equal(request.product_model, "balanced");
});

test("handoff commits only after native cancellation succeeds", async () => {
  const calls = [];
  const result = await runHandoffTransaction({
    prepare: async () => {
      calls.push("prepare");
      return { id: "reservation-1" };
    },
    cancelNative: async () => calls.push("cancel-native"),
    commit: async (reservation) => {
      calls.push(`commit:${reservation.id}`);
      return { id: reservation.id, status: "running" };
    },
    abort: async () => calls.push("abort")
  });

  assert.deepEqual(calls, ["prepare", "cancel-native", "commit:reservation-1"]);
  assert.equal(result.status, "running");
});

test("failed native cancellation aborts the reservation and never commits", async () => {
  const calls = [];
  await assert.rejects(
    runHandoffTransaction({
      prepare: async () => {
        calls.push("prepare");
        return { id: "reservation-2" };
      },
      cancelNative: async () => {
        calls.push("cancel-native");
        throw new Error("browser refused cancellation");
      },
      commit: async () => calls.push("commit"),
      abort: async (reservation) => calls.push(`abort:${reservation.id}`)
    }),
    /browser refused cancellation/
  );
  assert.deepEqual(calls, ["prepare", "cancel-native", "abort:reservation-2"]);
});

test("commit failure is marked as occurring after native cancellation", async () => {
  let failure;
  try {
    await runHandoffTransaction({
      prepare: async () => ({ id: "reservation-3" }),
      cancelNative: async () => {},
      commit: async () => {
        throw new Error("daemon went away during commit");
      },
      abort: async () => {}
    });
  } catch (error) {
    failure = error;
  }
  assert.match(failure.message, /daemon went away/);
  assert.equal(failure.nativeCancelled, true);
});

test("chrome callback errors reject instead of being silently ignored", async () => {
  global.chrome = { runtime: { lastError: { message: "download not cancellable" } } };
  try {
    await assert.rejects(
      chromeCall((callback) => callback(undefined)),
      /download not cancellable/
    );
  } finally {
    delete global.chrome;
  }
});
