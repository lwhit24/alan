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
BASELINE = 'acae1ebcc7727c0b4a6e66a0dbdb3a55f82428b8'
BOOTSTRAP = '8eabb54ea4238976c9194c6a7308cb354f0d5a02e7baea18d102003d3b11a972'
PINS = {'deployment/operations/engine.py': ('fe2f0b6fe5ba91fcb9004ae11b16389985b86467994ce1787f47d52915bf78f2', '2f79b19b3b65ee1f7e94762300436b4ffa344eb236af9e8a2b8fb41dac0b7951'), 'deployment/operations/release.py': ('9172884198ab915aa6a8353b53912b4378fc62bc1d5612f4c0af5eaa64ad974a', 'ef9db11c2b448b7ad438926f3e800d5e107baca45d2862dc061e47fc01b6664c'), '.github/workflows/operations-validation.yml': ('9e326c5da8f5b018fe571fa748bdbc78124692d2a04d250a8d66ac9f17b9854d', 'dce1dafde0d4b0109cd82887981b495bd8cd5da188005333e8089c9ef80f7e7d')}
LIBRARY = Path('/usr/local/lib/alan-operations')
CONFIG = Path('/etc/alan-operations/policy.json')
STATE = Path('/var/lib/alan-operations')


def require(condition, code):
    if not condition:
        raise RuntimeError('image_upgrade_' + code)


def digest(value):
    return hashlib.sha256(value).hexdigest()


def snapshot_digest(value):
    return digest(json.dumps(value, sort_keys=True).encode())


def trusted(path, directory=False, private=False):
    info = path.lstat()
    require(info.st_uid == os.getuid() and not info.st_mode & (0o077 if private else 0o022), 'permissions')
    require(stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode), 'type')


def validate_policy(policy, pins):
    require(policy.get('repository') == 'lwhit24/alan' and policy.get('repository_id') == 1485124314 and policy.get('owner_id') == 167648926 and policy.get('controller_revision') == CONTROLLER, 'identity')
    require(all(policy.get('release_files', {}).get(path) == values[pins] for path, values in PINS.items()), 'release_pins')


def validate_source(policy, source, installed):
    for collection in ['control_files', 'release_files']:
        for path, checksum in policy[collection].items():
            if path in PINS:
                require(checksum in PINS[path], 'source_pin')
                checksum = PINS[path][1]
            require(digest((source / path).read_bytes()) == checksum, 'source_changed')
            if path.startswith('deployment/operations/'):
                local = installed / Path(path).name
                trusted(local)
                require(digest(local.read_bytes()) in PINS[path] if path in PINS else digest(local.read_bytes()) == checksum, 'installed_changed')
    require(digest((source / '.github/workflows/operations.yml').read_bytes()) == policy['entry_sha256'], 'entry_changed')


