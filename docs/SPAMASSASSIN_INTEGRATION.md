# SpamAssassin Integration

## Overview

The mail relay tracker now automatically extracts and stores SpamAssassin scores and spam detection results when SpamAssassin is configured as a Postfix milter.

## What Gets Tracked

From log lines like:
```
Nov 15 13:22:59 mercury postfix/cleanup[2998030]: 485DF3F2DA: milter-header-info: header X-Spam-Status: No, score=-2.7 required=5.0 tests=DKIM_SIGNED from fnbo-8-1.bm14.bt.zetaglobal.net[96.47.26.15]
```

The script extracts:
- **spam_status**: Yes or No (whether message was classified as spam)
- **spam_score**: The SpamAssassin score (can be negative, zero, or positive)
- **spam_required**: The threshold for marking as spam (typically 5.0)
- **spam_tests**: Comma-separated list of tests that were triggered

## Database Schema

### New Fields

```sql
spam_status VARCHAR(10)      -- SpamAssassin status (Yes/No)
spam_score DECIMAL(6,2)      -- SpamAssassin score
spam_required DECIMAL(6,2)   -- SpamAssassin required threshold
spam_tests TEXT              -- SpamAssassin tests that were triggered
```

### Index

```sql
INDEX idx_spam_status (spam_status)
```

## Migration for Existing Databases

If you already have a database running, apply the migration:

```bash
mysql -u mailtracker -p mail_tracking < migrate_add_spamassassin.sql
```

This will:
1. Add the four new SpamAssassin columns
2. Add the spam_status index
3. Display verification queries

## Examples

### Example 1: Clean Email (Negative Score)

**Log entry:**
```
header X-Spam-Status: No, score=-2.7 required=5.0 tests=DKIM_SIGNED
```

**Database values:**
- spam_status: `No`
- spam_score: `-2.7`
- spam_required: `5.0`
- spam_tests: `DKIM_SIGNED`

**Interpretation:** Legitimate email with good authentication, well below spam threshold.

### Example 2: Obvious Spam (High Score)

**Log entry:**
```
header X-Spam-Status: Yes, score=15.2 required=5.0 tests=LOTS_OF_MONEY,FREEBIE,MILLION_DOLLARS
```

**Database values:**
- spam_status: `Yes`
- spam_score: `15.2`
- spam_required: `5.0`
- spam_tests: `LOTS_OF_MONEY,FREEBIE,MILLION_DOLLARS`

**Interpretation:** Clearly spam, score is 3x the threshold.

### Example 3: Borderline Case

**Log entry:**
```
header X-Spam-Status: No, score=4.9 required=5.0 tests=HTML_MESSAGE,MPART_ALT_DIFF
```

**Database values:**
- spam_status: `No`
- spam_score: `4.9`
- spam_required: `5.0`
- spam_tests: `HTML_MESSAGE,MPART_ALT_DIFF`

**Interpretation:** Just below spam threshold, might be legitimate marketing email.

## Useful Queries

### Spam Statistics

```sql
SELECT 
    COUNT(*) as total_checked,
    SUM(CASE WHEN spam_status = 'Yes' THEN 1 ELSE 0 END) as marked_spam,
    SUM(CASE WHEN spam_status = 'No' THEN 1 ELSE 0 END) as not_spam,
    ROUND(100.0 * SUM(CASE WHEN spam_status = 'Yes' THEN 1 ELSE 0 END) / COUNT(*), 2) as spam_percentage,
    AVG(spam_score) as avg_score
FROM mail_relay_log
WHERE spam_status IS NOT NULL
  AND first_seen >= DATE_SUB(NOW(), INTERVAL 7 DAY);
```

### Score Distribution

```sql
SELECT 
    CASE 
        WHEN spam_score < 0 THEN 'Negative (Good Auth)'
        WHEN spam_score >= 0 AND spam_score < 2 THEN '0-2 (Clean)'
        WHEN spam_score >= 2 AND spam_score < 5 THEN '2-5 (Suspicious)'
        WHEN spam_score >= 5 AND spam_score < 10 THEN '5-10 (Spam)'
        ELSE '10+ (Obvious Spam)'
    END as score_range,
    COUNT(*) as count,
    ROUND(AVG(spam_score), 2) as avg_score
FROM mail_relay_log
WHERE spam_status IS NOT NULL
  AND first_seen >= DATE_SUB(NOW(), INTERVAL 7 DAY)
GROUP BY score_range
ORDER BY avg_score;
```

