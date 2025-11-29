#!/usr/bin/env python3

import sys
import os
import argparse
import logging
import time
import re
import json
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
queue_data = defaultdict(dict)
queue_last_seen = {}
spf_results = {}  # Store SPF results from policyd-spf by (client_ip, timestamp)
last_file_position = 0
last_inode = None


##############################################################################
#
# Configuration Management
#
##############################################################################

def load_config(config_file):
    """Load configuration from file"""
    if not os.path.exists(config_file):
        log_fatal(f"Configuration file not found: {config_file}")
    
    cfg = ConfigParser()
    cfg.read(config_file)
    
    # Validate required sections
    required_sections = ['database', 'logging', 'state', 'system']
    for section in required_sections:
        if not cfg.has_section(section):
            log_fatal(f"Missing required section in config: [{section}]")
    
    return cfg


def get_server_hostname():
    """Get server hostname from config or system"""
    hostname = config.get('system', 'server_hostname', fallback='')
    if not hostname:
        hostname = socket.gethostname()
    return hostname


def find_spf_result(client_ip, timestamp):
    """
    Find SPF result from policyd-spf for a given client IP and timestamp.
    Returns the SPF result string or None if not found.
    SPF entries should be within a few seconds before the client connection.
    """
    global spf_results
    
    # Look for SPF results within 10 seconds before the client connection
    # (policyd-spf runs before the queue ID is assigned)
    for (spf_ip, spf_time) in list(spf_results.keys()):
        if spf_ip == client_ip:
            # Check if SPF result is within 10 seconds before client connection
            time_diff = (timestamp - spf_time).total_seconds()
            if 0 <= time_diff <= 10:
                result = spf_results.get((spf_ip, spf_time))
                # Remove the used SPF result
                del spf_results[(spf_ip, spf_time)]
                log_debug(f"Matched SPF result '{result}' for IP {client_ip}")
                return result
    
    return None


def cleanup_old_spf_results():
    """Remove SPF results older than 30 seconds that haven't been matched"""
    global spf_results
    
    current_time = datetime.now()
    old_keys = []
    
    for (spf_ip, spf_time) in spf_results.keys():
        age = (current_time - spf_time).total_seconds()
        if age > 30:
            old_keys.append((spf_ip, spf_time))
    
    for key in old_keys:
        del spf_results[key]
    
    if old_keys:
        log_debug(f"Cleaned up {len(old_keys)} old SPF result(s)")


def insert_noqueue_rejection(data):
    """
    Insert a NOQUEUE rejection record directly into the database.
    These are messages rejected before being queued, so they need immediate insertion.
    """
    global db_connection
    
    # Check domain filtering
    orig_to = data.get('orig_to')
    upstream_to = data.get('upstream_to') or orig_to
    
    if not should_track_recipient(orig_to, upstream_to):
        log_debug(f"Skipping NOQUEUE rejection, recipient={upstream_to} (not in tracked domains)")
        return
    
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
        
        # Generate a pseudo queue_id for NOQUEUE entries using timestamp
        queue_id = f"NOQUEUE-{data['timestamp'].strftime('%Y%m%d%H%M%S%f')}"
        
        values = (
            server_hostname,
            queue_id,
            data['timestamp'],
            datetime.now(),
            data.get('client_hostname'),
            data.get('client_ip'),
            data.get('envelope_from'),
            data.get('original_envelope_from'),
            orig_to,
            upstream_to,
            'rejected',  # Status is 'rejected' not 'sent' or 'bounced'
            data.get('smtp_code'),
            data.get('relay_message')
        )
        
        cursor.execute(sql, values)
        db_connection.commit()
        cursor.close()
        
        log_debug(f"Inserted NOQUEUE rejection for recipient={upstream_to}, reason={data.get('relay_message', 'N/A')[:50]}")
        
    except MySQLError as e:
        log_error(f"Failed to insert NOQUEUE rejection: {e}")
        db_connection.rollback()
        
        # Try to reconnect
        if "MySQL server has gone away" in str(e) or "Lost connection" in str(e):
            log_warning("Database connection lost, attempting to reconnect...")
            if reconnect_database():
                # Retry the insert
                try:
                    cursor = db_connection.cursor()
                    cursor.execute(sql, values)
                    db_connection.commit()
                    cursor.close()
                    log_info(f"Successfully inserted NOQUEUE rejection after reconnect")
                except MySQLError as e2:
                    log_error(f"Failed to insert NOQUEUE rejection after reconnect: {e2}")



