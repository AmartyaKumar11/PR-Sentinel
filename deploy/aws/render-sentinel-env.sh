#!/usr/bin/env bash
# Writes /etc/pr-sentinel/env (Sentinel) and /etc/pr-sentinel/ngrok.env (ngrok) from SSM, mode 0600.
# Runs as root from ExecStartPre=+ . Fails loudly and names every missing parameter. Never prints a value.
set -euo pipefail

PREFIX="${SENTINEL_SSM_PREFIX:-/treefleet}"
PREFIX="${PREFIX%/}"
OUT_DIR="${SENTINEL_ENV_DIR:-/etc/pr-sentinel}"
DB_PATH="${SENTINEL_DB_PATH:-/var/lib/pr-sentinel/sentinel.db}"
PUBLIC_URL="${SENTINEL_PUBLIC_URL:-https://harpist-parachute-ream.ngrok-free.dev}"

# SSM parameter name -> environment variable. Format: PARAM:ENVVAR[:optional]
MAP=(
  "GH_TOKEN:GITHUB_TOKEN"
  "CURSOR_API_KEY:CURSOR_API_KEY"
  "DEEPSEEK_API_KEY:DEEPSEEK_API_KEY"
  "GITHUB_WEBHOOK_SECRET:GITHUB_WEBHOOK_SECRET"
  "DISCORD_BOT_TOKEN:DISCORD_BOT_TOKEN"
  "DISCORD_CHANNEL_ID:DISCORD_CHANNEL_ID"
  "DISCORD_OWNER_ID:DISCORD_OWNER_ID"
  "DISCORD_GUILD_ID:DISCORD_GUILD_ID:optional"
  "TYPESAFE_API_KEY:TYPESAFE_API_KEY"
  "NGROK_AUTHTOKEN:NGROK_AUTHTOKEN"
)

if [ -z "${AWS_REGION:-}" ] && [ -z "${AWS_DEFAULT_REGION:-}" ]; then
  # IMDSv2. No credentials involved.
  imds_token="$(curl -fsS -m 3 -X PUT http://169.254.169.254/latest/api/token \
    -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' 2>/dev/null || true)"
  if [ -n "$imds_token" ]; then
    AWS_REGION="$(curl -fsS -m 3 -H "X-aws-ec2-metadata-token: $imds_token" \
      http://169.254.169.254/latest/meta-data/placement/region 2>/dev/null || true)"
    export AWS_REGION
  fi
fi
if [ -z "${AWS_REGION:-}" ] && [ -z "${AWS_DEFAULT_REGION:-}" ]; then
  echo "render-sentinel-env: no AWS region (set AWS_REGION, or run on EC2 with IMDS)" >&2
  exit 1
fi
command -v aws >/dev/null || { echo "render-sentinel-env: aws CLI not found" >&2; exit 1; }

umask 077
mkdir -p "$OUT_DIR"
chmod 0700 "$OUT_DIR"
tmp_main="$(mktemp "$OUT_DIR/.env.XXXXXX")"
tmp_ngrok="$(mktemp "$OUT_DIR/.ngrok.env.XXXXXX")"
trap 'rm -f "$tmp_main" "$tmp_ngrok"' EXIT

missing=()
for entry in "${MAP[@]}"; do
  IFS=: read -r param var flag <<<"$entry"
  if ! value="$(aws ssm get-parameter --name "$PREFIX/$param" --with-decryption \
        --query Parameter.Value --output text 2>/dev/null)"; then
    [ "$flag" = "optional" ] || missing+=("$PREFIX/$param")
    continue
  fi
  if [ -z "$value" ] || [ "$value" = "None" ]; then
    [ "$flag" = "optional" ] || missing+=("$PREFIX/$param (empty)")
    continue
  fi
  case "$value" in
    *$'\n'*|*$'\r'*|\"*|\'*|\ *) echo "render-sentinel-env: $PREFIX/$param has a newline, a leading quote or a leading space; refusing" >&2; exit 1 ;;
  esac
  if [ "$var" = "NGROK_AUTHTOKEN" ]; then
    printf '%s=%s\n' "$var" "$value" >>"$tmp_ngrok"
  else
    printf '%s=%s\n' "$var" "$value" >>"$tmp_main"
  fi
done

if [ "${#missing[@]}" -gt 0 ]; then
  echo "render-sentinel-env: missing SSM parameters:" >&2
  printf '  %s\n' "${missing[@]}" >&2
  exit 1
fi

# Fixed settings. ALLOW_INSECURE_DEV is deliberately never written.
cat >>"$tmp_main" <<EOF
AUTOPILOT_ANALYZE=true
AUTOPILOT_APPROVE_FIX=false
MAX_CONCURRENT_REVIEWS=2
PR_SENTINEL_BACKEND=cursor
SENTINEL_PUBLIC_URL=$PUBLIC_URL
DATABASE_PATH=$DB_PATH
LOG_LEVEL=info
EOF

if grep -q '^ALLOW_INSECURE_DEV=' "$tmp_main"; then
  echo "render-sentinel-env: ALLOW_INSECURE_DEV must not be set" >&2
  exit 1
fi

chmod 0600 "$tmp_main" "$tmp_ngrok"
mv -f "$tmp_main" "$OUT_DIR/env"
mv -f "$tmp_ngrok" "$OUT_DIR/ngrok.env"
trap - EXIT
echo "render-sentinel-env: wrote $OUT_DIR/env and $OUT_DIR/ngrok.env (0600) from $PREFIX/"