### False Negatives (Spam That Got Through)

```sql
-- Messages marked as "No" spam but were still bounced by recipient
SELECT 
    client_ip,
    COALESCE(original_envelope_from, envelope_from) as sender,
    spam_score,
    spam_tests,
    relay_message,
    first_seen
FROM mail_relay_log
WHERE spam_status = 'No'
  AND relay_status = 'bounced'
  AND smtp_code = 550
  AND relay_message LIKE '%spam%'
  AND first_seen >= DATE_SUB(NOW(), INTERVAL 7 DAY)
ORDER BY spam_score DESC;
```

### Most Common Spam Tests

```sql
SELECT 
    spam_tests,
    COUNT(*) as count,
    AVG(spam_score) as avg_score,
    SUM(CASE WHEN spam_status = 'Yes' THEN 1 ELSE 0 END) as spam_count,
    SUM(CASE WHEN spam_status = 'No' THEN 1 ELSE 0 END) as not_spam_count
FROM mail_relay_log
WHERE spam_tests IS NOT NULL
  AND first_seen >= DATE_SUB(NOW(), INTERVAL 7 DAY)
GROUP BY spam_tests
ORDER BY count DESC
LIMIT 20;
```

### Sender Spam Analysis

```sql
-- Which sender domains have the highest average spam scores?
SELECT 
    SUBSTRING_INDEX(COALESCE(original_envelope_from, envelope_from), '@', -1) as sender_domain,
    COUNT(*) as messages,
    AVG(spam_score) as avg_spam_score,
    MAX(spam_score) as max_spam_score,
    SUM(CASE WHEN spam_status = 'Yes' THEN 1 ELSE 0 END) as spam_count
FROM mail_relay_log
WHERE spam_status IS NOT NULL
  AND first_seen >= DATE_SUB(NOW(), INTERVAL 7 DAY)
GROUP BY sender_domain
HAVING messages >= 5
ORDER BY avg_spam_score DESC
LIMIT 20;
```

### SpamAssassin Effectiveness

```sql
-- How effective is SpamAssassin at catching spam?
-- (Comparing spam=Yes vs actual bounces)
SELECT 
    spam_status,
    relay_status,
    COUNT(*) as count
FROM mail_relay_log
WHERE spam_status IS NOT NULL
  AND relay_status IN ('sent', 'bounced')
  AND first_seen >= DATE_SUB(NOW(), INTERVAL 7 DAY)
GROUP BY spam_status, relay_status
ORDER BY spam_status, relay_status;
```

### Threshold Analysis

```sql
-- If you adjusted the spam threshold, how many messages would be affected?
SELECT 
    CASE 
        WHEN spam_score >= 3.0 THEN 'Would be spam at 3.0'
        WHEN spam_score >= 5.0 THEN 'Would be spam at 5.0'
        WHEN spam_score >= 7.0 THEN 'Would be spam at 7.0'
        ELSE 'Not spam at any threshold'
    END as threshold_test,
    COUNT(*) as count,
    SUM(CASE WHEN relay_status = 'bounced' THEN 1 ELSE 0 END) as eventually_bounced
FROM mail_relay_log
WHERE spam_status IS NOT NULL
  AND first_seen >= DATE_SUB(NOW(), INTERVAL 7 DAY)
GROUP BY threshold_test;
```

## Testing

Run the test suite to verify parsing:

```bash
python3 test_spamassassin_parsing.py
```

Expected output:
```
✓ PASS | Clean email with negative score
✓ PASS | Spam message with high score
✓ PASS | Trusted sender with zero score
✓ PASS | Just below spam threshold
✓ PASS | Obvious spam with very high score

All tests passed! ✓
```

## Understanding SpamAssassin Scores

### Score Ranges

- **Negative scores (-10 to 0)**: Strong positive indicators (DKIM signed, SPF pass, etc.)
- **0 to 2**: Normal legitimate mail
- **2 to 5**: Suspicious but below threshold
- **5 to 10**: Spam (above default threshold)
- **10+**: Obvious spam with multiple triggers

### Common Tests

Some frequently seen SpamAssassin tests:

