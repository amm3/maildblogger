-- Database Migration: Add SpamAssassin Tracking Fields
-- Run this on existing databases to add spam score tracking

-- Add the new columns
ALTER TABLE mail_relay_log 
ADD COLUMN spam_status VARCHAR(10) COMMENT 'SpamAssassin status (Yes/No)' AFTER dmarc_result,
ADD COLUMN spam_score DECIMAL(6,2) COMMENT 'SpamAssassin score' AFTER spam_status,
ADD COLUMN spam_required DECIMAL(6,2) COMMENT 'SpamAssassin required threshold' AFTER spam_score,
ADD COLUMN spam_tests TEXT COMMENT 'SpamAssassin tests that were triggered' AFTER spam_required;

-- Add index for spam_status
ALTER TABLE mail_relay_log
ADD INDEX idx_spam_status (spam_status);

-- Verify the changes
DESCRIBE mail_relay_log;

-- Check that indexes were added
SHOW INDEXES FROM mail_relay_log WHERE Key_name = 'idx_spam_status';

-- Sample query to test the new fields
SELECT 
    COUNT(*) as total,
    SUM(CASE WHEN spam_status = 'Yes' THEN 1 ELSE 0 END) as marked_spam,
    SUM(CASE WHEN spam_status = 'No' THEN 1 ELSE 0 END) as not_spam,
    SUM(CASE WHEN spam_status IS NULL THEN 1 ELSE 0 END) as no_spam_check,
    AVG(spam_score) as avg_spam_score,
    MAX(spam_score) as max_spam_score,
    MIN(spam_score) as min_spam_score
FROM mail_relay_log
WHERE first_seen >= DATE_SUB(NOW(), INTERVAL 1 DAY);
