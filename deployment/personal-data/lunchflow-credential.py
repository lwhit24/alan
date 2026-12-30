import fcntl
import getpass
import hashlib
import hmac
import json
import os
import runpy
import stat
import sys
import warnings
from pathlib import Path


REVISION = 'b12ae207c1bbb7b2290889c8c7f58115cafecf78'
INSTALLER_SHA256 = 'a769fcad2eef5079faa0768b3aa5ae00147e5b6a0785f483f7f5d7834dbcff08'


class Refused(Exception):
    def __init__(self, code):
        self.code = code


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


def check_ready(engine, verify_application):
    require(engine.record.get('version') == 1 and engine.record.get('stage') == 'complete' and not engine.record.get('failed_stage'), 'installation_not_complete')
    target = engine.config / 'secrets/lunchflow_api_key'
    require(not target.exists() and not target.is_symlink() and not engine.record.get('provider_credentials', {}).get('lunchflow'), 'provider_credential_exists')
    engine.check_files()
    require(all(item['running'] and item['health'] == 'healthy' for item in engine.matching_containers().values()), 'personal_services_not_healthy')
    require(verify_application() == engine.record['application_before'], 'application_changed_since_install')


def store_credential(engine, value, verify_application):
    require(isinstance(value, str) and 1 <= len(value) <= 4096 and all(33 <= ord(char) <= 126 for char in value), 'invalid_credential')
    check_ready(engine, verify_application)
    m = engine.install.__func__.__globals__
    target = engine.config / 'secrets/lunchflow_api_key'
    try:
        m['write_new'](target, value.encode('ascii'), 0o400)
        m['trusted'](target, private=True)
        require(stat.S_IMODE(target.stat().st_mode) == 0o400 and hmac.compare_digest(target.read_bytes(), value.encode('ascii')), 'credential_write_verification')
        salt = os.urandom(16)
        verifier = hashlib.pbkdf2_hmac('sha256', value.encode('ascii'), salt, 600000)
        engine.record.setdefault('provider_credentials', {})['lunchflow'] = {'algorithm': 'pbkdf2-sha256', 'iterations': 600000, 'salt': salt.hex(), 'verifier': verifier.hex(), 'used': False}
        engine.save('complete')
        require(verify_application() == engine.record['application_before'], 'application_changed')
    except BaseException as error:
        error.credential_state_uncertain = True
        raise
    return {'ok': True, 'stage': 'credential_stored', 'provider': 'lunchflow', 'credential_used': False, 'application_preserved': True}


def read_credential():
    require(sys.stdin.isatty() and sys.stderr.isatty(), 'interactive_root_console_required')
    with warnings.catch_warnings():
        warnings.simplefilter('error', getpass.GetPassWarning)
        return getpass.getpass('Lunch Flow REST API key (hidden; paste here and press Enter): ')


def main():
    require(sys.argv[1:] == ['--approve-credential-entry'], 'credential_entry_approval_required')
    require(os.geteuid() == 0, 'root_console_required')
    require(sys.stdin.isatty() and sys.stderr.isatty(), 'interactive_root_console_required')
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
        check_ready(engine, m['production_snapshot'])
        value = read_credential()
        return store_credential(engine, value, m['production_snapshot'])


if __name__ == '__main__':
    try:
        print(json.dumps(main(), sort_keys=True), flush=True)
    except BaseException as error:
        result = {'ok': False, 'code': getattr(error, 'code', type(error).__name__)}
        if getattr(error, 'credential_state_uncertain', False):
            result['credential_state_uncertain'] = True
        print(json.dumps(result, sort_keys=True), flush=True)
        raise SystemExit(1)
