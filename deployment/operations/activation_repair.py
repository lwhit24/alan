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
OLD_CONTROLLER = '6e54e9fbb715d4c477d9199901bbc2b0455bb199'
CONTROLLER = 'd76c441d720194917432399ed8e174ba89f2f07d'
INSTALLED_SOURCE = '51973edd2e0f4cd39de2ee78a4c368d11a765034'
RUNTIME = '.github/workflows/operations-runtime.yml'
VALIDATION = '.github/workflows/operations-validation.yml'
PROBE = '.github/workflows/operations-secret-probe.yml'
OLD_RUNTIME = 'ec2eebb8323f0120a71699880e5324147cbb00e14ba84221109452ba58fb25bd'
OLD_VALIDATION = 'e19cb3f8415ce32c9c7f7bd0c43f0f7cb1d2b2e83240cdd9573ec89b45bc5f7f'
NEW_RUNTIME = '25d70bf116c62c2e082692893b18f76e6bd7104b7a743e720042682d2ec2f60f'
NEW_VALIDATION = '6792bc04ba80a5347a89510e98c3953792e78132978aabedfac4e29dcef1db43'
NEW_PROBE = '91b2e2f0d690fec0f8fb437b5efca65952d573272780887f4f59c412e045a3bb'
SECRETS = ['TS_CLIENT_ID', 'TS_AUDIENCE', 'ALAN_KNOWN_HOSTS', 'ALAN_TAILSCALE_IP', 'ALAN_PUBLIC_IP']
LIBRARY = Path('/usr/local/lib/alan-operations')
CONFIG = Path('/etc/alan-operations/policy.json')
STATE = Path('/var/lib/alan-operations')


def require(condition, code):
    if not condition:
        raise RuntimeError(code)


def digest(value):
    return hashlib.sha256(value).hexdigest()


def snapshot_digest(value):
    return digest(json.dumps(value, sort_keys=True).encode())


def trusted(path, directory=False, private=False):
    info = path.lstat()
    require(info.st_uid == os.getuid() and not info.st_mode & (0o077 if private else 0o022), 'activation_repair_permissions')
    require(stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode), 'activation_repair_type')


def target_policy(original, entry):
    require(original.get('controller_revision') == OLD_CONTROLLER and original.get('entry_sha256') == OLD_ENTRY and original.get('repository') == 'lwhit24/alan' and original.get('repository_id') == 1485124314 and original.get('owner_id') == 167648926, 'activation_repair_identity')
    require(original['control_files'].get(RUNTIME) == OLD_RUNTIME and original['release_files'].get(VALIDATION) == OLD_VALIDATION and PROBE not in original['release_files'], 'activation_repair_original_controls')
    target = copy.deepcopy(original)
    target['controller_revision'] = CONTROLLER
    target['entry_sha256'] = digest(entry)
    target['control_files'][RUNTIME] = NEW_RUNTIME
    target['release_files'][VALIDATION] = NEW_VALIDATION
    target['release_files'][PROBE] = NEW_PROBE
    return target


def validate_entry(entry):
    old_pin = ('    uses: lwhit24/alan/.github/workflows/operations-runtime.yml@' + OLD_CONTROLLER + '\n').encode()
    new_pin = old_pin.replace(OLD_CONTROLLER.encode(), CONTROLLER.encode())
    forwarded = new_pin + ('    secrets:\n' + ''.join('      ' + name + ': ${{ secrets.' + name + ' }}\n' for name in SECRETS)).encode()
    require(entry.count(forwarded) == 1 and digest(entry.replace(forwarded, old_pin, 1)) == OLD_ENTRY, 'activation_repair_entry')


