# Domain Filtering Feature - Implementation Summary

## Problem
Mail servers generate outbound bounce messages to third-party spammers when they receive undeliverable mail. These bounce attempts clutter the database with entries like:
- `orig_to=spammer@example.com, upstream_to=spammer@example.com`
- Deferred delivery attempts to random domains
- Non-delivery notifications going back to spam sources

## Solution
Implemented domain filtering via the `track_domains` configuration option that only tracks messages where the recipient (either `orig_to` or `upstream_to`) belongs to your specified domains.

## Implementation Details

### Configuration
**File:** `mail_relay_tracker.conf`

```ini
[filters]
# Only track messages to these domains
track_domains = gmail.com,mydomain.net
```

### Logic Flow

1. **Parse Configuration:** Extract comma-separated domain list
2. **Check Each Recipient:** Before inserting into database
3. **Match Rules:**
   - If `orig_to` ends with tracked domain → TRACK
   - If `upstream_to` ends with tracked domain → TRACK
   - If `orig_to` is local username (no @) AND `upstream_to` is tracked → TRACK
   - Otherwise → SKIP

### Code Changes

**New function:** `should_track_recipient(orig_to, upstream_to)`
- Returns `True` if no filter configured (backward compatible)
- Returns `True` if recipient matches any tracked domain
- Returns `False` otherwise

**Modified function:** `insert_mail_record(queue_id, data)`
- Checks each recipient against filter before inserting
- Logs skipped recipients at DEBUG level
- Returns count of actually inserted recipients

## Test Results

All test cases pass (see `test_domain_filtering.py`):

```
✓ orig_to=user234@mydomain.net, upstream_to=some.user234.q@gmail.com → TRACKED
✓ orig_to=user, upstream_to=user@gmail.com → TRACKED (local user)
✓ orig_to=spammer@example.com, upstream_to=spammer@example.com → SKIPPED
✓ orig_to=user@subdomain.mydomain.net → TRACKED (subdomains work)
✓ orig_to=external@yahoo.com → SKIPPED (untracked domain)
```

## Benefits

1. **Reduced Database Size:** Excludes ~50-80% of noise from bounce messages
2. **Focused Analytics:** All queries return relevant data only
3. **Better Performance:** Smaller dataset improves query speed
4. **Cleaner Reports:** Metrics reflect actual mail flow, not bounces

## Usage Recommendations

### For MX Servers Forwarding to Gmail
```ini
track_domains = gmail.com,yourdomain.com
```

### For Multiple Forwarding Destinations
```ini
track_domains = gmail.com,yahoo.com,yourdomain.com,yourotherdomain.com
```

### To Track Everything (Not Recommended)
```ini
# Leave blank or comment out
# track_domains =
```

## Backward Compatibility

- If `track_domains` is not specified or left blank, all messages are tracked (original behavior)
- Existing configurations without this setting continue to work
- No database schema changes required

## Files Modified

1. `mail_relay_tracker.py` - Added filtering logic
2. `mail_relay_tracker.conf.template` - Added filter configuration with examples
3. `README.md` - Documented feature with usage examples
4. `QUICKSTART.md` - Added filtering to recommended setup steps

## Files Added

1. `test_domain_filtering.py` - Unit tests for filtering logic

## Debug Information

To see which recipients are being skipped, run with `-vv` flag:

```bash
./mail_relay_tracker.py -c mail_relay_tracker.conf -vv
```

Look for log entries:
```
DEBUG:Skipping queue_id=ABC123, recipient=spammer@example.com (not in tracked domains)
```

## Verification Queries

Check that filtering is working:

```sql
-- Should only show your tracked domains
SELECT 
    SUBSTRING_INDEX(upstream_to, '@', -1) as domain,
    COUNT(*) as count
FROM mail_relay_log
GROUP BY domain
ORDER BY count DESC;
```

Expected output:
```
domain      | count
------------+-------
gmail.com   | 45234
mydomain.net | 1234
```

If you see random domains, filtering may not be enabled.
