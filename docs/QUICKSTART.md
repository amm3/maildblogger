# Quick Start Guide

## Initial Setup (5 minutes)

### 1. Database Setup

Create the database and user:
```bash
mysql -u root -p
```

```sql
CREATE DATABASE mail_tracking;
CREATE USER 'mailtracker'@'%' IDENTIFIED BY 'YOUR_SECURE_PASSWORD';
GRANT INSERT, SELECT, UPDATE ON mail_tracking.* TO 'mailtracker'@'%';
FLUSH PRIVILEGES;
USE mail_tracking;
SOURCE schema.sql;
EXIT;
```

### 2. Install Dependencies

```bash
pip3 install mysql-connector-python
```

### 3. Configure

```bash
cp mail_relay_tracker.conf.template mail_relay_tracker.conf
nano mail_relay_tracker.conf
```

Edit these critical settings:
- `[database]` section: host, user, password
- `[system]` server_hostname: Use a unique name for each MX server (e.g., mx1.mydomain.net)
- `[filters]` track_domains: **Recommended!** Set to your domains (e.g., `gmail.com,mydomain.net`) to exclude bounce messages to spammers

### 4. Create State Directory

```bash
sudo mkdir -p /var/lib/mail_relay_tracker
sudo chown $USER:$USER /var/lib/mail_relay_tracker
```

### 5. Test Run

```bash
chmod +x mail_relay_tracker.py
./mail_relay_tracker.py -c mail_relay_tracker.conf -vv
```

Watch for:
- "Connected to database" message
- "Starting from beginning of log file" message (first run)
- Log entries being processed (you'll see DEBUG messages with -vv)

**Note:** On first run, the script will process the entire current mail.log file from the beginning. This may take a few minutes depending on file size. Subsequent runs will resume from the last saved position.

Press Ctrl+C to stop.

### 6. Verify Data

```bash
mysql -u mailtracker -p mail_tracking -e "SELECT COUNT(*), relay_status FROM mail_relay_log GROUP BY relay_status;"
```

## Running in Production

### Option 1: Systemd Service (Recommended)

```bash
# Edit service file to match your paths
sudo cp mail_relay_tracker.service /etc/systemd/system/
sudo nano /etc/systemd/system/mail_relay_tracker.service

# Start service
sudo systemctl daemon-reload
sudo systemctl enable mail_relay_tracker
sudo systemctl start mail_relay_tracker

# Check status
sudo systemctl status mail_relay_tracker
sudo journalctl -u mail_relay_tracker -f
```

### Option 2: Screen/Tmux Session

```bash
screen -S mail_tracker
./mail_relay_tracker.py -c mail_relay_tracker.conf -v
# Press Ctrl+A, then D to detach
```

## Monitoring

### Check Recent Activity

```sql
SELECT 
    DATE(first_seen) as date,
    COUNT(*) as total_messages,
    SUM(CASE WHEN relay_status = 'sent' THEN 1 ELSE 0 END) as sent,
    SUM(CASE WHEN relay_status = 'bounced' THEN 1 ELSE 0 END) as bounced,
    SUM(CASE WHEN milter_action IS NOT NULL THEN 1 ELSE 0 END) as held
FROM mail_relay_log
WHERE first_seen >= DATE_SUB(NOW(), INTERVAL 7 DAY)
GROUP BY DATE(first_seen)
ORDER BY date DESC;
```

### Top Bounce Reasons

```sql
SELECT 
    smtp_code,
    LEFT(relay_message, 100) as reason,
    COUNT(*) as count
FROM mail_relay_log
WHERE relay_status = 'bounced'
    AND first_seen >= DATE_SUB(NOW(), INTERVAL 1 DAY)
GROUP BY smtp_code, LEFT(relay_message, 100)
ORDER BY count DESC
LIMIT 10;
```

### Authentication Failures

```sql
SELECT 
    dmarc_result,
    dmarc_domain,
    COUNT(*) as failures,
    GROUP_CONCAT(DISTINCT client_ip) as source_ips
FROM mail_relay_log
WHERE dmarc_result = 'fail'
    AND first_seen >= DATE_SUB(NOW(), INTERVAL 1 DAY)
GROUP BY dmarc_result, dmarc_domain
ORDER BY failures DESC;
```

## Troubleshooting

**Script stops working:**
1. Check if mail.log has been rotated
2. Check database connection: `sudo journalctl -u mail_relay_tracker -n 50`
3. Restart service: `sudo systemctl restart mail_relay_tracker`

**Missing data:**
- Verify Postfix is logging correctly: `tail -f /var/log/mail.log`
- Check for parsing errors in debug output: `./mail_relay_tracker.py -c mail_relay_tracker.conf -vv`

**State file issues:**
- Delete state file to start fresh: `rm /var/lib/mail_relay_tracker/state.json`
- Check permissions: `ls -la /var/lib/mail_relay_tracker/`
- To skip historical data on large log files, create an empty state file pointing to end of file:
  ```bash
  echo '{"position": '$(stat -c%s /var/log/mail.log)', "inode": '$(stat -c%i /var/log/mail.log)'}' > /var/lib/mail_relay_tracker/state.json
  ```

## Multiple MX Servers

Run the script independently on each server with:
1. Unique `server_hostname` in the config
2. Same database credentials pointing to central database
3. Different state file paths (or same path is fine, they won't conflict)

Example for second server:
```ini
[system]
server_hostname = mx2.mydomain.net
```

## Notes

- **First run behavior:** The script processes from the beginning of the current mail.log file to capture historical data. On large log files (several GB), this may take time. To skip historical processing, manually create a state file pointing to the end of the log (see Troubleshooting above).
- Queue timeout (30 seconds) means data appears in DB about 30 seconds after message completes
- Script uses very little CPU/memory (< 1% CPU, ~30MB RAM)
- Database inserts are committed immediately (no batching)
- State file updates every 10 seconds (configurable via cleanup_interval)
