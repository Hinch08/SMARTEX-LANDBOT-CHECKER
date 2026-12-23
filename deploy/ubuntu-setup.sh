#!/usr/bin/env bash
#
# Smartex land-audit — Ubuntu 24.04 server bootstrap (Oracle Cloud VM).
#
# Run it ON the VM, from the repo checkout:
#
#     sudo ./deploy/ubuntu-setup.sh
#
# With a domain whose A record already points at this VM:
#
#     sudo DOMAIN=landbot.example.com CERT_EMAIL=you@example.com ./deploy/ubuntu-setup.sh
#
# Idempotent — safe to re-run. It never overwrites an existing /srv/smartex/.env,
# and it never rotates the database password on a re-run.
#
# Options (env vars):
#   DOMAIN          public hostname (enables certbot / HTTPS)
#   CERT_EMAIL      Let's Encrypt registration email (required with DOMAIN)
#   SKIP_PLAYWRIGHT=1   skip the ~500 MB Chromium install (cause-list scraper
#                       will not work until you run it manually)

set -euo pipefail

APP_DIR=/srv/smartex
APP_USER=smartex
DB_NAME=smartex_land_audit
DB_USER=smartex
LISTEN_PORT=8000

DOMAIN="${DOMAIN:-}"
CERT_EMAIL="${CERT_EMAIL:-}"
SKIP_PLAYWRIGHT="${SKIP_PLAYWRIGHT:-0}"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