def unwrap_srs_address(address):
    """
    Unwrap an SRS (Sender Rewriting Scheme) address to get the original sender.
    
    SRS format: SRS0=hash=timestamp=originaldomain=localpart@forwardingdomain
    Example: SRS0=+FX2=5V=example.com=user@mydomain.net -> user@example.com
    
    Returns the original address if successfully unwrapped, or None if not an SRS address.
    """
    if not address:
        return None
    
    # Check if it's an SRS address (case-insensitive)
    if not address.upper().startswith('SRS0=') and not address.upper().startswith('SRS1='):
        return None
    
    try:
        # Split on @ to separate SRS part from forwarding domain
        parts = address.split('@')
        if len(parts) != 2:
            return None
        
        srs_part = parts[0]
        
        # Split SRS part by '='
        # Format: SRS0=hash=timestamp=originaldomain=localpart
        srs_fields = srs_part.split('=')
        
        if len(srs_fields) < 5:
            # Not enough fields for valid SRS
            return None
        
        # Extract original domain (position 3)
        original_domain = srs_fields[3]
        
        # Extract original localpart (position 4 onwards, may contain '=')
        original_localpart = '='.join(srs_fields[4:])
        
        # Reconstruct original address
        original_address = f"{original_localpart}@{original_domain}"
        
        log_debug(f"Unwrapped SRS: {address} -> {original_address}")
        return original_address
        
    except Exception as e:
        log_debug(f"Failed to unwrap SRS address {address}: {e}")
        return None


def should_track_recipient(orig_to, upstream_to):
    """
    Determine if a recipient should be tracked based on domain filters.
    Returns True if no filters configured, or if recipient matches filters.
    Excludes SRS rewritten bounce addresses.
    """
    # Exclude SRS rewritten addresses (bounce messages to external domains)
    if orig_to and orig_to.upper().startswith('SRS0='):
        return False
    if upstream_to and upstream_to.upper().startswith('SRS0='):
        return False
    
    # Get configured domains to track
    track_domains_str = config.get('filters', 'track_domains', fallback='').strip()
    
    # If no filter configured, track everything
    if not track_domains_str:
        return True
    
    # Parse comma-separated domains
    track_domains = [d.strip().lower() for d in track_domains_str.split(',') if d.strip()]
    
    if not track_domains:
        return True
    
    # Check orig_to
    if orig_to:
        orig_to_lower = orig_to.lower()
        # Handle local usernames (no domain)
        if '@' not in orig_to_lower:
            # Local username - check if upstream_to is in tracked domains
            if upstream_to:
                upstream_to_lower = upstream_to.lower()
                for domain in track_domains:
                    if upstream_to_lower.endswith('@' + domain) or upstream_to_lower.endswith('.' + domain):
                        return True
        else:
            # Full email address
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
#
# Database Functions
#
##############################################################################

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
        log_info(f"Connected to database: {config.get('database', 'database')}")
        return True
    except MySQLError as e:
        log_fatal(f"Database connection failed: {e}")
        return False


def reconnect_database():
    """Reconnect to database if connection is lost"""
    global db_connection
    
    try:
        if db_connection:
            db_connection.close()
    except:
        pass
    
    return connect_database()


