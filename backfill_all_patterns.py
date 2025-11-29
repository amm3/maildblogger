#!/usr/bin/env python3
"""
Comprehensive backfill script for ALL mail log patterns.

This script processes old/rotated mail.log files and inserts ALL types of mail
records into the database (queued messages, NOQUEUE rejections, etc.). It avoids
duplicates by checking for existing records before insertion.

Usage:
    ./backfill_all_patterns.py -c mail_relay_tracker.conf -l /var/log/mail.log.1
    ./backfill_all_patterns.py -c mail_relay_tracker.conf -l /var/log/mail.log.2.gz
    ./backfill_all_patterns.py -c mail_relay_tracker.conf --all-logs
"""

import sys
import os
import argparse
import logging
import re
import gzip
import socket
import time
from configparser import ConfigParser
from datetime import datetime
from collections import defaultdict
import mysql.connector
from mysql.connector import Error as MySQLError

DEFAULT_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
LOGGING_FORMAT = '%(asctime)s:%(levelname)s:%(message)s'

# Global configuration
config = None
db_connection = None
queue_data = defaultdict(dict)
queue_last_seen = {}
spf_results = {}
stats = {
    'lines_read': 0,
    'patterns_matched': 0,
    'queues_processed': 0,
    'already_exists': 0,
    'inserted': 0,
    'errors': 0,
    'by_pattern': defaultdict(int)
}

##############################################################################
# Configuration and Database Functions (from main script)
##############################################################################

def load_config(config_file):
    """Load configuration from file"""
    if not os.path.exists(config_file):
        print(f"ERROR: Configuration file not found: {config_file}")
        sys.exit(1)
    
    cfg = ConfigParser()
    cfg.read(config_file)
    
    required_sections = ['database', 'system']
    for section in required_sections:
        if not cfg.has_section(section):
            print(f"ERROR: Missing required section in config: [{section}]")
            sys.exit(1)
    
    return cfg

def connect_database():
    """Establish database connection"""
    global db_connection
    
    try:
        db_connection = mysql.connector.connect(
            host=config.get('database', 'host'),
            port=config.getint('database', 'port', fallback=3306),
            database=config.get('database', 'database'),
            user=config.get('database', 'user'),
            password=config.get('database', 'password'),
            autocommit=False
        )
        logging.info(f"Connected to database: {config.get('database', 'database')}")
        return True
    except MySQLError as e:
        logging.error(f"Database connection failed: {e}")
        return False

def get_server_hostname():
    """Get server hostname from config or system"""
    hostname = config.get('system', 'server_hostname', fallback='')
    if not hostname:
        hostname = socket.gethostname()
    return hostname

def unwrap_srs_address(address):
    """Unwrap an SRS address to get the original sender"""
    if not address:
        return None
    
    if not address.upper().startswith('SRS0=') and not address.upper().startswith('SRS1='):
        return None
    
    try:
        parts = address.split('@')
        if len(parts) != 2:
            return None
        
        srs_part = parts[0]
        srs_fields = srs_part.split('=')
        
        if len(srs_fields) < 5:
            return None
        
        original_domain = srs_fields[3]
        original_localpart = '='.join(srs_fields[4:])
        original_address = f"{original_localpart}@{original_domain}"
        
        return original_address
    except:
        return None

def should_track_recipient(orig_to, upstream_to):
    """Determine if a recipient should be tracked based on domain filters"""
    # Exclude SRS rewritten addresses
    if orig_to and orig_to.upper().startswith('SRS0='):
        return False
    if upstream_to and upstream_to.upper().startswith('SRS0='):
        return False
    
    # Get configured domains to track
    track_domains_str = config.get('filters', 'track_domains', fallback='').strip()
    
    if not track_domains_str:
        return True
    
    track_domains = [d.strip().lower() for d in track_domains_str.split(',') if d.strip()]
    
    if not track_domains:
        return True
    
    # Check orig_to
    if orig_to:
        orig_to_lower = orig_to.lower()
        if '@' not in orig_to_lower:
            if upstream_to:
                upstream_to_lower = upstream_to.lower()
                for domain in track_domains:
                    if upstream_to_lower.endswith('@' + domain) or upstream_to_lower.endswith('.' + domain):
                        return True
        else:
            for domain in track_domains:
                if orig_to_lower.endswith('@' + domain) or orig_to_lower.endswith('.' + domain):
                    return True
    
    # Check upstream_to
    if upstream_to:
        upstream_to_lower = upstream_to.lower()
        for domain in track_domains:
            if upstream_to_lower.endswith('@' + domain) or upstream_to_lower.endswith('.' + domain):
                return True
    
    return False

