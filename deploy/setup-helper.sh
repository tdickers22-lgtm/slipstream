#!/usr/bin/env bash
# Install Slipstream helper on a fresh Ubuntu/Debian VPS.
# Usage (on the VPS):
#   export SLIPSTREAM_SECRET="your-shared-secret"
#   curl -sL https://raw.githubusercontent.com/tdickers22-lgtm/slipstream/main/deploy/setup-helper.sh | bash
#
# Or: clone the repo and run `sudo -E bash deploy/setup-helper.sh`.

set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "error: run this as root (sudo -E bash $0)" >&2
    exit 1
fi

SECRET="${SLIPSTREAM_SECRET:-}"
PORT="${PORT:-8001}"
REPO="${SLIPSTREAM_REPO:-https://github.com/tdickers22-lgtm/slipstream}"

apt-get update
apt-get install -y python3 python3-venv python3-pip git

id -u slipstream &>/dev/null || useradd -r -m -s /bin/bash slipstream

sudo -u slipstream bash <<EOF
set -euo pipefail
cd ~
if [[ ! -d venv ]]; then
    python3 -m venv venv
fi
. venv/bin/activate
pip install --upgrade pip
pip install "slipstream @ git+${REPO}"
EOF

install -o root -g root -m 600 /dev/stdin /etc/slipstream-helper.env <<EOF
SLIPSTREAM_SECRET=${SECRET}
PORT=${PORT}
EOF

cat >/etc/systemd/system/slipstream-helper.service <<EOF
[Unit]
Description=Slipstream Helper
After=network-online.target
Wants=network-online.target

[Service]
User=slipstream
EnvironmentFile=/etc/slipstream-helper.env
ExecStart=/home/slipstream/venv/bin/slipstream-helper
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now slipstream-helper

echo
echo "slipstream helper installed and running on port ${PORT}"
echo "health check: curl http://localhost:${PORT}/health"