def repair(config, state, entry, revision, writer, restore=False):
    trusted(config)
    trusted(state, True, True)
    require(re.fullmatch('[a-f0-9]{40}', revision) is not None, 'activation_repair_revision')
    validate_entry(entry)
    policy = json.loads(config.read_bytes())
    marker_path = state / 'bootstrap.json'
    for name in ['bootstrap.json', 'bootstrap-transaction.json']:
        trusted(state / name)
    marker = json.loads(marker_path.read_bytes())
    transaction = json.loads((state / 'bootstrap-transaction.json').read_bytes())
    require(marker.get('source_revision') == transaction.get('source_revision') == INSTALLED_SOURCE and transaction.get('version') == 1 and transaction.get('status') == 'complete' and transaction.get('phase') == 'complete', 'activation_repair_not_ready')
    backup = state / 'activation-trust-before.json'
    record = state / 'activation-trust-repair.json'
    new_entry = digest(entry)
    if record.exists() or record.is_symlink():
        trusted(record, private=True)
        saved = json.loads(record.read_bytes())
        require(saved.get('version') == 1 and saved.get('stage') in {'prepared', 'complete', 'restored'} and saved.get('source_revision') == revision and saved.get('new_entry_sha256') == new_entry and saved.get('old_controller') == OLD_CONTROLLER and saved.get('new_controller') == CONTROLLER, 'activation_repair_record')
        if backup.exists() or backup.is_symlink():
            trusted(backup, private=True)
            original = json.loads(backup.read_bytes())
        else:
            require(saved['stage'] == 'prepared', 'activation_repair_backup_missing')
            original = {'policy': copy.deepcopy(policy), 'bootstrap': copy.deepcopy(marker)}
        require(snapshot_digest(original) == saved.get('backup_sha256'), 'activation_repair_backup_changed')
        if not backup.exists():
            writer(backup, original)
    else:
        require(not restore and not backup.exists() and not backup.is_symlink(), 'activation_repair_current_entry')
        require(marker.get('ready') is True and marker.get('controller_revision') == OLD_CONTROLLER, 'activation_repair_not_ready')
        target_policy(policy, entry)
        original = {'policy': copy.deepcopy(policy), 'bootstrap': copy.deepcopy(marker)}
        saved = {'version': 1, 'source_revision': revision, 'new_entry_sha256': new_entry, 'old_controller': OLD_CONTROLLER, 'new_controller': CONTROLLER, 'backup_sha256': snapshot_digest(original), 'stage': 'prepared'}
        writer(record, saved)
        writer(backup, original)
    original_policy = original['policy']
    original_marker = original['bootstrap']
    require(original_marker.get('ready') is True and original_marker.get('controller_revision') == OLD_CONTROLLER and original_marker.get('source_revision') == INSTALLED_SOURCE, 'activation_repair_original_marker')
    expected = target_policy(original_policy, entry)
    expected_marker = {**original_marker, 'controller_revision': CONTROLLER}
    require(policy == original_policy or policy == expected, 'activation_repair_policy_changed')
    require(marker in [original_marker, expected_marker, {**original_marker, 'ready': False}, {**expected_marker, 'ready': False}], 'activation_repair_marker_changed')
    target = original_policy if restore else expected
    target_marker = original_marker if restore else expected_marker
    if policy != target or marker != target_marker:
        writer(marker_path, {**marker, 'ready': False})
        writer(config, target)
        writer(marker_path, target_marker)
    require(json.loads(config.read_bytes()) == target and json.loads(marker_path.read_bytes()) == target_marker, 'activation_repair_readback')
    saved['stage'] = 'restored' if restore else 'complete'
    writer(record, saved)
    return {'ok': True, 'operation': 'restore_activation_trust' if restore else 'repair_activation_trust', 'application_updated': False, 'controller_revision': target['controller_revision']}


def validate_source(policy, source, installed=None):
    changed = {RUNTIME: (OLD_RUNTIME, NEW_RUNTIME), VALIDATION: (OLD_VALIDATION, NEW_VALIDATION), PROBE: (NEW_PROBE, NEW_PROBE)}
    for collection in ['control_files', 'release_files']:
        for path, checksum in policy[collection].items():
            if path in changed:
                require(checksum in changed[path], 'activation_repair_original_controls')
                checksum = changed[path][1]
            require(digest((source / path).read_bytes()) == checksum, 'activation_repair_controller_changed')
            if installed is not None and path.startswith('deployment/operations/'):
                local = installed / Path(path).name
                trusted(local)
                require(digest(local.read_bytes()) == checksum, 'activation_repair_installed_changed')
    require(digest((source / PROBE).read_bytes()) == NEW_PROBE, 'activation_repair_probe_changed')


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
            return repair(CONFIG, STATE, (source / '.github/workflows/operations.yml').read_bytes(), arguments.source_revision, write_private, arguments.restore_trust)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--source-revision', required=True)
    parser.add_argument('--archive-sha256', required=True)
    parser.add_argument('--restore-trust', action='store_true')
    arguments = parser.parse_args()
    try:
        print(json.dumps(main(arguments)))
    except BaseException as error:
        code = str(error) if isinstance(error, RuntimeError) and re.fullmatch('[a-z_]{1,100}', str(error)) else 'activation_repair_failed'
        print(json.dumps({'ok': False, 'code': code}))
        raise SystemExit(1)