##############################################################################
# Duplicate Detection
##############################################################################

def record_exists(queue_id, orig_to, first_seen, server_hostname):
    """
    Check if a mail record already exists in the database.
    
    For NOQUEUE entries: Uses queue_id + recipient + first_seen (no server_hostname)
        - NOQUEUE queue IDs are timestamp-based and unique across servers
        - This matches the NOQUEUE-only backfill script behavior
    
    For queued messages: Uses queue_id + server_hostname + first_seen + recipient
        - Real queue IDs (like AB4BB3F2FE) are reused over time
        - server_hostname distinguishes between different servers/timeframes
    """
    global db_connection
    
    try:
        cursor = db_connection.cursor()
        
        # NOQUEUE entries: Don't check server_hostname
        # (timestamp-based queue_id is already unique)
        if queue_id.startswith('NOQUEUE-'):
            sql = """
                SELECT id FROM mail_relay_log 
                WHERE queue_id = %s 
                  AND orig_to = %s
                  AND first_seen = %s
                LIMIT 1
            """
            cursor.execute(sql, (queue_id, orig_to, first_seen))
        else:
            # Regular queued messages: Check all 4 fields
            sql = """
                SELECT id FROM mail_relay_log 
                WHERE queue_id = %s 
                  AND orig_to = %s
                  AND first_seen = %s
                  AND server_hostname = %s
                LIMIT 1
            """
            cursor.execute(sql, (queue_id, orig_to, first_seen, server_hostname))
        
        result = cursor.fetchone()
        cursor.close()
        
        return result is not None
        
    except MySQLError as e:
        logging.error(f"Error checking for duplicates: {e}")
        return True  # Assume it exists to avoid duplicates on error

##############################################################################
# Log Parsing (from main script)
##############################################################################

# All regex patterns
PATTERNS = {
    'client': re.compile(r'postfix/smtpd\[\d+\]: ([A-F0-9]+): client=([^\[]+)\[([^\]]+)\]'),
    'message_id': re.compile(r'postfix/cleanup\[\d+\]: ([A-F0-9]+): message-id=<([^>]+)>'),
    'dkim_signatures': re.compile(r'opendkim\[\d+\]: ([A-F0-9]+): message has signatures from (.+)'),
    'dkim_details': re.compile(r'opendkim\[\d+\]: ([A-F0-9]+): s=(\S+) d=(\S+) a=([\S]+)'),
    'dmarc': re.compile(r'opendmarc\[\d+\]: ([A-F0-9]+): (\S+) (pass|fail)'),
    'qmgr': re.compile(r'postfix/qmgr\[\d+\]: ([A-F0-9]+): from=<([^>]*)>, size=(\d+), nrcpt=(\d+)'),
    'smtp_delivery': re.compile(r'postfix/smtp\[\d+\]: ([A-F0-9]+): to=<([^>]+)>, (?:orig_to=<([^>]+)>, )?relay=([^,]+), delay=([\d.]+), .+? dsn=([\d.]+), status=(\w+)(.*)'),
    'milter_hold': re.compile(r'postfix/cleanup\[\d+\]: ([A-F0-9]+): milter-hold: (.+)'),
    'spf': re.compile(r'postfix/smtpd\[\d+\]: ([A-F0-9]+):.+?(SPF [^:]+): (.+)'),
    'spamassassin': re.compile(r'postfix/cleanup\[\d+\]: ([A-F0-9]+): milter-header-info: header X-Spam-Status: (Yes|No), score=([\d.-]+) required=([\d.]+) tests=([^\s]+)'),
    'policyd_spf': re.compile(r'policyd-spf\[\d+\]: prepend Received-SPF: (Pass|Fail|Softfail|Neutral|None|Temperror|Permerror) \(mailfrom\) identity=mailfrom; client-ip=([^;]+); .*?envelope-from=([^;]+);'),
    'noqueue_reject': re.compile(r'postfix/smtpd\[\d+\]: NOQUEUE: reject: RCPT from ([^\[]+)\[([^\]]+)\]: (\d+) ([\d.]+) <([^>]+)>: (.*?); from=<([^>]*)> to=<([^>]+)>'),
    'noqueue_postscreen': re.compile(r'postfix/postscreen\[\d+\]: NOQUEUE: reject: RCPT from \[([^\]]+)\]:(\d+): (\d+) ([\d.]+) (.+?); from=<([^>]*)>, to=<([^>]+)>'),
}

