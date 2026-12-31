import argparse
import datetime
import fcntl
import hashlib
import json
import os
import re
import sys
import urllib.request
import uuid
from pathlib import Path


ACTIVATION = '8adcebadbd741d82dc564dbf718ee9fcfb0fec88'
ACTIVATION_SHA256 = '336e102b922dd2c90bfacb3eb871f1f66a436e772e0a6e4f26588456c9a9c466'
CAPTURE_REVISION = 'a8865c3489c91d66100b23d75ded29043c3b9738'
CAPTURE_STATE = Path('/var/lib/alan-financial-ingest/installation.json')
CONNECTION_KEYS = ('connection_id', 'connectionId')
PARENT_KEYS = ('parent_account_id', 'parentAccountId', 'parent_id', 'parentId')
OWNERSHIP_KEYS = ('ownership', 'ownership_type', 'ownershipType', 'is_joint', 'isJoint')
TYPE_KEYS = ('account_type', 'accountType', 'type', 'is_pot', 'isPot')


class Refused(Exception):
    def __init__(self, code):
        self.code = code


def require(condition, code):
    if not condition:
        raise Refused(code)


def load_activation():
    url = 'https://raw.githubusercontent.com/lwhit24/alan/' + ACTIVATION + '/deployment/personal-data/activate.py'
    with urllib.request.urlopen(url, timeout=30) as response:
        require(response.geturl() == url, 'source_redirect_refused')
        content = response.read(65537)
    require(len(content) <= 65536 and hashlib.sha256(content).hexdigest() == ACTIVATION_SHA256, 'activation_source_checksum')
    namespace = {'__name__': 'verified_inventory_activation'}
    exec(compile(content, '<verified-inventory-activation>', 'exec'), namespace)
    return namespace


def read_source(m, path=CAPTURE_STATE):
    m['trusted'](path.parent, directory=True, private=True)
    m['trusted'](path, private=True)
    record = json.loads(path.read_bytes())
    require(record.get('revision') == CAPTURE_REVISION and record.get('stage') == 'complete' and not record.get('failed_stage'), 'financial_installation_not_complete')
    return str(uuid.UUID(record['source_id']))


def snapshot_query(source):
    source = str(uuid.UUID(source))
    return """BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL search_path=pg_catalog,warehouse,analysis;
SET LOCAL statement_timeout='5000ms';
SET LOCAL lock_timeout='500ms';
SET LOCAL idle_in_transaction_session_timeout='5000ms';
WITH latest AS (
  SELECT b.batch_id,b.retrieved_at FROM warehouse.observation_batches b
  WHERE b.source_id='""" + source + """' AND b.record_type='account' AND b.coverage_complete
  ORDER BY b.retrieved_at DESC,b.batch_id DESC LIMIT 1
)
SELECT json_build_object(
  'transaction_read_only',current_setting('transaction_read_only'),
  'provider',(SELECT s.provider FROM warehouse.sources s WHERE s.source_id='""" + source + """'),
  'source_enabled',(SELECT s.enabled FROM warehouse.sources s WHERE s.source_id='""" + source + """'),
  'inventory_retrieved_at',(SELECT retrieved_at FROM latest),
  'inventory',coalesce((SELECT json_agg(json_build_object('account_id',o.source_record_id,'payload',o.payload,'source_refreshed_at',o.source_refreshed_at) ORDER BY o.source_record_id)
    FROM warehouse.observations o JOIN latest l ON l.batch_id=o.batch_id),'[]'::json),
  'financial',coalesce((SELECT json_agg(json_build_object('account_id',f.account_id,'transaction_count',f.transaction_count,'settled_count',f.settled_count,'pending_count',f.pending_count) ORDER BY f.account_id)
    FROM analysis.financial_coverage f WHERE f.source_id='""" + source + """'),'[]'::json),
  'balance_snapshot_count',(SELECT count(*) FROM analysis.balances_latest b WHERE b.source_id='""" + source + """'),
  'stored_financial_capture_count',(SELECT count(*) FROM warehouse.financial_captures c WHERE c.source_id='""" + source + """')
) AS snapshot;
ROLLBACK;"""


