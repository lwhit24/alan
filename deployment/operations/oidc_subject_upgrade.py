import argparse
import base64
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


CONTROLLER = '4d1b0bd13d5a2dee2b9f2f0fab3b32ad26545992'
OLD_CONTROLLER = 'd76c441d720194917432399ed8e174ba89f2f07d'
OLD_ENTRY = 'a9ae6831f44dde09e970b33381a6fd85ade9967cc72ca5ee261520df436bba42'
OLD_PROTOCOL = '078897d60284717dfd20458a1c92427ad7911069310023f01d3faaf6d05a76e4'
NEW_PROTOCOL = '381c5e762a9ce3bfe82ce5d34a6a9bea066f707384952cd231cd8407d8ede660'
BOOTSTRAP = '8eabb54ea4238976c9194c6a7308cb354f0d5a02e7baea18d102003d3b11a972'
INSTALLED_SOURCE = '51973edd2e0f4cd39de2ee78a4c368d11a765034'
PRIOR_REPAIR = '1b253b4405159bcef22be87381deca2ea2849bd3'
PROTOCOL = 'deployment/operations/protocol.py'
NETWORK = 'deployment/operations/network.py'
OLD_NETWORK = 'ee2e706dc87d193b108a537da9703e12718b235af40eaa1a682817f1032ee51c'
NEW_NETWORK = '115daeb6bfaff79477032f6aeb19bb12c0edea1f06fa77173202ad83d60eb7ff'
PINS = {PROTOCOL: (OLD_PROTOCOL, NEW_PROTOCOL), NETWORK: (OLD_NETWORK, NEW_NETWORK)}
LIBRARY = Path('/usr/local/lib/alan-operations')
CONFIG = Path('/etc/alan-operations/policy.json')
STATE = Path('/var/lib/alan-operations')


def require(condition, code):
    if not condition:
        raise RuntimeError('oidc_upgrade_' + code)


def digest(value):
    return hashlib.sha256(value).hexdigest()


def snapshot_digest(value):
    return digest(json.dumps(value, sort_keys=True).encode())


def trusted(path, directory=False, private=False):
    info = path.lstat()
    require(info.st_uid == os.getuid() and not info.st_mode & (0o077 if private else 0o022), 'permissions')
    require(stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode), 'type')


def validate_entry(entry):
    old = ('uses: lwhit24/alan/.github/workflows/operations-runtime.yml@' + OLD_CONTROLLER).encode()
    new = old.replace(OLD_CONTROLLER.encode(), CONTROLLER.encode())
    require(entry.count(new) == 1 and digest(entry.replace(new, old, 1)) == OLD_ENTRY, 'entry')


def target_policy(original, entry):
    validate_entry(entry)
    require(original.get('repository') == 'lwhit24/alan' and original.get('repository_id') == 1485124314 and original.get('owner_id') == 167648926 and original.get('controller_revision') == OLD_CONTROLLER and original.get('entry_sha256') == OLD_ENTRY, 'identity')
    require(all(original.get(collection, {}).get(PROTOCOL) == OLD_PROTOCOL for collection in ['control_files', 'release_files']), 'original_protocol')
    require(original['control_files'].get(NETWORK) == OLD_NETWORK, 'original_network')
    target = copy.deepcopy(original)
    target['controller_revision'] = CONTROLLER
    target['entry_sha256'] = digest(entry)
    for collection in ['control_files', 'release_files']:
        target[collection][PROTOCOL] = NEW_PROTOCOL
    target['control_files'][NETWORK] = NEW_NETWORK
    return target


def validate_source(policy, source, installed):
    validate_entry((source / '.github/workflows/operations.yml').read_bytes())
    require(all(digest((source / path).read_bytes()) == pins[1] for path, pins in PINS.items()), 'source_code')
    for collection in ['control_files', 'release_files']:
        for path, checksum in policy[collection].items():
            if path in PINS:
                require(checksum in PINS[path], 'code_pin')
                checksum = PINS[path][1]
            require(digest((source / path).read_bytes()) == checksum, 'source_changed')
            if path.startswith('deployment/operations/') and path not in PINS:
                local = installed / Path(path).name
                trusted(local)
                require(digest(local.read_bytes()) == checksum, 'installed_changed')


