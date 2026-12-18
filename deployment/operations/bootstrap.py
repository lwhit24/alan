import argparse
import fcntl
import getpass
import hashlib
import io
import ipaddress
import json
import os
import pwd
import re
import shutil
import signal
import stat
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


def write_private(path, value, mode=0o600):
    temporary = path.with_name(path.name + '.installing')
    with temporary.open('wb') as stream:
        os.fchmod(stream.fileno(), mode)
        stream.write(value if isinstance(value, bytes) else json.dumps(value, sort_keys=True).encode())
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    descriptor = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class Installation:
    def __init__(self, state=STATE, destination=DESTINATION, configuration=CONFIGURATION, system_root=Path('/'), command=run, lookup=pwd.getpwnam):
        self.state = state
        self.destination = destination
        self.configuration = configuration
        self.command = command
        self.lookup = lookup
        self.service = system_root / 'etc/systemd/system/alan-tailscaled.service'
        self.ssh = system_root / 'etc/ssh/sshd_config.d/80-alan-operations.conf'
        self.sudo = system_root / 'etc/sudoers.d/alan-operations'
        self.home = system_root / 'var/empty/alan-deploy'
        self.executables = [system_root / 'usr/local/bin/alan-ssh-transport', *[system_root / 'usr/local/libexec' / name for name in ['alan-dispatch', 'alan-authorize-key']]]
        self.record = state / 'bootstrap-transaction.json'
        self.started = False
        self.details = {}

    def phase(self, value, **fields):
        self.details.update(phase=value, **fields)
        write_private(self.record, self.details)

    def begin(self, revision, checksum, retry=False):
        for path in [self.destination, self.configuration, self.service, self.ssh, self.sudo, self.home, *self.executables]:
            if path.exists() or path.is_symlink():
                raise RuntimeError('existing_operations_installation_requires_review')
        if self.state.exists():
            info = self.state.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or not retry:
                raise RuntimeError('existing_operations_state_requires_review')
            previous = json.loads(self.record.read_bytes())
            if previous.get('status') != 'rolled_back':
                raise RuntimeError('bootstrap_cleanup_required')
        else:
            self.state.mkdir(mode=0o700)
        self.details = {'version': 1, 'source_revision': revision, 'archive_sha256': checksum, 'status': 'installing', 'github_changes_started': False}
        self.phase('local_setup')
        self.started = True
        write_private(self.state / 'bootstrap-source.py', Path(__file__).read_bytes())
        write_private(self.state / 'bootstrap.json', {'ready': False})

    def prepare_directories(self):
        self.destination.mkdir(mode=0o755)
        self.configuration.mkdir(mode=0o755)
        for name in ['journal', 'releases', 'snapshots']:
            path = self.state / name
            try:
                path.mkdir(mode=0o700)
            except FileExistsError:
                pass
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise RuntimeError('bootstrap_state_directory_permissions')

    def snapshot_github(self, admin):
        snapshot = {}
        for path in ['/branches/main/protection', '/actions/permissions/workflow', '/actions/oidc/customization/sub', '/environments/production', '/environments/production-inspect']:
            snapshot[path] = admin.api('GET', path, allow_missing=True)
        for environment in ['production', 'production-inspect']:
            if snapshot['/environments/' + environment] is not None:
                for suffix in ['/deployment-branch-policies', '/variables', '/secrets']:
                    path = '/environments/' + environment + suffix
                    snapshot[path] = admin.api('GET', path)
        path = self.state / 'github-before-bootstrap.json'
        if not path.exists():
            write_private(path, snapshot)
        self.phase('github_configuration', github_changes_started=True)

    def unrelated_ssh(self):
        return {user: hashlib.sha256(self.command(['sshd', '-T', '-C', 'user=' + user + ',host=vps-01,addr=198.51.100.1'])).hexdigest() for user in ['root', 'nobody']}

    def verify_unrelated_ssh(self):
        if self.unrelated_ssh() != self.details['ssh_before']:
            raise RuntimeError('existing_ssh_policy_changed')

    def recover(self):
        info = self.state.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RuntimeError('bootstrap_recovery_permissions')
        self.details = json.loads(self.record.read_bytes())
        if self.details.get('version') != 1 or self.details.get('status') == 'complete':
            raise RuntimeError('completed_installation_requires_separate_review')
        self.phase('cleanup', status='recovering', failed_phase=self.details.get('failed_phase', self.details.get('phase')))
        write_private(self.state / 'bootstrap.json', {'ready': False})
        errors = []
        def attempt(name, callback):
            try:
                callback()
            except BaseException:
                errors.append(name)
        if self.ssh.exists():
            attempt('remove_ssh_match', lambda: self.ssh.unlink())
            attempt('validate_restored_ssh', lambda: self.command(['sshd', '-t']))
            if 'ssh_before' in self.details:
                attempt('verify_restored_ssh', self.verify_unrelated_ssh)
            if not errors:
                attempt('reload_restored_ssh', lambda: self.command(['systemctl', 'reload', 'ssh']))
        if self.sudo.exists():
            attempt('remove_sudo_rule', lambda: self.sudo.unlink())
        if self.service.exists():
            attempt('stop_private_network', lambda: self.command(['systemctl', 'disable', '--now', 'alan-tailscaled.service']))
            attempt('remove_private_network_unit', lambda: self.service.unlink())
            attempt('reload_service_manager', lambda: self.command(['systemctl', 'daemon-reload']))
        try:
            account = self.lookup('alan-deploy')
        except KeyError:
            account = None
        if account:
            if account.pw_dir != str(self.home) or account.pw_shell != '/bin/sh' or account.pw_uid <= 0:
                errors.append('deployment_account_changed')
            else:
                attempt('remove_deployment_account', lambda: self.command(['userdel', 'alan-deploy']))
        if (not account or 'deployment_account_changed' not in errors) and self.home.exists() and not self.home.is_symlink():
            attempt('remove_deployment_home', lambda: shutil.rmtree(self.home))
        for path in self.executables:
            if path.exists() or path.is_symlink():
                attempt('remove_transport', lambda path=path: path.unlink())
        for path in [self.destination, self.configuration]:
            if path.exists() and not path.is_symlink():
                attempt('remove_installation', lambda path=path: shutil.rmtree(path))
        self.phase('cleanup_complete' if not errors else 'cleanup_requires_review', status='rolled_back' if not errors else 'cleanup_failed', cleanup_errors=errors)
        return {'ok': not errors, 'local_access_removed': not errors, 'github_protections_retained': self.details.get('github_changes_started', False), 'settings_snapshot_retained': (self.state / 'github-before-bootstrap.json').exists(), 'manual_retry_required': True}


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


