# Slipstream Browser Hook

This unpacked Chromium/Brave extension is the first click-to-Slipstream bridge.
When enabled, it cancels ordinary HTTP(S) browser downloads and hands the URL to
the local `slipstream-daemon` running on `127.0.0.1:8765`.

Run the daemon first:

```bash
slipstream-daemon
```

Then load this folder as an unpacked extension in `chrome://extensions` or
`brave://extensions`. Click the extension icon to toggle the hook on or off.

The daemon writes files to `~/Downloads` by default. Override that with:

```bash
export SLIPSTREAM_DOWNLOAD_DIR=/path/to/downloads
```
