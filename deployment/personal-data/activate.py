import argparse
import datetime
import fcntl
import hashlib
import hmac
import ipaddress
import json
import os
import re
import runpy
import secrets
import signal
import stat
import subprocess
import time
import urllib.request
import uuid
from pathlib import Path


INSTALLATION = 'b12ae207c1bbb7b2290889c8c7f58115cafecf78'
INSTALLER = 'a769fcad2eef5079faa0768b3aa5ae00147e5b6a0785f483f7f5d7834dbcff08'
SOURCE = 'https://raw.githubusercontent.com/lwhit24/alan/'
PINS = {'observations.sql': 'a106302055f1a8c385cd07f6f777e6e369af5d23c9c18a06370f4d4021414d4a', 'query-permissions.sql': '2a936a7e415f5cb0a25e9557bdd4b842dd03a6191bfbbd8141ec17f37ebd4ceb', 'query.mjs': '2a124cf79f601256abe9bf5405906c4df59a0a0528af7917f07c697464a6a66c', 'sql-mcp.mjs': '302d38a8736c94e4bd8cf2a8805c6e5154adc52145dd2cfe6e1478b7b12a7e22', 'accounts-collector.mjs': '43f1094cb1848f735fb52b10f45c088129dfa23cb78ad37c783d92e58767c070', 'observations-workflow.mjs': 'ec21bbb86011b98406f870269eab58585f73864520cf9605b3f09964322a8b90', 'n8n-workflow.mjs': '3eb0994cbdb7be5b7c8ef6ed3f3bbaaabfcdf06b38f18a22c3bb7c8c0e53ed7b', 'records.sql': '4933f37414663438dc5341f55c8536b4ea76f4e02aa6c4c0c1f03924750f3e17', 'n8n-observe-run.mjs': '0e46f0a89d5e492ade50eae6659420a4d7a3ec45ead4103496d163e040b1f34e'}
CODE = Path('/opt/alan-personal-ingest')
STATE = Path('/var/lib/alan-personal-ingest')
CONFIG = Path('/etc/alan-personal-ingest')


class Refused(Exception):
    def __init__(self, code):
        self.code = code


def require(condition, code):
    if not condition:
        raise Refused(code)


def load_installer():
    package = Path('/root/alan-personal-package-' + INSTALLATION[:12])
    path = package / 'install.py'
    for target, directory in [(package, True), (path, False)]:
        info = target.lstat()
        require(info.st_uid == 0 and not info.st_mode & (0o077 if directory else 0o022), 'cached_package_permissions')
        require(stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode), 'cached_package_type')
    require(hashlib.sha256(path.read_bytes()).hexdigest() == INSTALLER, 'cached_installer_checksum')
    m = runpy.run_path(str(path))
    m['payload'](package)
    return m


def network(m, identity, logical, internal):
    mappings = json.loads(m['docker']('inspect', '--format', '{{json .NetworkSettings.Networks}}', identity))
    selected = []
    for name, binding in mappings.items():
        details = json.loads(m['docker']('network', 'inspect', binding['NetworkID']))[0]
        labels = details.get('Labels') or {}
        if labels.get('com.docker.compose.network') == logical:
            require(details['Name'] == name and details['Driver'] == 'bridge' and details['Internal'] is internal, 'private_network_contract')
            require(details.get('IPAM', {}).get('Config') and all(ipaddress.ip_network(item['Subnet']).is_private for item in details['IPAM']['Config']), 'private_network_subnet')
            selected.append(details)
    require(len(selected) == 1, 'private_network_identity')
    return selected[0]


def bound_key(engine, m):
    require(engine.record.get('stage') == 'complete' and not engine.record.get('failed_stage'), 'installation_not_complete')
    metadata = engine.record.get('provider_credentials', {}).get('lunchflow', {})
    require(metadata.get('used') is True and metadata.get('algorithm') == 'pbkdf2-sha256' and metadata.get('iterations') == 600000, 'credential_binding_contract')
    probe = metadata.get('probe', {})
    require(probe == {'status': 'complete', 'http_status': 200, 'account_count': 37, 'account_id_type': 'integer', 'reported_total_matches': True}, 'authenticated_coverage_contract')
    require(re.fullmatch('[a-f0-9]{32}', metadata.get('salt', '')) and re.fullmatch('[a-f0-9]{64}', metadata.get('verifier', '')), 'credential_verifier_contract')
    path = engine.config / 'secrets/lunchflow_api_key'
    m['trusted'](path, private=True)
    info = path.lstat()
    require(stat.S_IMODE(info.st_mode) == 0o400 and info.st_gid == 0 and 1 <= info.st_size <= 4096, 'credential_permissions')
    value = path.read_bytes()
    require(all(33 <= char <= 126 for char in value), 'credential_format')
    require(hmac.compare_digest(hashlib.pbkdf2_hmac('sha256', value, bytes.fromhex(metadata['salt']), 600000).hex(), metadata['verifier']), 'credential_changed')
    return value.decode('ascii')