def read_snapshot(m, engine, source):
    expected = engine.record['containers']['warehouse']
    actual = m['inspect_container'](expected['id'])
    require(m['preserved'](actual) == expected and actual['reference'] == m['IMAGES']['warehouse'], 'warehouse_identity_changed')
    require(actual['running'] and actual['health'] == 'healthy', 'warehouse_not_healthy')
    try:
        output = m['docker']('exec', '-i', actual['id'], 'psql', '-X', '-qAt', '-U', 'warehouse_admin', '-d', 'personal', '-v', 'ON_ERROR_STOP=1', '-v', 'VERBOSITY=sqlstate', data=snapshot_query(source).encode(), timeout=15)
    except m['Refused'] as error:
        match = re.search(rb'ERROR:\s+([A-Z0-9]{5})', getattr(error, 'stderr', b''))
        if match:
            error.sqlstate = match[1].decode()
        raise
    result = json.loads(output)
    require(result.get('provider') == 'lunchflow', 'inventory_source_changed')
    return result


def present(payload, keys):
    return any(key in payload and payload[key] is not None for key in keys)


def scalar(payload, keys):
    for key in keys:
        value = payload.get(key)
        if type(value) is int or (isinstance(value, str) and value.strip()):
            return value
    return None


def inventory_rows(snapshot):
    rows = snapshot.get('inventory')
    require(isinstance(rows, list) and len(rows) <= 1000, 'inventory_snapshot_contract')
    seen = set()
    for row in rows:
        require(isinstance(row, dict) and isinstance(row.get('payload'), dict), 'inventory_snapshot_contract')
        identity = row.get('account_id')
        value = row['payload'].get('id')
        require(isinstance(identity, str) and re.fullmatch('[0-9]{1,16}', identity) and type(value) is int and 0 <= value <= 9007199254740991 and str(value) == identity and identity not in seen, 'inventory_identity_contract')
        seen.add(identity)
    return rows


def age_band(value, now):
    if not isinstance(value, str):
        return 'unknown'
    try:
        stamp = datetime.datetime.fromisoformat(value.replace('Z', '+00:00'))
        if stamp.tzinfo is None:
            return 'unknown'
        seconds = (now - stamp).total_seconds()
    except (ValueError, TypeError, OverflowError):
        return 'unknown'
    if seconds < 0:
        return 'future'
    if seconds < 86400:
        return 'under_one_day'
    return 'one_to_seven_days' if seconds <= 604800 else 'older_than_week'


def report_snapshot(snapshot, now=None):
    require(snapshot.get('transaction_read_only') == 'on' and type(snapshot.get('source_enabled')) is bool, 'read_only_snapshot_contract')
    rows = inventory_rows(snapshot)
    financial = snapshot.get('financial')
    require(isinstance(financial, list) and len(financial) <= 1000, 'financial_snapshot_contract')
    account_ids = {row['account_id'] for row in rows}
    financial_ids = set()
    settled = pending = 0
    for item in financial:
        require(isinstance(item, dict) and isinstance(item.get('account_id'), str) and re.fullmatch('[0-9]{1,16}', item['account_id']) and item['account_id'] not in financial_ids, 'financial_snapshot_contract')
        require(all(type(item.get(key)) is int and 0 <= item[key] <= 1000 for key in ['transaction_count', 'settled_count', 'pending_count']) and item['settled_count'] + item['pending_count'] == item['transaction_count'], 'financial_snapshot_contract')
        financial_ids.add(item['account_id'])
        settled += item['settled_count']
        pending += item['pending_count']
    require(type(snapshot.get('balance_snapshot_count')) is int and 0 <= snapshot['balance_snapshot_count'] <= 1000 and type(snapshot.get('stored_financial_capture_count')) is int and 0 <= snapshot['stored_financial_capture_count'] <= 9223372036854775807, 'financial_snapshot_contract')
    connections = {json.dumps([type(value).__name__, value]) for row in rows if (value := scalar(row['payload'], CONNECTION_KEYS)) is not None}
    return {
        'ok': True, 'stage': 'stored_inventory_audited', 'read_only_verified': True,
        'provider_requests_made': 0, 'financial_records_written': 0, 'provider_credential_used': False,
        'credential_decryption_performed': False, 'source_enabled': snapshot['source_enabled'],
        'inventory_account_count': len(rows),
        'inventory_snapshot_age_band': age_band(snapshot.get('inventory_retrieved_at'), now or datetime.datetime.now(datetime.timezone.utc)),
        'accounts_with_stored_connection_metadata': sum(present(row['payload'], CONNECTION_KEYS) for row in rows),
        'distinct_stored_connection_values': len(connections),
        'accounts_with_type_metadata': sum(present(row['payload'], TYPE_KEYS) for row in rows),
        'accounts_with_ownership_metadata': sum(present(row['payload'], OWNERSHIP_KEYS) for row in rows),
        'accounts_with_candidate_parent_metadata': sum(present(row['payload'], PARENT_KEYS) for row in rows),
        'accounts_with_recorded_source_refresh': sum(row.get('source_refreshed_at') is not None for row in rows),
        'financial_account_count': len(financial_ids),
        'accounts_without_financial_capture': len(account_ids - financial_ids),
        'financial_accounts_missing_from_inventory': len(financial_ids - account_ids),
        'balance_snapshot_count': snapshot['balance_snapshot_count'],
        'stored_financial_capture_count': snapshot['stored_financial_capture_count'],
        'visible_settled_transaction_count': settled, 'visible_pending_transaction_count': pending,
        'live_rest_inventory_verified': False, 'intended_account_coverage_verified': False,
        'ownership_semantics_verified': False, 'account_pot_relationships_verified': False,
        'source_freshness_verified': False, 'historical_coverage_verified': False,
        'pending_reconciliation_verified': False, 'expenditure_model_enabled': False,
    }


