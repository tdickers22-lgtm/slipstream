#!/usr/bin/env bash
# Install a Slipstream coordinator on a fresh Ubuntu/Debian host.
#
# Required:
#   SLIPSTREAM_COORDINATOR_TOKEN=<at-least-32-character URL-safe token>
#   SLIPSTREAM_REF=<full reviewed commit SHA or published release tag>
#
# Optional:
#   SLIPSTREAM_REPO=https://github.com/tdickers22-lgtm/slipstream.git
#   PORT=8000                         # loopback port behind your TLS proxy
#
# Run from a trusted checkout:
#   sudo -E env SLIPSTREAM_COORDINATOR_TOKEN="$TOKEN" \
#       SLIPSTREAM_REF="$COMMIT" bash deploy/setup-coordinator.sh

set -euo pipefail
umask 077

die() {
    printf 'error: %s\n' "$*" >&2
    exit 1
}

[[ ${EUID} -eq 0 ]] || die "run as root (sudo -E bash deploy/setup-coordinator.sh)"

TOKEN="${SLIPSTREAM_COORDINATOR_TOKEN:-}"
PORT="${PORT:-8000}"
REPO="${SLIPSTREAM_REPO:-https://github.com/tdickers22-lgtm/slipstream.git}"
REF="${SLIPSTREAM_REF:-}"
INSTALL_ROOT="/opt/slipstream-coordinator"
SOURCE_DIR="${INSTALL_ROOT}/src"
VENV_DIR="${INSTALL_ROOT}/venv"

[[ ${TOKEN} =~ ^[A-Za-z0-9_-]{32,256}$ ]] || \
    die "SLIPSTREAM_COORDINATOR_TOKEN must be a 32-256 character URL-safe token"
[[ -n ${REF} ]] || \
    die "SLIPSTREAM_REF is required; use a full reviewed commit SHA or published release tag"
[[ ${PORT} =~ ^[0-9]{1,5}$ ]] || die "PORT must be an integer from 1 to 65535"
PORT="$((10#${PORT}))"
((PORT >= 1 && PORT <= 65535)) || die "PORT must be an integer from 1 to 65535"
[[ ${REPO} =~ ^https://[^[:space:]]+$ ]] || \
    die "SLIPSTREAM_REPO must be an HTTPS URL without whitespace"
[[ ${REF} =~ ^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$ ]] || \
    die "SLIPSTREAM_REF must be a published release tag or commit without shell metacharacters"
if [[ ${REF} == "main" || ${REF} == "master" ]]; then
    printf 'warning: SLIPSTREAM_REF=%s is mutable and suitable only for development\n' "${REF}" >&2
fi

apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    ca-certificates git python3 python3-venv

if ! id -u slipstream-coordinator >/dev/null 2>&1; then
    useradd --system --home-dir /var/lib/slipstream-coordinator \
        --create-home --shell /usr/sbin/nologin slipstream-coordinator
fi

install -d -o root -g root -m 0755 "${INSTALL_ROOT}"
if [[ -d ${SOURCE_DIR}/.git ]]; then
    [[ "$(git -C "${SOURCE_DIR}" remote get-url origin)" == "${REPO}" ]] || \
        die "${SOURCE_DIR} exists with a different git origin"
else
    [[ ! -e ${SOURCE_DIR} ]] || die "${SOURCE_DIR} exists but is not a git checkout"
    git clone --no-checkout --filter=blob:none "${REPO}" "${SOURCE_DIR}"
fi

git -C "${SOURCE_DIR}" fetch --force --depth=1 origin "${REF}"
git -C "${SOURCE_DIR}" checkout --detach --force FETCH_HEAD
git -C "${SOURCE_DIR}" clean -ffdqx

if [[ ! -x ${VENV_DIR}/bin/python ]]; then
    python3 -m venv "${VENV_DIR}"
fi
"${VENV_DIR}/bin/python" -m pip install --disable-pip-version-check \
    --upgrade "${SOURCE_DIR}"

install -d -o root -g slipstream-coordinator -m 0750 /etc/slipstream
if [[ ! -f /etc/slipstream/helpers.json ]]; then
    install -o root -g slipstream-coordinator -m 0640 /dev/stdin \
        /etc/slipstream/helpers.json <<'EOF'
[]
EOF
fi
chown root:slipstream-coordinator /etc/slipstream/helpers.json
chmod 0640 /etc/slipstream/helpers.json

install -o root -g root -m 0600 /dev/stdin /etc/slipstream/coordinator.env <<EOF
SLIPSTREAM_COORDINATOR_TOKEN=${TOKEN}
SLIPSTREAM_HELPERS=/etc/slipstream/helpers.json
SLIPSTREAM_HELPER_METADATA=/var/lib/slipstream-coordinator/helper-metadata.json
HOST=127.0.0.1
PORT=${PORT}
EOF

install -o root -g root -m 0644 /dev/stdin \
    /etc/systemd/system/slipstream-coordinator.service <<EOF
[Unit]
Description=Slipstream coordinator
Documentation=https://github.com/tdickers22-lgtm/slipstream
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=slipstream-coordinator
Group=slipstream-coordinator
EnvironmentFile=/etc/slipstream/coordinator.env
ExecStart=${VENV_DIR}/bin/slipstream-coordinator
Restart=on-failure
RestartSec=3s
TimeoutStopSec=30s
UMask=0077
StateDirectory=slipstream-coordinator
StateDirectoryMode=0700
WorkingDirectory=/var/lib/slipstream-coordinator

NoNewPrivileges=true
PrivateDevices=true
PrivateTmp=true
ProtectClock=true
ProtectControlGroups=true
ProtectHome=true
ProtectHostname=true
ProtectKernelLogs=true
ProtectKernelModules=true
ProtectKernelTunables=true
ProtectSystem=strict
ReadOnlyPaths=/etc/slipstream/helpers.json
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
RestrictRealtime=true
RestrictNamespaces=true
RestrictSUIDSGID=true
RemoveIPC=true
LockPersonality=true
CapabilityBoundingSet=
AmbientCapabilities=
SystemCallArchitectures=native
LimitNOFILE=4096

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable slipstream-coordinator
systemctl restart slipstream-coordinator

printf '\nSlipstream coordinator installed from %s at %s.\n' "${REF}" \
    "$(git -C "${SOURCE_DIR}" rev-parse --short=12 HEAD)"
printf 'Edit /etc/slipstream/helpers.json, validate it, then restart the service.\n'
printf 'It is listening only on http://127.0.0.1:%s for your HTTPS reverse proxy.\n' "${PORT}"
printf 'Local health check: curl --fail http://127.0.0.1:%s/health\n' "${PORT}"