def parse_timestamp(log_line, year=None):
    """Extract timestamp from syslog line"""
    parts = log_line.split()
    if len(parts) < 3:
        return datetime.now()
    
    try:
        if year is None:
            year = datetime.now().year
        timestamp_str = f"{parts[0]} {parts[1]} {parts[2]} {year}"
        timestamp = datetime.strptime(timestamp_str, "%b %d %H:%M:%S %Y")
        return timestamp
    except:
        return datetime.now()

def parse_log_line(line):
    """Parse a log line for any matching pattern"""
    for pattern_name, pattern in PATTERNS.items():
        match = pattern.search(line)
        if match:
            return {
                'pattern': pattern_name,
                'match': match,
                'line': line
            }
    
    return None

def find_spf_result(client_ip, timestamp):
    """Find SPF result from policyd-spf for a given client IP and timestamp"""
    global spf_results
    
    for (spf_ip, spf_time) in list(spf_results.keys()):
        if spf_ip == client_ip:
            time_diff = (timestamp - spf_time).total_seconds()
            if 0 <= time_diff <= 10:
                result = spf_results.get((spf_ip, spf_time))
                del spf_results[(spf_ip, spf_time)]
                logging.debug(f"Matched SPF result '{result}' for IP {client_ip}")
                return result
    
    return None

def cleanup_old_spf_results(current_time):
    """Remove SPF results older than 30 seconds"""
    global spf_results
    
    old_keys = []
    for (spf_ip, spf_time) in spf_results.keys():
        age = (current_time - spf_time).total_seconds()
        if age > 30:
            old_keys.append((spf_ip, spf_time))
    
    for key in old_keys:
        del spf_results[key]

##############################################################################
# Queue Data Management (from main script)
##############################################################################

def update_queue_data(queue_id, pattern, match, timestamp):
    """Update queue data based on parsed log line"""
    global queue_data, queue_last_seen, spf_results, stats
    
    # Special handling for policyd-spf (no queue_id)
    if pattern == 'policyd_spf':
        spf_result = match.group(1)
        client_ip = match.group(2)
        spf_results[(client_ip, timestamp)] = spf_result
        logging.debug(f"Stored SPF result '{spf_result}' for IP {client_ip}")
        return None  # No queue_id to return
    
    # Special handling for NOQUEUE rejections (immediate processing)
    if pattern in ('noqueue_reject', 'noqueue_postscreen'):
        return process_noqueue_rejection(pattern, match, timestamp)
    
    # Regular queued message processing
    if 'first_seen' not in queue_data[queue_id]:
        queue_data[queue_id]['first_seen'] = timestamp
    
    queue_last_seen[queue_id] = timestamp
    
    if pattern == 'client':
        queue_data[queue_id]['client_hostname'] = match.group(2).strip()
        client_ip = match.group(3).strip()
        queue_data[queue_id]['client_ip'] = client_ip
        
        # Look up SPF result
        spf_result = find_spf_result(client_ip, timestamp)
        if spf_result:
            queue_data[queue_id]['spf_result'] = spf_result
        
    elif pattern == 'message_id':
        queue_data[queue_id]['message_id'] = match.group(2)
        
    elif pattern == 'dkim_signatures':
        queue_data[queue_id]['dkim_signatures'] = match.group(2).strip()
        
    elif pattern == 'dkim_details':
        queue_data[queue_id]['dkim_selector'] = match.group(2)
        queue_data[queue_id]['dkim_domain'] = match.group(3)
        queue_data[queue_id]['dkim_algorithm'] = match.group(4)
        
    elif pattern == 'dmarc':
        queue_data[queue_id]['dmarc_domain'] = match.group(2)
        queue_data[queue_id]['dmarc_result'] = match.group(3)
        
    elif pattern == 'qmgr':
        envelope_from = match.group(2)
        queue_data[queue_id]['envelope_from'] = envelope_from
        queue_data[queue_id]['message_size'] = int(match.group(3))
        
        # Unwrap SRS address
        original_from = unwrap_srs_address(envelope_from)
        if original_from:
            queue_data[queue_id]['original_envelope_from'] = original_from
        else:
            queue_data[queue_id]['original_envelope_from'] = envelope_from
        
    elif pattern == 'smtp_delivery':
        if 'recipients' not in queue_data[queue_id]:
            queue_data[queue_id]['recipients'] = []
        
        upstream_to = match.group(2)
        orig_to = match.group(3) if match.group(3) else upstream_to
        
        recipient_data = {
            'upstream_to': upstream_to,
            'orig_to': orig_to,
            'relay_host': match.group(4),
            'total_delay': float(match.group(5)),
            'dsn_code': match.group(6),
            'relay_status': match.group(7)
        }
        
        # Parse SMTP code and message
        status_text = match.group(8)
        if 'said:' in status_text:
            smtp_match = re.search(r'said: (\d+)', status_text)
            if smtp_match:
                recipient_data['smtp_code'] = int(smtp_match.group(1))
            
            msg_match = re.search(r'said: \d+[^\]]+\[([^\]]+)\]', status_text)
            if msg_match:
                recipient_data['relay_message'] = msg_match.group(1).strip()
            else:
                msg_match = re.search(r'said: (.+)', status_text)
                if msg_match:
                    recipient_data['relay_message'] = msg_match.group(1).strip()
        elif 'status=sent' in status_text.lower():
            smtp_match = re.search(r'\((\d+)', status_text)
            if smtp_match:
                recipient_data['smtp_code'] = int(smtp_match.group(1))
        
        queue_data[queue_id]['recipients'].append(recipient_data)
        
    elif pattern == 'milter_hold':
        queue_data[queue_id]['milter_action'] = 'HOLD'
        queue_data[queue_id]['milter_reason'] = match.group(2)
        
    elif pattern == 'spf':
        queue_data[queue_id]['spf_result'] = match.group(3).strip()
        
    elif pattern == 'spamassassin':
        queue_data[queue_id]['spam_status'] = match.group(2)
        queue_data[queue_id]['spam_score'] = float(match.group(3))
        queue_data[queue_id]['spam_required'] = float(match.group(4))
        queue_data[queue_id]['spam_tests'] = match.group(5)
    
    return queue_id