def upgrade(config, state, library, entry, code, revision, writer, restore=False):
    for path in [config, *[library / Path(name).name for name in PINS], state / 'bootstrap.json', state / 'bootstrap-transaction.json', state / 'activation-trust-repair.json']:
        trusted(path)
    trusted(state, True, True)
    require(re.fullmatch('[a-f0-9]{40}', revision) is not None, 'revision')
    validate_entry(entry)
    require(set(code) == set(PINS) and all(digest(code[path]) == pins[1] for path, pins in PINS.items()), 'source_code')
    policy = json.loads(config.read_bytes())
    marker_path = state / 'bootstrap.json'
    marker = json.loads(marker_path.read_bytes())
    transaction = json.loads((state / 'bootstrap-transaction.json').read_bytes())
    prior = json.loads((state / 'activation-trust-repair.json').read_bytes())
    require(transaction.get('version') == 1 and transaction.get('status') == 'complete' and transaction.get('phase') == 'complete' and transaction.get('source_revision') == INSTALLED_SOURCE, 'transaction')
    require(prior.get('version') == 1 and prior.get('stage') == 'complete' and prior.get('source_revision') == PRIOR_REPAIR and prior.get('new_controller') == OLD_CONTROLLER, 'prior_repair')
    current_code = {name: (library / Path(name).name).read_bytes() for name in PINS}
    modes = {name: stat.S_IMODE((library / Path(name).name).stat().st_mode) for name in PINS}
    require(all(mode in {0o600, 0o644} for mode in modes.values()), 'code_mode')
    backup = state / 'oidc-subject-before.json'
    record = state / 'oidc-subject-upgrade.json'
    binding = {'version': 1, 'source_revision': revision, 'old_controller': OLD_CONTROLLER, 'new_controller': CONTROLLER, 'new_entry_sha256': digest(entry), 'new_code_sha256': {name: pins[1] for name, pins in PINS.items()}}
    if record.exists() or record.is_symlink():
        trusted(record, private=True)
        saved = json.loads(record.read_bytes())
        require(all(saved.get(key) == value for key, value in binding.items()) and saved.get('stage') in {'prepared', 'complete', 'restored'}, 'record')
        if backup.exists() or backup.is_symlink():
            trusted(backup, private=True)
            original = json.loads(backup.read_bytes())
        else:
            require(saved['stage'] == 'prepared', 'backup_missing')
            original = {'policy': policy, 'bootstrap': marker, 'code': {name: base64.b64encode(value).decode() for name, value in current_code.items()}, 'modes': modes}
        require(snapshot_digest(original) == saved.get('backup_sha256'), 'backup_changed')
    else:
        require(not restore and not backup.exists() and not backup.is_symlink(), 'backup_exists')
        original = {'policy': policy, 'bootstrap': marker, 'code': {name: base64.b64encode(value).decode() for name, value in current_code.items()}, 'modes': modes}
        saved = {**binding, 'stage': 'prepared', 'backup_sha256': snapshot_digest(original)}
    original_policy = original['policy']
    original_marker = original['bootstrap']
    require(set(original['code']) == set(original['modes']) == set(PINS), 'original_code')
    old_code = {name: base64.b64decode(value, validate=True) for name, value in original['code'].items()}
    require(modes == original['modes'] and all(digest(old_code[name]) == pins[0] for name, pins in PINS.items()), 'original_code')
    require(original_marker.get('source_revision') == INSTALLED_SOURCE and original_marker.get('ready') is True and original_marker.get('controller_revision') == OLD_CONTROLLER, 'original_marker')
    expected = target_policy(original_policy, entry)
    expected_marker = {**original_marker, 'controller_revision': CONTROLLER}
    require(policy in [original_policy, expected], 'policy_changed')
    require(all(current_code[name] in [old_code[name], code[name]] for name in PINS), 'code_changed')
    require(marker in [original_marker, expected_marker, {**original_marker, 'ready': False}, {**expected_marker, 'ready': False}], 'marker_changed')
    if marker['ready']:
        require((policy == original_policy and current_code == old_code and marker == original_marker) or (policy == expected and current_code == code and marker == expected_marker), 'inconsistent_ready')
    if not record.exists():
        writer(record, saved)
    if not backup.exists():
        writer(backup, original)
    trusted(backup, private=True)
    trusted(record, private=True)
    require(snapshot_digest(json.loads(backup.read_bytes())) == saved['backup_sha256'] and json.loads(record.read_bytes()) == saved, 'backup_readback')
    target = original_policy if restore else expected
    target_marker = original_marker if restore else expected_marker
    target_code = old_code if restore else code
    if policy != target or marker != target_marker or current_code != target_code:
        writer(marker_path, {**marker, 'ready': False})
        for name in PINS:
            writer(library / Path(name).name, target_code[name], modes[name])
        writer(config, target)
        require(all((library / Path(name).name).read_bytes() == target_code[name] and stat.S_IMODE((library / Path(name).name).stat().st_mode) == modes[name] for name in PINS) and json.loads(config.read_bytes()) == target, 'code_readback')
        writer(marker_path, target_marker)
    require(all((library / Path(name).name).read_bytes() == target_code[name] and stat.S_IMODE((library / Path(name).name).stat().st_mode) == modes[name] for name in PINS) and json.loads(config.read_bytes()) == target and json.loads(marker_path.read_bytes()) == target_marker, 'readback')
    saved['stage'] = 'restored' if restore else 'complete'
    writer(record, saved)
    return {'ok': True, 'operation': 'restore_oidc_subject' if restore else 'upgrade_oidc_subject', 'controller_revision': target['controller_revision'], 'application_updated': False}


