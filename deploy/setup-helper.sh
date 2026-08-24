#!/usr/bin/env bash
# Install a Slipstream helper on a fresh Ubuntu/Debian host.
#
# Required:
#   SLIPSTREAM_SECRET=<at-least-32-character URL-safe token>
#   SLIPSTREAM_REF=<full reviewed commit SHA or published release tag>
#
# Optional:
#   SLIPSTREAM_REPO=https://github.com/tdickers22-lgtm/slipstream.git
#   PORT=8001                         # loopback port behind your TLS proxy
#
# Run from a trusted checkout:
#   sudo -E env SLIPSTREAM_SECRET="$TOKEN" SLIPSTREAM_REF="$COMMIT" \
#       bash deploy/setup-helper.sh

set -euo pipefail
umask 077

die() {
    printf 'error: %s\n' "$*" >&2
    exit 1
}

[[ ${EUID} -eq 0 ]] || die "run as root (sudo -E bash deploy/setup-helper.sh)"

SECRET="${SLIPSTREAM_SECRET:-}"
PORT="${PORT:-8001}"
REPO="${SLIPSTREAM_REPO:-https://github.com/tdickers22-lgtm/slipstream.git}"
REF="${SLIPSTREAM_REF:-}"
RELAY_KEY="${SLIPSTREAM_RELAY_X25519_PRIVATE_KEY:-}"
INSTALL_ROOT="/opt/slipstream-helper"
SOURCE_DIR="${INSTALL_ROOT}/src"
VENV_DIR="${INSTALL_ROOT}/venv"

[[ ${SECRET} =~ ^[A-Za-z0-9_-]{32,256}$ ]] || \
    die "SLIPSTREAM_SECRET must be a 32-256 character URL-safe token"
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

if ! id -u slipstream-helper >/dev/null 2>&1; then
    useradd --system --home-dir /var/lib/slipstream-helper \
        --create-home --shell /usr/sbin/nologin slipstream-helper
fi

install -d -o root -g root -m 0755 "${INSTALL_ROOT}"
if [[ -d ${SOURCE_DIR}/.git ]]; then
    [[ "$(git -C "${SOURCE_DIR}" remote get-url origin)" == "${REPO}" ]] || \
        die "${SOURCE_DIR} exists with a different git origin"
else
    [[ ! -e ${SOURCE_DIR} ]] || die "${SOURCE_DIR} exists but is not a git checkout"
    git clone --no-checkout --filter=blob:none "${REPO}" "${SOURCE_DIR}"
fi

# Fetch exactly the requested release/commit and install from that detached tree.
# A commit SHA is immutable; a signed release tag is the friendlier operator choice.
git -C "${SOURCE_DIR}" fetch --force --depth=1 origin "${REF}"
git -C "${SOURCE_DIR}" checkout --detach --force FETCH_HEAD
git -C "${SOURCE_DIR}" clean -ffdqx

if [[ ! -x ${VENV_DIR}/bin/python ]]; then
    python3 -m venv "${VENV_DIR}"
fi
"${VENV_DIR}/bin/python" -m pip install --disable-pip-version-check \
    --upgrade "${SOURCE_DIR}[relay]"

if [[ -z ${RELAY_KEY} ]]; then
    RELAY_KEY="$(python3 -c 'import base64, secrets; print(base64.b64encode(secrets.token_bytes(32)).decode("ascii"))')"
fi
python3 -c 'import base64, sys
try:
    value = base64.b64decode(sys.stdin.read().strip(), validate=True)
except Exception:
    raise SystemExit(1)
raise SystemExit(0 if len(value) == 32 else 1)' <<<"${RELAY_KEY}" || \
    die "SLIPSTREAM_RELAY_X25519_PRIVATE_KEY must be base64 for exactly 32 bytes"

install -d -o root -g root -m 0755 /etc/slipstream
install -o root -g root -m 0600 /dev/stdin /etc/slipstream/helper.env <<EOF
SLIPSTREAM_SECRET=${SECRET}
SLIPSTREAM_RELAY_X25519_PRIVATE_KEY=${RELAY_KEY}
SLIPSTREAM_CACHE_DIR=/var/cache/slipstream-helper
SLIPSTREAM_ALLOW_PRIVATE_TARGETS=0
HOST=127.0.0.1
PORT=${PORT}
EOF

install -o root -g root -m 0644 /dev/stdin \
    /etc/systemd/system/slipstream-helper.service <<EOF
[Unit]
Description=Slipstream helper
Documentation=https://github.com/tdickers22-lgtm/slipstream
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=slipstream-helper
Group=slipstream-helper
EnvironmentFile=/etc/slipstream/helper.env
ExecStart=${VENV_DIR}/bin/slipstream-helper
Restart=on-failure
RestartSec=3s
TimeoutStopSec=30s
UMask=0077
CacheDirectory=slipstream-helper
CacheDirectoryMode=0700
StateDirectory=slipstream-helper
StateDirectoryMode=0700
WorkingDirectory=/var/lib/slipstream-helper

# Service sandbox: outbound HTTP(S), DNS, and its private cache/state are all it needs.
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
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
RestrictRealtime=true
RestrictNamespaces=true
RestrictSUIDSGID=true
RemoveIPC=true
LockPersonality=true
CapabilityBoundingSet=
AmbientCapabilities=
SystemCallArchitectures=native
LimitNOFILE=8192

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable slipstream-helper
systemctl restart slipstream-helper

printf '\nSlipstream helper installed from %s at %s.\n' "${REF}" \
    "$(git -C "${SOURCE_DIR}" rev-parse --short=12 HEAD)"
printf 'It is listening only on http://127.0.0.1:%s. Put that address behind an authenticated HTTPS reverse proxy.\n' "${PORT}"
printf 'Local health check: curl --fail http://127.0.0.1:%s/health\n' "${PORT}"