def insert_mail_record(queue_id, data):
    """Insert a mail record into the database"""
    global db_connection
    
    # Handle multiple recipients
    recipients = data.get('recipients', [])
    if not recipients:
        # No delivery info yet, store what we have
        recipients = [{}]
    
    server_hostname = get_server_hostname()
    first_seen = data.get('first_seen')
    
    inserted_count = 0
    
    for recipient in recipients:
        orig_to = recipient.get('orig_to')
        upstream_to = recipient.get('upstream_to')
        
        # Apply domain filtering
        if not should_track_recipient(orig_to, upstream_to):
            log_debug(f"Skipping queue_id={queue_id}, recipient={upstream_to or orig_to} (not in tracked domains)")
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
            
            inserted_count += 1
            log_debug(f"Inserted record for queue_id={queue_id}, recipient={recipient.get('upstream_to', 'N/A')}")
            
        except MySQLError as e:
            log_error(f"Failed to insert record for queue_id={queue_id}: {e}")
            db_connection.rollback()
            
            # Try to reconnect
            if "MySQL server has gone away" in str(e) or "Lost connection" in str(e):
                log_warning("Database connection lost, attempting to reconnect...")
                if reconnect_database():
                    # Retry the insert
                    try:
                        cursor = db_connection.cursor()
                        cursor.execute(sql, values)
                        db_connection.commit()
                        cursor.close()
                        inserted_count += 1
                        log_info(f"Successfully inserted after reconnect: queue_id={queue_id}")
                    except MySQLError as e2:
                        log_error(f"Failed to insert after reconnect: {e2}")
    
    if inserted_count > 0:
        log_debug(f"Inserted {inserted_count} recipient(s) for queue_id={queue_id}")
    
    return inserted_count


##############################################################################
#
# State File Management
#
##############################################################################

def load_state():
    """Load last position from state file"""
    global last_file_position, last_inode
    
    state_file = config.get('state', 'state_file')
    
    if not os.path.exists(state_file):
        log_info("No state file found, starting from beginning of log")
        return
    
    try:
        with open(state_file, 'r') as f:
            state = json.load(f)
            last_file_position = state.get('position', 0)
            last_inode = state.get('inode')
            log_info(f"Loaded state: position={last_file_position}, inode={last_inode}")
    except Exception as e:
        log_warning(f"Failed to load state file: {e}, starting from beginning")


def save_state(position, inode):
    """Save current position to state file"""
    state_file = config.get('state', 'state_file')
    
    # Ensure directory exists
    state_dir = os.path.dirname(state_file)
    if state_dir and not os.path.exists(state_dir):
        try:
            os.makedirs(state_dir, exist_ok=True)
        except Exception as e:
            log_error(f"Failed to create state directory: {e}")
            return
    
    state = {
        'position': position,
        'inode': inode,
        'timestamp': datetime.now().isoformat(),
        'hostname': get_server_hostname()
    }
    
    try:
        # Write to temp file first, then rename (atomic operation)
        temp_file = state_file + '.tmp'
        with open(temp_file, 'w') as f:
            json.dump(state, f, indent=2)
        os.rename(temp_file, state_file)
        log_debug(f"Saved state: position={position}, inode={inode}")
    except Exception as e:
        log_error(f"Failed to save state file: {e}")


##############################################################################
#
# Log Parsing Functions
#
##############################################################################

# Regex patterns for different log line types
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


def parse_timestamp(log_line):
    """Extract timestamp from syslog line"""
    # Syslog format: Nov 13 13:44:37
    parts = log_line.split()
    if len(parts) < 3:
        return datetime.now()
    
    try:
        # Parse the timestamp and add current year
        timestamp_str = f"{parts[0]} {parts[1]} {parts[2]} {datetime.now().year}"
        timestamp = datetime.strptime(timestamp_str, "%b %d %H:%M:%S %Y")
        return timestamp
    except:
        return datetime.now()


def parse_log_line(line):
    """Parse a log line and extract relevant information"""
    timestamp = parse_timestamp(line)
    
    # Try each pattern
    for pattern_name, pattern in PATTERNS.items():
        match = pattern.search(line)
        if match:
            return {
                'pattern': pattern_name,
                'timestamp': timestamp,
                'match': match,
                'line': line  # Keep original line for policyd-spf
            }
    
    return None


