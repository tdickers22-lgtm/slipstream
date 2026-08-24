# Slipstream Browser Hook

This unpacked Chromium/Brave extension is the click-to-Slipstream bridge.
When enabled, it hands ordinary HTTP(S) browser downloads to the local
`slipstream-daemon` running on `127.0.0.1:8765`.

The hook is off by default. When enabled, it asks the daemon to preflight the
source and reserve the output first. It only commits a Slipstream job after the
browser confirms cancellation of its native transfer. If preflight,
reservation, or native cancellation fails, no Slipstream transfer starts and
the browser download is left alone. The extension monitors committed jobs and
shows a browser notification if the daemon reports a failure.

Run the daemon first:

```bash
# Run from the repository root until v0.3.0 is published. The release
# distribution name is slipstream-transfer.
python -m pip install -e .
slipstream-daemon
```

Then load this folder as an unpacked extension in `chrome://extensions` or
`brave://extensions`. Click the extension icon to toggle the hook, pick the
download product model, test daemon reachability, change the local daemon URL,
and paste the token from `~/.slipstream/daemon.token` before enabling it. New
installs default to the privacy-conscious **Balanced Auto** model. The
dashboard button passes that token in a URL fragment (which is not sent in the
HTTP request), and the dashboard keeps it only for the browser-tab session.
The extension has localhost permissions without pinning port `8765`, so custom
`SLIPSTREAM_DAEMON_PORT` values still work.

The daemon writes files to `~/Downloads` by default. Override that with:

```bash
export SLIPSTREAM_DOWNLOAD_DIR=/path/to/downloads
```
