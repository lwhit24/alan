import argparse
import datetime
import fcntl
import hashlib
import json
import os
import platform
import re
import secrets
import signal
import socket
import stat
import subprocess
from pathlib import Path


APPLICATION = '2a882720417f7464040e61b6e149dd006315357f'
CONTROLLER = '4d1b0bd13d5a2dee2b9f2f0fab3b32ad26545992'
PROJECT = 'alan-personal-data'
PINS = {
    'compose.yaml': '3f94e7ee6530e606392df4a1a13ef3727c7536cbd4918ba10d2257c8cd6f98be',
    'schema.sql': '10c44764f55e9e523513de54690a74e0ea03e1027bee518ca51d8eb22b8afd40',
    'n8n-init.sh': '1f96b010da0e9d7f23eacc32c3c5ad32358d4fbe80f1cad4b73f9c12298ece0f',
}
IMAGES = {
    'warehouse': 'postgres:17-alpine@sha256:eee6c6e1b0894fa4fe0075eb054af9fd1cf39a35321c2d4110626cfe506411fb',
    'n8n-db': 'postgres:17-alpine@sha256:eee6c6e1b0894fa4fe0075eb054af9fd1cf39a35321c2d4110626cfe506411fb',
    'n8n': 'n8nio/n8n:3.7.6@sha256:ff18419c60e40a4c4d74b17118d767619678f3f7b273ed99e66fc2b4307f1e1d',
}
FORMAT = '{"id":{{json .Id}},"image":{{json .Image}},"reference":{{json .Config.Image}},"running":{{json .State.Running}},"health":{{if $health := index .State "Health"}}{{json $health.Status}}{{else}}"none"{{end}},"mounts":{{json .Mounts}}}'


class Refused(Exception):
    def __init__(self, code, status=None):
        self.code = code
        self.status = status


def require(condition, code):
    if not condition:
        raise Refused(code)


def digest(value):
    return hashlib.sha256(value).hexdigest()


def trusted(path, directory=False, private=False, owner=0):
    info = path.lstat()
    require(info.st_uid == owner and not info.st_mode & (0o077 if private else 0o022), 'file_permissions')
    require(stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode), 'file_type')


def write_new(path, content, mode=0o600, uid=0, gid=0):
    with path.open('xb') as output:
        os.fchmod(output.fileno(), mode)
        os.fchown(output.fileno(), uid, gid)
        output.write(content)
        output.flush()
        os.fsync(output.fileno())
    descriptor = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def directory_new(path):
    path.mkdir(mode=0o700)
    descriptor = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def atomic(path, value):
    temporary = path.with_name(path.name + '.new-' + secrets.token_hex(8))
    write_new(temporary, json.dumps(value, sort_keys=True).encode())
    os.replace(temporary, path)
    descriptor = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def command(argv, data=None, timeout=60):
    environment = {'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin', 'LANG': 'C.UTF-8'}
    result = subprocess.run(argv, input=data, capture_output=True, timeout=timeout, env=environment)
    if result.returncode:
        error = Refused('command_failed', result.returncode)
        error.stderr = result.stderr[-6000:]
        raise error
    require(len(result.stdout) <= 4 * 1024 * 1024, 'command_output_limit')
    return result.stdout


def docker(*args, **kwargs):
    return command(['docker', '--host=unix:///var/run/docker.sock', *args], **kwargs)


def inspect_container(identity):
    require(re.fullmatch('[a-f0-9]{12,64}', identity) is not None, 'container_identity')
    return json.loads(docker('inspect', '--format', FORMAT, identity))


def preserved(value):
    return {**{key: value[key] for key in ['id', 'image', 'reference']}, 'mounts': sorted(value['mounts'], key=lambda item: item['Destination'])}


def payload(directory):
    result = {}
    for name, checksum in PINS.items():
        path = directory / name
        require(path.is_file() and not path.is_symlink(), 'source_type')
        require(path.stat().st_size <= 65536, 'source_size')
        result[name] = path.read_bytes()
        require(digest(result[name]) == checksum, 'source_checksum')
    return result


