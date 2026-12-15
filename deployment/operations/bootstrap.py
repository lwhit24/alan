import argparse
import getpass
import hashlib
import io
import ipaddress
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path


BASELINE = 'acae1ebcc7727c0b4a6e66a0dbdb3a55f82428b8'
TAILSCALE_VERSION = '1.104.5'
DESTINATION = Path('/usr/local/lib/alan-operations')
CONFIGURATION = Path('/etc/alan-operations')
STATE = Path('/var/lib/alan-operations')


def run(argv, *, data=None, environment=None):
    result = subprocess.run(argv, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, env=environment, timeout=300)
    if result.returncode:
        raise RuntimeError('bootstrap_command_failed')
    return result.stdout


def fetch(url, limit):
    with urllib.request.urlopen(url, timeout=120) as response:
        value = response.read(limit + 1)
    if len(value) > limit:
        raise RuntimeError('bootstrap_download_size')
    return value


def source_bundle(revision, checksum, directory):
    if not re.fullmatch('[a-f0-9]{40}', revision) or not re.fullmatch('[a-f0-9]{64}', checksum):
        raise RuntimeError('bootstrap_revision')
    content = fetch('https://codeload.github.com/lwhit24/alan/tar.gz/' + revision, 128 * 1024 * 1024)
    if hashlib.sha256(content).hexdigest() != checksum:
        raise RuntimeError('bootstrap_checksum')
    with tarfile.open(fileobj=io.BytesIO(content), mode='r:gz') as archive:
        for member in archive:
            path = Path(member.name)
            if path.is_absolute() or '..' in path.parts:
                raise RuntimeError('bootstrap_archive_path')
            relative = Path(*path.parts[1:])
            selected = str(relative).startswith(('deployment/operations/', '.github/workflows/'))
            if selected and member.isfile():
                if member.size > 1024 * 1024:
                    raise RuntimeError('bootstrap_file_size')
                target = directory / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(archive.extractfile(member).read())
    return directory


def install_tailscale(directory):
    existing = shutil.which('tailscale')
    if existing:
        version = run([existing, 'version']).decode().splitlines()[0]
        if version != TAILSCALE_VERSION:
            raise RuntimeError('existing_tailscale_version_requires_review')
        state = json.loads(run([existing, 'status', '--json']))
        if state.get('BackendState') == 'Running' or state.get('Self'):
            raise RuntimeError('existing_tailnet_requires_review')
        return existing
    name = f'tailscale_{TAILSCALE_VERSION}_amd64.tgz'
    base = 'https://pkgs.tailscale.com/stable/'
    checksum = fetch(base + name + '.sha256', 1024).decode().split()[0]
    if not re.fullmatch('[a-f0-9]{64}', checksum):
        raise RuntimeError('tailscale_checksum_format')
    content = fetch(base + name, 128 * 1024 * 1024)
    if hashlib.sha256(content).hexdigest() != checksum:
        raise RuntimeError('tailscale_checksum')
    with tarfile.open(fileobj=io.BytesIO(content), mode='r:gz') as archive:
        for name in ['tailscale', 'tailscaled']:
            member = archive.getmember(f'tailscale_{TAILSCALE_VERSION}_amd64/{name}')
            if not member.isfile() or member.size > 128 * 1024 * 1024:
                raise RuntimeError('tailscale_binary')
            (directory / name).write_bytes(archive.extractfile(member).read())
            (directory / name).chmod(0o755)
    service = Path('/etc/systemd/system/alan-tailscaled.service')
    service.write_text('[Unit]\nDescription=Alan private deployment network\nAfter=network-online.target\nWants=network-online.target\n[Service]\nExecStart=/usr/local/lib/alan-operations/tailscaled --state=/var/lib/alan-operations/tailscaled.state --socket=/run/alan-tailscaled.sock\nRestart=on-failure\nUMask=0077\n[Install]\nWantedBy=multi-user.target\n')
    run(['systemctl', 'daemon-reload'])
    run(['systemctl', 'enable', '--now', 'alan-tailscaled.service'])
    return str(directory / 'tailscale')


