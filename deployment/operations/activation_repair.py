import argparse
import copy
import fcntl
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from pathlib import Path


OLD_ENTRY = '33a229cc1696f8c379930f842beaa442d33bf5277dd2fe860089879001aff91d'
BOOTSTRAP = '8eabb54ea4238976c9194c6a7308cb354f0d5a02e7baea18d102003d3b11a972'
CONTROLLER = '6e54e9fbb715d4c477d9199901bbc2b0455bb199'
INSTALLED_SOURCE = '51973edd2e0f4cd39de2ee78a4c368d11a765034'
LIBRARY = Path('/usr/local/lib/alan-operations')
CONFIG = Path('/etc/alan-operations/policy.json')
STATE = Path('/var/lib/alan-operations')


def require(condition, code):
    if not condition:
        raise RuntimeError(code)


def digest(value):
    return hashlib.sha256(value).hexdigest()


def trusted(path, directory=False, private=False):
    info = path.lstat()
    require(info.st_uid == os.getuid() and not info.st_mode & (0o077 if private else 0o022), 'activation_repair_permissions')
    require(stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode), 'activation_repair_type')


def repair(config, state, entry, revision, writer, restore=False):
    trusted(config)
    trusted(state, True, True)
    require(re.fullmatch('[a-f0-9]{40}', revision) is not None, 'activation_repair_revision')
    pin = ('    uses: lwhit24/alan/.github/workflows/operations-runtime.yml@' + CONTROLLER + '\n').encode()
    forwarded = pin + b'    secrets: inherit\n'
    require(entry.count(forwarded) == 1 and entry.count(b'    secrets: inherit\n') == 1 and digest(entry.replace(forwarded, pin, 1)) == OLD_ENTRY, 'activation_repair_entry')
    policy = json.loads(config.read_bytes())
    require(policy.get('controller_revision') == CONTROLLER and policy.get('repository') == 'lwhit24/alan' and policy.get('repository_id') == 1485124314 and policy.get('owner_id') == 167648926, 'activation_repair_identity')
    for name in ['bootstrap.json', 'bootstrap-transaction.json']:
        trusted(state / name)
    marker = json.loads((state / 'bootstrap.json').read_bytes())
    transaction = json.loads((state / 'bootstrap-transaction.json').read_bytes())
    require(marker.get('ready') is True and marker.get('controller_revision') == CONTROLLER and marker.get('source_revision') == transaction.get('source_revision') == INSTALLED_SOURCE and transaction.get('version') == 1 and transaction.get('status') == 'complete' and transaction.get('phase') == 'complete', 'activation_repair_not_ready')
    backup = state / 'activation-entry-policy-before.json'
    record = state / 'activation-entry-repair.json'
    new_entry = digest(entry)
    if record.exists() or record.is_symlink():
        trusted(record, private=True)
        saved = json.loads(record.read_bytes())
        require(saved.get('version') == 1 and saved.get('stage') in {'prepared', 'complete', 'restored'} and saved.get('source_revision') == revision and saved.get('old_entry_sha256') == OLD_ENTRY and saved.get('new_entry_sha256') == new_entry, 'activation_repair_record')
        if backup.exists() or backup.is_symlink():
            trusted(backup, private=True)
            original = json.loads(backup.read_bytes())
        else:
            require(saved['stage'] == 'prepared' and policy.get('entry_sha256') == OLD_ENTRY, 'activation_repair_backup_missing')
            original = copy.deepcopy(policy)
        require(original.get('entry_sha256') == OLD_ENTRY and digest(json.dumps(original, sort_keys=True).encode()) == saved.get('policy_before_sha256'), 'activation_repair_backup_changed')
        if not backup.exists():
            writer(backup, original)
    else:
        require(not restore and not backup.exists() and not backup.is_symlink() and policy.get('entry_sha256') == OLD_ENTRY, 'activation_repair_current_entry')
        original = copy.deepcopy(policy)
        saved = {'version': 1, 'source_revision': revision, 'old_entry_sha256': OLD_ENTRY, 'new_entry_sha256': new_entry, 'policy_before_sha256': digest(json.dumps(original, sort_keys=True).encode()), 'stage': 'prepared'}
        writer(record, saved)
        writer(backup, original)
    expected = {**original, 'entry_sha256': new_entry}
    require(policy == original or policy == expected, 'activation_repair_policy_changed')
    target = original if restore else expected
    writer(config, target)
    require(json.loads(config.read_bytes()) == target, 'activation_repair_readback')
    saved['stage'] = 'restored' if restore else 'complete'
    writer(record, saved)
    return {'ok': True, 'operation': 'restore_activation_entry' if restore else 'repair_activation_entry', 'controller_unchanged': True, 'application_updated': False}


def validate_source(policy, source, installed=None):
    for collection in ['control_files', 'release_files']:
        for path, checksum in policy[collection].items():
            require(digest((source / path).read_bytes()) == checksum, 'activation_repair_controller_changed')
            if installed is not None and path.startswith('deployment/operations/'):
                local = installed / Path(path).name
                trusted(local)
                require(digest(local.read_bytes()) == checksum, 'activation_repair_installed_changed')


def main(arguments):
    require(os.getuid() == 0, 'root_activation_repair_required')
    os.umask(0o077)
    trusted(LIBRARY, True)
    trusted(CONFIG.parent, True)
    trusted(STATE, True, True)
    for path in LIBRARY.glob('*.py'):
        trusted(path)
    require(digest((LIBRARY / 'bootstrap.py').read_bytes()) == BOOTSTRAP, 'activation_repair_bootstrap')
    sys.path.insert(0, str(LIBRARY))
    from bootstrap import source_bundle, write_private
    with tempfile.TemporaryDirectory(prefix='alan-activation-repair-') as temporary:
        source = source_bundle(arguments.source_revision, arguments.archive_sha256, Path(temporary))
        policy = json.loads(CONFIG.read_bytes())
        validate_source(policy, source, LIBRARY)
        lock = STATE / 'operations.lock'
        if lock.exists() or lock.is_symlink():
            trusted(lock, private=True)
        with lock.open('a') as stream:
            os.fchmod(stream.fileno(), 0o600)
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError('activation_repair_busy') from None
            return repair(CONFIG, STATE, (source / '.github/workflows/operations.yml').read_bytes(), arguments.source_revision, write_private, arguments.restore_entry)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--source-revision', required=True)
    parser.add_argument('--archive-sha256', required=True)
    parser.add_argument('--restore-entry', action='store_true')
    arguments = parser.parse_args()
    try:
        print(json.dumps(main(arguments)))
    except BaseException as error:
        code = str(error) if isinstance(error, RuntimeError) and re.fullmatch('[a-z_]{1,100}', str(error)) else 'activation_repair_failed'
        print(json.dumps({'ok': False, 'code': code}))
        raise SystemExit(1)
