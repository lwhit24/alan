import json
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import network


def check_vendor(argv, environment=None, timeout=240):
    if len(argv) != 2 or argv[0] != 'node' or not argv[1].endswith('/dist/index.js'):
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
    if result.returncode != 0 and reason == 'oidc_boundary':
        return b''
    raise RuntimeError('pinned_sdk_compatibility_failed')


def main():
    network.quiet_original = network.quiet
    environment = {'TS_CLIENT_ID': 'alan-synthetic-sdk-client', 'TS_AUDIENCE': 'alan-synthetic-sdk-audience', 'ALAN_NETWORK_TAG': 'tag:alan-ops-inspect'}
    try:
        with patch.dict(os.environ, environment), patch.object(network, 'quiet', side_effect=check_vendor):
            network.connect()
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
