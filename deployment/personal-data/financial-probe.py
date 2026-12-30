import argparse
import datetime
import fcntl
import getpass
import hashlib
import json
import os
import re
import signal
import stat
import subprocess
import sys
import urllib.request
import uuid
import warnings
from pathlib import Path


ACTIVATION = '8adcebadbd741d82dc564dbf718ee9fcfb0fec88'
ACTIVATION_SHA256 = '336e102b922dd2c90bfacb3eb871f1f66a436e772e0a6e4f26588456c9a9c466'
PAYLOAD_SHA256 = 'c58da7d1d2042290cc5e5fddbfc4347cbe4a6525b0286f7a383d7f20d0d65146'
STATE = Path('/var/lib/alan-financial-probe')
CODE = Path('/opt/alan-financial-probe')
NAME = 'alan-financial-contract-probe'


class Refused(Exception):
    def __init__(self, code):
        self.code = code


def require(condition, code):
    if not condition:
        raise Refused(code)


def download(url, expected):
    with urllib.request.urlopen(url, timeout=30) as response:
        require(response.geturl() == url, 'source_redirect_refused')
        data = response.read(65537)
    require(len(data) <= 65536 and hashlib.sha256(data).hexdigest() == expected, 'source_checksum')
    return data


def load_activation():
    source = download('https://raw.githubusercontent.com/lwhit24/alan/' + ACTIVATION + '/deployment/personal-data/activate.py', ACTIVATION_SHA256)
    namespace = {'__name__': 'verified_activation'}
    exec(compile(source, '<verified-activation>', 'exec'), namespace)
    return namespace


def private_choice(accounts):
    require(sys.stdin.isatty(), 'interactive_root_console_required')
    with open('/dev/tty', 'w') as terminal:
        terminal.write('Private account selection. Do not share this list or a screenshot.\n')
        for index, account in enumerate(accounts, 1):
            terminal.write(str(index) + ': ' + json.dumps({key: account[key] for key in ['account_name', 'institution_name', 'currency']}, ensure_ascii=True) + '\n')
        terminal.flush()
        with warnings.catch_warnings():
            warnings.simplefilter('error', getpass.GetPassWarning)
            try:
                choice = getpass.getpass('Account number (hidden): ', stream=terminal)
            except (getpass.GetPassWarning, EOFError):
                raise Refused('private_entry_unavailable') from None
    require(re.fullmatch('[1-9][0-9]?', choice) is not None and 1 <= int(choice) <= len(accounts), 'private_choice_invalid')
    return accounts[int(choice) - 1]['account_id']


