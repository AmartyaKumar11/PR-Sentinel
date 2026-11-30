#!/usr/bin/env bash
# PR Sentinel bootstrap for Ubuntu 24.04 amd64 (python3.12 and uv already installed). Run as root, e.g. via SSM.
# Idempotent. Installs and enables everything, starts nothing.
#   SENTINEL_REPO_REF=<branch|tag|sha>  (default feat/treefleet-autopilot)
set -euo pipefail

REPO_URL="https://github.com/AmartyaKumar11/PR-Sentinel.git"
REF="${SENTINEL_REPO_REF:-feat/treefleet-autopilot}"
APP_DIR=/opt/pr-sentinel
DATA_DIR=/var/lib/pr-sentinel
ETC_DIR=/etc/pr-sentinel
USER_NAME=pr-sentinel

# ngrok, pinned. SHA256 from the signed apt metadata (https://ngrok-agent.s3.amazonaws.com/dists/buster/main/binary-amd64/Packages)
# and re-checked against the downloaded file. Minimum supported version is 3.30.0.
NGROK_VERSION=3.39.13
NGROK_DEB_URL="https://ngrok-agent.s3.amazonaws.com/pool/main/n/ngrok/ngrok_${NGROK_VERSION}-0_amd64.deb"
NGROK_DEB_SHA256=7b8d56ff9eff875b4b5668e29c1d5c1a3be948991884bfa98d8c4f1c958dd9e0

[ "$(id -u)" -eq 0 ] || { echo "run as root" >&2; exit 1; }
export DEBIAN_FRONTEND=noninteractive

step() { printf '\n== %s\n' "$*"; }

step "service user and directories"
id -u "$USER_NAME" >/dev/null 2>&1 || useradd --system --home-dir "$DATA_DIR" --shell /usr/sbin/nologin "$USER_NAME"
install -d -m 0750 -o "$USER_NAME" -g "$USER_NAME" "$DATA_DIR"   # SQLite DB (DATABASE_PATH is set to this by render-sentinel-env.sh)
install -d -m 0700 "$ETC_DIR"

step "packages"
apt-get update -qq
apt-get install -y -qq git curl ca-certificates nginx >/dev/null
if ! command -v aws >/dev/null; then
  command -v snap >/dev/null || { echo "aws CLI is missing and snap is unavailable; install the AWS CLI v2 and rerun" >&2; exit 1; }
  snap install aws-cli --classic
fi
UV="$(command -v uv || true)"
for c in /usr/local/bin/uv /root/.local/bin/uv /home/ubuntu/.local/bin/uv /home/ssm-user/.local/bin/uv; do
  [ -n "$UV" ] || { [ -x "$c" ] && UV="$c"; }
done
[ -n "$UV" ] || { echo "uv not found (tried PATH and common install dirs)" >&2; exit 1; }
command -v python3.12 >/dev/null || { echo "python3.12 not found" >&2; exit 1; }

step "code: $REPO_URL @ $REF (shallow)"
if [ -d "$APP_DIR/.git" ]; then
  PREV="$(git -C "$APP_DIR" rev-parse HEAD 2>/dev/null || echo none)"
  git -C "$APP_DIR" fetch --depth 1 origin "$REF"
  git -C "$APP_DIR" checkout -q --force FETCH_HEAD
else
  PREV=none
  git clone -q --depth 1 --branch "$REF" "$REPO_URL" "$APP_DIR" 2>/dev/null || {
    # A commit sha cannot be passed to --branch. Fetch it by hand.
    rm -rf "$APP_DIR"; git init -q "$APP_DIR"
    git -C "$APP_DIR" remote add origin "$REPO_URL"
    git -C "$APP_DIR" fetch --depth 1 origin "$REF"
    git -C "$APP_DIR" checkout -q --force FETCH_HEAD
  }
fi
NEW="$(git -C "$APP_DIR" rev-parse HEAD)"
echo "previous=$PREV new=$NEW"
printf '%s\n' "$PREV" >"$DATA_DIR/previous-commit"; chown "$USER_NAME:$USER_NAME" "$DATA_DIR/previous-commit"

step "python venv and requirements (wheels only: nothing here needs a compiler on 3.12 x86_64)"
"$UV" venv --python 3.12 --allow-existing "$APP_DIR/.venv"
"$UV" pip install --python "$APP_DIR/.venv/bin/python" --only-binary :all: -r "$APP_DIR/backend/requirements.txt"
"$APP_DIR/.venv/bin/python" -c "import fastapi, uvicorn, discord, tree_sitter, typesafe_sdk; print('imports ok')"

step "ngrok $NGROK_VERSION (checksum verified)"
if ! ngrok version 2>/dev/null | grep -q "ngrok version $NGROK_VERSION"; then
  tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
  curl -fsSL -o "$tmp/ngrok.deb" "$NGROK_DEB_URL"
  echo "$NGROK_DEB_SHA256  $tmp/ngrok.deb" | sha256sum -c -
  dpkg -i "$tmp/ngrok.deb"
fi
found="$(command -v ngrok)"
[ "$found" = /usr/local/bin/ngrok ] || ln -sf "$found" /usr/local/bin/ngrok
ngrok version

step "nginx site (127.0.0.1:8080)"
install -m 0644 "$APP_DIR/deploy/aws/nginx-sentinel.conf" /etc/nginx/sites-available/pr-sentinel
ln -sf /etc/nginx/sites-available/pr-sentinel /etc/nginx/sites-enabled/pr-sentinel
rm -f /etc/nginx/sites-enabled/default
nginx -t

step "systemd units (enabled, not started)"
chmod 0755 "$APP_DIR"/deploy/aws/*.sh
install -m 0644 "$APP_DIR/deploy/aws/pr-sentinel.service" /etc/systemd/system/pr-sentinel.service
install -m 0644 "$APP_DIR/deploy/aws/pr-sentinel-tunnel.service" /etc/systemd/system/pr-sentinel-tunnel.service
systemctl daemon-reload
systemctl stop nginx 2>/dev/null || true     # the package starts it with its default site; leave it stopped
systemctl enable nginx pr-sentinel.service pr-sentinel-tunnel.service

echo
echo "bootstrap done at $NEW. Nothing is started. Next: put the SSM parameters, then see README-sentinel.md."