def production_snapshot(expected=APPLICATION, health=True):
    config = Path('/etc/alan-operations/policy.json')
    state = Path('/var/lib/alan-operations')
    trusted(config.parent, True)
    trusted(state, True, True)
    for path in [config, state / 'current.json', state / 'bootstrap.json', state / 'bootstrap-transaction.json']:
        trusted(path, private=True)
    policy = json.loads(config.read_bytes())
    current = json.loads((state / 'current.json').read_bytes())
    bootstrap = json.loads((state / 'bootstrap.json').read_bytes())
    transaction = json.loads((state / 'bootstrap-transaction.json').read_bytes())
    require(policy['controller_revision'] == CONTROLLER and bootstrap.get('ready') is True and bootstrap.get('controller_revision') == CONTROLLER, 'operations_not_ready')
    require(bootstrap.get('source_revision') == transaction.get('source_revision') and transaction.get('version') == 1 and transaction.get('status') == 'complete' and transaction.get('phase') == 'complete', 'operations_transaction_incomplete')
    require(policy.get('repository') == 'lwhit24/alan' and policy.get('repository_id') == 1485124314 and policy.get('owner_id') == 167648926, 'operations_identity')
    if expected:
        require(current['revision'] == expected and not current.get('degraded'), 'application_revision')
    active = Path(policy['active'])
    for path, checksum in policy['layout'].items():
        trusted(active / path)
        require(digest((active / path).read_bytes()) == checksum, 'application_layout')
    wrapper = Path(policy['compose_wrapper'])
    trusted(wrapper)
    require(digest(wrapper.read_bytes()) == policy['compose_wrapper_sha256'], 'compose_wrapper')
    revision = command(['git', '-C', str(active), 'rev-parse', 'HEAD']).decode().strip()
    require(revision == current['revision'], 'application_checkout')
    result = {}
    for service in ['server', 'browser', 'workspace', 'postgres', 'runtime', 'workspace-network', 'https']:
        identity = command([str(wrapper), 'ps', '--all', '--quiet', service]).decode().strip()
        if service == 'https' and not identity:
            continue
        require(bool(identity) and '\n' not in identity, 'application_container')
        info = inspect_container(identity)
        if health:
            require(info['running'] and info['health'] in {'healthy', 'none'}, 'application_health')
        result[service] = preserved(info)
    return {'revision': revision, 'containers': result}


def capacity():
    require(docker('compose', 'version', '--short').decode().strip().removeprefix('v') == '5.8.1', 'compose_version')
    info = json.loads(docker('info', '--format', '{{json .}}'))
    memory = {line.split(':')[0]: int(line.split()[1]) for line in Path('/proc/meminfo').read_text().splitlines()}
    disk = os.statvfs(info['DockerRootDir'])
    require(platform.system() == 'Linux' and platform.machine() == 'x86_64', 'host_platform')
    require(info['NCPU'] >= 4 and memory['MemAvailable'] >= 4096 * 1024, 'host_capacity')
    require(disk.f_bavail * disk.f_frsize >= 25600 * 1048576, 'host_disk_capacity')
    require(os.stat(info['DockerRootDir']).st_dev == os.stat('/').st_dev, 'docker_backup_filesystem')
    with socket.socket() as probe:
        try:
            probe.bind(('127.0.0.1', 5679))
        except OSError:
            raise Refused('editor_port_in_use') from None
    for identity in docker('ps', '-aq').decode().split():
        reference = inspect_container(identity)['reference'].split('@')[0].split(':')[0]
        require(reference not in {'n8nio/n8n', 'docker.n8n.io/n8nio/n8n'}, 'existing_n8n_review_required')


