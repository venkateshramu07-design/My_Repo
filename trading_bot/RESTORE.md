# Backup and restore the bot

## What is backed up
GitHub already has the code. `backup.sh` saves everything else: `.env` (settings and keys), `data/` (trades database,
trial log, models; not the price-history downloads), the service file, the watchdog crontab and the exact Bot version.
The file is encrypted with YOUR backup password and sent to your Telegram chat. It also stays on the server
(`~/tradebot_backups`, last 14). Without the password nobody can open it, including you: keep the password outside the server.

## Make a backup (on the current server)
    cd ~/My_Repo/trading_bot && git pull -q && ./backup.sh
The first time it asks you to choose the password. After that it runs without asking.
A daily automatic backup (Mon–Fri 16:05 IST on a UTC server) is added by:
    (crontab -l 2>/dev/null | grep -v backup.sh; echo "35 10 * * 1-5 $HOME/My_Repo/trading_bot/backup.sh >> $HOME/tradebot_backups/backup.log 2>&1") | crontab -

## Restore on a new server (if the old one is lost)
1. Create a new Ubuntu 22.04/24.04 droplet (1 GB RAM is enough) and log in as root with Termius.
2. Download the latest "🔒 Bot backup" file from your Telegram chat and upload it to the server's /root folder
   (Termius: SFTP, drag the file in).
3. Run (change the file name):
       curl -fsSL https://raw.githubusercontent.com/venkateshramu07-design/My_Repo/ccr-8332c8c4-vefma0/trading_bot/restore.sh -o restore.sh && bash restore.sh /root/tradebot_backup_YYYY-MM-DD_HHMM.tar.gz.enc
4. Type the backup password. It installs everything, restores the same Bot version, settings and trades, and starts the bot.
5. After it says "Bot is running":
   - Groww: if your Groww API key is tied to the old server's IP, allow the new IP in Groww.
   - Chartink: change both webhook URLs (short and long) to the new server IP (same secret path as before).
   - Open http://NEW-IP:8000: the Rules tab must show the same Bot version as the backup.
   - Turn on the daily backup again (command above) and make one backup by hand.