def main(arguments):
    require(os.getuid() == 0, 'root_required')
    os.umask(0o077)
    trusted(LIBRARY, True)
    trusted(CONFIG.parent, True)
    trusted(STATE, True, True)
    for path in LIBRARY.glob('*.py'):
        trusted(path)
    require(digest((LIBRARY / 'bootstrap.py').read_bytes()) == BOOTSTRAP, 'bootstrap')
    sys.path.insert(0, str(LIBRARY))
    from bootstrap import source_bundle, write_private
    lock = STATE / 'operations.lock'
    if lock.exists() or lock.is_symlink():
        trusted(lock, private=True)
    with lock.open('a') as stream:
        os.fchmod(stream.fileno(), 0o600)
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('oidc_upgrade_busy') from None
        with tempfile.TemporaryDirectory(prefix='alan-oidc-upgrade-') as temporary:
            source = source_bundle(arguments.source_revision, arguments.archive_sha256, Path(temporary))
            validate_source(json.loads(CONFIG.read_bytes()), source, LIBRARY)
            return upgrade(CONFIG, STATE, LIBRARY, (source / '.github/workflows/operations.yml').read_bytes(), {name: (source / name).read_bytes() for name in PINS}, arguments.source_revision, write_private, arguments.restore)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--source-revision', required=True)
    parser.add_argument('--archive-sha256', required=True)
    parser.add_argument('--restore', action='store_true')
    arguments = parser.parse_args()
    try:
        print(json.dumps(main(arguments)))
    except BaseException as error:
        code = str(error) if isinstance(error, RuntimeError) and re.fullmatch('oidc_upgrade_[a-z_]{1,100}', str(error)) else 'oidc_upgrade_failed'
        print(json.dumps({'ok': False, 'code': code}))
        raise SystemExit(1)
