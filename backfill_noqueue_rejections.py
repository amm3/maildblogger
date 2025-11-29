#!/usr/bin/env python3
"""
Backfill script for NOQUEUE rejections from historical log files.

This script processes old/rotated mail.log files and inserts NOQUEUE rejection
records into the database. It avoids duplicates by checking for existing records
before insertion.

Usage:
    ./backfill_noqueue_rejections.py -c mail_relay_tracker.conf -l /var/log/mail.log.1
    ./backfill_noqueue_rejections.py -c mail_relay_tracker.conf -l /var/log/mail.log.2.gz
    ./backfill_noqueue_rejections.py -c mail_relay_tracker.conf --all-logs
"""

import sys
import os
import argparse
import logging
import re
import gzip
import socket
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
stats = {
    'lines_read': 0,
    'noqueue_found': 0,
    'already_exists': 0,
    'inserted': 0,
    'errors': 0
}

##############################################################################
# Configuration and Database Functions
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

def noqueue_exists(queue_id, orig_to, timestamp):
    """
    Check if a NOQUEUE rejection already exists in the database.
    Uses queue_id, recipient, and timestamp to detect duplicates.
    """
    global db_connection
    
    try:
        cursor = db_connection.cursor()
        
        # Check for exact match
        sql = """
            SELECT id FROM mail_relay_log 
            WHERE queue_id = %s 
              AND orig_to = %s
              AND first_seen = %s
            LIMIT 1
        """
        
        cursor.execute(sql, (queue_id, orig_to, timestamp))
        result = cursor.fetchone()
        cursor.close()
        
        return result is not None
        
    except MySQLError as e:
        logging.error(f"Error checking for duplicates: {e}")
        return True  # Assume it exists to avoid duplicates on error

##############################################################################
# Log Parsing
##############################################################################

