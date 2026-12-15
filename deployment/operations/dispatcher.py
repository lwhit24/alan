#!/usr/bin/python3 -I
import fcntl
import json
import os
import signal
import stat
import sys
import time
from pathlib import Path

sys.path.insert(0, '/usr/local/lib/alan-operations')

from engine import Commands, Engine, atomic
from protocol import GitHub, Refused, authorize, canonical, digest, jwks, require, validate_request, verify_jwt


CONFIG = Path('/etc/alan-operations/policy.json')
STATE = Path('/var/lib/alan-operations')


def trusted(path, directory=False):
    info = path.lstat()
    require(info.st_uid == 0 and not info.st_mode & 0o022 and not stat.S_ISLNK(info.st_mode), 'installation_permissions')
    require(stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode), 'installation_type')


def execute(envelope, policy, state, network=None, keys=None, commands=None):
    require(type(envelope) is dict and set(envelope) == {'request', 'token', 'github_token'}, 'envelope')
    request = validate_request(envelope['request'])
    require(type(envelope['github_token']) is str and 0 < len(envelope['github_token']) <= 4096, 'github_credential')
    claims = verify_jwt(envelope['token'], 'alan-operations:' + digest(canonical(request)), jwks() if keys is None else keys)
    github = network or GitHub(policy['repository'], envelope['github_token'])
    authorize(request, claims, policy, github)
    journal = state / 'journal' / f"{request['run_id']}-{request['operation']}.json"
    fingerprint = digest(canonical(request))
    if journal.exists():
        saved = json.loads(journal.read_bytes())
        require(saved['fingerprint'] == fingerprint, 'request_replay_changed')
        require(saved['state'] == 'completed', 'uncertain_operation_no_replay')
        return saved['result']
    engine = Engine(policy, state, commands or Commands(state / 'private.log'))
    entry = {'run_id': request['run_id'], 'operation': request['operation'], 'fingerprint': fingerprint, 'state': 'started', 'stage': 'preflight'}
    atomic(journal, entry)
    started = time.monotonic()
    try:
        result = engine.operate(request, state / 'releases' / str(request['run_id']), github)
        result['elapsed_ms'] = round((time.monotonic() - started) * 1000)
        entry.update(state='completed', stage='complete', result=result)
        atomic(journal, entry)
        return result
    except BaseException:
        entry.update(state='uncertain' if engine.changed else 'failed', stage=engine.stage)
        atomic(journal, entry)
        raise


def installation_ready(state, policy):
    marker = json.loads((state / 'bootstrap.json').read_bytes())
    transaction = json.loads((state / 'bootstrap-transaction.json').read_bytes())
    require(marker.get('ready') is True and marker.get('controller_revision') == policy['controller_revision'] and marker.get('source_revision') == transaction.get('source_revision') and transaction.get('version') == 1 and transaction.get('status') == 'complete' and transaction.get('phase') == 'complete', 'installation_not_ready')


def main():
    os.umask(0o077)
    require(os.getuid() == 0 and len(sys.argv) == 1, 'root_dispatcher_only')
    for directory in [CONFIG.parent, STATE, Path('/usr/local/lib/alan-operations')]:
        trusted(directory, True)
    for path in [CONFIG, *Path('/usr/local/lib/alan-operations').glob('*.py')]:
        trusted(path)
    policy = json.loads(CONFIG.read_bytes())
    for path in [STATE / 'bootstrap.json', STATE / 'bootstrap-transaction.json']:
        trusted(path)
    installation_ready(STATE, policy)
    for directory in ['journal', 'releases', 'snapshots']:
        (STATE / directory).mkdir(mode=0o700, exist_ok=True)
        trusted(STATE / directory, True)
    data = sys.stdin.buffer.read(32769)
    require(len(data) <= 32768, 'envelope_size')
    try:
        envelope = json.loads(data)
    except ValueError:
        raise Refused('envelope_json') from None
    request = validate_request(envelope.get('request', {}))
    write = request['operation'] in {'deploy', 'rollback'}
    lock_path = STATE / ('operations.lock' if write else f"read-{request['run_id']}-{request['operation']}.lock")
    with lock_path.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused('operation_busy') from None
        result = execute(envelope, policy, STATE)
    print(json.dumps(result, sort_keys=True))


def interrupted(signum, frame):
    raise Refused('interrupted')


if __name__ == '__main__':
    for number in [signal.SIGTERM, signal.SIGINT, signal.SIGHUP]:
        signal.signal(number, interrupted)
    try:
        main()
    except Refused as error:
        print(json.dumps({'ok': False, 'code': error.code}))
        sys.exit(1)
    except BaseException:
        print(json.dumps({'ok': False, 'code': 'operation_failed'}))
        sys.exit(1)