def install_transport(source, destination=Path('/usr/local/bin/alan-ssh-transport')):
    parent = destination.parent
    info = parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022 or not info.st_mode & 0o001:
        raise RuntimeError('transport_directory_permissions')
    if destination.exists() or destination.is_symlink():
        raise RuntimeError('existing_transport_requires_review')
    shutil.copyfile(source, destination)
    destination.chmod(0o755)


def ssh_configuration(user='alan-deploy', authorizer='/usr/local/libexec/alan-authorize-key', transport='/usr/local/bin/alan-ssh-transport'):
    return f'Match User {user}\n    AuthorizedKeysFile none\n    AuthorizedKeysCommand {authorizer} %C %t %k\n    AuthorizedKeysCommandUser root\n    AuthenticationMethods publickey\n    PubkeyAuthentication yes\n    PasswordAuthentication no\n    KbdInteractiveAuthentication no\n    PermitTTY no\n    PermitUserRC no\n    DisableForwarding yes\n    PermitTunnel no\n    AllowUsers {user}@100.64.0.0/10 {user}@fd7a:115c:a1e0::/48\n    ForceCommand {transport}\nMatch all\n'


def verify_ssh_restrictions(effective, user='alan-deploy', authorizer='/usr/local/libexec/alan-authorize-key', transport='/usr/local/bin/alan-ssh-transport'):
    settings = {}
    for line in effective.splitlines():
        fields = line.split()
        if fields:
            settings.setdefault(fields[0], []).extend(fields[1:])
    expected = {'permittty': 'no', 'passwordauthentication': 'no', 'kbdinteractiveauthentication': 'no', 'pubkeyauthentication': 'yes', 'disableforwarding': 'yes', 'permituserrc': 'no', 'permittunnel': 'no', 'authenticationmethods': 'publickey', 'authorizedkeysfile': 'none', 'authorizedkeyscommand': authorizer + ' %C %t %k', 'authorizedkeyscommanduser': 'root', 'forcecommand': transport}
    if any(settings.get(name) != value.split() for name, value in expected.items()):
        raise RuntimeError('ssh_restriction_verification')
    if sorted(settings.get('allowusers', [])) != sorted([user + '@100.64.0.0/10', user + '@fd7a:115c:a1e0::/48']):
        raise RuntimeError('ssh_restriction_verification')