def process_noqueue_rejection(pattern, match, timestamp):
    """Process NOQUEUE rejection immediately"""
    global stats
    
    # Generate pseudo queue_id
    queue_id = f"NOQUEUE-{timestamp.strftime('%Y%m%d%H%M%S%f')}"
    
    if pattern == 'noqueue_reject':
        noqueue_data = {
            'queue_id': queue_id,
            'timestamp': timestamp,
            'client_hostname': match.group(1).strip(),
            'client_ip': match.group(2).strip(),
            'smtp_code': int(match.group(3)),
            'dsn_code': match.group(4),
            'envelope_from': match.group(7),
            'orig_to': match.group(8),
            'upstream_to': match.group(8),
            'relay_message': match.group(6).strip()
        }
    elif pattern == 'noqueue_postscreen':
        noqueue_data = {
            'queue_id': queue_id,
            'timestamp': timestamp,
            'client_hostname': 'unknown',
            'client_ip': match.group(1).strip(),
            'smtp_code': int(match.group(3)),
            'dsn_code': match.group(4),
            'envelope_from': match.group(6),
            'orig_to': match.group(7),
            'upstream_to': match.group(7),
            'relay_message': match.group(5).strip()
        }
    
    # Handle SRS unwrapping
    envelope_from = noqueue_data['envelope_from']
    original_from = unwrap_srs_address(envelope_from)
    noqueue_data['original_envelope_from'] = original_from if original_from else envelope_from
    
    # Create fake recipients list for insert function
    noqueue_data['recipients'] = [{
        'orig_to': noqueue_data['orig_to'],
        'upstream_to': noqueue_data['upstream_to'],
        'relay_status': 'rejected'
    }]
    
    # Insert immediately
    insert_mail_record(queue_id, noqueue_data)
    return None  # Already processed, don't add to queue_data

##############################################################################
# Database Insertion
##############################################################################

