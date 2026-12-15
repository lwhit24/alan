import ipaddress
import json
import os
import socket
import subprocess
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

from protocol import Refused, canonical, digest, require, validate_request


def request_token(audience):
    url = os.environ['ACTIONS_ID_TOKEN_REQUEST_URL'] + '&audience=' + urllib.parse.quote(audience, safe='')
    request = urllib.request.Request(url, headers={'Authorization': 'Bearer ' + os.environ['ACTIONS_ID_TOKEN_REQUEST_TOKEN']})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)['value']


def invoke(request):
    validate_request(request)
    host = os.environ['ALAN_TAILSCALE_IP']
    address = ipaddress.ip_address(host)
    require(address in ipaddress.ip_network('100.64.0.0/10') if address.version == 4 else address in ipaddress.ip_network('fd7a:115c:a1e0::/48'), 'private_network_required')
    known = os.environ['ALAN_KNOWN_HOSTS']
    require(len(known) < 32768, 'ssh_configuration')
    envelope = {'request': request, 'token': request_token('alan-operations:' + digest(canonical(request))), 'github_token': os.environ['GH_TOKEN']}
    with tempfile.TemporaryDirectory(prefix='alan-ssh-') as directory:
        directory = Path(directory)
        subprocess.run(['ssh-keygen', '-t', 'ed25519', '-N', '', '-f', str(directory / 'identity')], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=10)
        for name, value in [('known_hosts', known)]:
            path = directory / name
            path.write_text(value + '\n')
            path.chmod(0o600)
        result = subprocess.run(['ssh', '-F', '/dev/null', '-T', '-o', 'ForwardAgent=no', '-o', 'ClearAllForwardings=yes', '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes', '-o', 'StrictHostKeyChecking=yes', '-o', 'ConnectTimeout=30', '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=4', '-o', 'UserKnownHostsFile=' + str(directory / 'known_hosts'), '-i', str(directory / 'identity'), 'alan-deploy@' + host, 'alan-operations'], input=canonical(envelope), capture_output=True, check=False, timeout=3600)
    require(len(result.stdout) <= 65536, 'response_size')
    try:
        report = json.loads(result.stdout)
    except ValueError:
        raise Refused('ssh_transport_failed') from None
    require(type(report) is dict and 'ok' in report, 'response_format')
    print(json.dumps(report, sort_keys=True))
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a') as output:
            output.write('Alan operation result\n\n```json\n' + json.dumps(report, indent=2, sort_keys=True) + '\n```\n')
    if request['operation'] == 'preflight' and report.get('ok'):
        with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
            output.write('revision=' + report['revision'] + '\n')
    require(result.returncode == 0 and report.get('ok'), report.get('code', 'operation_failed'))


def main():
    if os.environ.get('ALAN_CHECK_PUBLIC_SSH') == 'true':
        address = ipaddress.ip_address(os.environ['ALAN_PUBLIC_IP'])
        require(address.is_global, 'public_ip_required')
        try:
            connection = socket.create_connection((str(address), 22), timeout=5)
        except (TimeoutError, ConnectionRefusedError, OSError):
            pass
        else:
            connection.close()
            raise Refused('public_ssh_reachable')
    request = {'version': 1, 'operation': os.environ['ALAN_OPERATION'], 'intent': os.environ['ALAN_INTENT'], 'revision': os.environ['ALAN_REVISION'], 'expected_current': os.environ.get('ALAN_EXPECTED_CURRENT', '0' * 40), 'artifact_id': int(os.environ.get('ALAN_ARTIFACT_ID') or '1'), 'artifact_sha256': os.environ.get('ALAN_ARTIFACT_SHA256') or '0' * 64, 'qualification_run_id': int(os.environ.get('ALAN_QUALIFICATION_RUN_ID') or '1'), 'run_id': int(os.environ['GITHUB_RUN_ID']), 'run_attempt': int(os.environ['GITHUB_RUN_ATTEMPT'])}
    invoke(request)


if __name__ == '__main__':
    try:
        main()
    except Refused as error:
        print(json.dumps({'ok': False, 'code': error.code}))
        raise SystemExit(1)
    except Exception:
        print(json.dumps({'ok': False, 'code': 'client_failed'}))
        raise SystemExit(1)
