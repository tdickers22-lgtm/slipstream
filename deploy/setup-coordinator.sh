#!/usr/bin/env bash
# Install Slipstream coordinator on a fresh Ubuntu/Debian VPS.
# Before running, prepare /etc/slipstream/helpers.json with your helper URLs.
#
# Usage (on the VPS):
#   sudo -E bash deploy/setup-coordinator.sh

set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "error: run this as root (sudo -E bash $0)" >&2
    exit 1
fi

PORT="${PORT:-8000}"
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

mkdir -p /etc/slipstream
if [[ ! -f /etc/slipstream/helpers.json ]]; then
    cat >/etc/slipstream/helpers.json <<'EOF'
[]
EOF
    echo "wrote empty /etc/slipstream/helpers.json -- edit it before starting!"
fi
chown -R slipstream:slipstream /etc/slipstream

install -o root -g root -m 644 /dev/stdin /etc/slipstream-coordinator.env <<EOF
SLIPSTREAM_HELPERS=/etc/slipstream/helpers.json
PORT=${PORT}
EOF

cat >/etc/systemd/system/slipstream-coordinator.service <<EOF
[Unit]
Description=Slipstream Coordinator
After=network-online.target
Wants=network-online.target

[Service]
User=slipstream
EnvironmentFile=/etc/slipstream-coordinator.env
ExecStart=/home/slipstream/venv/bin/slipstream-coordinator
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now slipstream-coordinator

echo
echo "slipstream coordinator installed and running on port ${PORT}"
echo "edit /etc/slipstream/helpers.json to add helpers, then: systemctl restart slipstream-coordinator"
