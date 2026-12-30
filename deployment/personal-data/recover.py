import argparse
import datetime
import fcntl
import hashlib
import json
import os
import runpy
import signal
import time
from pathlib import Path


REVISION = 'b12ae207c1bbb7b2290889c8c7f58115cafecf78'
INSTALLER_SHA256 = 'a769fcad2eef5079faa0768b3aa5ae00147e5b6a0785f483f7f5d7834dbcff08'


def load_installer(package):
    source = package / 'install.py'
    for path in [package, source]:
        info = path.lstat()
        if path.is_symlink() or info.st_uid != 0 or info.st_mode & 0o022:
            raise SystemExit('Cached installer ownership or permissions changed.')
    if package.stat().st_mode & 0o077:
        raise SystemExit('Cached installer directory is not private.')
    if not package.is_dir() or not source.is_file() or source.stat().st_size > 65536:
        raise SystemExit('Cached installer type or size changed.')
    if hashlib.sha256(source.read_bytes()).hexdigest() != INSTALLER_SHA256:
        raise SystemExit('Cached installer checksum failed.')
    installer = runpy.run_path(str(source))
    installer['payload'](package)
    return installer


def progress(stage):
    print(json.dumps({'ok': True, 'stage': stage}, sort_keys=True), flush=True)


def start_project(engine):
    m = engine.install.__func__.__globals__
    engine.compose('start', timeout=120)
    deadline = time.monotonic() + 180
    while True:
        inventory = engine.matching_containers()
        m['require'](all(item['running'] for item in inventory.values()), 'recovery_project_stopped')
        if all(item['health'] == 'healthy' for item in inventory.values()):
            return
        m['require'](time.monotonic() < deadline, 'recovery_project_health_timeout')
        time.sleep(2)


def recover(engine, files, verify_application, report=progress):
    m = engine.install.__func__.__globals__
    require = m['require']
    require(engine.record['stage'] == 'stopped' and not engine.record.get('failed_stage') and not engine.record.get('recovery'), 'recovery_state_not_eligible')
    require(engine.record.get('version') == 1 and engine.record.get('files') == {name: m['digest'](value) for name, value in files.items()}, 'recovery_payload_binding')
    engine.check_files()
    containers = engine.matching_containers()
    require(all(not item['running'] for item in containers.values()), 'recovery_requires_stopped_project')
    actual_ids = set(m['docker']('ps', '-aq', '--no-trunc', '--filter', 'label=com.docker.compose.project=' + engine.project).decode().split())
    require(actual_ids == {item['id'] for item in containers.values()}, 'unexpected_project_containers')
    require(verify_application() == engine.record['application_before'], 'application_changed_since_install')
    engine.record['recovery'] = {'version': 1, 'status': 'started'}
    try:
        engine.save('recovery_starting')
        report('recovery_starting')
        start_project(engine)
        inventory = engine.matching_containers()
        require(all(item['running'] and item['health'] == 'healthy' for item in inventory.values()), 'recovery_project_health')
        engine.save('recovery_checking_empty')
        report('recovery_checking_empty')
        empty = engine.sql(b"SELECT current_database()='personal', (SELECT count(*) FROM pg_namespace WHERE nspname NOT IN ('pg_catalog','information_schema','public') AND nspname NOT LIKE 'pg_toast%' AND nspname NOT LIKE 'pg_temp%'), (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_toast%' AND n.nspname NOT LIKE 'pg_temp%'), (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname NOT IN ('pg_catalog','information_schema')), (SELECT count(*) FROM pg_roles WHERE rolname !~ '^pg_' AND rolname <> 'warehouse_admin');")
        require(empty.strip() == b't|0|0|0|0', 'warehouse_not_pristine')
        n8n_empty = m['docker']('exec', '-i', inventory['n8n-db']['id'], 'psql', '-X', '-U', 'n8n_admin', '-d', 'n8n', '-v', 'ON_ERROR_STOP=1', '-v', 'VERBOSITY=sqlstate', '-At', data=b'SELECT (SELECT count(*) FROM workflow_entity), (SELECT count(*) FROM credentials_entity);')
        require(n8n_empty.strip() == b'0|0', 'n8n_not_empty')
        engine.save('recovery_schema_applying')
        report('recovery_schema_applying')
        engine.sql(files['schema.sql'])
        engine.save('recovery_logins_applying')
        report('recovery_logins_applying')
        ingest = (engine.config / 'secrets/ingest_password').read_text()
        analyst = (engine.config / 'secrets/analyst_password').read_text()
        engine.sql(("BEGIN; SET LOCAL log_min_error_statement='panic'; "
            "CREATE ROLE personal_ingest LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 2 IN ROLE alan_ingest PASSWORD '" + ingest + "'; "
            "CREATE ROLE personal_analyst LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 2 IN ROLE alan_analyst PASSWORD '" + analyst + "'; "
            "ALTER ROLE personal_analyst SET default_transaction_read_only=on; ALTER ROLE personal_analyst SET statement_timeout='2s'; "
            "ALTER ROLE personal_analyst SET lock_timeout='500ms'; ALTER ROLE personal_analyst SET temp_file_limit='16MB'; COMMIT;").encode())
        engine.save('recovery_verifying')
        report('recovery_verifying')
        require(engine.sql(b'SELECT (SELECT count(*) FROM warehouse.sources), (SELECT count(*) FROM warehouse.sync_runs), (SELECT count(*) FROM warehouse.records);').strip() == b'0|0|0', 'warehouse_not_empty')
        require(all(item['running'] and item['health'] == 'healthy' for item in engine.matching_containers().values()), 'recovery_project_health')
        require(verify_application() == engine.record['application_before'], 'application_changed')
        engine.record['recovery']['status'] = 'complete'
        engine.save('complete')
        return {'ok': True, 'stage': 'complete', 'application_preserved': True, 'services_healthy': True, 'real_data_ingested': False, 'credentials_retained': True}
    except BaseException as error:
        error.stage = engine.record['stage']
        engine.record['failed_stage'] = engine.record['stage']
        engine.record['recovery']['status'] = 'failed'
        try:
            engine.stop()
            engine.save('failed')
        except BaseException:
            engine.save('inspection_required')
        try:
            engine.record['application_preserved_after_failure'] = verify_application() == engine.record['application_before']
        except BaseException:
            engine.record['application_preserved_after_failure'] = False
        engine.save(engine.record['stage'])
        raise


