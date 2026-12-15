import argparse
import json
import re
import subprocess
import urllib.request
from pathlib import Path

from engine import sha_file
from protocol import subject


def render(revision, archive_sha256, bootstrap_sha256, controller):
    policy = {'repository': 'lwhit24/alan', 'repository_id': 1485124314, 'owner_id': 167648926, 'controller_revision': controller}
    command = f'''(set -e; t=$(mktemp); trap 'rm -f "$t"' EXIT; curl -fsSL https://raw.githubusercontent.com/lwhit24/alan/{revision}/deployment/operations/bootstrap.py -o "$t"; echo "{bootstrap_sha256}  $t" | sha256sum -c -; python3 "$t" --source-revision {revision} --archive-sha256 {archive_sha256})'''
    return '\n'.join([
        'Milestone 5 setup sheet — requires PR review, merge and separate activation approval before use.',
        '', 'No VPS command below has been executed by preparing this sheet.',
        'Application baseline remains acae1ebcc7727c0b4a6e66a0dbdb3a55f82428b8.',
        'Infrastructure revision: ' + revision, 'Pinned controller: ' + controller,
        'Source archive SHA256: ' + archive_sha256,
        'Bootstrap SHA256: ' + bootstrap_sha256,
        '', 'Personal Free account: https://login.tailscale.com/start',
        'New tailnet policy: replace the new account default allow-all with this complete policy. Do not install anything on the laptop.', '```json', Path('deployment/operations/tailnet-policy.json').read_text().strip(), '```',
        '', 'Inspection federated credential:', 'Issuer: https://token.actions.githubusercontent.com', 'Subject: ' + subject(policy, 'production-inspect'), 'Scope: auth_keys write; tag:alan-ops-inspect only.',
        '', 'Deployment federated credential:', 'Issuer: https://token.actions.githubusercontent.com', 'Subject: ' + subject(policy, 'production'), 'Scope: auth_keys write; tag:alan-ops-deploy only.',
        '', 'Create one non-reusable, short-expiry VPS enrolment key with tag:alan-production. Never paste that key into chat.',
        'Create an expiring GitHub fine-grained token for lwhit24/alan only: Administration, Environments and Actions write; Contents read. Environments write covers encrypted environment configuration. Revoke after successful bootstrap. Never paste it into chat.',
        '', 'After explicit activation approval, run as root in the Hostinger HTTPS web console:', '', '```sh', command, '```',
        '', 'The command asks for client IDs/audiences and hidden one-time credentials. SSH keys are generated only on ephemeral runners, and no private SSH key is stored in GitHub. Do not relay one-time keys or raw output through chat.',
        '', 'Failure recovery only, after review:', '```sh', 'python3 /var/lib/alan-operations/bootstrap-source.py --recover-local', '```', 'After successful recorded cleanup and an explicitly approved retry:', '```sh', f'python3 /var/lib/alan-operations/bootstrap-source.py --source-revision {revision} --archive-sha256 {archive_sha256} --retry-after-cleanup', '```', 'GitHub protections are retained after local recovery. The original settings snapshot remains private; no automatic weakening or blind retry is performed.',
        'After installation, Codex dispatches a read-only preflight and retrieves its Actions report. A deploy/rollback still requires the owner production approval gate.',
    ]) + '\n'


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('archive', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    arguments = parser.parse_args()
    revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()
    entry = Path('.github/workflows/operations.yml').read_text()
    match = re.search(r'operations-runtime.yml@([a-f0-9]{40})', entry)
    if not match:
        raise SystemExit('Controller pin is not ready.')
    arguments.output.write_text(render(revision, sha_file(arguments.archive), sha_file(Path('deployment/operations/bootstrap.py')), match[1]))
    print('Pinned setup sheet written; no production changes performed.')