def read_secret(prompt):
    value = getpass.getpass(prompt)
    if not value or any(ord(character) < 33 or ord(character) > 126 for character in value):
        raise RuntimeError('credential_input_invalid')
    return value


def tailscale_service():
    return '[Unit]\nDescription=Alan private deployment network\nAfter=network-online.target\nWants=network-online.target\nStartLimitIntervalSec=60\nStartLimitBurst=3\n[Service]\nExecStart=/usr/local/lib/alan-operations/tailscaled --state=/var/lib/alan-operations/tailscaled.state --socket=/run/alan-tailscaled.sock\nRestart=on-failure\nRestartSec=5s\nUMask=0077\n[Install]\nWantedBy=multi-user.target\n'


def install_tailscale(directory):
    existing = shutil.which('tailscale')
    if existing:
        raise RuntimeError('existing_tailscale_installation_requires_review')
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
    write_private(service, tailscale_service().encode(), 0o644)
    run(['systemctl', 'daemon-reload'])
    run(['systemctl', 'enable', '--now', 'alan-tailscaled.service'])
    return str(directory / 'tailscale')


def install(arguments, transaction):
    os.umask(0o077)
    if os.getuid() != 0 or os.uname().machine != 'x86_64':
        raise RuntimeError('root_linux_amd64_required')
    if CONFIGURATION.exists() or DESTINATION.exists():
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
    token = read_secret('One-time GitHub fine-grained repository administration token (not stored): ')
    client_ids = {}
    audiences = {}
    for name in ['production-inspect', 'production']:
        client_ids[name] = input(name + ' Tailscale federated credential client ID: ').strip()
        audiences[name] = input(name + ' Tailscale federated credential audience: ').strip()
    authkey = read_secret('One-time non-reusable Tailscale key for tag:alan-production (not stored): ')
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
        run(['sshd', '-t'])
        transaction.begin(arguments.source_revision, arguments.archive_sha256, arguments.retry_after_cleanup)
        transaction.phase('local_setup', ssh_before=transaction.unrelated_ssh())
        transaction.prepare_directories()
        for path in (source / 'deployment/operations').glob('*.py'):
            if path.name.startswith('test_'):
                continue
            shutil.copyfile(path, DESTINATION / path.name)
            (DESTINATION / path.name).chmod(0o644)
        controls = {'.github/workflows/operations-runtime.yml': digest((source / '.github/workflows/operations-runtime.yml').read_bytes()), 'deployment/operations/client.py': digest((source / 'deployment/operations/client.py').read_bytes()), 'deployment/operations/protocol.py': digest((source / 'deployment/operations/protocol.py').read_bytes()), 'deployment/operations/budget.py': digest((source / 'deployment/operations/budget.py').read_bytes()), 'deployment/operations/network.py': digest((source / 'deployment/operations/network.py').read_bytes())}
        release_files = {path: digest((source / path).read_bytes()) for path in ['.github/workflows/qualify-release.yml', '.github/workflows/ci.yml', '.github/workflows/security.yml', '.github/workflows/operations-validation.yml', '.github/workflows/operations-oidc-check.yml', '.github/workflows/operations-secret-probe.yml', 'deployment/operations/release.py', 'deployment/operations/qualification.py', 'deployment/operations/engine.py', 'deployment/operations/protocol.py']}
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
        transaction.phase('private_network_setup')
        tailscale = install_tailscale(DESTINATION)
        socket = [] if not tailscale.startswith(str(DESTINATION)) else ['--socket=/run/alan-tailscaled.sock']
        run([tailscale, *socket, 'up', '--auth-key=file:/dev/stdin', '--advertise-tags=tag:alan-production', '--hostname=vps-01', '--ssh=false', '--accept-routes=false', '--accept-dns=false', '--netfilter-mode=off'], data=authkey.encode())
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
        metadata = {'ALAN_TAILSCALE_IP': ip, 'ALAN_KNOWN_HOSTS': known, 'ALAN_PUBLIC_IP': public[0]}
        transaction.phase('restricted_access_setup')
        run(['useradd', '--system', '--create-home', '--home-dir', '/var/empty/alan-deploy', '--shell', '/bin/sh', '--password', 'x', '--user-group', 'alan-deploy'])
        if run(['id', '-Gn', 'alan-deploy']).decode().strip() != 'alan-deploy':
            raise RuntimeError('deployment_group_membership')
        libexec = Path('/usr/local/libexec')
        libexec.mkdir(mode=0o755, exist_ok=True)
        if libexec.is_symlink() or libexec.stat().st_uid != 0 or libexec.stat().st_mode & 0o022:
            raise RuntimeError('libexec_ownership')
        install_transport(source / 'deployment/operations/ssh-transport.sh')
        run(['sudo', '-n', '-u', 'alan-deploy', '--', '/usr/bin/test', '-x', '/usr/local/bin/alan-ssh-transport'])
        dispatcher = Path('/usr/local/libexec/alan-dispatch')
        dispatcher.symlink_to(DESTINATION / 'dispatcher.py')
        Path('/usr/local/libexec/alan-authorize-key').symlink_to(DESTINATION / 'authorize_key.py')
        (DESTINATION / 'authorize_key.py').chmod(0o755)
        (DESTINATION / 'dispatcher.py').chmod(0o755)
        sudo = Path('/etc/sudoers.d/alan-operations')
        sudo_candidate = STATE / 'sudo-candidate'
        sudo_candidate.write_text('Defaults:alan-deploy env_reset, !setenv\nalan-deploy ALL=(root) NOPASSWD: /usr/local/libexec/alan-dispatch ""\n')
        run(['visudo', '-cf', str(sudo_candidate)])
        write_private(sudo, sudo_candidate.read_bytes(), 0o440)
        ssh = Path('/etc/ssh/sshd_config.d/80-alan-operations.conf')
        ssh_candidate = STATE / 'ssh-candidate'
        ssh_candidate.write_text(ssh_configuration())
        validation = STATE / 'sshd-validation'
        validation.write_text('Include ' + str(ssh_candidate) + '\nInclude /etc/ssh/sshd_config\n')
        run(['sshd', '-t', '-f', str(validation)])
        write_private(ssh, ssh_candidate.read_bytes(), 0o644)
        run(['sshd', '-t'])
        effective = run(['sshd', '-T', '-C', 'user=alan-deploy,host=vps-01,addr=' + ip]).decode()
        verify_ssh_restrictions(effective)
        transaction.verify_unrelated_ssh()
        transaction.snapshot_github(admin)
        for environment in ['production-inspect', 'production']:
            if admin.api('GET', '/environments/' + environment, allow_missing=True):
                slots = set(metadata) | {'TS_CLIENT_ID', 'TS_AUDIENCE'}
                public = {item['name'] for item in admin.api('GET', '/environments/' + environment + '/variables')['variables']}
                private = {item['name'] for item in admin.api('GET', '/environments/' + environment + '/secrets')['secrets']}
                if slots & public or slots & private and not arguments.retry_after_cleanup:
                    raise RuntimeError('existing_environment_metadata_requires_review')
        configure(admin)
        for environment in ['production-inspect', 'production']:
            for name, value in {**metadata, 'TS_CLIENT_ID': client_ids[environment], 'TS_AUDIENCE': audiences[environment]}.items():
                admin.secret(name, value, environment)
            names = {item['name'] for item in admin.api('GET', '/environments/' + environment + '/secrets')['secrets']}
            if not (set(metadata) | {'TS_CLIENT_ID', 'TS_AUDIENCE'}) <= names:
                raise RuntimeError('environment_metadata_readback')
        transaction.phase('transport_activation')
        run(['sshd', '-t'])
        transaction.verify_unrelated_ssh()
        run(['systemctl', 'reload', 'ssh'])
        atomic(STATE / 'bootstrap.json', {'version': 1, 'baseline': BASELINE, 'controller_revision': controller_revision, 'source_revision': arguments.source_revision, 'ready': True})
        transaction.phase('complete', status='complete')
        print(json.dumps({'ok': True, 'baseline': BASELINE, 'controller_revision': controller_revision, 'application_updated': False, 'private_transport_installed': True, 'approval_gate_verified': True}))
        for environment in ['production-inspect', 'production']:
            print(environment + ' federated subject: ' + subject(policy, environment))


