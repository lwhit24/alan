import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from protocol import Refused, require


ACTION_REVISION = '15aab698c4bc2ba4baecf36031adbc296b594f36'


def quiet(argv, environment=None, timeout=240):
    try:
        result = subprocess.run(argv, capture_output=True, env=environment, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise Refused('private_network_timeout') from None
    except OSError:
        raise Refused('private_network_process_failed') from None
    if result.returncode:
        output = (result.stderr + result.stdout).decode(errors='replace')
        reason = next((value for value in ['invalid_client', 'invalid_grant', 'unauthorized_client', 'invalid_token', 'access_denied'] if re.search(r'\b' + value + r'\b', output)), 'command_failed')
        raise Refused('private_network_' + reason)
    return result.stdout


def logout():
    executable = shutil.which('tailscale')
    if executable:
        environment = {'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin', 'HOME': os.environ.get('HOME', '/home/runner')}
        quiet(['sudo', '-n', executable, 'logout'], environment, 30)


def connect():
    root = Path(os.environ['GITHUB_WORKSPACE']) / '.alan-network-action'
    require(quiet(['git', '-C', str(root), 'rev-parse', 'HEAD']).decode().strip() == ACTION_REVISION, 'network_action_identity')
    require(quiet(['git', '-C', str(root), 'status', '--porcelain', '--untracked-files=no']).strip() == b'', 'network_action_changed')
    require(quiet(['node', '--version']).decode().startswith('v24.'), 'network_node_version')
    tag = os.environ['ALAN_NETWORK_TAG']
    require(tag in {'tag:alan-ops-inspect', 'tag:alan-ops-deploy'}, 'network_tag')
    require(bool(os.environ.get('TS_CLIENT_ID')) and bool(os.environ.get('TS_AUDIENCE')), 'network_federation_configuration')
    environment = {key: value for key, value in os.environ.items() if not key.startswith('INPUT_')}
    inputs = {'oauth-client-id': os.environ['TS_CLIENT_ID'], 'audience': os.environ['TS_AUDIENCE'], 'tags': tag, 'version': '1.104.5', 'use-cache': 'false', 'log-mode': 'quiet', 'retry': '1', 'timeout': '60s', 'args': '--accept-routes=false --accept-dns=false'}
    for name, value in inputs.items():
        environment['INPUT_' + name.upper()] = value
    bundle = (root / 'dist/index.js').read_bytes()
    require(hashlib.sha256(bundle).hexdigest() == '212f69087325ccc5f706ec72fba1027b12a696dd092f6ee4461a78dfd28094e7', 'network_bundle_changed')
    redundant = b'        "--accept-routes",\n'
    require(bundle.count(redundant) == 1, 'network_route_default_changed')
    with tempfile.NamedTemporaryFile(prefix='.alan-network-', suffix='.js', dir=root / 'dist') as script:
        script.write(bundle.replace(redundant, b'', 1))
        script.flush()
        quiet(['node', script.name], environment)


def main():
    try:
        operation = os.environ.get('ALAN_NETWORK_OPERATION')
        require(operation in {'connect', 'logout'}, 'network_operation')
        if operation == 'connect':
            try:
                connect()
            except BaseException:
                try:
                    logout()
                except BaseException:
                    pass
                raise
        else:
            logout()
        print(json.dumps({'ok': True, 'operation': operation}))
    except Refused as error:
        print(json.dumps({'ok': False, 'code': error.code}))
        raise SystemExit(1)
    except BaseException:
        print(json.dumps({'ok': False, 'code': 'private_network_failed'}))
        raise SystemExit(1)


if __name__ == '__main__':
    main()