def host_preflight(m):
    require = m['require']
    require(m['docker']('compose', 'version', '--short').decode().strip().removeprefix('v') == '5.8.1', 'compose_version')
    info = json.loads(m['docker']('info', '--format', '{{json .}}'))
    memory = {line.split(':')[0]: int(line.split()[1]) for line in Path('/proc/meminfo').read_text().splitlines()}
    disk = os.statvfs(info['DockerRootDir'])
    require(m['platform'].system() == 'Linux' and m['platform'].machine() == 'x86_64', 'host_platform')
    require(info['NCPU'] >= 4 and memory['MemAvailable'] >= 4096 * 1024, 'host_capacity')
    require(disk.f_bavail * disk.f_frsize >= 25600 * 1048576, 'host_disk_capacity')
    require(os.stat(info['DockerRootDir']).st_dev == os.stat('/').st_dev, 'docker_backup_filesystem')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--approve-recovery', action='store_true')
    args = parser.parse_args()
    if not args.approve_recovery:
        raise SystemExit('Explicit approval for the reviewed stopped-project recovery is required.')
    if os.geteuid() != 0:
        raise SystemExit('Use the existing VPS root console.')
    m = load_installer(Path('/root/alan-personal-package-' + REVISION[:12]))
    for path in [Path('/opt'), Path('/etc'), Path('/var/lib'), Path('/var/lib/alan-operations')]:
        m['trusted'](path, directory=True)
    lock = Path('/var/lib/alan-operations/operations.lock')
    m['trusted'](lock, private=True)
    with lock.open('r') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise m['Refused']('operation_busy') from None
        host_preflight(m)
        engine = m['Installation'](Path('/opt/alan-personal-data'), Path('/etc/alan-personal-data'), Path('/var/lib/alan-personal-data'))
        engine.load(REVISION)
        backup = datetime.date.fromisoformat(engine.record['backup_date'])
        m['require'](0 <= (datetime.datetime.now(datetime.timezone.utc).date() - backup).days <= 8, 'backup_date_stale')
        return recover(engine, m['payload'](Path('/root/alan-personal-package-' + REVISION[:12])), m['production_snapshot'])


if __name__ == '__main__':
    def interrupted(signum, frame):
        error = RuntimeError()
        error.code = 'interrupted'
        raise error
    for number in [signal.SIGTERM, signal.SIGINT, signal.SIGHUP]:
        signal.signal(number, interrupted)
    try:
        print(json.dumps(main(), sort_keys=True), flush=True)
    except SystemExit:
        raise
    except BaseException as error:
        result = {'ok': False, 'code': getattr(error, 'code', type(error).__name__)}
        for name in ['stage', 'exit_status', 'sqlstate', 'changed_fields']:
            value = getattr(error, 'status' if name == 'exit_status' else name, None)
            if value is not None:
                result[name] = value
        print(json.dumps(result, sort_keys=True), flush=True)
        raise SystemExit(1)