class Probe:
    def __init__(self, activation, m, engine):
        self.activation, self.m, self.engine, self.record = activation, m, engine, None
        self.guard = activation['Activation'](m, engine)

    def save(self, stage):
        self.record['stage'] = stage
        self.m['atomic'](STATE / 'probe.json', self.record)
        print(json.dumps({'ok': True, 'stage': stage}), flush=True)

    def context(self):
        a, m = self.activation, self.m
        for path in [a['STATE'], a['CONFIG']]:
            m['trusted'](path, directory=True, private=True)
        m['trusted'](a['CODE'], directory=True)
        journal = a['STATE'] / 'activation.json'
        m['trusted'](journal, private=True)
        record = json.loads(journal.read_bytes())
        require(record.get('revision') == ACTIVATION and record.get('stage') == 'complete' and not record.get('failed_stage') and record.get('files') == a['PINS'], 'activation_not_complete')
        for name, checksum in a['PINS'].items():
            path = a['CODE'] / name
            m['trusted'](path)
            require(m['digest'](path.read_bytes()) == checksum, 'activation_source_changed')
        self.engine.check_files()
        require(all(item['running'] and item['health'] == 'healthy' for item in self.engine.matching_containers().values()), 'personal_services_not_healthy')
        before = m['production_snapshot']()
        require(before == record['application_before'], 'application_changed')
        prior = a['Activation'](m, self.engine)
        prior.record = record
        require(prior.matching('sql')['running'], 'sql_service_not_running')
        require(a['network'](m, before['containers']['server']['id'], 'outbound', False)['Id'] == record['outbound_network'], 'outbound_network_changed')
        a['bound_key'](self.engine, m)
        source = str(uuid.UUID(record['source_id']))
        require(self.engine.sql(("SELECT enabled FROM warehouse.sources WHERE source_id='" + source + "' AND provider='lunchflow'").encode()).strip() == b't', 'source_paused_or_missing')
        rows = self.engine.sql(("SELECT coalesce(json_agg(a ORDER BY account_id),'[]') FROM (SELECT account_id,account_name,institution_name,currency FROM analysis.accounts_current WHERE source_id='" + source + "') a").encode())
        accounts = json.loads(rows)
        require(len(accounts) == 37 and all(isinstance(item.get('account_id'), str) and re.fullmatch('[0-9]{1,16}', item['account_id']) and int(item['account_id']) <= 9007199254740991 for item in accounts), 'account_inventory_changed')
        return record, accounts

    def prepare(self, revision, prior, account, source):
        m = self.m
        require(m['digest'](source) == PAYLOAD_SHA256 and len(source) <= 65536, 'financial_payload_checksum')
        for path in [STATE, CODE]:
            require(not path.exists() and not path.is_symlink(), 'probe_state_exists')
            require(os.stat(path.parent).st_dev == os.stat('/').st_dev, 'probe_backup_filesystem')
        require(not m['docker']('ps', '-aq', '--filter', 'name=^/' + NAME + '$').strip(), 'probe_container_exists')
        m['directory_new'](STATE)
        self.record = {'version': 1, 'revision': revision, 'payload_sha256': PAYLOAD_SHA256, 'application_before': prior['application_before'], 'containers': {}, 'financial_data_stored': False}
        self.save('preparing')
        m['directory_new'](CODE)
        os.chmod(CODE, 0o755)
        m['write_new'](CODE / 'financial-contract.mjs', source, 0o444)
        today = datetime.datetime.now(datetime.timezone.utc).date()
        request = {'key': self.activation['bound_key'](self.engine, m), 'accountId': int(account), 'from': (today - datetime.timedelta(days=6)).isoformat(), 'to': today.isoformat()}
        self.save('creating_probe')
        identity = m['docker']('create', '--name', NAME, '--pull=never', '--log-driver=none', '--network', prior['outbound_network'], '--user=1000:1000', '--memory=256m', '--cpus=.25', '--pids-limit=64', '--cap-drop=ALL', '--security-opt=no-new-privileges:true', '--read-only', '--entrypoint=node', '-e', 'NODE_OPTIONS=--max-old-space-size=128', '--label', 'alan.financial.probe=' + revision, '--mount', 'type=bind,src=' + str(CODE / 'financial-contract.mjs') + ',dst=/probe.mjs,readonly', '-i', prior['runtime_image'], '/probe.mjs').decode().strip()
        self.record['containers']['probe'] = {**m['preserved'](m['inspect_container'](identity)), 'networks': self.guard.networks(identity)}
        self.guard.record = self.record
        self.save('probe_ready')
        return request

    def execute(self, request):
        _, accounts = self.context()
        require(any(int(account['account_id']) == request['accountId'] for account in accounts), 'selected_account_changed')
        identity = self.guard.matching('probe')['id']
        self.save('financial_requests_attempting')
        result = subprocess.run(['docker', '--host=unix:///var/run/docker.sock', 'start', '-a', '-i', identity], input=json.dumps(request).encode(), capture_output=True, timeout=85, env={'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin', 'LANG': 'C.UTF-8'})
        require(len(result.stdout) <= 16384, 'probe_report_limit')
        try:
            report = json.loads(result.stdout)
        except (ValueError, UnicodeError):
            raise Refused('probe_report_invalid') from None
        state = json.loads(self.m['docker']('inspect', '--format', '{{json .State}}', identity))
        if result.returncode or state['ExitCode'] or state['Running'] or state['OOMKilled']:
            error = Refused('financial_probe_failed')
            if isinstance(report, dict) and re.fullmatch('(financial_probe_request_invalid|balance_contract_changed|transactions_contract_changed|transaction_account_scope_mismatch|transaction_fields_changed|provider_timeout|provider_transport_error|provider_redirect_refused|provider_http_error|response_content_type|response_size_limit|provider_body_transport_error|response_json_invalid|financial_probe_failed)', str(report.get('code'))):
                error.worker_code = report['code']
                if type(report.get('http_status')) is int and 100 <= report['http_status'] <= 599:
                    error.http_status = report['http_status']
            raise error
        require(isinstance(report, dict) and report.get('ok') is True and report.get('stage') == 'financial_contract_observed' and report.get('requests_completed') == 3 and report.get('financial_data_stored') is False, 'probe_report_contract')
        require(self.m['production_snapshot']() == self.record['application_before'], 'application_changed')
        self.engine.check_files()
        self.guard.matching('probe')
        self.record['report'] = report
        self.save('complete')
        return {**report, 'application_preserved': True}

    def stop(self):
        for name in self.record['containers']:
            current = self.guard.matching(name)
            if current['running']:
                self.m['docker']('stop', '--time=30', current['id'], timeout=60)
            require(not self.guard.matching(name)['running'], 'probe_stop_failed')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--revision', required=True)
    parser.add_argument('--approve-financial-contract-probe', action='store_true')
    args = parser.parse_args()
    require(os.geteuid() == 0 and sys.stdin.isatty() and args.approve_financial_contract_probe, 'financial_probe_approval_required')
    require(re.fullmatch('[a-f0-9]{40}', args.revision), 'probe_revision')
    a = load_activation()
    m = a['load_installer']()
    lock = Path('/var/lib/alan-operations/operations.lock')
    m['trusted'](lock, private=True)
    with lock.open('r') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused('operation_busy') from None
        for path in [STATE, CODE]:
            m['trusted'](path.parent, directory=True)
            require(not path.exists() and not path.is_symlink(), 'probe_state_exists')
        engine = m['Installation'](Path('/opt/alan-personal-data'), Path('/etc/alan-personal-data'), Path('/var/lib/alan-personal-data'))
        engine.load(a['INSTALLATION'])
        probe = Probe(a, m, engine)
        prior, accounts = probe.context()
        account = private_choice(accounts)
        source = download('https://raw.githubusercontent.com/lwhit24/alan/' + args.revision + '/deployment/personal-data/financial-contract.mjs', PAYLOAD_SHA256)
        try:
            request = probe.prepare(args.revision, prior, account, source)
            return probe.execute(request)
        except BaseException as error:
            if probe.record:
                probe.record['failed_stage'] = probe.record['stage']
                probe.record['failure_code'] = getattr(error, 'code', type(error).__name__)
                try:
                    probe.stop()
                    probe.save('stopped_after_failure')
                except BaseException:
                    probe.save('inspection_required')
            raise


if __name__ == '__main__':
    def interrupted(signum, frame):
        raise Refused('interrupted')
    for number in [signal.SIGINT, signal.SIGHUP, signal.SIGTERM]:
        signal.signal(number, interrupted)
    try:
        print(json.dumps(main(), sort_keys=True), flush=True)
    except BaseException as error:
        result = {'ok': False, 'code': getattr(error, 'code', type(error).__name__), 'automatic_retry_supported': False, 'financial_data_stored': False}
        for field in ['worker_code', 'http_status', 'sqlstate']:
            if getattr(error, field, None) is not None:
                result[field] = getattr(error, field)
        print(json.dumps(result, sort_keys=True), flush=True)
        raise SystemExit(1)