def update_queue_data(queue_id, pattern, match, timestamp, line=None):
    """Update queue data based on parsed log line"""
    global queue_data, queue_last_seen, spf_results
    
    # Special handling for policyd-spf (no queue_id)
    if pattern == 'policyd_spf':
        spf_result = match.group(1)
        client_ip = match.group(2)
        # Store SPF result indexed by (client_ip, timestamp) for later lookup
        spf_results[(client_ip, timestamp)] = spf_result
        log_debug(f"Stored SPF result '{spf_result}' for IP {client_ip} at {timestamp}")
        return
    
    # Special handling for NOQUEUE rejections (immediate insertion)
    if pattern == 'noqueue_reject':
        client_hostname = match.group(1).strip()
        client_ip = match.group(2).strip()
        smtp_code = int(match.group(3))
        dsn_code = match.group(4)
        rejected_address = match.group(5)
        rejection_reason = match.group(6).strip()
        envelope_from = match.group(7)
        recipient_to = match.group(8)
        
        noqueue_data = {
            'timestamp': timestamp,
            'client_hostname': client_hostname,
            'client_ip': client_ip,
            'smtp_code': smtp_code,
            'dsn_code': dsn_code,
            'envelope_from': envelope_from,
            'orig_to': recipient_to,
            'upstream_to': recipient_to,
            'relay_message': rejection_reason
        }
        
        # Unwrap SRS address if present, otherwise use envelope_from as-is
        original_from = unwrap_srs_address(envelope_from)
        if original_from:
            noqueue_data['original_envelope_from'] = original_from
        else:
            # Not an SRS address, so original is the same as envelope_from
            noqueue_data['original_envelope_from'] = envelope_from
        
        # Insert immediately
        insert_noqueue_rejection(noqueue_data)
        return
    
    # Special handling for postscreen NOQUEUE rejections (immediate insertion)
    if pattern == 'noqueue_postscreen':
        client_ip = match.group(1).strip()
        port = match.group(2)
        smtp_code = int(match.group(3))
        dsn_code = match.group(4)
        rejection_reason = match.group(5).strip()
        envelope_from = match.group(6)
        recipient_to = match.group(7)
        
        noqueue_data = {
            'timestamp': timestamp,
            'client_hostname': 'unknown',  # postscreen doesn't log hostname
            'client_ip': client_ip,
            'smtp_code': smtp_code,
            'dsn_code': dsn_code,
            'envelope_from': envelope_from,
            'orig_to': recipient_to,
            'upstream_to': recipient_to,
            'relay_message': rejection_reason
        }
        
        # Unwrap SRS address if present, otherwise use envelope_from as-is
        original_from = unwrap_srs_address(envelope_from)
        if original_from:
            noqueue_data['original_envelope_from'] = original_from
        else:
            # Not an SRS address, so original is the same as envelope_from
            noqueue_data['original_envelope_from'] = envelope_from
        
        # Insert immediately
        insert_noqueue_rejection(noqueue_data)
        return
    
    if 'first_seen' not in queue_data[queue_id]:
        queue_data[queue_id]['first_seen'] = timestamp
    
    queue_last_seen[queue_id] = time.time()
    
    if pattern == 'client':
        queue_data[queue_id]['client_hostname'] = match.group(2).strip()
        client_ip = match.group(3).strip()
        queue_data[queue_id]['client_ip'] = client_ip
        
        # Look up SPF result from policyd-spf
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
        
        # Unwrap SRS address if present, otherwise use envelope_from as-is
        original_from = unwrap_srs_address(envelope_from)
        if original_from:
            queue_data[queue_id]['original_envelope_from'] = original_from
        else:
            # Not an SRS address, so original is the same as envelope_from
            queue_data[queue_id]['original_envelope_from'] = envelope_from
        
    elif pattern == 'smtp_delivery':
        # Multiple recipients possible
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
        
        # Parse SMTP code and message from status
        status_text = match.group(8)
        if 'said:' in status_text:
            # Extract SMTP code and message from bounce
            smtp_match = re.search(r'said: (\d+)', status_text)
            if smtp_match:
                recipient_data['smtp_code'] = int(smtp_match.group(1))
            
            # Extract relay message
            msg_match = re.search(r'said: \d+[^\]]+\[([^\]]+)\]', status_text)
            if msg_match:
                recipient_data['relay_message'] = msg_match.group(1).strip()
            else:
                # Try to get everything after "said:"
                msg_match = re.search(r'said: (.+)', status_text)
                if msg_match:
                    recipient_data['relay_message'] = msg_match.group(1).strip()
        elif 'status=sent' in status_text.lower():
            # Successful delivery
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


