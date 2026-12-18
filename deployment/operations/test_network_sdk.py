import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import network


def check_vendor(argv, environment=None, timeout=240):
    if len(argv) != 2 or argv[0] != 'node' or not (Path(argv[1]).name.startswith('.alan-network-') and Path(argv[1]).suffix == '.js'):
        return network.quiet_original(argv, environment, timeout)
    environment = {key: value for key, value in environment.items() if not key.startswith('ACTIONS_') and key not in {'GH_TOKEN', 'GITHUB_TOKEN'}}
    environment['INPUT_LOG-MODE'] = 'grouped'
    result = subprocess.run(argv, capture_output=True, env=environment, timeout=timeout, check=False)
    output = (result.stdout + result.stderr).decode(errors='replace')
    reasons = {
        'oidc_boundary': r'Unable to get ACTIONS_ID_TOKEN_REQUEST_(?:TOKEN|URL) env variable',
        'checksum': r'SHA256 checksum mismatch',
        'bundle_entrypoint': r'Cannot find module',
        'version_input': r'Invalid version',
        'boolean_input': r'Input does not meet YAML',
        'daemon_readiness': r'tailscaled daemon did not become ready',
        'download_destination': r'Destination file path already exists',
        'tls_trust': r'unable to get local issuer certificate',
        'runner_permissions': r'Permission denied|permission denied',
    }
    reason = next((name for name, pattern in reasons.items() if re.search(pattern, output)), 'unknown')
    stages = {'Resolving Tailscale version': 'resolve_version', 'Installing Tailscale': 'install', 'Starting tailscaled': 'daemon', 'Connecting to Tailscale': 'authentication', 'Checking Tailscale status': 'status'}
    groups = re.findall(r'::group::([^\r\n]+)', output)
    stage = next((stages[group] for group in reversed(groups) if group in stages), 'inputs')
    print(json.dumps({'pinned_sdk_reason': reason, 'stage': stage, 'exit_code': result.returncode, 'production_credentials_used': False}))
    if result.returncode != 0 and reason == 'oidc_boundary' and stage == 'authentication':
        return b''
    raise RuntimeError('pinned_sdk_compatibility_failed')


def check_cli_arguments():
    with tempfile.TemporaryDirectory(prefix='alan-sdk-cli-', dir=os.environ['GITHUB_WORKSPACE']) as temporary:
        socket = Path(temporary) / 'absent.sock'
        arguments = ['sudo', '-n', '/usr/local/bin/tailscale', '--socket=' + str(socket), 'up', '--advertise-tags=tag:alan-ops-inspect', '--hostname=alan-sdk-test', '--accept-routes=false', '--accept-dns=false', '--client-id=alan-synthetic-sdk-client?preauthorized=true&ephemeral=true', '--id-token=alan-synthetic-id-token']
        environment = {key: value for key, value in os.environ.items() if not key.startswith('ACTIONS_') and key not in {'GH_TOKEN', 'GITHUB_TOKEN'}}
        status = subprocess.run(['/usr/local/bin/tailscale', 'status', '--json'], capture_output=True, env=environment, timeout=15, check=False)
        if json.loads(status.stdout).get('BackendState') != 'NeedsLogin':
            raise RuntimeError('expected_unauthenticated_daemon')
        result = subprocess.run(arguments, capture_output=True, env=environment, timeout=15, check=False)
        output = (result.stdout + result.stderr).decode(errors='replace')
        expected = result.returncode != 0 and bool(re.search(r'failed to connect to local tailscaled|dial unix .*no such file|connect: no such file', output, re.I))
        reason = 'local_socket_boundary' if expected else 'cli_arguments_rejected' if re.search(r'flag provided but not defined|flag.*repeated|flag.*twice|flag provided multiple times', output, re.I) else 'unexpected_cli_boundary'
        words = set(re.findall(r'[a-z]+', output.lower()))
        allowed = {'root', 'sudo', 'permission', 'denied', 'socket', 'connect', 'connection', 'tailscaled', 'not', 'running', 'failed', 'refused', 'argument', 'arguments', 'flag', 'flags', 'unknown', 'invalid', 'boolean', 'access', 'login', 'token', 'client', 'requires', 'required', 'once', 'twice', 'set', 'dial', 'unix', 'unable', 'file', 'directory', 'exist', 'such', 'deadline', 'exceeded', 'timeout', 'no', 'found', 'key', 'redefined', 'unrecognized', 'error', 'up', 'auth', 'unexpected', 'must', 'too', 'many', 'non', 'only', 'cannot'}
        print(json.dumps({'pinned_cli_reason': reason, 'fixed_error_terms': sorted(words & allowed), 'production_credentials_used': False}))
        if not expected:
            raise RuntimeError('pinned_cli_compatibility_failed')


def main():
    network.quiet_original = network.quiet
    environment = {'TS_CLIENT_ID': 'alan-synthetic-sdk-client', 'TS_AUDIENCE': 'alan-synthetic-sdk-audience', 'ALAN_NETWORK_TAG': 'tag:alan-ops-inspect'}
    try:
        with patch.dict(os.environ, environment), patch.object(network, 'quiet', side_effect=check_vendor):
            network.connect()
        check_cli_arguments()
    finally:
        executable = Path('/usr/local/bin/tailscale')
        if executable.is_file():
            subprocess.run(['sudo', '-n', str(executable), 'logout'], capture_output=True, timeout=15, check=False)


if __name__ == '__main__':
    try:
        main()
    except BaseException:
        print(json.dumps({'ok': False, 'code': 'pinned_sdk_compatibility_failed'}))
        sys.exit(1)