log()  { printf '\n\033[1m=== %s\033[0m\n' "$*"; }
die()  { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "run me with sudo:  sudo $0"
[[ -f "$REPO_DIR/schema.sql" && -f "$REPO_DIR/requirements.txt" ]] \
  || die "$REPO_DIR does not look like the smartex repo (schema.sql missing)"

# --------------------------------------------------------------------------
log "1/8  packages + timezone"
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y --no-install-recommends \
  python3 python3-venv python3-pip build-essential \
  postgresql postgresql-contrib \
  nginx certbot python3-certbot-nginx \
  curl git rsync openssl tzdata ca-certificates
# The box's timezone is deliberately left alone (shared host, other services
# and crontabs already running on Etc/UTC) — /etc/cron.d/smartex uses UTC.

# --------------------------------------------------------------------------
log "2/8  4 GB swapfile (the Always Free micro shape ships with 1 GB RAM)"
if ! swapon --show | grep -q .; then
  fallocate -l 4G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=4096
  chmod 600 /swapfile
  mkswap /swapfile >/dev/null
  swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
  grep -q '^vm.swappiness' /etc/sysctl.conf || echo 'vm.swappiness=10' >> /etc/sysctl.conf
  sysctl -w vm.swappiness=10 >/dev/null
fi

# --------------------------------------------------------------------------
log "3/8  app code -> $APP_DIR"
id -u "$APP_USER" >/dev/null 2>&1 || useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin "$APP_USER"
mkdir -p "$APP_DIR" /var/log/smartex

if [[ "$REPO_DIR" != "$APP_DIR" ]]; then
  rsync -a \
    --exclude '.git' --exclude '.venv' --exclude '__pycache__' \
    --exclude '.env' --exclude '*.pdf' --exclude 'artifacts/' \
    "$REPO_DIR"/ "$APP_DIR"/
fi

# A Windows checkout carries CRLF; systemd's EnvironmentFile and psql choke on it.
find "$APP_DIR" -type f \( -name '.env*' -o -name '*.sql' -o -name '*.sh' -o -name '*.txt' \) \
  -exec sed -i 's/\r$//' {} +

# --------------------------------------------------------------------------
log "4/8  python venv + requirements"
if [[ ! -d "$APP_DIR/.venv" ]]; then
  python3 -m venv "$APP_DIR/.venv"
fi
"$APP_DIR/.venv/bin/pip" install --quiet --upgrade pip wheel
"$APP_DIR/.venv/bin/pip" install --quiet -r "$APP_DIR/requirements.txt"

if [[ "$SKIP_PLAYWRIGHT" != "1" ]]; then
  log "      playwright: system deps"
  "$APP_DIR/.venv/bin/playwright" install-deps chromium
  log "      playwright: chromium -> $APP_DIR/.cache/ms-playwright"
  # /srv/smartex is still root-owned at this point (the chown happens in step 7),
  # so hand the browser cache to the app user BEFORE the install runs as smartex.
  mkdir -p "$APP_DIR/.cache"
  chown -R "$APP_USER:$APP_USER" "$APP_DIR/.cache"
  sudo -u "$APP_USER" PLAYWRIGHT_BROWSERS_PATH="$APP_DIR/.cache/ms-playwright" \
    "$APP_DIR/.venv/bin/playwright" install chromium
fi

# --------------------------------------------------------------------------
log "5/8  postgresql"
systemctl enable --now postgresql >/dev/null

# password: reuse the one already in .env on a re-run, generate on first run
if [[ -f "$APP_DIR/.env" ]] && grep -qE '^DATABASE_URL=' "$APP_DIR/.env"; then
  DB_PASS="$(sed -nE 's#^DATABASE_URL=.*://[^:]+:([^@]+)@.*#\1#p' "$APP_DIR/.env" | tail -1)"
fi
DB_PASS="${DB_PASS:-$(openssl rand -hex 16)}"

sudo -u postgres psql -tAc "SELECT 1 FROM pg_roles WHERE rolname='$DB_USER'" | grep -q 1 \
  || sudo -u postgres psql -qc "CREATE ROLE $DB_USER LOGIN PASSWORD '$DB_PASS'"
sudo -u postgres psql -tAc "SELECT 1 FROM pg_database WHERE datname='$DB_NAME'" | grep -q 1 \
  || sudo -u postgres psql -qc "CREATE DATABASE $DB_NAME OWNER $DB_USER"

# schema.sql is fully idempotent (IF NOT EXISTS everywhere) — re-runnable
PGPASSWORD="$DB_PASS" psql -h 127.0.0.1 -U "$DB_USER" -d "$DB_NAME" \
  -v ON_ERROR_STOP=1 -f "$APP_DIR/schema.sql"

# --------------------------------------------------------------------------
log "6/8  .env"
[[ -f "$APP_DIR/.env" ]] || cp "$APP_DIR/.env.example" "$APP_DIR/.env"
sed -i 's/\r$//' "$APP_DIR/.env"

set_env() { # key value
  local k="$1" v="$2" f="$APP_DIR/.env"
  if grep -qE "^${k}=" "$f"; then sed -i "s|^${k}=.*|${k}=${v}|" "$f"
  else printf '%s=%s\n' "$k" "$v" >> "$f"; fi
}

PUBLIC_IP="$(curl -fsS --max-time 6 https://api.ipify.org || echo "")"
if [[ -n "$DOMAIN" ]]; then
  APP_BASE="https://${DOMAIN}"
elif [[ -n "$PUBLIC_IP" ]]; then
  APP_BASE="http://${PUBLIC_IP}"
else
  APP_BASE="http://localhost:${LISTEN_PORT}"
fi

set_env APP_ENV       prod
set_env BASE_URL      "$APP_BASE"
set_env DATABASE_URL  "postgresql+psycopg://${DB_USER}:${DB_PASS}@127.0.0.1:5432/${DB_NAME}"
# .env is created from .env.example once and then never rewritten (rsync
# excludes it), so a stale USER_AGENT survives code updates. kenyalaw.org
# 403s the old bot string; keep the browser one pinned here so re-running
# the script repairs an existing .env too.
set_env USER_AGENT    "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

# --------------------------------------------------------------------------
log "7/8  systemd + nginx"
chown -R "$APP_USER:$APP_USER" "$APP_DIR" /var/log/smartex
chmod 600 "$APP_DIR/.env"

install -m 644 "$APP_DIR/deploy/smartex.service" /etc/systemd/system/smartex.service
systemctl daemon-reload
systemctl enable --now smartex >/dev/null

install -m 644 "$APP_DIR/deploy/nginx-smartex.conf" /etc/nginx/sites-available/smartex
# Certbot's nginx installer matches on server_name, so the block must carry
# the real hostname — otherwise "Could not automatically find a matching
# server block" and the issued cert never gets installed.
if [[ -n "$DOMAIN" ]]; then
  sed -i "s/^\(\s*\)server_name _;/\1server_name ${DOMAIN};/" /etc/nginx/sites-available/smartex
fi
ln -sf /etc/nginx/sites-available/smartex /etc/nginx/sites-enabled/smartex
rm -f /etc/nginx/sites-enabled/default
nginx -t >/dev/null 2>&1 && systemctl reload nginx

if [[ -n "$DOMAIN" ]]; then
  if [[ -n "$CERT_EMAIL" ]]; then
    certbot --nginx --non-interactive --agree-tos --redirect \
      -m "$CERT_EMAIL" -d "$DOMAIN" || echo "certbot failed — HTTP still works, re-run it later"
  else
    echo "DOMAIN set but CERT_EMAIL missing — skipping certbot."
    echo "  sudo certbot --nginx -d $DOMAIN"
  fi
fi

install -m 644 "$APP_DIR/deploy/crontab.txt" /etc/cron.d/smartex

# --------------------------------------------------------------------------
log "8/8  verify"
sleep 4
systemctl status smartex --no-pager | sed -n '1,8p' || true
printf '\nhealth: '
curl -fsS --max-time 10 "http://127.0.0.1:${LISTEN_PORT}/health" \
  && printf '\n\nAPI is up.\n' \
  || { printf 'FAILED — see: journalctl -u smartex -n 50\n'; exit 1; }

cat <<EOF

Done.
  app dir     $APP_DIR
  api         http://127.0.0.1:${LISTEN_PORT}  (nginx on :80${DOMAIN:+ -> https://${DOMAIN}})
  base_url    $(grep -E '^BASE_URL=' "$APP_DIR/.env" | cut -d= -f2-)
  logs        journalctl -u smartex -f
  scrapers    /var/log/smartex/*.log   (cron: /etc/cron.d/smartex)

Next: fill WHATSAPP_* and MPESA_* in $APP_DIR/.env, then
      systemctl restart smartex
EOF