def upgrade(config, state, library, code, revision, writer, restore=False):
    files = {path: library / Path(path).name for path in PINS if path.startswith('deployment/')}
    marker_path = state / 'bootstrap.json'
    for path in [config, marker_path, state / 'current.json', *files.values()]:
        trusted(path, private=path in [config, marker_path, state / 'current.json'])
    trusted(state, directory=True, private=True)
    require(re.fullmatch('[a-f0-9]{40}', revision) is not None, 'revision')
    require(set(code) == set(files) and all(digest(value) == PINS[path][1] for path, value in code.items()), 'source_code')
    current = json.loads((state / 'current.json').read_bytes())
    require(current.get('revision') == BASELINE and not current.get('degraded'), 'application_changed')
    policy = json.loads(config.read_bytes())
    marker = json.loads(marker_path.read_bytes())
    require(marker.get('controller_revision') == CONTROLLER, 'marker_identity')
    current_code = {path: file.read_bytes() for path, file in files.items()}
    modes = {path: stat.S_IMODE(file.stat().st_mode) for path, file in files.items()}
    require(all(mode in {0o600, 0o644} for mode in modes.values()), 'code_mode')
    backup = state / 'image-identity-before.json'
    record = state / 'image-identity-upgrade.json'
    binding = {'version': 1, 'source_revision': revision, 'controller_revision': CONTROLLER, 'pins': {path: values[1] for path, values in PINS.items()}}
    if record.exists() or record.is_symlink():
        trusted(record, private=True)
        saved = json.loads(record.read_bytes())
        require(all(saved.get(key) == value for key, value in binding.items()) and saved.get('stage') in {'prepared', 'complete', 'restored'}, 'record')
        if backup.exists() or backup.is_symlink():
            trusted(backup, private=True)
            original = json.loads(backup.read_bytes())
        else:
            require(saved['stage'] == 'prepared', 'backup_missing')
            original = {'policy': policy, 'marker': base64.b64encode(marker_path.read_bytes()).decode(), 'code': {path: base64.b64encode(value).decode() for path, value in current_code.items()}, 'modes': modes}
        require(snapshot_digest(original) == saved.get('backup_sha256'), 'backup_changed')
    else:
        require(not restore and not backup.exists() and not backup.is_symlink() and marker.get('ready') is True, 'installation_state')
        original = {'policy': policy, 'marker': base64.b64encode(marker_path.read_bytes()).decode(), 'code': {path: base64.b64encode(value).decode() for path, value in current_code.items()}, 'modes': modes}
        saved = {**binding, 'backup_sha256': snapshot_digest(original), 'stage': 'prepared'}
    validate_policy(original['policy'], 0)
    old_code = {path: base64.b64decode(value, validate=True) for path, value in original['code'].items()}
    require(set(old_code) == set(files) and all(digest(value) == PINS[path][0] for path, value in old_code.items()) and modes == original['modes'], 'original_code')
    original_marker = base64.b64decode(original['marker'], validate=True)
    require(json.loads(original_marker).get('ready') is True and json.loads(original_marker).get('controller_revision') == CONTROLLER, 'original_marker')
    expected = copy.deepcopy(original['policy'])
    expected['release_files'].update({path: values[1] for path, values in PINS.items()})
    require(policy in [original['policy'], expected], 'policy_changed')
    require(all(value in [old_code[path], code[path]] for path, value in current_code.items()), 'code_changed')
    require(marker == json.loads(original_marker) or marker == {**json.loads(original_marker), 'ready': False}, 'marker_changed')
    if marker.get('ready'):
        require((policy == original['policy'] and current_code == old_code) or (policy == expected and current_code == code), 'inconsistent_ready')
    if not record.exists():
        writer(record, saved)
    if not backup.exists():
        writer(backup, original)
    trusted(backup, private=True)
    trusted(record, private=True)
    require(snapshot_digest(json.loads(backup.read_bytes())) == saved['backup_sha256'] and json.loads(record.read_bytes()) == saved, 'backup_readback')
    target_policy = original['policy'] if restore else expected
    target_code = old_code if restore else code
    if policy != target_policy or current_code != target_code or marker_path.read_bytes() != original_marker:
        fenced = {**marker, 'ready': False}
        writer(marker_path, fenced)
        trusted(marker_path, private=True)
        require(json.loads(marker_path.read_bytes()) == fenced, 'fence_readback')
        for path, file in files.items():
            writer(file, target_code[path], modes[path])
        writer(config, target_policy)
        trusted(config, private=True)
        require(all(file.read_bytes() == target_code[path] and stat.S_IMODE(file.stat().st_mode) == modes[path] for path, file in files.items()) and json.loads(config.read_bytes()) == target_policy, 'code_readback')
        writer(marker_path, original_marker)
    require(all(file.read_bytes() == target_code[path] and stat.S_IMODE(file.stat().st_mode) == modes[path] for path, file in files.items()) and json.loads(config.read_bytes()) == target_policy and marker_path.read_bytes() == original_marker, 'readback')
    saved['stage'] = 'restored' if restore else 'complete'
    writer(record, saved)
    return {'ok': True, 'operation': 'restore_image_identity' if restore else 'upgrade_image_identity', 'controller_revision': CONTROLLER, 'application_updated': False}


def main(arguments):
    require(os.getuid() == 0, 'root_required')
    os.umask(0o077)
    for path in [LIBRARY, CONFIG.parent, STATE]:
        trusted(path, directory=True, private=path == STATE)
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
            raise RuntimeError('image_upgrade_busy') from None
        with tempfile.TemporaryDirectory(prefix='alan-image-upgrade-') as temporary:
            source = source_bundle(arguments.source_revision, arguments.archive_sha256, Path(temporary))
            validate_source(json.loads(CONFIG.read_bytes()), source, LIBRARY)
            return upgrade(CONFIG, STATE, LIBRARY, {path: (source / path).read_bytes() for path in PINS if path.startswith('deployment/')}, arguments.source_revision, write_private, arguments.restore)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--source-revision', required=True)
    parser.add_argument('--archive-sha256', required=True)
    parser.add_argument('--restore', action='store_true')
    arguments = parser.parse_args()
    try:
        print(json.dumps(main(arguments)))
    except BaseException as error:
        code = str(error) if isinstance(error, RuntimeError) and re.fullmatch('image_upgrade_[a-z_]{1,100}', str(error)) else 'image_upgrade_failed'
        print(json.dumps({'ok': False, 'code': code}))
        raise SystemExit(1)
