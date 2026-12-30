import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import re
import runpy
import signal
import socket
import ssl
import stat
import sys
import urllib.error
import urllib.request
from pathlib import Path


REVISION = 'b12ae207c1bbb7b2290889c8c7f58115cafecf78'
INSTALLER_SHA256 = 'a769fcad2eef5079faa0768b3aa5ae00147e5b6a0785f483f7f5d7834dbcff08'
ACCOUNTS_URL = 'https://www.lunchflow.app/api/v1/accounts'


class Refused(Exception):
    def __init__(self, code, http_status=None):
        self.code, self.http_status = code, http_status


def require(condition, code):
    if not condition:
        raise Refused(code)


def load_installer(package):
    source = package / 'install.py'
    for path, directory in [(package, True), (source, False)]:
        info = path.lstat()
        require(info.st_uid == 0 and not info.st_mode & (0o077 if directory else 0o022), 'cached_package_permissions')
        require(stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode), 'cached_package_type')
    require(source.stat().st_size <= 65536 and hashlib.sha256(source.read_bytes()).hexdigest() == INSTALLER_SHA256, 'cached_installer_checksum')
    m = runpy.run_path(str(source))
    m['payload'](package)
    return m



class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, stream, code, message, headers, new_url):
        return None


@contextlib.contextmanager
def request_deadline(seconds):
    def expired(signum, frame):
        raise Refused('provider_deadline')
    previous = signal.signal(signal.SIGALRM, expired)
    timer = signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        if timer[0]:
            signal.setitimer(signal.ITIMER_REAL, *timer)


def fetch_accounts(url, key, timeout=20, deadline=45):
    require(isinstance(key, str) and 1 <= len(key) <= 4096 and all(33 <= ord(char) <= 126 for char in key), 'invalid_credential')
    request = urllib.request.Request(url, headers={'x-api-key': key, 'accept': 'application/json'}, method='GET')
    with request_deadline(deadline):
        try:
            with urllib.request.build_opener(NoRedirect).open(request, timeout=timeout) as response:
                if response.status != 200:
                    raise Refused('unexpected_http_status', response.status)
                if response.headers.get_content_type() != 'application/json':
                    raise Refused('response_content_type', 200)
                content = response.read(1048577)
        except urllib.error.HTTPError as error:
            status = error.code
            error.close()
            raise Refused('redirect_refused' if 300 <= status < 400 else 'provider_http_error', status) from None
        except TimeoutError:
            raise Refused('provider_timeout') from None
        except urllib.error.URLError as error:
            reason = error.reason
            failure = Refused('provider_timeout' if isinstance(reason, TimeoutError) else 'provider_tls_error' if isinstance(reason, ssl.SSLError) else 'provider_dns_error' if isinstance(reason, socket.gaierror) else 'provider_transport_error')
            if type(getattr(reason, 'errno', None)) is int:
                failure.transport_errno = reason.errno
            raise failure from None
    if len(content) > 1048576:
        raise Refused('response_size_limit', 200)
    try:
        value = json.loads(content)
    except (UnicodeError, ValueError):
        raise Refused('response_json_invalid', 200) from None
    if not isinstance(value, dict) or not isinstance(value.get('accounts'), list) or len(value['accounts']) > 1000:
        raise Refused('accounts_contract_invalid', 200)
    identifiers = set()
    kinds = set()
    for account in value['accounts']:
        identity = account.get('id') if isinstance(account, dict) else None
        integer = type(identity) is int and identity >= 0
        string = isinstance(identity, str) and 1 <= len(identity) <= 1000
        if not (integer or string) or (type(identity), identity) in identifiers:
            raise Refused('account_identifier_contract_invalid', 200)
        identifiers.add((type(identity), identity))
        kinds.add('integer' if integer else 'string')
    total = value.get('total')
    if total is not None and (type(total) is not int or not 0 <= total <= 1000):
        raise Refused('account_total_contract_invalid', 200)
    return {'ok': True, 'stage': 'authenticated', 'account_count': len(identifiers), 'account_id_type': next(iter(kinds)) if len(kinds) == 1 else 'mixed' if kinds else 'none', 'reported_total_matches': None if total is None else total == len(identifiers), 'real_data_ingested': False}