def locked_main(arguments):
    transaction = Installation()
    if arguments.recover_local:
        if os.getuid() != 0:
            raise RuntimeError('root_recovery_required')
        print(json.dumps(transaction.recover()))
        return
    try:
        install(arguments, transaction)
    except BaseException as error:
        phase = transaction.details.get('phase', 'preflight')
        refusal = getattr(sys.modules.get('protocol'), 'Refused', RuntimeError)
        code = str(error) if isinstance(error, (RuntimeError, refusal)) and re.fullmatch('[a-z_]{1,100}', str(error)) else 'bootstrap_unexpected_failure'
        error_class = type(error).__name__
        if error_class not in {'RuntimeError', 'Refused', 'FileExistsError', 'FileNotFoundError', 'PermissionError', 'OSError', 'ValueError', 'TypeError', 'KeyError', 'HTTPError', 'URLError', 'TimeoutError'}:
            error_class = 'UnexpectedError'
        cleanup = {'local_access_removed': True, 'github_protections_retained': False}
        if transaction.started:
            try:
                transaction.phase(phase, failure_code=code)
                cleanup = transaction.recover()
            except BaseException:
                cleanup = {'local_access_removed': False, 'manual_recovery_required': True}
        print(json.dumps({**cleanup, 'ok': False, 'code': code, 'phase': phase, 'error_class': error_class}))
        raise SystemExit(1)


def main(arguments):
    if os.getuid() != 0:
        print(json.dumps({'ok': False, 'code': 'root_bootstrap_required'}))
        raise SystemExit(1)
    path = Path('/run/alan-bootstrap.lock')
    if path.exists() and (path.is_symlink() or path.stat().st_uid != 0 or path.stat().st_mode & 0o022):
        raise RuntimeError('bootstrap_lock_permissions')
    with path.open('a') as lock:
        os.fchmod(lock.fileno(), 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({'ok': False, 'code': 'bootstrap_busy'}))
            raise SystemExit(1)
        locked_main(arguments)


def interrupted(signum, frame):
    raise RuntimeError('bootstrap_interrupted')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--source-revision')
    parser.add_argument('--archive-sha256')
    parser.add_argument('--recover-local', action='store_true')
    parser.add_argument('--retry-after-cleanup', action='store_true')
    arguments = parser.parse_args()
    for number in [signal.SIGTERM, signal.SIGINT, signal.SIGHUP]:
        signal.signal(number, interrupted)
    main(arguments)
