#!/usr/bin/env bash
# Encrypted backup of everything the bot needs that is NOT in GitHub: .env (settings + keys), data/ (trades database,
# trial log, models), the systemd service, the crontab (watchdog) and the exact code version. The file is encrypted
# with your backup password, kept in ~/tradebot_backups (last 14) and sent to your Telegram by the bot.
# First run asks for the password (write it down OUTSIDE the server: without it a backup can't be opened).
# Restore on a new server: see RESTORE.md.
set -euo pipefail
BOT="$(cd "$(dirname "$0")" && pwd)"
PASSFILE="${BACKUP_PASS_FILE:-$HOME/.tradebot_backup_pass}"
OUT="${BACKUP_DIR:-$HOME/tradebot_backups}"
KEEP=14
cd "$BOT"
if [ ! -s "$PASSFILE" ]; then
  if [ ! -t 0 ]; then echo "No backup password yet: run ./backup.sh once by hand first"; exit 1; fi
  read -rsp "Choose a backup password (write it down OUTSIDE this server): " p1; echo
  read -rsp "Type it again: " p2; echo
  if [ -z "$p1" ] || [ "$p1" != "$p2" ]; then echo "Passwords empty or different: nothing saved"; exit 1; fi
  (umask 077; printf '%s' "$p1" > "$PASSFILE")
fi
STAMP=$(date +%Y-%m-%d_%H%M)
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/b/data" "$OUT"
# the databases: a consistent copy even while the bot is running
for db in data/*.db; do
  [ -e "$db" ] || continue
  python3 -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close()" "$db" "$TMP/b/$db"
done
# the rest of data/, without the price-history downloads (they can be downloaded again)
if [ -d data ]; then
  tar -C "$BOT" --exclude='data/*.db' --exclude='data/*.db-*' --exclude='data/history' -cf - data | tar -C "$TMP/b" -xf -
fi
cp .env "$TMP/b/env"
{ git rev-parse HEAD; git rev-parse --abbrev-ref HEAD; git remote get-url origin; } > "$TMP/b/VERSION"
cp /etc/systemd/system/tradebot.service "$TMP/b/tradebot.service" 2>/dev/null || true
crontab -l > "$TMP/b/crontab.txt" 2>/dev/null || true
.venv/bin/pip freeze > "$TMP/b/pip_freeze.txt" 2>/dev/null || true
FILE="$OUT/tradebot_backup_$STAMP.tar.gz.enc"
tar -C "$TMP/b" -czf - . | openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt -pass file:"$PASSFILE" -out "$FILE"
ls -1t "$OUT"/tradebot_backup_*.tar.gz.enc | tail -n +$((KEEP + 1)) | xargs -r rm -f
SIZE=$(stat -c %s "$FILE")
VER=$(head -c 7 "$TMP/b/VERSION")
echo "Backup saved: $FILE ($(( (SIZE + 1023) / 1024 )) KB, Bot version $VER)"
val() { { grep -E "^$1=" .env || true; } | tail -1 | cut -d= -f2- | tr -d "\"' \r"; }
TOKEN=$(val TELEGRAM_BOT_TOKEN); CHAT=$(val TELEGRAM_CHAT_ID)
if [ -z "$TOKEN" ] || [ -z "$CHAT" ]; then
  echo "Telegram not set up: copy the file off the server yourself"
elif [ "$SIZE" -gt 48000000 ]; then
  echo "Too big for Telegram (over 48 MB): copy the file off the server yourself"
elif curl -sS --max-time 120 --form-string chat_id="$CHAT" \
      --form-string caption="🔒 Bot backup $STAMP, version $VER (open with your backup password, see RESTORE.md)" \
      -F document=@"$FILE" "https://api.telegram.org/bot$TOKEN/sendDocument" 2>/dev/null | grep -q '"ok":true'; then
  echo "Sent to Telegram"
else
  echo "Telegram send FAILED: the backup is still on the server"
fi