def read_bound_key(engine):
    require(engine.record.get('version') == 1 and engine.record.get('stage') == 'complete' and not engine.record.get('failed_stage'), 'installation_not_complete')
    metadata = engine.record.get('provider_credentials', {}).get('lunchflow')
    require(isinstance(metadata, dict) and metadata.get('used') is False and not metadata.get('probe'), 'probe_not_eligible')
    require(metadata.get('algorithm') == 'pbkdf2-sha256' and type(metadata.get('iterations')) is int and metadata['iterations'] == 600000, 'credential_verifier_contract')
    require(isinstance(metadata.get('salt'), str) and re.fullmatch('[a-f0-9]{32}', metadata['salt']) is not None and isinstance(metadata.get('verifier'), str) and re.fullmatch('[a-f0-9]{64}', metadata['verifier']) is not None, 'credential_verifier_format')
    engine.check_files()
    m = engine.install.__func__.__globals__
    target = engine.config / 'secrets/lunchflow_api_key'
    m['trusted'](target, private=True)
    info = target.lstat()
    require(stat.S_IMODE(info.st_mode) == 0o400 and info.st_gid == 0 and 1 <= info.st_size <= 4096, 'credential_file_contract')
    value = target.read_bytes()
    verifier = hashlib.pbkdf2_hmac('sha256', value, bytes.fromhex(metadata['salt']), metadata['iterations'])
    require(hmac.compare_digest(verifier.hex(), metadata['verifier']), 'credential_binding_changed')
    require(all(33 <= char <= 126 for char in value), 'invalid_credential')
    return value.decode('ascii'), metadata


def execute_probe(engine, verify_application, endpoint=ACCOUNTS_URL):
    key, metadata = read_bound_key(engine)
    require(all(item['running'] and item['health'] == 'healthy' for item in engine.matching_containers().values()), 'personal_services_not_healthy')
    require(verify_application() == engine.record['application_before'], 'application_changed_since_install')
    metadata['used'] = True
    metadata['probe'] = {'status': 'attempting'}
    try:
        engine.save('complete')
    except BaseException:
        raise Refused('probe_journal_uncertain') from None
    result = None
    try:
        result = fetch_accounts(endpoint, key)
        require(verify_application() == engine.record['application_before'], 'application_changed')
        metadata['probe'] = {'status': 'complete', 'http_status': 200, **{name: result[name] for name in ['account_count', 'account_id_type', 'reported_total_matches']}}
        engine.save('complete')
        return {**result, 'application_preserved': True, 'credential_use_attempted': True}
    except BaseException as error:
        error.credential_use_attempted = True
        if result is not None and getattr(error, 'http_status', None) is None:
            error.http_status = 200
        metadata['probe'] = {'status': 'failed', 'code': getattr(error, 'code', type(error).__name__)}
        if getattr(error, 'http_status', None) is not None:
            metadata['probe']['http_status'] = error.http_status
        try:
            engine.save('complete')
        except BaseException:
            error.probe_state_uncertain = True
        raise


def main():
    require(sys.argv[1:] == ['--approve-api-probe'], 'api_probe_approval_required')
    require(os.geteuid() == 0, 'root_console_required')
    m = load_installer(Path('/root/alan-personal-package-' + REVISION[:12]))
    for path in [Path('/opt'), Path('/etc'), Path('/var/lib'), Path('/var/lib/alan-operations')]:
        m['trusted'](path, directory=True)
    lock = Path('/var/lib/alan-operations/operations.lock')
    m['trusted'](lock, private=True)
    with lock.open('r') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused('operation_busy') from None
        engine = m['Installation'](Path('/opt/alan-personal-data'), Path('/etc/alan-personal-data'), Path('/var/lib/alan-personal-data'))
        engine.load(REVISION)
        print(json.dumps({'ok': True, 'stage': 'api_probe_preflight'}, sort_keys=True), flush=True)
        return execute_probe(engine, m['production_snapshot'])


def failure_report(error):
    result = {'ok': False, 'code': getattr(error, 'code', type(error).__name__), 'real_data_ingested': False}
    for name in ['http_status', 'transport_errno', 'credential_use_attempted', 'probe_state_uncertain']:
        value = getattr(error, name, None)
        if value is not None:
            result[name] = value
    if getattr(error, 'status', None) is not None:
        result['exit_status'] = error.status
    return result


if __name__ == '__main__':
    def interrupted(signum, frame):
        raise Refused('interrupted')
    for number in [signal.SIGTERM, signal.SIGINT, signal.SIGHUP]:
        signal.signal(number, interrupted)
    try:
        print(json.dumps(main(), sort_keys=True), flush=True)
    except BaseException as error:
        print(json.dumps(failure_report(error), sort_keys=True), flush=True)
        raise SystemExit(1)
