# Backfilling Historical NOQUEUE Rejections

## Overview

The backfill script lets you extract NOQUEUE rejections from historical/rotated log files and add them to your database **without creating duplicates** or disrupting your running mail tracker service.

## When to Use This

- ✓ You just upgraded the script and want historical NOQUEUE data
- ✓ You have rotated logs with NOQUEUE rejections not yet in the database
- ✓ You want to analyze historical spam patterns
- ✓ You need to backfill after a database issue

## Safety Features

The backfill script:
- ✓ **Checks for duplicates** before inserting (by queue_id, recipient, timestamp)
- ✓ **Respects domain filtering** (honors your `track_domains` config)
- ✓ **Runs independently** (doesn't interfere with the main tracker service)
- ✓ **Supports dry-run mode** (test without making changes)
- ✓ **Shows progress** (every 10,000 lines)
- ✓ **Handles compressed logs** (.gz files automatically detected)

## Quick Start

### Step 1: Make Script Executable
```bash
chmod +x backfill_noqueue_rejections.py
```

### Step 2: Dry Run (Test First!)
```bash
# Test on a single log file
./backfill_noqueue_rejections.py -c mail_relay_tracker.conf -l /var/log/mail.log.1 --dry-run

# Test on all rotated logs
./backfill_noqueue_rejections.py -c mail_relay_tracker.conf --all-logs --dry-run
```

This shows you what **would** be inserted without making any changes.

### Step 3: Run the Backfill
```bash
# Process a single log file
./backfill_noqueue_rejections.py -c mail_relay_tracker.conf -l /var/log/mail.log.1

# Process all rotated logs
./backfill_noqueue_rejections.py -c mail_relay_tracker.conf --all-logs

# Process with verbose output
./backfill_noqueue_rejections.py -c mail_relay_tracker.conf --all-logs -v
```

## Usage Examples

### Example 1: Backfill from Yesterday's Log
```bash
./backfill_noqueue_rejections.py \
  -c mail_relay_tracker.conf \
  -l /var/log/mail.log.1
```

Output:
```
INFO: Connected to database: mail_tracking
INFO: Found 1 log file(s) to process
INFO: Processing log file: /var/log/mail.log.1
INFO: Progress: 10000 lines, 45 NOQUEUE found, 45 inserted
INFO: Progress: 20000 lines, 89 NOQUEUE found, 89 inserted

======================================================================
BACKFILL SUMMARY
======================================================================
Lines read:            23,456
NOQUEUE found:         92
Already in database:   0
Newly inserted:        92
Errors:                0
======================================================================
```

### Example 2: Backfill All Rotated Logs
```bash
./backfill_noqueue_rejections.py \
  -c mail_relay_tracker.conf \
  --all-logs
```

This automatically finds and processes:
- `/var/log/mail.log.1`
- `/var/log/mail.log.2.gz`
- `/var/log/mail.log.3.gz`
- etc.

### Example 3: Process Compressed Logs
```bash
# Works automatically with .gz files
./backfill_noqueue_rejections.py \
  -c mail_relay_tracker.conf \
  -l /var/log/mail.log.5.gz
```

### Example 4: Logs from a Different Year
If your rotated logs are from a different year (log rotation doesn't always preserve the year):

```bash
./backfill_noqueue_rejections.py \
  -c mail_relay_tracker.conf \
  -l /var/log/mail.log.50.gz \
  -y 2024  # Specify the year
```

### Example 5: Verbose Mode for Troubleshooting
```bash
./backfill_noqueue_rejections.py \
  -c mail_relay_tracker.conf \
  -l /var/log/mail.log.1 \
  -v  # Show DEBUG output
```

## What Gets Inserted

The script extracts:
- **postscreen rejections** (DNSBL blocks, pregreet failures)
- **smtpd rejections** (sender blocklists, policy violations)

Each record includes:
- queue_id (generated: `NOQUEUE-YYYYMMDDHHMMSS######`)
- timestamp (from log line)
- client_ip and client_hostname
- envelope_from (with SRS unwrapping)
- original_envelope_from (always populated)
- recipient (orig_to)
- smtp_code, dsn_code
- relay_status = 'rejected'
- relay_message (rejection reason)

## Duplicate Prevention

The script checks for duplicates using:
- queue_id (timestamp-based for NOQUEUE)
- orig_to (recipient)
- first_seen (timestamp)

If a record with these three fields already exists, it's skipped.

## Progress Monitoring

The script reports progress every 10,000 lines:

```
INFO: Progress: 10000 lines, 45 NOQUEUE found, 45 inserted
INFO: Progress: 20000 lines, 89 NOQUEUE found, 89 inserted
```

You can see:
- **Lines read**: Total lines processed
- **NOQUEUE found**: Number of NOQUEUE rejections matched
- **Inserted**: Number of new records added

## Performance

Processing speed depends on:
- Log file size
- Disk I/O
- Database connection speed
- Whether logs are compressed

Typical performance:
- **Uncompressed logs**: ~50,000 lines/second
- **Compressed logs**: ~20,000 lines/second

A 100MB log file (~1 million lines) takes about 20-60 seconds.

## Best Practices

### 1. Always Test with Dry Run First
```bash
./backfill_noqueue_rejections.py -c config.conf --all-logs --dry-run
```

Review the output to see what would be inserted.

### 2. Process Oldest Logs First
```bash
# Process specific old logs in order
./backfill_noqueue_rejections.py -c config.conf -l /var/log/mail.log.10.gz
./backfill_noqueue_rejections.py -c config.conf -l /var/log/mail.log.9.gz
# ... etc
```

Or use `--all-logs` which automatically processes oldest first.

### 3. Keep Main Service Running
The backfill script **does not** interfere with your running mail tracker service. Both can run simultaneously:
- Main service tracks **new** messages from current log
- Backfill script processes **old** messages from rotated logs

### 4. Verify Results
After backfilling:

```sql
-- Check newly inserted records
SELECT 
    DATE(first_seen) as date,
    COUNT(*) as rejections
FROM mail_relay_log
WHERE relay_status = 'rejected'
GROUP BY DATE(first_seen)
ORDER BY date DESC;

-- Verify no duplicates
SELECT queue_id, orig_to, COUNT(*) as count
FROM mail_relay_log
WHERE relay_status = 'rejected'
GROUP BY queue_id, orig_to
HAVING COUNT(*) > 1;
```

### 5. Archive Old Logs After Processing
Once backfilled:

```bash
# Move processed logs to archive
mkdir -p /var/log/archive/mail
mv /var/log/mail.log.*.gz /var/log/archive/mail/
```

## Troubleshooting

### Issue: "No rotated logs found"
**Solution:** Check your log rotation directory:
```bash
ls -lh /var/log/mail.log*
```

### Issue: "Database connection failed"
**Solution:** Verify your config file:
```bash
mysql -h HOST -u USER -p DATABASE -e "SELECT 1"
```

### Issue: Many "Already in database"
This is **normal** if:
- You're re-running the script on the same logs
- The main service already processed recent logs
- You previously ran a partial backfill

**Solution:** This is safe - the script is preventing duplicates!

### Issue: Wrong timestamps
If log rotation doesn't preserve year info:
```bash
# Specify the year explicitly
./backfill_noqueue_rejections.py -c config.conf -l old.log.gz -y 2023
```

## Example Workflow

Complete workflow for backfilling a week of rotated logs:

```bash
# 1. Check what logs you have
ls -lh /var/log/mail.log*

# Output:
# -rw-r----- 1 syslog adm  50M Nov 18 10:00 /var/log/mail.log
# -rw-r----- 1 syslog adm  45M Nov 17 00:00 /var/log/mail.log.1
# -rw-r----- 1 syslog adm  15M Nov 16 00:00 /var/log/mail.log.2.gz
# -rw-r----- 1 syslog adm  14M Nov 15 00:00 /var/log/mail.log.3.gz
# -rw-r----- 1 syslog adm  16M Nov 14 00:00 /var/log/mail.log.4.gz

# 2. Dry run to see what would happen
./backfill_noqueue_rejections.py \
  -c mail_relay_tracker.conf \
  --all-logs \
  --dry-run

# 3. Review the dry run output
# Look at: Lines read, NOQUEUE found, Already in database

# 4. Run the actual backfill
./backfill_noqueue_rejections.py \
  -c mail_relay_tracker.conf \
  --all-logs

# 5. Verify the results
mysql mail_tracking -e "
  SELECT 
    DATE(first_seen) as date,
    relay_status,
    COUNT(*) as count
  FROM mail_relay_log
  WHERE first_seen >= DATE_SUB(NOW(), INTERVAL 7 DAY)
  GROUP BY date, relay_status
  ORDER BY date DESC;
"

# 6. Check for any duplicates (should be none)
mysql mail_tracking -e "
  SELECT COUNT(*) as duplicate_check
  FROM (
    SELECT queue_id, orig_to, first_seen, COUNT(*) as cnt
    FROM mail_relay_log
    GROUP BY queue_id, orig_to, first_seen
    HAVING cnt > 1
  ) dupes;
"
```

## Command Line Options

| Option | Description |
|--------|-------------|
| `-c`, `--config` | **Required.** Path to mail_relay_tracker.conf |
| `-l`, `--log-file` | Specific log file to process |
| `--all-logs` | Process all rotated logs automatically |
| `-y`, `--year` | Specify year for timestamps (default: current) |
| `-v`, `--verbose` | Enable DEBUG logging |
| `--dry-run` | Test without making database changes |

## Safety Checklist

Before running on production:

- [ ] Tested with `--dry-run` first
- [ ] Verified database connection
- [ ] Confirmed domain filtering in config
- [ ] Main tracker service is running normally
- [ ] Have database backup (just in case)
- [ ] Checked disk space for database growth

## Summary

The backfill script provides a **safe, efficient way** to add historical NOQUEUE rejections to your database:

✓ **No duplicates** - Checks before inserting  
✓ **No disruption** - Runs independently of main service  
✓ **Progress tracking** - Shows status every 10K lines  
✓ **Dry run mode** - Test before committing  
✓ **Handles compression** - .gz files work automatically  
✓ **Respects filtering** - Uses your track_domains config  

After backfilling, you'll have **complete historical visibility** into all mail rejections, not just queued messages!
