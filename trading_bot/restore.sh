#!/usr/bin/env bash
# Rebuild the bot on a NEW Ubuntu server from a backup made by backup.sh. Run as root:
#   bash restore.sh /root/tradebot_backup_YYYY-MM-DD_HHMM.tar.gz.enc
# It asks for the backup password, installs Python and git, downloads the SAME code version from GitHub, puts back
# .env and data/, installs the service and the watchdog, and starts the bot. See RESTORE.md.
set -euo pipefail
ENC="${1:?usage: bash restore.sh <backup file>}"
ENC="$(readlink -f "$ENC")"
HOME_DIR="${RESTORE_HOME:-$HOME}"
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
if [ -n "${BACKUP_PASS_FILE:-}" ]; then PASS="file:$BACKUP_PASS_FILE"
else read -rsp "Backup password: " p; echo; PASS="pass:$p"; fi
openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -pass "$PASS" -in "$ENC" | tar -C "$TMP" -xzf - \
  || { echo "Could not open the backup: wrong password or damaged file"; exit 1; }
HASH=$(sed -n 1p "$TMP/VERSION"); BRANCH=$(sed -n 2p "$TMP/VERSION"); URL=$(sed -n 3p "$TMP/VERSION")
echo "Backup holds Bot version ${HASH:0:7} (branch $BRANCH)"
if [ -z "${RESTORE_NO_SYSTEM:-}" ]; then
  apt-get update -qq && apt-get install -y -qq python3-venv python3-pip git sqlite3 curl openssl >/dev/null
fi
REPO="$HOME_DIR/My_Repo"
if [ -d "$REPO/.git" ]; then echo "$REPO already exists: using it"; else git clone -q "$URL" "$REPO"; fi
cd "$REPO"
git fetch -q origin "$BRANCH" && git checkout -q -B "$BRANCH" FETCH_HEAD && git reset -q --hard "$HASH"
BOT="$REPO/trading_bot"
mkdir -p "$BOT/data"
cp "$TMP/env" "$BOT/.env"; chmod 600 "$BOT/.env"
cp -a "$TMP/data/." "$BOT/data/"
python3 -m venv "$BOT/.venv"
"$BOT/.venv/bin/pip" install -q -r "$BOT/requirements.txt"
if [ -z "${RESTORE_NO_SYSTEM:-}" ]; then
  if [ -s "$TMP/tradebot.service" ]; then
    sed "s#/[^ ]*/My_Repo/trading_bot#$BOT#g" "$TMP/tradebot.service" > /etc/systemd/system/tradebot.service
  else
    cat > /etc/systemd/system/tradebot.service <<UNIT
[Unit]
Description=Trading bot
After=network-online.target
[Service]
WorkingDirectory=$BOT
ExecStart=$BOT/.venv/bin/gunicorn -w 1 --threads 8 -b 0.0.0.0:8000 "app:create_app()"
Restart=always
[Install]
WantedBy=multi-user.target
UNIT
  fi
  if [ -s "$TMP/crontab.txt" ]; then sed "s#/[^ ]*/My_Repo/trading_bot#$BOT#g" "$TMP/crontab.txt" | crontab -; fi
  systemctl daemon-reload && systemctl enable -q tradebot && systemctl restart tradebot
  sleep 5; systemctl is-active tradebot >/dev/null && echo "Bot is running" || echo "Bot did NOT start: journalctl -u tradebot -n 50"
fi
echo "Restored Bot version $(git -C "$REPO" log --oneline -1 | cut -c1-7). Dashboard: http://<new server IP>:8000"
