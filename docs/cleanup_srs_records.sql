-- Cleanup Script: Remove SRS Bounce Records
-- Run this to remove existing SRS rewritten bounce messages from your database

-- Preview what will be deleted (run this first)
SELECT 
    id,
    queue_id,
    first_seen,
    orig_to,
    upstream_to,
    relay_status
FROM mail_relay_log
WHERE orig_to LIKE 'SRS0=%' 
   OR orig_to LIKE 'srs0=%'
   OR upstream_to LIKE 'SRS0=%'
   OR upstream_to LIKE 'srs0=%'
ORDER BY first_seen DESC
LIMIT 20;

-- Count total SRS records
SELECT 
    COUNT(*) as total_srs_records,
    SUM(CASE WHEN relay_status = 'deferred' THEN 1 ELSE 0 END) as deferred,
    SUM(CASE WHEN relay_status = 'bounced' THEN 1 ELSE 0 END) as bounced,
    SUM(CASE WHEN relay_status = 'sent' THEN 1 ELSE 0 END) as sent
FROM mail_relay_log
WHERE orig_to LIKE 'SRS0=%' 
   OR orig_to LIKE 'srs0=%'
   OR upstream_to LIKE 'SRS0=%'
   OR upstream_to LIKE 'srs0=%';

-- CAUTION: This will DELETE records. Make a backup first!
-- Uncomment the following line to actually delete:

-- DELETE FROM mail_relay_log 
-- WHERE orig_to LIKE 'SRS0=%' 
--    OR orig_to LIKE 'srs0=%'
--    OR upstream_to LIKE 'SRS0=%'
--    OR upstream_to LIKE 'srs0=%';

-- After deletion, verify counts:
-- SELECT COUNT(*) as remaining_records FROM mail_relay_log;

-- Optional: Check for other bounce patterns you might want to clean up
SELECT 
    SUBSTRING_INDEX(upstream_to, '@', -1) as domain,
    COUNT(*) as count,
    AVG(CASE WHEN relay_status = 'bounced' THEN 1 ELSE 0 END) * 100 as bounce_rate
FROM mail_relay_log
WHERE upstream_to IS NOT NULL
GROUP BY domain
HAVING count > 10
ORDER BY count DESC
LIMIT 20;
