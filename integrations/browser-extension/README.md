# Slipstream Browser Hook

This unpacked Chromium/Brave extension is the click-to-Slipstream bridge.
When enabled, it hands ordinary HTTP(S) browser downloads to the local
`slipstream-daemon` running on `127.0.0.1:8765`.

The hook posts to the daemon first and only cancels the browser's native
download after Slipstream accepts the job. If the daemon is offline or rejects
the URL, the browser download is left alone.

Run the daemon first:

```bash
slipstream-daemon
```

Then load this folder as an unpacked extension in `chrome://extensions` or
`brave://extensions`. Click the extension icon to toggle the hook, pick the
download product model, test daemon reachability, change the local daemon URL,
or open the dashboard. The extension has localhost permissions without pinning
port `8765`, so custom `SLIPSTREAM_DAEMON_PORT` values still work.

The daemon writes files to `~/Downloads` by default. Override that with:

```bash
export SLIPSTREAM_DOWNLOAD_DIR=/path/to/downloads
```