def insert_mail_record(queue_id, data):
    """Insert a mail record into the database (with duplicate checking)"""
    global db_connection, stats
    
    recipients = data.get('recipients', [])
    if not recipients:
        recipients = [{}]
    
    server_hostname = get_server_hostname()
    first_seen = data.get('first_seen') or data.get('timestamp')
    
    for recipient in recipients:
        orig_to = recipient.get('orig_to')
        upstream_to = recipient.get('upstream_to')
        
        # Apply domain filtering
        if not should_track_recipient(orig_to, upstream_to):
            logging.debug(f"Skipping queue_id={queue_id}, recipient={upstream_to or orig_to} (not in tracked domains)")
            continue
        
        # Check for duplicates
        if record_exists(queue_id, orig_to, first_seen, server_hostname):
            stats['already_exists'] += 1
            logging.debug(f"Record already exists: {queue_id}/{orig_to}, skipping")
            continue
        
        try:
            cursor = db_connection.cursor()
            
            sql = """
                INSERT INTO mail_relay_log (
                    server_hostname, queue_id, first_seen, processed_at,
                    client_hostname, client_ip, message_id, message_size, envelope_from, original_envelope_from,
                    spf_result, dkim_signatures, dkim_selector, dkim_domain, dkim_algorithm,
                    dmarc_domain, dmarc_result,
                    spam_status, spam_score, spam_required, spam_tests,
                    orig_to, upstream_to, relay_host, relay_status, dsn_code, smtp_code,
                    relay_message, total_delay,
                    milter_action, milter_reason
                ) VALUES (
                    %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s,
                    %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s,
                    %s, %s,
                    %s, %s
                )
            """
            
            values = (
                server_hostname,
                queue_id,
                first_seen,
                datetime.now(),
                data.get('client_hostname'),
                data.get('client_ip'),
                data.get('message_id'),
                data.get('message_size'),
                data.get('envelope_from'),
                data.get('original_envelope_from'),
                data.get('spf_result'),
                data.get('dkim_signatures'),
                data.get('dkim_selector'),
                data.get('dkim_domain'),
                data.get('dkim_algorithm'),
                data.get('dmarc_domain'),
                data.get('dmarc_result'),
                data.get('spam_status'),
                data.get('spam_score'),
                data.get('spam_required'),
                data.get('spam_tests'),
                recipient.get('orig_to'),
                recipient.get('upstream_to'),
                recipient.get('relay_host'),
                recipient.get('relay_status'),
                recipient.get('dsn_code'),
                recipient.get('smtp_code'),
                recipient.get('relay_message'),
                recipient.get('total_delay'),
                data.get('milter_action'),
                data.get('milter_reason')
            )
            
            cursor.execute(sql, values)
            db_connection.commit()
            cursor.close()
            
            stats['inserted'] += 1
            logging.debug(f"Inserted record for queue_id={queue_id}, recipient={recipient.get('upstream_to', 'N/A')}")
            
        except MySQLError as e:
            logging.error(f"Failed to insert record for queue_id={queue_id}: {e}")
            db_connection.rollback()
            stats['errors'] += 1

##############################################################################
# Log File Processing
##############################################################################

def process_stale_queues(current_time, timeout=30):
    """Process queue IDs that haven't seen activity for timeout period"""
    global queue_data, queue_last_seen, stats
    
    stale_queues = []
    
    for queue_id, last_seen in queue_last_seen.items():
        age = (current_time - last_seen).total_seconds()
        if age >= timeout:
            stale_queues.append(queue_id)
    
    for queue_id in stale_queues:
        logging.debug(f"Processing stale queue: {queue_id}")
        insert_mail_record(queue_id, queue_data[queue_id])
        stats['queues_processed'] += 1
        
        # Clean up
        del queue_data[queue_id]
        del queue_last_seen[queue_id]