def process_stale_queues():
    """Process queue IDs that haven't seen activity for timeout period"""
    global queue_data, queue_last_seen
    
    timeout = config.getfloat('logging', 'queue_timeout', fallback=30)
    current_time = time.time()
    stale_queues = []
    
    for queue_id, last_seen in queue_last_seen.items():
        if current_time - last_seen >= timeout:
            stale_queues.append(queue_id)
    
    for queue_id in stale_queues:
        log_debug(f"Processing stale queue: {queue_id}")
        insert_mail_record(queue_id, queue_data[queue_id])
        
        # Clean up
        del queue_data[queue_id]
        del queue_last_seen[queue_id]
    
    # Also cleanup old unmatched SPF results
    cleanup_old_spf_results()
    
    if stale_queues:
        log_info(f"Processed {len(stale_queues)} stale queue(s)")


##############################################################################
#
# Log Tailing Functions
#
##############################################################################

def get_file_inode(filepath):
    """Get inode of file"""
    try:
        return os.stat(filepath).st_ino
    except OSError:
        return None


def tail_log_file():
    """Tail the log file in real-time with rotation detection"""
    global last_file_position, last_inode
    
    log_file = config.get('logging', 'log_file')
    rotation_check_interval = config.getfloat('system', 'rotation_check_interval', fallback=5)
    cleanup_interval = config.getfloat('logging', 'cleanup_interval', fallback=10)
    
    last_cleanup = time.time()
    last_rotation_check = time.time()
    
    # Open file with encoding error handling
    try:
        f = open(log_file, 'r', encoding='utf-8', errors='replace')
        current_inode = get_file_inode(log_file)
        
        # If we have state and inode matches, seek to saved position
        if last_inode and last_inode == current_inode:
            f.seek(last_file_position)
            log_info(f"Resumed from position {last_file_position}")
        else:
            # Start from beginning of file
            f.seek(0)
            last_file_position = 0
            log_info("Starting from beginning of log file")
        
        last_inode = current_inode
        
    except IOError as e:
        log_fatal(f"Cannot open log file {log_file}: {e}")
    
    write_status(f"Monitoring {log_file} for mail relay activity...")
    
    while True:
        current_time = time.time()
        
        # Check for file rotation
        if current_time - last_rotation_check >= rotation_check_interval:
            current_inode = get_file_inode(log_file)
            
            if current_inode != last_inode:
                log_info("Log file rotation detected, reopening file")
                f.close()
                
                # Save state before reopening
                save_state(0, current_inode)
                
                try:
                    f = open(log_file, 'r', encoding='utf-8', errors='replace')
                    last_inode = current_inode
                    last_file_position = 0
                except IOError as e:
                    log_error(f"Cannot reopen log file: {e}")
                    time.sleep(5)
                    continue
            
            last_rotation_check = current_time
        
        # Process stale queues periodically
        if current_time - last_cleanup >= cleanup_interval:
            process_stale_queues()
            last_cleanup = current_time
            
            # Save state periodically
            save_state(last_file_position, last_inode)
        
        # Read new lines
        line = f.readline()
        
        if not line:
            # No new data, sleep briefly
            time.sleep(0.1)
            continue
        
        line = line.strip()
        if not line:
            continue
        
        # Update position
        last_file_position = f.tell()
        
        # Parse and process line
        try:
            parsed = parse_log_line(line)
            if parsed:
                pattern = parsed['pattern']
                
                # policyd-spf, noqueue_reject, and noqueue_postscreen don't have a queue_id
                if pattern in ('policyd_spf', 'noqueue_reject', 'noqueue_postscreen'):
                    update_queue_data(
                        None,  # No queue_id
                        pattern,
                        parsed['match'],
                        parsed['timestamp'],
                        parsed.get('line')
                    )
                else:
                    queue_id = parsed['match'].group(1)
                    update_queue_data(
                        queue_id,
                        pattern,
                        parsed['match'],
                        parsed['timestamp'],
                        parsed.get('line')
                    )
        except Exception as e:
            log_debug(f"Error parsing log line: {e}")
            # Continue processing other lines
            continue


