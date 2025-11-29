-- Mail Relay Tracking Database Schema
-- This table tracks email messages processed through Postfix MX servers
-- Multiple rows with the same queue_id indicate multiple recipients
--
-- CHARACTER SET NOTES:
-- - utf8mb4: Full UTF-8 support (required for international domains, emojis)
-- - For MySQL 8.0+: Consider utf8mb4_0900_ai_ci for better Unicode accuracy
-- - For MySQL 5.7 and below: Use utf8mb4_unicode_ci (as shown below)

CREATE TABLE IF NOT EXISTS mail_relay_log (
    id INT AUTO_INCREMENT PRIMARY KEY,
    
    -- Tracking information
    server_hostname VARCHAR(255) NOT NULL COMMENT 'MX server that processed this message',
    queue_id VARCHAR(50) NOT NULL COMMENT 'Postfix queue ID',
    first_seen DATETIME NOT NULL COMMENT 'Timestamp of first log entry for this queue ID',
    processed_at DATETIME NOT NULL COMMENT 'Timestamp when record was inserted into database',
    
    -- Source information
    client_hostname VARCHAR(255) COMMENT 'Hostname of connecting client',
    client_ip VARCHAR(45) COMMENT 'IP address of connecting client',
    message_id VARCHAR(512) COMMENT 'RFC Message-ID header',
    message_size INT COMMENT 'Message size in bytes',
    envelope_from VARCHAR(512) COMMENT 'Envelope sender (MAIL FROM) - may be SRS wrapped',
    original_envelope_from VARCHAR(512) COMMENT 'Original sender unwrapped from SRS if applicable',
    
    -- Authentication results
    spf_result VARCHAR(100) COMMENT 'SPF check result if present',
    dkim_signatures TEXT COMMENT 'Comma-separated list of DKIM signing domains',
    dkim_selector VARCHAR(100) COMMENT 'DKIM selector (s= value)',
    dkim_domain VARCHAR(255) COMMENT 'DKIM signing domain (d= value)',
    dkim_algorithm VARCHAR(50) COMMENT 'DKIM algorithm (a= value)',
    dmarc_domain VARCHAR(255) COMMENT 'DMARC checked domain',
    dmarc_result VARCHAR(20) COMMENT 'DMARC result (pass/fail)',
    
    -- SpamAssassin results
    spam_status VARCHAR(10) COMMENT 'SpamAssassin status (Yes/No)',
    spam_score DECIMAL(6,2) COMMENT 'SpamAssassin score',
    spam_required DECIMAL(6,2) COMMENT 'SpamAssassin required threshold',
    spam_tests TEXT COMMENT 'SpamAssassin tests that were triggered',
    
    -- Recipient and delivery information
    orig_to VARCHAR(255) COMMENT 'Original recipient address (local)',
    upstream_to VARCHAR(255) COMMENT 'Final recipient address (forwarded)',
    relay_host VARCHAR(255) COMMENT 'Relay host that accepted/rejected message',
    relay_status VARCHAR(20) COMMENT 'Delivery status (sent/bounced/deferred)',
    dsn_code VARCHAR(20) COMMENT 'DSN status code (e.g., 2.0.0, 5.7.1)',
    smtp_code INT COMMENT 'SMTP response code (e.g., 250, 550)',
    relay_message TEXT COMMENT 'Relay response message (especially for bounces)',
    total_delay DECIMAL(10,3) COMMENT 'Total delivery delay in seconds',
    
    -- Milter actions
    milter_action VARCHAR(50) COMMENT 'Milter action taken (e.g., HOLD, REJECT)',
    milter_reason TEXT COMMENT 'Reason for milter action',
    
    -- Indexes for common queries
    INDEX idx_queue_id (queue_id),
    INDEX idx_server_hostname (server_hostname),
    INDEX idx_first_seen (first_seen),
    INDEX idx_relay_status (relay_status),
    INDEX idx_orig_to (orig_to),
    INDEX idx_client_ip (client_ip),
    INDEX idx_dmarc_result (dmarc_result),
    INDEX idx_spam_status (spam_status),
    INDEX idx_original_envelope_from (original_envelope_from),
    INDEX idx_composite_tracking (queue_id, upstream_to)
    
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
COMMENT='Tracks email relay and delivery status through Postfix MX servers';

-- For MySQL 8.0+, you can optionally use the newer collation for better performance:
-- ALTER TABLE mail_relay_log CONVERT TO CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;