class Activation:
    def __init__(self, m, engine):
        self.m, self.engine, self.record = m, engine, None

    def save(self, stage):
        self.record['stage'] = stage
        self.m['atomic'](STATE / 'activation.json', self.record)
        print(json.dumps({'ok': True, 'stage': stage}), flush=True)

    def docker(self, *args, **kwargs):
        return self.m['docker'](*args, **kwargs)

    def remember(self, name, identity):
        self.record['containers'][name] = {**self.m['preserved'](self.m['inspect_container'](identity)), 'networks': self.networks(identity)}
        self.save(self.record['stage'])

    def networks(self, identity):
        values = json.loads(self.docker('inspect', '--format', '{{json .NetworkSettings.Networks}}', identity))
        result = {}
        for key, item in values.items():
            details = json.loads(self.docker('network', 'inspect', key))[0]
            require(details['Name'] == key and item['NetworkID'] in {'', details['Id']}, 'activation_network_changed')
            result[key] = {'id': details['Id'], 'aliases': sorted(item.get('Aliases') or [])}
        return result

    def matching(self, name):
        expected = self.record['containers'][name]
        actual = self.m['inspect_container'](expected['id'])
        require({**self.m['preserved'](actual), 'networks': self.networks(expected['id'])} == expected, 'activation_container_changed')
        return actual

    def create(self, name, network_id, image, arguments, command):
        require(name not in self.record['containers'], 'activation_container_exists')
        identity = self.docker('create', '--name', 'alan-personal-' + name, '--pull=never', '--log-driver=none', '--label', 'alan.personal.activation=' + self.record['revision'], '--network', network_id, '--user=1000:1000', '--cap-drop=ALL', '--security-opt=no-new-privileges:true', '-i', *arguments, image, *command).decode().strip()
        self.remember(name, identity)
        return identity

    def run(self, name, value=None, timeout=120):
        identity = self.matching(name)['id']
        result = subprocess.run(['docker', '--host=unix:///var/run/docker.sock', 'start', '-a', '-i', identity], input=None if value is None else json.dumps(value).encode(), capture_output=True, timeout=timeout, env={'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin', 'LANG': 'C.UTF-8'})
        require(len(result.stdout) <= 4 * 1024 * 1024, 'worker_output_limit')
        try:
            output = json.loads(result.stdout)
        except (ValueError, UnicodeError):
            raise Refused('worker_output_invalid') from None
        require(isinstance(output, dict), 'worker_output_contract')
        status = json.loads(self.docker('inspect', '--format', '{{json .State}}', identity))
        if result.returncode or status['Running'] or status['ExitCode'] or status['OOMKilled']:
            error = Refused('worker_failed')
            allowed = {'invalid_credential','invalid_collection_request','collection_request_limit','account_coverage_changed','account_identifier_contract_changed','provider_transport_error','provider_redirect_refused','provider_http_error','provider_timeout','response_content_type','response_size_limit','response_json_invalid','collection_failed','n8n_operation_failed'}
            if output.get('code') in allowed:
                error.worker_code = output['code']
            if type(output.get('http_status')) is int and 100 <= output['http_status'] <= 599:
                error.http_status = output['http_status']
            if re.fullmatch('[A-Z0-9]{5}', output.get('error_class') or ''):
                error.sqlstate = output['error_class']
            raise error
        return output

    def stop(self):
        for name in self.record['containers']:
            current = self.matching(name)
            if current['running']:
                self.docker('stop', '--time=30', current['id'], timeout=60)
            require(not self.matching(name)['running'], 'activation_stop_failed')

    def n8n(self, name, value):
        args = ['--memory=1536m', '--cpus=1', '--pids-limit=256', '--tmpfs', '/tmp:uid=1000,gid=1000,mode=1777,size=64m', '--entrypoint=node']
        for key, val in {
            'DB_TYPE': 'postgresdb', 'DB_POSTGRESDB_HOST': 'n8n-db', 'DB_POSTGRESDB_DATABASE': 'n8n', 'DB_POSTGRESDB_USER': 'n8n_owner',
            'DB_POSTGRESDB_PASSWORD_FILE': '/run/secrets/n8n_db_password', 'DB_POSTGRESDB_POOL_SIZE': '2',
            'N8N_ENCRYPTION_KEY_FILE': '/run/secrets/n8n_encryption_key', 'N8N_DIAGNOSTICS_ENABLED': 'false',
            'N8N_VERSION_NOTIFICATIONS_ENABLED': 'false', 'N8N_TEMPLATES_ENABLED': 'false', 'N8N_LICENSE_AUTO_RENEW_ENABLED': 'false',
            'N8N_ENFORCE_SETTINGS_FILE_PERMISSIONS': 'true', 'N8N_LOG_LEVEL': 'error',
            'EXECUTIONS_DATA_SAVE_ON_ERROR': 'none', 'EXECUTIONS_DATA_SAVE_ON_SUCCESS': 'none',
            'EXECUTIONS_DATA_SAVE_ON_PROGRESS': 'false', 'EXECUTIONS_DATA_SAVE_MANUAL_EXECUTIONS': 'false',
            'N8N_RESTRICT_FILE_ACCESS_TO': '/tmp/alan-personal-input', 'N8N_BINARY_DATA_STORAGE_PATH': '/tmp/alan-personal-binary',
            'NODE_OPTIONS': '--max-old-space-size=1024',
        }.items():
            args += ['-e', key + '=' + val]
        for secret in ['n8n_db_password', 'n8n_encryption_key']:
            args += ['--mount', 'type=bind,src=' + str(self.engine.config / 'secrets' / secret) + ',dst=/run/secrets/' + secret + ',readonly']
        args += ['--mount', 'type=volume,src=' + self.record['n8n_volume'] + ',dst=/home/node/.n8n', '--mount', 'type=bind,src=' + str(CODE / 'n8n-observe-run.mjs') + ',dst=/runner.mjs,readonly']
        identity = self.create(name, self.record['warehouse_network'], self.m['IMAGES']['n8n'], args, ['/runner.mjs'])
        self.docker('network', 'connect', self.record['n8n_network'], identity)
        self.remember(name, identity)
        return self.run(name, value, timeout=210)

    def prepare(self, revision, backup_date):
        m = self.m
        before = m['production_snapshot']()
        require(before == self.engine.record['application_before'], 'application_changed_since_install')
        self.engine.check_files()
        require(all(item['running'] and item['health'] == 'healthy' for item in self.engine.matching_containers().values()), 'personal_services_not_healthy')
        bound_key(self.engine, m)
        memory = {line.split(':')[0]: int(line.split()[1]) for line in Path('/proc/meminfo').read_text().splitlines()}
        require(memory['MemAvailable'] >= 5120 * 1024, 'activation_memory_headroom')
        docker_root = json.loads(self.docker('info', '--format', '{{json .DockerRootDir}}'))
        require(os.stat(docker_root).st_dev == os.stat('/').st_dev, 'docker_backup_filesystem')
        disk = os.statvfs(docker_root)
        require(disk.f_bavail * disk.f_frsize >= 10 * 1024 ** 3, 'activation_disk_headroom')
        for path in [STATE, CODE, CONFIG]:
            require(os.stat(path.parent).st_dev == os.stat('/').st_dev, 'activation_backup_filesystem')
            require(not path.exists() and not path.is_symlink(), 'activation_state_exists')
        require(not self.docker('ps', '-aq', '--filter', 'name=^/alan-personal-(sql|collect|workflow|import|execute)$').strip(), 'activation_name_collision')
        server = before['containers']['server']
        outbound = network(m, server['id'], 'outbound', False)
        inventory = self.engine.matching_containers()
        warehouse = network(m, inventory['warehouse']['id'], 'warehouse', True)
        n8n_db = network(m, inventory['n8n-db']['id'], 'n8n-db', True)
        require(warehouse.get('Labels', {}).get('com.docker.compose.project') == self.engine.project and n8n_db.get('Labels', {}).get('com.docker.compose.project') == self.engine.project, 'personal_network_project')
        backend = network(m, before['containers']['postgres']['id'], 'backend', True)
        require(outbound.get('Labels', {}).get('com.docker.compose.project') == backend.get('Labels', {}).get('com.docker.compose.project') and len({outbound['Id'], warehouse['Id'], n8n_db['Id'], backend['Id']}) == 4, 'network_isolation_contract')
        require(not any('alan-personal-sql' in (json.loads(self.docker('inspect', '--format', '{{json .NetworkSettings.Networks}}', item)).get(outbound['Name'], {}).get('Aliases') or []) for item in outbound.get('Containers', {})), 'sql_alias_collision')
        image = json.loads(self.docker('image', 'inspect', server['image']))[0]
        require(image['Os'] == 'linux' and image['Architecture'] == 'amd64' and not any(value.split('=', 1)[0] not in {'PATH', 'NODE_VERSION', 'YARN_VERSION', 'NODE_ENV', 'NOD_ENVIRONMENT', 'NOD_DATA_ROOT', 'NOD_HOST'} for value in image['Config'].get('Env', [])), 'runtime_image_contract')
        for service in inventory.values():
            for mount in service['mounts']:
                if mount['Type'] == 'volume':
                    volume = json.loads(self.docker('volume', 'inspect', mount['Name']))[0]
                    require(volume['Driver'] == 'local' and not volume.get('Options') and volume['Mountpoint'] == mount['Source'] and os.stat(volume['Mountpoint']).st_dev == os.stat('/').st_dev, 'persistent_volume_backup_filesystem')
        volumes = [item['Name'] for item in inventory['n8n']['mounts'] if item['Type'] == 'volume' and item['Destination'] == '/home/node/.n8n']
        require(len(volumes) == 1 and os.stat(json.loads(self.docker('volume', 'inspect', volumes[0]))[0]['Mountpoint']).st_dev == os.stat('/').st_dev, 'n8n_backup_filesystem')
        require(self.engine.sql(b"SELECT (SELECT count(*) FROM warehouse.records)=0 AND (SELECT count(*) FROM warehouse.sources)=0 AND to_regclass('warehouse.observation_batches') IS NULL AND NOT EXISTS(SELECT 1 FROM pg_roles WHERE rolname='alan_observation_writer')").strip() == b't', 'warehouse_requires_empty_baseline')
        for path in [STATE, CODE, CONFIG]:
            m['directory_new'](path)
        os.chmod(CODE, 0o755)
        self.record = {'version': 1, 'revision': revision, 'backup_date': backup_date,
                       'application_before': before, 'containers': {}, 'source_id': str(uuid.uuid4()), 'batch_id': str(uuid.uuid4()),
                       'workflow_id': 'AlanAccounts' + secrets.token_hex(8), 'credential_id': 'AlanIngest' + secrets.token_hex(8),
                       'warehouse_network': warehouse['Id'], 'n8n_network': n8n_db['Id'], 'outbound_network': outbound['Id'],
                       'n8n_volume': volumes[0], 'runtime_image': server['image'], 'files': PINS}
        self.save('preparing')
        for name, checksum in PINS.items():
            url = SOURCE + revision + '/deployment/personal-data/' + name
            with urllib.request.urlopen(url, timeout=30) as response:
                require(response.geturl() == url, 'payload_redirect_refused')
                content = response.read(65537)
            require(len(content) <= 65536 and m['digest'](content) == checksum, 'activation_payload_checksum')
            m['write_new'](CODE / name, content, 0o444)
        m['write_new'](CONFIG / 'mcp_token', secrets.token_hex(32).encode(), 0o400, 1000, 1000)
        m['write_new'](CONFIG / 'analyst_password', (self.engine.config / 'secrets/analyst_password').read_bytes(), 0o400, 1000, 1000)
        self.save('prepared')

    def activate(self):
        mount = ['--mount', 'type=bind,src=' + str(CODE) + ',dst=/app/deployment/personal-data,readonly']
        self.save('schema_applying')
        self.engine.sql((CODE / 'observations.sql').read_bytes())
        self.engine.sql((CODE / 'query-permissions.sql').read_bytes())
        source = self.record['source_id']
        self.engine.sql(("INSERT INTO warehouse.sources(source_id,provider) VALUES ('" + source + "','lunchflow')").encode())
        self.save('workflow_preparing')
        self.create('workflow', self.record['warehouse_network'], self.record['runtime_image'], [*mount, '--read-only', '--memory=256m', '--cpus=.25', '--pids-limit=64', '--entrypoint=node', '--workdir=/app'], ['/app/deployment/personal-data/observations-workflow.mjs'])
        workflow = self.run('workflow')
        workflow['id'] = self.record['workflow_id']
        workflow['nodes'][-1]['credentials'] = {'postgres': {'id': self.record['credential_id'], 'name': 'Personal warehouse ingestion'}}
        credentials = [{'id': self.record['credential_id'], 'name': 'Personal warehouse ingestion', 'type': 'postgres', 'data': {
            'host': 'warehouse', 'port': 5432, 'database': 'personal', 'user': 'personal_ingest',
            'password': (self.engine.config / 'secrets/ingest_password').read_text(), 'ssl': 'disable',
        }}]
        self.save('draft_importing')
        require(self.n8n('import', {'action': 'import', 'workflowId': workflow['id'], 'workflow': workflow, 'credentials': credentials}) == {'ok': True, 'stage': 'draft_imported'}, 'draft_import_failed')
        self.save('account_collection_attempting')
        self.create('collect', self.record['outbound_network'], self.record['runtime_image'], [*mount, '--read-only', '--memory=256m', '--cpus=.25', '--pids-limit=64', '--entrypoint=node', '--workdir=/app'], ['/app/deployment/personal-data/accounts-collector.mjs'])
        batch = self.run('collect', {'key': bound_key(self.engine, self.m), 'sourceId': source, 'batchId': self.record['batch_id'], 'expectedCount': 37})
        require(batch.get('batch_id') == self.record['batch_id'] and batch.get('complete') is True and len(batch.get('records', [])) == 37, 'account_collection_failed')
        self.save('observations_staging')
        result = self.n8n('execute', {'action': 'execute', 'workflowId': workflow['id'], 'batch': batch})
        require(result == {'ok': True, 'stage': 'observations_staged', 'outcome': 'success', 'record_count': 37, 'replayed': False, 'error_class': None}, 'observations_acknowledgement_failed')
        del batch
        return self.start_sql()

    def start_sql(self):
        mount = ['--mount', 'type=bind,src=' + str(CODE) + ',dst=/app/deployment/personal-data,readonly']
        self.save('sql_service_creating')
        args = [*mount, '--read-only', '--memory=256m', '--cpus=.25', '--pids-limit=64', '--tmpfs', '/tmp:uid=1000,gid=1000,size=16m', '--entrypoint=node', '--workdir=/app', '--restart=unless-stopped', '-e', 'NODE_OPTIONS=--max-old-space-size=128']
        for name in ['analyst_password', 'mcp_token']:
            args += ['--mount', 'type=bind,src=' + str(CONFIG / name) + ',dst=/run/secrets/' + name + ',readonly']
        identity = self.create('sql', self.record['outbound_network'], self.record['runtime_image'], args, ['/app/deployment/personal-data/sql-mcp.mjs'])
        self.docker('network', 'disconnect', self.record['outbound_network'], identity)
        self.docker('network', 'connect', '--alias=alan-personal-sql', self.record['outbound_network'], identity)
        self.docker('network', 'connect', self.record['warehouse_network'], identity)
        self.remember('sql', identity)
        self.docker('start', identity)
        self.save('private_sql_verifying')
        return self.verify()

    def verify(self):
        query = "SELECT count(*) AS accounts,count(*) FILTER (WHERE source_refreshed_at IS NULL) AS unknown FROM analysis.accounts_current WHERE source_id='" + self.record['source_id'] + "'"
        script = "import{Client}from'@modelcontextprotocol/sdk/client/index.js';import{StreamableHTTPClientTransport}from'@modelcontextprotocol/sdk/client/streamableHttp.js';import{ownerFetch}from'/app/src/providers/discovered/remote.ts';let token='';for await(const b of process.stdin)token+=b;const origin='http://alan-personal-sql:8080';const c=new Client({name:'private-warehouse-verifier',version:'1'});const deadline=setTimeout(()=>process.exit(1),10000);deadline.unref();try{await c.connect(new StreamableHTTPClientTransport(new URL(origin+'/mcp'),{requestInit:{headers:{Authorization:'Bearer '+token}},fetch:ownerFetch(origin)}),{timeout:3000});const r=await c.callTool({name:'query_warehouse',arguments:{sql:" + json.dumps(query) + "}},undefined,{timeout:3000});const v=JSON.parse(r.content[0].text);if(r.isError||v.rows.length!==1||v.rows[0].accounts!=='37'||v.rows[0].unknown!=='37')process.exitCode=1;else console.log('{\"ok\":true,\"accounts\":37,\"unknown_source_freshness\":37}');await c.close();clearTimeout(deadline)}catch{console.log('{\"ok\":false,\"code\":\"private_sql_verification_failed\"}');process.exitCode=1}"
        result = None
        for attempt in range(15):
            require(self.matching('sql')['running'], 'sql_service_not_running')
            try:
                output = self.docker('exec', '-i', '--workdir=/app', self.record['application_before']['containers']['server']['id'], 'env', '-i', 'PATH=/usr/local/bin:/usr/bin:/bin', 'NODE_ENV=production', 'node', '--input-type=module', '-e', script, data=(CONFIG / 'mcp_token').read_bytes(), timeout=15)
                result = json.loads(output)
                break
            except self.m['Refused']:
                time.sleep(1)
        require(result == {'ok': True, 'accounts': 37, 'unknown_source_freshness': 37}, 'private_sql_verification_failed')
        require(self.m['production_snapshot']() == self.record['application_before'], 'application_changed')
        self.engine.check_files()
        require(all(item['running'] and item['health'] == 'healthy' for item in self.engine.matching_containers().values()), 'personal_services_not_healthy')
        self.save('complete')
        return {'ok': True, 'stage': 'complete', 'application_preserved': True, 'account_count': 37, 'unknown_source_freshness': 37, 'private_sql_verified_from_alan': True, 'workflow_active': False, 'transactions_ingested': False}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--revision', required=True)
    parser.add_argument('--backup-date', required=True)
    parser.add_argument('--approve-first-ingestion-and-sql', action='store_true')
    args = parser.parse_args()
    require(os.geteuid() == 0 and args.approve_first_ingestion_and_sql, 'activation_approval_required')
    require(re.fullmatch('[a-f0-9]{40}', args.revision), 'activation_revision')
    backup = datetime.date.fromisoformat(args.backup_date)
    require(0 <= (datetime.datetime.now(datetime.timezone.utc).date() - backup).days <= 8, 'backup_date_stale')
    m = load_installer()
    for path in [Path('/opt'), Path('/etc'), Path('/var/lib'), Path('/var/lib/alan-operations')]:
        m['trusted'](path, directory=True)
    lock = Path('/var/lib/alan-operations/operations.lock')
    m['trusted'](lock, private=True)
    with lock.open('r') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused('operation_busy') from None
        engine = m['Installation'](Path('/opt/alan-personal-data'), Path('/etc/alan-personal-data'), Path('/var/lib/alan-personal-data'))
        engine.load(INSTALLATION)
        activation = Activation(m, engine)
        try:
            activation.prepare(args.revision, args.backup_date)
            return activation.activate()
        except BaseException as error:
            if activation.record:
                activation.record['failed_stage'] = activation.record['stage']
                activation.record['failure_code'] = getattr(error, 'code', type(error).__name__)
                try:
                    activation.stop()
                    activation.save('stopped_after_failure')
                except BaseException:
                    activation.save('inspection_required')
            raise


if __name__ == '__main__':
    def interrupted(signum, frame):
        raise Refused('interrupted')
    for number in [signal.SIGTERM, signal.SIGINT, signal.SIGHUP]:
        signal.signal(number, interrupted)
    try:
        print(json.dumps(main(), sort_keys=True), flush=True)
    except BaseException as error:
        result = {'ok': False, 'code': getattr(error, 'code', type(error).__name__), 'automatic_retry_supported': False, 'credentials_and_data_retained': True}
        if getattr(error, 'status', None) is not None:
            result['exit_status'] = error.status
        for field in ['worker_code', 'http_status']:
            if getattr(error, field, None) is not None:
                result[field] = getattr(error, field)
        if getattr(error, 'sqlstate', None):
            result['sqlstate'] = error.sqlstate
        print(json.dumps(result, sort_keys=True), flush=True)
        raise SystemExit(1)