**Good Indicators (lower score):**
- `DKIM_SIGNED`: Message has valid DKIM signature
- `SPF_PASS`: Sender's IP matches SPF record

**Neutral:**
- `HTML_MESSAGE`: Email contains HTML
- `MIME_HTML_ONLY`: Email is HTML-only, no text version

**Suspicious (raise score):**
- `BAYES_99`: Bayesian filter says 99% chance of spam
- `URIBL_BLOCKED`: URLs in message are on blocklists
- `RAZOR2_CHECK`: Message matches known spam patterns

**Spam Indicators (high score):**
- `LOTS_OF_MONEY`: Contains phrases about money
- `FREEBIE`: Offers free items
- `MILLION_DOLLARS`: Contains phrases about large sums

## Important Notes

### Null Values

The spam fields will be `NULL` for messages where:
- SpamAssassin is not configured
- SpamAssassin didn't check the message (whitelisted, etc.)
- Log entry doesn't include the X-Spam-Status header

Always use `WHERE spam_status IS NOT NULL` in queries to only analyze checked messages.

### Multiple Tests

The `spam_tests` field contains a comma-separated list of test names. To search for a specific test:

```sql
-- Find messages that triggered BAYES_99
SELECT * FROM mail_relay_log
WHERE spam_tests LIKE '%BAYES_99%'
  AND first_seen >= DATE_SUB(NOW(), INTERVAL 1 DAY);
```

### Score vs Status

A message can have:
- **Negative score with status="No"**: Good (authenticated mail)
- **Score < required with status="No"**: Clean
- **Score >= required with status="Yes"**: Spam

The `spam_status` is determined by comparing `spam_score` to `spam_required`.

## Integration with Other Features

### Combined with SRS Unwrapping

See which original senders have the highest spam scores:

```sql
SELECT 
    original_envelope_from as sender,
    COUNT(*) as messages,
    AVG(spam_score) as avg_score,
    SUM(CASE WHEN spam_status = 'Yes' THEN 1 ELSE 0 END) as spam_count
FROM mail_relay_log
WHERE original_envelope_from IS NOT NULL
  AND spam_status IS NOT NULL
  AND first_seen >= DATE_SUB(NOW(), INTERVAL 7 DAY)
GROUP BY sender
HAVING messages >= 3
ORDER BY avg_score DESC
LIMIT 20;
```

### Combined with DMARC

See correlation between DMARC failures and spam:

```sql
SELECT 
    dmarc_result,
    AVG(spam_score) as avg_spam_score,
    SUM(CASE WHEN spam_status = 'Yes' THEN 1 ELSE 0 END) as spam_count,
    COUNT(*) as total
FROM mail_relay_log
WHERE dmarc_result IS NOT NULL
  AND spam_status IS NOT NULL
  AND first_seen >= DATE_SUB(NOW(), INTERVAL 7 DAY)
GROUP BY dmarc_result;
```

## Troubleshooting

**No spam data appearing:**
1. Verify SpamAssassin is configured as a Postfix milter
2. Check that `milter-header-info` entries appear in mail.log:
   ```bash
   grep "milter-header-info: header X-Spam-Status" /var/log/mail.log | tail -5
   ```
3. Run script with debug logging: `./mail_relay_tracker.py -c mail_relay_tracker.conf -vv`
4. Look for "spamassassin" pattern matches in debug output

**Spam scores seem wrong:**
- SpamAssassin scores are cumulative and can be negative (good authentication)
- Check your SpamAssassin configuration and test weights
- Compare with actual `X-Spam-Status` headers in delivered mail

**Missing spam_tests:**
- The regex extracts tests up to the first space
- If tests are formatted differently in your logs, the pattern may need adjustment

## Performance Impact

SpamAssassin tracking has minimal overhead:
- Simple regex pattern matching
- 4 additional database fields per message
- Decimal fields are efficiently stored and indexed

## Summary

SpamAssassin integration provides valuable data for:
- ✅ Analyzing spam patterns
- ✅ Tuning spam thresholds
- ✅ Identifying problematic senders
- ✅ Measuring filter effectiveness
- ✅ Detecting false positives/negatives
- ✅ Understanding why messages were bounced

Combined with domain filtering and SRS unwrapping, this gives you a complete picture of your mail relay's spam handling.