class Installation:
    def __init__(self, code, config, state, project=PROJECT):
        self.code, self.config, self.state, self.project = code, config, state, project
        self.journal = state / 'installation.json'
        self.record = None

    def compose(self, *args, **kwargs):
        self.check_files()
        return docker('compose', '-f', str(self.code / 'compose.yaml'), '-p', self.project, *args, **kwargs)

    def check_files(self):
        for name, checksum in self.record['files'].items():
            path = self.code / name
            trusted(path)
            require(digest(path.read_bytes()) == checksum, 'installed_source_changed')
        trusted(self.config, True, True)
        trusted(self.config / 'secrets', True, True)
        for name, metadata in self.record['secrets'].items():
            path = self.config / 'secrets' / name
            trusted(path, owner=metadata['uid'])
            info = path.lstat()
            require(stat.S_IMODE(info.st_mode) == metadata['mode'] and info.st_gid == metadata['gid'], 'secret_permissions')
            content = path.read_bytes()
            require(re.fullmatch(b'[a-f0-9]{64}', content) is not None, 'secret_format')
            require(digest(content) == metadata['sha256'], 'secret_changed')

    def save(self, stage):
        self.record['stage'] = stage
        atomic(self.journal, self.record)

    def load(self, revision):
        trusted(self.state, True, True)
        trusted(self.journal, private=True)
        self.record = json.loads(self.journal.read_bytes())
        require(self.record.get('revision') == revision and self.record.get('project') == self.project, 'installation_binding')
        require(self.record.get('installer_sha256') == digest(Path(__file__).read_bytes()), 'installer_changed')

    def inventory(self):
        result = {}
        for service in IMAGES:
            identity = self.compose('ps', '--all', '--quiet', service).decode().strip()
            require(bool(identity) and '\n' not in identity, 'new_container_missing')
            info = inspect_container(identity)
            require(info['reference'] == IMAGES[service], 'new_image_reference')
            result[service] = info
        return result

    def matching_containers(self):
        expected = self.record.get('containers', {})
        require(set(expected) == set(IMAGES), 'container_ownership_uncertain')
        actual = self.inventory()
        changed = [service + '.' + key for service, info in actual.items() for key, value in preserved(info).items() if value != expected[service][key]]
        if changed:
            error = Refused('new_container_changed')
            error.changed_fields = changed
            raise error
        return actual

    def stop(self):
        self.matching_containers()
        self.save('stopping')
        self.compose('stop', '--timeout', '30', timeout=120)
        require(all(not item['running'] for item in self.matching_containers().values()), 'new_container_still_running')
        self.save('stopped')
        return {'ok': True, 'stage': 'stopped', 'volumes_retained': True, 'credentials_retained': True}

    def sql(self, statement):
        identity = self.matching_containers()['warehouse']['id']
        try:
            return docker('exec', '-i', identity, 'psql', '-X', '-U', 'warehouse_admin', '-d', 'personal', '-v', 'ON_ERROR_STOP=1', '-v', 'VERBOSITY=sqlstate', '-At', data=statement, timeout=60)
        except Refused as error:
            match = re.search(rb'ERROR:\s+([A-Z0-9]{5})', getattr(error, 'stderr', b''))
            if match:
                error.sqlstate = match[1].decode()
            raise

    def configure(self, files, revision, backup_date, before):
        require(set(files) == set(PINS), 'source_members')
        for path in [self.code, self.config, self.state]:
            require(not path.exists() and not path.is_symlink(), 'installation_already_exists')
        require(not docker('ps', '-aq', '--filter', 'label=com.docker.compose.project=' + self.project).strip(), 'project_exists')
        for category, names in [('volume', ['warehouse-data', 'n8n-db-data', 'n8n-state']), ('network', ['warehouse', 'n8n-db'])]:
            existing = docker(category, 'ls', '--format', '{{.Name}}').decode().split()
            require(not set(existing) & {self.project + '_' + name for name in names}, 'resource_name_collision')
        directory_new(self.state)
        self.record = {'version': 1, 'revision': revision, 'project': self.project, 'installer_sha256': digest(Path(__file__).read_bytes()), 'backup_date': backup_date, 'application_before': before, 'files': {name: digest(value) for name, value in files.items()}, 'secrets': {}, 'containers': {}}
        self.save('preparing')
        directory_new(self.code)
        directory_new(self.config)
        directory_new(self.config / 'secrets')
        for name, content in files.items():
            write_new(self.code / name, content, 0o644)
        for name in ['warehouse_password', 'n8n_admin_password', 'n8n_db_password', 'n8n_encryption_key', 'ingest_password', 'analyst_password']:
            uid = 1000 if name in {'n8n_db_password', 'n8n_encryption_key'} else 0
            gid = 70 if name == 'n8n_db_password' else uid
            mode = 0o440 if name == 'n8n_db_password' else 0o400
            value = secrets.token_hex(32).encode()
            write_new(self.config / 'secrets' / name, value, mode, uid, gid)
            self.record['secrets'][name] = {'uid': uid, 'gid': gid, 'mode': mode, 'sha256': digest(value)}
        self.save('configured')

    def install(self, files, revision, backup_date, before, verify_application):
        self.configure(files, revision, backup_date, before)
        try:
            self.save('pulling_images')
            for image in set(IMAGES.values()):
                docker('pull', image, timeout=900)
                details = json.loads(docker('image', 'inspect', image))[0]
                require(details['Os'] == 'linux' and details['Architecture'] == 'amd64', 'image_platform')
            self.save('creating')
            self.compose('create', '--no-build', '--pull', 'never', timeout=120)
            self.record['containers'] = {service: preserved(value) for service, value in self.inventory().items()}
            self.save('created')
            self.save('starting')
            self.compose('up', '-d', '--no-recreate', '--no-build', '--pull', 'never', '--wait', '--wait-timeout', '180', timeout=240)
            require(all(value['running'] and value['health'] == 'healthy' for value in self.matching_containers().values()), 'new_project_health')
            self.save('schema_applying')
            self.sql(files['schema.sql'])
            self.save('logins_applying')
            ingest = (self.config / 'secrets/ingest_password').read_text()
            analyst = (self.config / 'secrets/analyst_password').read_text()
            self.sql(("BEGIN; SET LOCAL log_min_error_statement='panic'; "
                "CREATE ROLE personal_ingest LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 2 IN ROLE alan_ingest PASSWORD '" + ingest + "'; "
                "CREATE ROLE personal_analyst LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 2 IN ROLE alan_analyst PASSWORD '" + analyst + "'; "
                "ALTER ROLE personal_analyst SET default_transaction_read_only=on; ALTER ROLE personal_analyst SET statement_timeout='2s'; "
                "ALTER ROLE personal_analyst SET lock_timeout='500ms'; ALTER ROLE personal_analyst SET temp_file_limit='16MB'; COMMIT;").encode())
            self.save('verifying')
            require(self.sql(b'SELECT count(*) FROM warehouse.records').strip() == b'0', 'warehouse_not_empty')
            require(verify_application() == before, 'application_changed')
            self.save('complete')
            return {'ok': True, 'stage': 'complete', 'application_preserved': True, 'services_healthy': True, 'real_data_ingested': False}
        except BaseException as error:
            error.stage = self.record['stage']
            self.record['failed_stage'] = self.record['stage']
            self.record['failure_code'] = error.code if isinstance(error, Refused) else type(error).__name__
            if isinstance(error, Refused) and error.status is not None:
                self.record['exit_status'] = error.status
            try:
                if self.record['containers']:
                    self.stop()
                self.save('failed')
            except BaseException:
                self.save('inspection_required')
            try:
                self.record['application_preserved_after_failure'] = verify_application() == before
            except BaseException:
                self.record['application_preserved_after_failure'] = False
            self.save(self.record['stage'])
            raise


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('operation', choices=['install', 'inspect', 'stop'])
    parser.add_argument('--revision', required=True)
    parser.add_argument('--backup-date')
    parser.add_argument('--approve-install', action='store_true')
    parser.add_argument('--approve-stop', action='store_true')
    args = parser.parse_args()
    require(os.geteuid() == 0, 'root_console_required')
    require(re.fullmatch('[a-f0-9]{40}', args.revision) is not None, 'source_revision')
    if args.operation == 'install':
        require(args.approve_install and args.backup_date is not None, 'installation_approval_required')
        backup = datetime.date.fromisoformat(args.backup_date)
        require(0 <= (datetime.datetime.now(datetime.timezone.utc).date() - backup).days <= 8, 'backup_date_stale')
    if args.operation == 'stop':
        require(args.approve_stop, 'stop_approval_required')
    files = payload(Path(__file__).parent)
    for path in [Path('/opt'), Path('/etc'), Path('/var/lib'), Path('/var/lib/alan-operations')]:
        trusted(path, directory=True)
    lock = Path('/var/lib/alan-operations/operations.lock')
    trusted(lock, private=True)
    with lock.open('r') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused('operation_busy') from None
        engine = Installation(Path('/opt/alan-personal-data'), Path('/etc/alan-personal-data'), Path('/var/lib/alan-personal-data'))
        if args.operation == 'install':
            before = production_snapshot()
            capacity()
            return engine.install(files, args.revision, args.backup_date, before, production_snapshot)
        engine.load(args.revision)
        if args.operation == 'stop':
            before = production_snapshot(expected=None, health=False)
            result = engine.stop()
            require(production_snapshot(expected=None, health=False) == before, 'application_changed')
            return result
        try:
            engine.check_files()
            files_complete = True
        except (OSError, Refused):
            files_complete = False
        inventory = engine.matching_containers() if files_complete and engine.record.get('containers') else {}
        return {'ok': True, 'stage': engine.record['stage'], 'files_complete': files_complete, 'tracked_containers': len(engine.record.get('containers', {})), 'services_running': sum(info['running'] for info in inventory.values()), 'services_healthy': sum(info['running'] and info['health'] == 'healthy' for info in inventory.values()), 'failed_stage': engine.record.get('failed_stage'), 'volumes_retained': True, 'automatic_resume_supported': False}


if __name__ == '__main__':
    def interrupted(signum, frame):
        raise Refused('interrupted')
    for number in [signal.SIGTERM, signal.SIGINT, signal.SIGHUP]:
        signal.signal(number, interrupted)
    try:
        print(json.dumps(main(), sort_keys=True))
    except BaseException as error:
        result = {'ok': False, 'code': error.code if isinstance(error, Refused) else type(error).__name__}
        if isinstance(error, Refused) and error.status is not None:
            result['exit_status'] = error.status
        if getattr(error, 'stage', None):
            result['stage'] = error.stage
        if getattr(error, 'sqlstate', None):
            result['sqlstate'] = error.sqlstate
        if getattr(error, 'changed_fields', None):
            result['changed_fields'] = error.changed_fields
        print(json.dumps(result, sort_keys=True))
        raise SystemExit(1)