def private_text(snapshot):
    rows = inventory_rows(snapshot)
    lines = ['Private stored inventory review. Do not share this list or a screenshot.', 'Compare these entries with the accounts you expect. Types and relationship metadata are unverified.']
    groups = {}
    for index, row in enumerate(rows, 1):
        payload = row['payload']
        value = scalar(payload, CONNECTION_KEYS)
        group = None
        if value is not None:
            key = json.dumps([type(value).__name__, value])
            group = groups.setdefault(key, 'C' + str(len(groups) + 1))
        entry = {'row': index, 'name': scalar(payload, ('name',)), 'institution': scalar(payload, ('institution_name', 'institutionName')), 'currency': scalar(payload, ('currency',)), 'status': scalar(payload, ('status',)), 'reported_type': scalar(payload, ('account_type', 'accountType', 'type')), 'stored_connection_group': group, 'candidate_parent_metadata_present': present(payload, PARENT_KEYS), 'ownership_metadata_present': present(payload, OWNERSHIP_KEYS)}
        entry = {key: value[:120] if isinstance(value, str) else value for key, value in entry.items()}
        lines.append(json.dumps(entry, ensure_ascii=True))
    lines.append('Review intended banks, Personal/Joint, credit-card and pot coverage privately. Return only the final JSON and whether coverage is complete or how many entries are missing.')
    return '\n'.join(lines) + '\n'


def private_review(snapshot):
    require(sys.stdin.isatty(), 'private_terminal_required')
    try:
        descriptor = os.open('/dev/tty', os.O_WRONLY | os.O_NOCTTY)
    except OSError:
        raise Refused('private_terminal_required') from None
    try:
        require(os.isatty(descriptor), 'private_terminal_required')
        output = private_text(snapshot).encode('utf8')
        with os.fdopen(descriptor, 'wb', closefd=False) as terminal:
            terminal.write(output)
            terminal.flush()
    finally:
        os.close(descriptor)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--private-review', action='store_true')
    args = parser.parse_args()
    require(os.geteuid() == 0, 'root_required')
    if args.private_review:
        require(sys.stdin.isatty(), 'private_terminal_required')
    activation = load_activation()
    m = activation['load_installer']()
    lock = Path('/var/lib/alan-operations/operations.lock')
    m['trusted'](lock, private=True)
    with lock.open('r') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused('operation_busy') from None
        source = read_source(m)
        engine = m['Installation'](Path('/opt/alan-personal-data'), Path('/etc/alan-personal-data'), Path('/var/lib/alan-personal-data'))
        engine.load(activation['INSTALLATION'])
        snapshot = read_snapshot(m, engine, source)
        report = report_snapshot(snapshot)
        if args.private_review:
            private_review(snapshot)
        return report


if __name__ == '__main__':
    try:
        print(json.dumps(main(), sort_keys=True), flush=True)
    except BaseException as error:
        result = {'ok': False, 'code': getattr(error, 'code', type(error).__name__), 'provider_requests_made': 0, 'financial_records_written': 0}
        if re.fullmatch('[A-Z0-9]{5}', getattr(error, 'sqlstate', '') or ''):
            result['sqlstate'] = error.sqlstate
        print(json.dumps(result, sort_keys=True), flush=True)
        raise SystemExit(1)