def process_log_file(log_file, year=None, timeout=30):
    """Process a single log file for all patterns"""
    global stats
    
    logging.info(f"Processing log file: {log_file}")
    
    if not os.path.exists(log_file):
        logging.error(f"Log file not found: {log_file}")
        return False
    
    is_gzipped = log_file.endswith('.gz')
    
    try:
        if is_gzipped:
            f = gzip.open(log_file, 'rt', encoding='utf-8', errors='replace')
        else:
            f = open(log_file, 'r', encoding='utf-8', errors='replace')
        
        last_cleanup = datetime.now()
        
        for line in f:
            stats['lines_read'] += 1
            
            if stats['lines_read'] % 10000 == 0:
                current_time = datetime.now()
                
                # Process stale queues periodically
                process_stale_queues(current_time, timeout)
                cleanup_old_spf_results(current_time)
                
                logging.info(f"Progress: {stats['lines_read']:,} lines, {stats['patterns_matched']} patterns matched, {stats['inserted']} inserted")
            
            line = line.strip()
            if not line:
                continue
            
            # Parse line
            parsed = parse_log_line(line)
            if not parsed:
                continue
            
            stats['patterns_matched'] += 1
            stats['by_pattern'][parsed['pattern']] += 1
            
            pattern = parsed['pattern']
            match = parsed['match']
            timestamp = parse_timestamp(line, year)
            
            # Update queue data
            update_queue_data(None if pattern == 'policyd_spf' else (parsed['match'].group(1) if pattern not in ('noqueue_reject', 'noqueue_postscreen') else None), 
                            pattern, match, timestamp)
        
        # Process any remaining queues
        logging.info("Processing remaining queues...")
        current_time = datetime.now()
        process_stale_queues(current_time, timeout=0)  # Force process all
        
        f.close()
        return True
        
    except Exception as e:
        logging.error(f"Error processing log file {log_file}: {e}")
        return False

def find_rotated_logs(base_log='/var/log/mail.log'):
    """Find all rotated versions of a log file"""
    log_files = []
    
    for i in range(1, 100):
        log_path = f"{base_log}.{i}"
        if os.path.exists(log_path):
            log_files.append(log_path)
        
        gz_path = f"{log_path}.gz"
        if os.path.exists(gz_path):
            log_files.append(gz_path)
    
    log_files.sort(key=lambda x: os.path.getmtime(x))
    return log_files

##############################################################################
# Main
##############################################################################

def main():
    global config
    
    parser = argparse.ArgumentParser(
        description='Backfill ALL mail log patterns from historical log files'
    )
    parser.add_argument('-c', '--config', required=True,
                       help='Configuration file path')
    parser.add_argument('-l', '--log-file',
                       help='Specific log file to process')
    parser.add_argument('--all-logs', action='store_true',
                       help='Process all rotated log files')
    parser.add_argument('-y', '--year', type=int,
                       help='Year to use for log timestamps (default: current year)')
    parser.add_argument('-t', '--timeout', type=int, default=30,
                       help='Queue timeout in seconds (default: 30)')
    parser.add_argument('-v', '--verbose', action='store_true',
                       help='Enable verbose (DEBUG) output')
    parser.add_argument('--dry-run', action='store_true',
                       help='Parse logs but do not insert into database')
    
    args = parser.parse_args()
    
    # Setup logging
    log_level = logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(
        level=log_level,
        format=LOGGING_FORMAT
    )
    
    # Load configuration
    config = load_config(args.config)
    
    # Connect to database
    if not args.dry_run:
        if not connect_database():
            logging.error("Failed to connect to database")
            sys.exit(1)
    else:
        logging.info("DRY RUN mode - no database changes will be made")
    
    # Determine which log files to process
    log_files = []
    
    if args.log_file:
        log_files.append(args.log_file)
    elif args.all_logs:
        base_log = config.get('logging', 'log_file', fallback='/var/log/mail.log')
        log_files = find_rotated_logs(base_log)
        if not log_files:
            logging.warning(f"No rotated logs found for {base_log}")
            sys.exit(0)
    else:
        logging.error("Must specify either --log-file or --all-logs")
        parser.print_help()
        sys.exit(1)
    
    # Process log files
    logging.info(f"Found {len(log_files)} log file(s) to process")
    
    for log_file in log_files:
        process_log_file(log_file, args.year, args.timeout)
    
    # Print summary
    print("\n" + "=" * 70)
    print("COMPREHENSIVE BACKFILL SUMMARY")
    print("=" * 70)
    print(f"Lines read:            {stats['lines_read']:,}")
    print(f"Patterns matched:      {stats['patterns_matched']:,}")
    print(f"Queues processed:      {stats['queues_processed']:,}")
    print(f"Already in database:   {stats['already_exists']:,}")
    print(f"Newly inserted:        {stats['inserted']:,}")
    print(f"Errors:                {stats['errors']:,}")
    print("\nBy pattern type:")
    for pattern, count in sorted(stats['by_pattern'].items(), key=lambda x: x[1], reverse=True):
        print(f"  {pattern:20s} {count:,}")
    print("=" * 70)
    
    if args.dry_run:
        print("\nDRY RUN - No changes were made to the database")
    
    # Close database connection
    if db_connection:
        db_connection.close()
    
    sys.exit(0)

if __name__ == '__main__':
    main()