# Regex patterns for NOQUEUE rejections only
PATTERNS = {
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
    """Parse a log line for NOQUEUE patterns only"""
    for pattern_name, pattern in PATTERNS.items():
        match = pattern.search(line)
        if match:
            return {
                'pattern': pattern_name,
                'match': match,
                'line': line
            }
    
    return None

def insert_noqueue_rejection(data):
    """Insert a NOQUEUE rejection record into the database"""
    global db_connection, stats
    
    # Check domain filtering
    orig_to = data.get('orig_to')
    upstream_to = data.get('upstream_to') or orig_to
    
    if not should_track_recipient(orig_to, upstream_to):
        logging.debug(f"Skipping NOQUEUE rejection, recipient={upstream_to} (not in tracked domains)")
        return False
    
    # Check for duplicates
    if noqueue_exists(data['queue_id'], orig_to, data['timestamp']):
        stats['already_exists'] += 1
        logging.debug(f"NOQUEUE rejection already exists: {data['queue_id']}, skipping")
        return False
    
    server_hostname = get_server_hostname()
    
    try:
        cursor = db_connection.cursor()
        
        sql = """
            INSERT INTO mail_relay_log (
                server_hostname, queue_id, first_seen, processed_at,
                client_hostname, client_ip, envelope_from, original_envelope_from,
                orig_to, upstream_to, relay_status, smtp_code, relay_message
            ) VALUES (
                %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s, %s, %s
            )
        """
        
        values = (
            server_hostname,
            data['queue_id'],
            data['timestamp'],
            datetime.now(),
            data.get('client_hostname'),
            data.get('client_ip'),
            data.get('envelope_from'),
            data.get('original_envelope_from'),
            orig_to,
            upstream_to,
            'rejected',
            data.get('smtp_code'),
            data.get('relay_message')
        )
        
        cursor.execute(sql, values)
        db_connection.commit()
        cursor.close()
        
        stats['inserted'] += 1
        logging.debug(f"Inserted NOQUEUE rejection for recipient={upstream_to}")
        return True
        
    except MySQLError as e:
        logging.error(f"Failed to insert NOQUEUE rejection: {e}")
        db_connection.rollback()
        stats['errors'] += 1
        return False

##############################################################################
# Log File Processing
##############################################################################

def process_log_file(log_file, year=None):
    """Process a single log file for NOQUEUE rejections"""
    global stats
    
    logging.info(f"Processing log file: {log_file}")
    
    if not os.path.exists(log_file):
        logging.error(f"Log file not found: {log_file}")
        return False
    
    # Determine if file is gzipped
    is_gzipped = log_file.endswith('.gz')
    
    try:
        if is_gzipped:
            f = gzip.open(log_file, 'rt', encoding='utf-8', errors='replace')
        else:
            f = open(log_file, 'r', encoding='utf-8', errors='replace')
        
        for line in f:
            stats['lines_read'] += 1
            
            if stats['lines_read'] % 10000 == 0:
                logging.info(f"Progress: {stats['lines_read']:,} lines, {stats['noqueue_found']} NOQUEUE found, {stats['inserted']} inserted")
            
            line = line.strip()
            if not line:
                continue
            
            # Parse line
            parsed = parse_log_line(line)
            if not parsed:
                continue
            
            stats['noqueue_found'] += 1
            
            pattern = parsed['pattern']
            match = parsed['match']
            timestamp = parse_timestamp(line, year)
            
            # Generate pseudo queue_id
            queue_id = f"NOQUEUE-{timestamp.strftime('%Y%m%d%H%M%S%f')}"
            
            if pattern == 'noqueue_reject':
                # SMTPD rejection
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
                # Postscreen rejection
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
            if original_from:
                noqueue_data['original_envelope_from'] = original_from
            else:
                noqueue_data['original_envelope_from'] = envelope_from
            
            # Insert into database
            insert_noqueue_rejection(noqueue_data)
        
        f.close()
        return True
        
    except Exception as e:
        logging.error(f"Error processing log file {log_file}: {e}")
        return False

def find_rotated_logs(base_log='/var/log/mail.log'):
    """Find all rotated versions of a log file"""
    log_files = []
    base_dir = os.path.dirname(base_log)
    base_name = os.path.basename(base_log)
    
    # Find numbered rotated logs
    for i in range(1, 100):  # Check up to .99
        log_path = f"{base_log}.{i}"
        if os.path.exists(log_path):
            log_files.append(log_path)
        
        # Also check gzipped versions
        gz_path = f"{log_path}.gz"
        if os.path.exists(gz_path):
            log_files.append(gz_path)
    
    # Sort by modification time (oldest first)
    log_files.sort(key=lambda x: os.path.getmtime(x))
    
    return log_files

##############################################################################
# Main
##############################################################################

def main():
    global config
    
    parser = argparse.ArgumentParser(
        description='Backfill NOQUEUE rejections from historical log files'
    )
    parser.add_argument('-c', '--config', required=True,
                       help='Configuration file path')
    parser.add_argument('-l', '--log-file',
                       help='Specific log file to process')
    parser.add_argument('--all-logs', action='store_true',
                       help='Process all rotated log files')
    parser.add_argument('-y', '--year', type=int,
                       help='Year to use for log timestamps (default: current year)')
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
        process_log_file(log_file, args.year)
    
    # Print summary
    print("\n" + "=" * 70)
    print("BACKFILL SUMMARY")
    print("=" * 70)
    print(f"Lines read:            {stats['lines_read']:,}")
    print(f"NOQUEUE found:         {stats['noqueue_found']:,}")
    print(f"Already in database:   {stats['already_exists']:,}")
    print(f"Newly inserted:        {stats['inserted']:,}")
    print(f"Errors:                {stats['errors']:,}")
    print("=" * 70)
    
    if args.dry_run:
        print("\nDRY RUN - No changes were made to the database")
    
    # Close database connection
    if db_connection:
        db_connection.close()
    
    sys.exit(0)

if __name__ == '__main__':
    main()