def main(arguments):
    os.umask(0o077)
    if os.getuid() != 0 or os.uname().machine != 'x86_64':
        raise RuntimeError('root_linux_amd64_required')
    if CONFIGURATION.exists() or STATE.exists() or DESTINATION.exists():
        raise RuntimeError('existing_operations_installation_requires_review')
    if any(os.environ.get(key) for key in ['NOD_AUTH_TOKEN', 'NOD_VAULT_KEY', 'NOD_POSTGRES_PASSWORD', 'DATABASE_URL', 'NOD_ENV_FILE', 'COMPOSE_PROJECT_NAME', 'NOD_IMAGE_TAG', 'DOCKER_HOST', 'DOCKER_CONTEXT']):
        raise RuntimeError('shell_overrides_refused')
    active = Path('/opt/alan/current').resolve(strict=True)
    if run(['git', '-C', str(active), 'rev-parse', 'HEAD']).decode().strip() != BASELINE:
        raise RuntimeError('accepted_baseline_required')
    if run(['git', '-C', str(active), 'status', '--porcelain', '--untracked-files=no']).strip():
        raise RuntimeError('dirty_baseline')
    for path in [active, active.parent, active / 'deployment/self-host/.env']:
        if path.stat().st_uid != 0 or path.stat().st_mode & 0o022:
            raise RuntimeError('baseline_ownership')
    wrapper = Path(shutil.which('alan-compose') or '')
    if not wrapper.is_file() or wrapper.stat().st_uid != 0 or wrapper.stat().st_mode & 0o022:
        raise RuntimeError('trusted_compose_wrapper_required')
    if run([str(wrapper), 'version', '--short']).decode().strip().removeprefix('v') != '5.8.1':
        raise RuntimeError('compose_581_required')
    if not shutil.which('gh') or not shutil.which('sudo'):
        if not shutil.which('apt-get'):
            raise RuntimeError('debian_or_ubuntu_prerequisites_required')
        run(['apt-get', 'update'])
        run(['apt-get', 'install', '--no-upgrade', '--no-install-recommends', '-y', 'gh', 'sudo'])
    for command in ['git', 'docker', 'openssl', 'sshd', 'sudo', 'systemctl', 'ssh-keygen', 'gh']:
        if not shutil.which(command):
            raise RuntimeError('missing_prerequisite_' + command)
    try:
        pwd.getpwnam('alan-deploy')
    except KeyError:
        pass
    else:
        raise RuntimeError('deployment_account_already_exists')
    token = getpass.getpass('One-time GitHub fine-grained repository administration token (not stored): ')
    client_ids = {}
    audiences = {}
    for name in ['production-inspect', 'production']:
        client_ids[name] = input(name + ' Tailscale federated credential client ID: ').strip()
        audiences[name] = input(name + ' Tailscale federated credential audience: ').strip()
    authkey = getpass.getpass('One-time non-reusable Tailscale key for tag:alan-production (not stored): ')
    with tempfile.TemporaryDirectory(prefix='alan-bootstrap-') as temporary:
        source = source_bundle(arguments.source_revision, arguments.archive_sha256, Path(temporary))
        entry = (source / '.github/workflows/operations.yml').read_bytes()
        pins = re.findall(rb'uses: lwhit24/alan/\.github/workflows/operations-runtime.yml@([a-f0-9]{40})', entry)
        if len(pins) != 1:
            raise RuntimeError('controller_pin_required')
        controller_revision = pins[0].decode()
        sys.path.insert(0, str(source / 'deployment/operations'))
        from configure_github import Administration, configure
        from engine import Commands, Engine, LAYOUT, atomic, sha_file
        from protocol import GitHub, digest, subject
        from release import fingerprint
        admin = Administration(token)
        configure(admin)
        DESTINATION.mkdir(mode=0o755)
        CONFIGURATION.mkdir(mode=0o755)
        STATE.mkdir(mode=0o700)
        for name in ['journal', 'releases', 'snapshots']:
            (STATE / name).mkdir(mode=0o700)
        for path in (source / 'deployment/operations').glob('*.py'):
            if path.name.startswith('test_'):
                continue
            shutil.copyfile(path, DESTINATION / path.name)
            (DESTINATION / path.name).chmod(0o644)
        controls = {'.github/workflows/operations-runtime.yml': digest((source / '.github/workflows/operations-runtime.yml').read_bytes()), 'deployment/operations/client.py': digest((source / 'deployment/operations/client.py').read_bytes()), 'deployment/operations/protocol.py': digest((source / 'deployment/operations/protocol.py').read_bytes()), 'deployment/operations/budget.py': digest((source / 'deployment/operations/budget.py').read_bytes())}
        release_files = {path: digest((source / path).read_bytes()) for path in ['.github/workflows/qualify-release.yml', '.github/workflows/ci.yml', '.github/workflows/security.yml', '.github/workflows/operations-validation.yml', '.github/workflows/operations-oidc-check.yml', 'deployment/operations/release.py', 'deployment/operations/qualification.py', 'deployment/operations/engine.py', 'deployment/operations/protocol.py']}
        github = GitHub('lwhit24/alan')
        if not all(digest(github.file(path, controller_revision)) == checksum for path, checksum in controls.items()):
            raise RuntimeError('controller_content_mismatch')
        policy = {'repository': 'lwhit24/alan', 'repository_id': 1485124314, 'owner_id': 167648926, 'active': str(active), 'controller_revision': controller_revision, 'entry_sha256': digest(entry), 'control_files': controls, 'release_files': release_files, 'compose_wrapper': str(wrapper), 'compose_wrapper_sha256': sha_file(wrapper), 'layout': {path: sha_file(active / path) for path in LAYOUT}}
        atomic(CONFIGURATION / 'policy.json', policy)
        commands = Commands(STATE / 'private.log')
        engine = Engine(policy, STATE, commands)
        inventory = engine.inventory()
        if not all(item['running'] and item['health'] in {'healthy', 'none'} for item in inventory.values()):
            raise RuntimeError('baseline_health')
        previous_directory = os.getcwd()
        os.chdir(active)
        runtime = fingerprint(BASELINE)
        os.chdir(previous_directory)
        atomic(STATE / 'current.json', {'revision': BASELINE, 'images': {service: inventory[service]['image'] for service in ['server', 'browser', 'workspace']}, 'runtime_fingerprint': runtime})
        engine.preflight()
        tailscale = install_tailscale(DESTINATION)
        socket = [] if not tailscale.startswith(str(DESTINATION)) else ['--socket=/run/alan-tailscaled.sock']
        run([tailscale, *socket, 'up', '--auth-key=file:/dev/stdin', '--advertise-tags=tag:alan-production', '--hostname=vps-01', '--ssh=false', '--accept-routes=false'], data=authkey.encode())
        policy['tailscale_binary'] = tailscale
        policy['tailscale_socket'] = socket
        atomic(CONFIGURATION / 'policy.json', policy)
        ip = run([tailscale, *socket, 'ip', '-4']).decode().strip()
        if ipaddress.ip_address(ip) not in ipaddress.ip_network('100.64.0.0/10'):
            raise RuntimeError('tailnet_address')
        addresses = json.loads(run(['ip', '-j', '-4', 'address', 'show', 'scope', 'global']))
        public = [row['local'] for interface in addresses for row in interface['addr_info'] if ipaddress.ip_address(row['local']).is_global]
        if len(public) != 1:
            raise RuntimeError('public_address_requires_review')
        hostkey = Path('/etc/ssh/ssh_host_ed25519_key.pub').read_text().split()
        known = ip + ' ' + ' '.join(hostkey[:2])
        for environment in ['production-inspect', 'production']:
            for name, value in {'TS_CLIENT_ID': client_ids[environment], 'TS_AUDIENCE': audiences[environment], 'ALAN_TAILSCALE_IP': ip, 'ALAN_KNOWN_HOSTS': known, 'ALAN_PUBLIC_IP': public[0]}.items():
                admin.variable(name, value, environment)
        run(['useradd', '--system', '--create-home', '--home-dir', '/var/empty/alan-deploy', '--shell', '/bin/sh', '--password', 'x', '--user-group', 'alan-deploy'])
        if run(['id', '-Gn', 'alan-deploy']).decode().strip() != 'alan-deploy':
            raise RuntimeError('deployment_group_membership')
        libexec = Path('/usr/local/libexec')
        libexec.mkdir(mode=0o755, exist_ok=True)
        if libexec.is_symlink() or libexec.stat().st_uid != 0 or libexec.stat().st_mode & 0o022:
            raise RuntimeError('libexec_ownership')
        shutil.copyfile(source / 'deployment/operations/ssh-transport.sh', '/usr/local/libexec/alan-ssh-transport')
        Path('/usr/local/libexec/alan-ssh-transport').chmod(0o755)
        dispatcher = Path('/usr/local/libexec/alan-dispatch')
        dispatcher.symlink_to(DESTINATION / 'dispatcher.py')
        Path('/usr/local/libexec/alan-authorize-key').symlink_to(DESTINATION / 'authorize_key.py')
        (DESTINATION / 'authorize_key.py').chmod(0o755)
        (DESTINATION / 'dispatcher.py').chmod(0o755)
        sudo = Path('/etc/sudoers.d/alan-operations')
        sudo.write_text('Defaults:alan-deploy env_reset, !setenv\nalan-deploy ALL=(root) NOPASSWD: /usr/local/libexec/alan-dispatch ""\n')
        sudo.chmod(0o440)
        run(['visudo', '-cf', str(sudo)])
        ssh = Path('/etc/ssh/sshd_config.d/80-alan-operations.conf')
        ssh.write_text('Match User alan-deploy\n    AuthorizedKeysFile none\n    AuthorizedKeysCommand /usr/local/libexec/alan-authorize-key %C %t %k\n    AuthorizedKeysCommandUser root\n    AuthenticationMethods publickey\n    PubkeyAuthentication yes\n    PasswordAuthentication no\n    KbdInteractiveAuthentication no\n    PermitTTY no\n    PermitUserRC no\n    DisableForwarding yes\n    PermitTunnel no\n    AllowUsers alan-deploy@100.64.0.0/10 alan-deploy@fd7a:115c:a1e0::/48\n    ForceCommand /usr/local/libexec/alan-ssh-transport\nMatch all\n')
        ssh.chmod(0o644)
        run(['sshd', '-t'])
        effective = run(['sshd', '-T', '-C', 'user=alan-deploy,host=vps-01,addr=' + ip]).decode()
        for setting in ['permittty no', 'passwordauthentication no', 'disableforwarding yes', 'permituserrc no', 'permittunnel no', 'authenticationmethods publickey', 'authorizedkeysfile none', 'authorizedkeyscommand /usr/local/libexec/alan-authorize-key %C %t %k', 'authorizedkeyscommanduser root', 'allowusers alan-deploy@100.64.0.0/10 alan-deploy@fd7a:115c:a1e0::/48', 'forcecommand /usr/local/libexec/alan-ssh-transport']:
            if setting not in effective:
                raise RuntimeError('ssh_restriction_verification')
        run(['systemctl', 'reload', 'ssh'])
        atomic(STATE / 'bootstrap.json', {'version': 1, 'baseline': BASELINE, 'controller_revision': controller_revision, 'source_revision': arguments.source_revision, 'ready': True})
        print(json.dumps({'ok': True, 'baseline': BASELINE, 'controller_revision': controller_revision, 'application_updated': False, 'private_transport_installed': True, 'approval_gate_verified': True}))
        for environment in ['production-inspect', 'production']:
            print(environment + ' federated subject: ' + subject(policy, environment))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--source-revision', required=True)
    parser.add_argument('--archive-sha256', required=True)
    arguments = parser.parse_args()
    try:
        main(arguments)
    except BaseException:
        print(json.dumps({'ok': False, 'code': 'bootstrap_stopped', 'action': 'inspect_partial_setup_before_retry'}))
        raise SystemExit(1)