##############################################################################
#
# Output and Logging Message Functions
#
##############################################################################

def write_out(message):
    info = {
        'levelname': 'OUTPUT',
        'asctime': time.strftime(DEFAULT_TIME_FORMAT, time.localtime()),
        'message': message
    }
    print(LOGGING_FORMAT % info)


def write_status(message):
    """Write status message to stderr (for progress updates independent of logging)"""
    info = {
        'levelname': 'STATUS',
        'asctime': time.strftime(DEFAULT_TIME_FORMAT, time.localtime()),
        'message': message
    }
    print(LOGGING_FORMAT % info, file=sys.stderr, flush=True)


def log_fatal(msg, exit_code=-1):
    logging.critical("Fatal Err: %s\n" % msg)
    sys.exit(exit_code)


def log_warning(msg):
    logging.warning(msg)


def log_error(msg):
    logging.error(msg)


def log_info(msg):
    logging.info(msg)


def log_debug(msg):
    logging.debug(msg)


##############################################################################
#
# Main Function
#
##############################################################################

def main():
    global config
    
    parser = argparse.ArgumentParser(
        description='Mail Relay Log Tracker - Monitor Postfix logs and track relay statistics',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s -c mail_relay_tracker.conf -v
  %(prog)s --config /etc/mail_relay_tracker.conf -vv
        """
    )
    parser.add_argument('-c', '--config', 
                        default='mail_relay_tracker.conf',
                        help='Path to configuration file (default: mail_relay_tracker.conf)')
    parser.add_argument('-v', action='store_true', default=False,
                        help='Print extra info (INFO level)')
    parser.add_argument('-vv', action='store_true', default=False,
                        help='Print even more info (DEBUG level)')
    args = parser.parse_args()
    
    ######################################
    # Establish LOGLEVEL
    ######################################
    if args.vv:
        logging.basicConfig(format=LOGGING_FORMAT, datefmt=DEFAULT_TIME_FORMAT, level=logging.DEBUG)
    elif args.v:
        logging.basicConfig(format=LOGGING_FORMAT, datefmt=DEFAULT_TIME_FORMAT, level=logging.INFO)
    else:
        logging.basicConfig(format=LOGGING_FORMAT, datefmt=DEFAULT_TIME_FORMAT, level=logging.WARNING)
    
    ######################################
    # Load Configuration
    ######################################
    log_info(f"Loading configuration from {args.config}")
    config = load_config(args.config)
    
    ######################################
    # Connect to Database
    ######################################
    if not connect_database():
        return 1
    
    ######################################
    # Load State
    ######################################
    load_state()
    
    ######################################
    # Start Tailing Log
    ######################################
    try:
        tail_log_file()
    except KeyboardInterrupt:
        log_info("Received interrupt signal, shutting down...")
        
        # Process remaining queues
        log_info("Processing remaining queue data...")
        for queue_id in list(queue_data.keys()):
            insert_mail_record(queue_id, queue_data[queue_id])
        
        # Save final state
        save_state(last_file_position, last_inode)
        
        # Close database
        if db_connection:
            db_connection.close()
        
        write_status("Shutdown complete")
        return 0
    except Exception as e:
        log_fatal(f"Unexpected error: {e}")
        return 1


#
# Initial Setup and call to main()
#
if __name__ == '__main__':
    sys.stdout = os.fdopen(sys.stdout.fileno(), 'w', 1)  # reopen STDOUT unbuffered
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(1)
