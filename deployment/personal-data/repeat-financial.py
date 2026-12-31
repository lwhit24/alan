import argparse
import copy
import datetime
import fcntl
import hashlib
import hmac
import json
import os
import re
import signal
import stat
import sys
import urllib.request
import uuid
from pathlib import Path


CAPTURE_REVISION = 'a8865c3489c91d66100b23d75ded29043c3b9738'
CAPTURE_SHA256 = 'ea2f0ccee7ff6510b6970c5922cc685ea12dc5638b88f4c5447331e8a5c25837'
CONTRACT_SHA256 = 'c58da7d1d2042290cc5e5fddbfc4347cbe4a6525b0286f7a383d7f20d0d65146'
RUNS = Path('/var/lib/alan-financial-runs')
PAYLOAD_SHA256 = 'd85efaffa868894675ef4cea82e44c8077f995bb9aea47bdc9df1c737eaf8f62'


class Refused(Exception):
    def __init__(self, code):
        self.code = code


def require(condition, code):
    if not condition:
        raise Refused(code)


def load_capture():
    url = 'https://raw.githubusercontent.com/lwhit24/alan/' + CAPTURE_REVISION + '/deployment/personal-data/persist-financial.py'
    with urllib.request.urlopen(url, timeout=30) as response:
        require(response.geturl() == url, 'source_redirect_refused')
        body = response.read(65537)
    require(len(body) <= 65536 and hashlib.sha256(body).hexdigest() == CAPTURE_SHA256, 'capture_source_checksum')
    namespace = {'__name__': 'verified_financial_capture'}
    exec(compile(body, '<verified-financial-capture>', 'exec'), namespace)
    return namespace


def download_payload(revision):
    url = 'https://raw.githubusercontent.com/lwhit24/alan/' + revision + '/deployment/personal-data/repeat-n8n-run.mjs'
    with urllib.request.urlopen(url, timeout=30) as response:
        require(response.geturl() == url, 'source_redirect_refused')
        body = response.read(65537)
    require(len(body) <= 65536 and hashlib.sha256(body).hexdigest() == PAYLOAD_SHA256, 'repeat_worker_checksum')
    return body


def repeat_class(capture, working, original, previous):
    base = capture['installation_class'](working)

    class RepeatCapture(base):
        def __init__(self, m, engine):
            super().__init__(m, engine)
            self.baseline_hash = None
            self.guard = None
            self.operation_path = None

        def save(self, stage):
            self.record['stage'] = stage
            self.m['atomic'](self.operation_path / 'operation.json', self.record)
            print(json.dumps({'ok': True, 'stage': stage}), flush=True)

        def files(self):
            require(self.guard is not None, 'capture_context_missing')
            self.guard.files()
            path = capture['STATE'] / 'installation.json'
            self.m['trusted'](path, private=True)
            require(hashlib.sha256(path.read_bytes()).hexdigest() == self.baseline_hash, 'capture_journal_changed')
            if self.record:
                worker = self.operation_path / 'repeat-n8n-run.mjs'
                self.m['trusted'](worker)
                require(hashlib.sha256(worker.read_bytes()).hexdigest() == PAYLOAD_SHA256, 'repeat_worker_changed')

        def create(self, name, network_id, image, arguments, command):
            if command == ['/runner.mjs']:
                require(image == self.m['IMAGES']['n8n'], 'repeat_worker_image_changed')
                old = 'type=bind,src=' + str(capture['CODE'] / 'n8n-observe-run.mjs') + ',dst=/runner.mjs,readonly'
                require(arguments.count(old) == 1, 'repeat_worker_mount_changed')
                new = 'type=bind,src=' + str(self.operation_path / 'repeat-n8n-run.mjs') + ',dst=/runner.mjs,readonly'
                arguments = [new if value == old else value for value in arguments]
                arguments += ['--mount', 'type=bind,src=' + str(capture['CODE'] / 'n8n-observe-run.mjs') + ',dst=/legacy-runner.mjs,readonly']
            return super().create(name, network_id, image, arguments, command)

        def n8n(self, name, value):
            result = super().n8n(name, {**value, 'credentialId': self.record['credential_id'], 'ingestPassword': (self.engine.config / 'secrets/ingest_password').read_text()})
            if result.get('ok') is False:
                code = result.get('code')
                require(code in {'ingestion_credential_changed', 'credential_verification_failed', 'n8n_operation_failed'}, 'repeat_worker_error_contract')
                error = Refused(code)
                if type(result.get('exit_status')) is int and 0 <= result['exit_status'] <= 255:
                    error.exit_status = result['exit_status']
                if re.fullmatch('[A-Z0-9]{5}', result.get('error_class') or ''):
                    error.sqlstate = result['error_class']
                raise error
            return result

        def preserved_services(self):
            self.files()
            require(self.m['production_snapshot']() == self.current['application_before'], 'application_changed')
            require(all(row['running'] and row['health'] == 'healthy' for row in self.engine.matching_containers().values()), 'personal_services_not_healthy')
            gateway = self.guard.matching('financial-sql')
            expected = self.current['containers']['financial-sql']
            require(gateway['running'] and self.guard.networks(gateway['id']) == expected['networks'], 'current_sql_service_changed')

        def context(self):
            m = self.m
            for path in [capture['STATE'], original['STATE'], original['CONFIG']]:
                m['trusted'](path, directory=True, private=True)
            for path in [capture['CODE'], original['CODE']]:
                m['trusted'](path, directory=True)
            require(all(os.stat(path).st_dev == os.stat('/').st_dev for path in [capture['STATE'], capture['CODE'], original['STATE'], original['CONFIG'], original['CODE'], self.engine.code, self.engine.config, self.engine.state]), 'capture_context_backup_filesystem')
            journal = capture['STATE'] / 'installation.json'
            m['trusted'](journal, private=True)
            content = journal.read_bytes()
            digest = hashlib.sha256(content).hexdigest()
            require(self.baseline_hash in {None, digest}, 'capture_journal_changed')
            current = json.loads(content)
            expected_files = {**capture['PINS'], 'query.mjs': original['PINS']['query.mjs'], 'financial-contract.mjs': CONTRACT_SHA256, 'n8n-observe-run.mjs': capture['PINS']['financial-n8n-run.mjs']}
            require(current.get('revision') == CAPTURE_REVISION and current.get('stage') == 'complete' and not current.get('failed_stage') and current.get('files') == expected_files and current.get('old_sql_stop_attempted') is True, 'capture_installation_not_complete')
            prior_path = original['STATE'] / 'activation.json'
            m['trusted'](prior_path, private=True)
            prior = json.loads(prior_path.read_bytes())
            require(prior.get('revision') == previous['ACTIVATION'] and prior.get('stage') == 'complete' and not prior.get('failed_stage') and prior.get('files') == original['PINS'], 'account_activation_changed')
            for name, checksum in original['PINS'].items():
                path = original['CODE'] / name
                m['trusted'](path)
                require(hashlib.sha256(path.read_bytes()).hexdigest() == checksum, 'account_activation_source_changed')
            for name in ['source_id', 'credential_id', 'application_before', 'warehouse_network', 'n8n_network', 'outbound_network', 'n8n_volume', 'runtime_image']:
                require(current.get(name) == prior.get(name), 'capture_context_changed')
            require(current.get('old_sql') == prior['containers']['sql'], 'previous_sql_identity_changed')
            source = str(uuid.UUID(current['source_id']))
            account = current['account_id']
            require(isinstance(account, str) and re.fullmatch('[0-9]{1,16}', account) and int(account) <= 9007199254740991, 'capture_account_contract')
            require(all(re.fullmatch('[A-Za-z0-9_-]{1,64}', current[name]) for name in ['workflow_id', 'credential_id']), 'capture_workflow_contract')
            self.current = current
            self.baseline_hash = digest
            self.guard = base(m, self.engine)
            self.guard.record = copy.deepcopy(current)
            self.preserved_services()
            old = original['Activation'](m, self.engine)
            old.record = {'containers': {'sql': current['old_sql']}}
            require(not old.matching('sql')['running'], 'previous_sql_unexpectedly_running')
            require(original['network'](m, current['application_before']['containers']['server']['id'], 'outbound', False)['Id'] == current['outbound_network'], 'outbound_network_changed')
            original['bound_key'](self.engine, m)
            for name in ['analyst_password', 'mcp_token']:
                path = original['CONFIG'] / name
                m['trusted'](path, private=True, owner=1000)
                metadata = path.lstat()
                require(stat.S_IMODE(metadata.st_mode) == 0o400 and metadata.st_gid == 1000 and re.fullmatch(b'[a-f0-9]{64}', path.read_bytes()), 'sql_secret_changed')
            require(hmac.compare_digest((original['CONFIG'] / 'analyst_password').read_bytes(), (self.engine.config / 'secrets/analyst_password').read_bytes()), 'analytical_password_changed')
            require(self.engine.sql(("SELECT enabled FROM warehouse.sources WHERE source_id='" + source + "' AND provider='lunchflow'").encode()).strip() == b't', 'source_paused_or_missing')
            inventory = json.loads(self.engine.sql(("SELECT json_build_object('inventory',count(*),'selected',count(*) FILTER (WHERE account_id='" + account + "')) FROM analysis.accounts_current WHERE source_id='" + source + "'").encode()))
            require(inventory == {'inventory': 37, 'selected': 1}, 'selected_account_inventory_changed')
            require(self.engine.sql(b'SELECT (SELECT count(*) FROM analysis.financial_coverage)=1 AND (SELECT count(*) FROM analysis.balances_latest)=1').strip() == b't', 'financial_account_scope_changed')
            initial = str(uuid.UUID(current['batch_id']))
            require(self.engine.sql(("SELECT count(*) FROM warehouse.financial_captures WHERE capture_id='" + initial + "' AND source_id='" + source + "' AND account_id='" + account + "'").encode()).strip() == b'1', 'initial_capture_binding_changed')
            function = json.loads(self.engine.sql(b"SELECT json_build_object('body',prosrc,'owner',pg_get_userbyid(proowner),'security_definer',prosecdef,'configuration',proconfig) FROM pg_proc WHERE oid='warehouse.stage_financial_capture(jsonb)'::regprocedure"))
            expected_body = (capture['CODE'] / 'financial.sql').read_text().split('AS $$', 1)[1].split('$$;', 1)[0]
            require(function['body'].strip() == expected_body.strip() and function['owner'] == 'alan_observation_writer' and function['security_definer'] is True and function['configuration'] == ['search_path=pg_catalog, warehouse'], 'financial_staging_function_changed')
            return current

        def coverage(self):
            source, account = self.current['source_id'], self.current['account_id']
            result = json.loads(self.engine.sql(("SELECT coalesce(json_agg(c),'[]') FROM (SELECT capture_id::text,transaction_count,settled_count,pending_count FROM analysis.financial_coverage WHERE source_id='" + source + "' AND account_id='" + account + "') c").encode()))
            require(len(result) == 1 and all(type(result[0].get(name)) is int and 0 <= result[0][name] <= 1000 for name in ['transaction_count', 'settled_count', 'pending_count']) and result[0]['settled_count'] + result[0]['pending_count'] == result[0]['transaction_count'], 'financial_coverage_contract')
            return result[0]

        def verify_endpoint(self):
            row = self.coverage()
            self.guard.record['counts'] = {name: row[name] for name in ['transaction_count', 'settled_count', 'pending_count']}
            self.guard.verify_sql('http://alan-personal-sql:8080', original)

        def workflow_query(self, statement):
            database = self.engine.matching_containers()['n8n-db']['id']
            return self.docker('exec', '-i', database, 'psql', '-X', '-U', 'n8n_admin', '-d', 'n8n', '-At', '-v', 'ON_ERROR_STOP=1', data=statement.encode())

        def check_workflow(self, expected):
            identity = self.current['workflow_id']
            statement = "SELECT json_build_object('id',id,'name',name,'active',active,'nodes',nodes,'connections',connections,'settings',settings,'pinData',coalesce(\"pinData\"::jsonb,'{}'::jsonb),'staticData',coalesce(\"staticData\"::jsonb,'{}'::jsonb)) FROM workflow_entity WHERE id='" + identity + "'"
            actual = json.loads(self.workflow_query(statement))
            credential = json.loads(self.workflow_query("SELECT json_build_object('name',name,'type',type,'data',data) FROM credentials_entity WHERE id='" + self.current['credential_id'] + "'"))
            require(credential.get('type') == 'postgres' and isinstance(credential.get('name'), str) and 1 <= len(credential['name']) <= 128 and isinstance(credential.get('data'), str), 'ingestion_credential_changed')
            digest = hashlib.sha256(credential['data'].encode()).hexdigest()
            require(self.record.get('credential_sha256', digest) == digest, 'ingestion_credential_changed')
            self.record['credential_sha256'] = digest
            expected = copy.deepcopy(expected)
            expected['nodes'][-1]['credentials']['postgres']['name'] = credential['name']
            require(actual == {**expected, 'pinData': {}, 'staticData': {}}, 'financial_workflow_changed')
            retained = 'SELECT count(*) FROM execution_data d JOIN execution_entity e ON e.id=d."executionId" WHERE e."workflowId"=' + "'" + identity + "'"
            require(self.workflow_query(retained).strip() == b'0', 'financial_execution_data_retained')

        def prepare(self, revision, operation_id, backup_date):
            capture['accepted_backup'](backup_date)
            parsed = uuid.UUID(operation_id)
            require(str(parsed) == operation_id and parsed.version == 4 and re.fullmatch('[a-f0-9]{40}', revision), 'capture_operation_contract')
            self.operation_path = RUNS / operation_id
            if self.operation_path.exists() or self.operation_path.is_symlink():
                error = Refused('capture_operation_exists')
                error.persistence_attempted = True
                raise error
            current = self.context()
            self.verify_endpoint()
            self.m['trusted'](RUNS.parent, directory=True)
            require(os.stat(RUNS.parent).st_dev == os.stat('/').st_dev, 'capture_backup_filesystem')
            if RUNS.exists() or RUNS.is_symlink():
                self.m['trusted'](RUNS, directory=True, private=True)
                require(os.stat(RUNS).st_dev == os.stat('/').st_dev, 'capture_backup_filesystem')
            info = json.loads(self.docker('info', '--format', '{"root":{{json .DockerRootDir}},"cpus":{{.NCPU}}}'))
            memory = {line.split(':')[0]: int(line.split()[1]) for line in Path('/proc/meminfo').read_text().splitlines()}
            require(info['cpus'] >= 4 and memory['MemAvailable'] >= 5120 * 1024, 'capture_memory_cpu_headroom')
            disk = os.statvfs(info['root'])
            require(disk.f_bavail * disk.f_frsize >= 10 * 1024**3 and os.stat(info['root']).st_dev == os.stat('/').st_dev, 'capture_storage_headroom')
            for service in self.engine.matching_containers().values():
                for mount in service['mounts']:
                    if mount['Type'] == 'volume':
                        volume = json.loads(self.docker('volume', 'inspect', mount['Name']))[0]
                        require(volume['Driver'] == 'local' and not volume.get('Options') and volume['Mountpoint'] == mount['Source'] and os.stat(volume['Mountpoint']).st_dev == os.stat('/').st_dev, 'capture_volume_backup_filesystem')
            prefix = 'capture-' + parsed.hex + '-'
            require(not self.docker('ps', '-aq', '--filter', 'name=^/alan-personal-' + prefix).strip(), 'capture_container_collision')
            if not RUNS.exists():
                self.m['directory_new'](RUNS)
            source = download_payload(revision)
            self.m['directory_new'](self.operation_path)
            self.m['write_new'](self.operation_path / 'repeat-n8n-run.mjs', source, 0o444)
            self.record = {name: copy.deepcopy(current[name]) for name in ['source_id', 'account_id', 'workflow_id', 'credential_id', 'application_before', 'warehouse_network', 'n8n_network', 'outbound_network', 'n8n_volume', 'runtime_image', 'files']}
            self.record.update({'version': 1, 'revision': revision, 'operation_id': operation_id, 'batch_id': str(uuid.uuid4()), 'prefix': prefix, 'backup_date': backup_date, 'baseline_sha256': self.baseline_hash, 'worker_sha256': PAYLOAD_SHA256, 'containers': {}, 'requests_may_have_been_attempted': False, 'persistence_attempted': False})
            self.save('capture_reserved')

        def execute(self):
            self.context()
            prefix = self.record['prefix']
            arguments = ['--mount', 'type=bind,src=' + str(capture['CODE']) + ',dst=/app/deployment/personal-data,readonly', '--read-only', '--memory=256m', '--cpus=.25', '--pids-limit=64', '--entrypoint=node', '--workdir=/app']
            self.save('capture_workflow_verifying')
            self.create(prefix + 'workflow', self.record['warehouse_network'], self.record['runtime_image'], arguments, ['/app/deployment/personal-data/financial-workflow.mjs'])
            workflow = self.run(prefix + 'workflow')
            workflow['id'] = self.record['workflow_id']
            workflow['nodes'][-1]['credentials'] = {'postgres': {'id': self.record['credential_id'], 'name': 'Personal warehouse ingestion'}}
            self.check_workflow(workflow)
            self.save('capture_credential_verifying')
            require(self.n8n(prefix + 'credential', {'action': 'check', 'workflowId': self.record['workflow_id']}) == {'ok': True, 'stage': 'ingestion_credential_verified'}, 'ingestion_credential_verification_failed')
            self.check_workflow(workflow)
            self.context()
            today = datetime.datetime.now(datetime.timezone.utc).date()
            self.create(prefix + 'collect', self.record['outbound_network'], self.record['runtime_image'], arguments, ['/app/deployment/personal-data/financial-collector.mjs'])
            self.record['requests_may_have_been_attempted'] = True
            self.save('capture_collection_attempting')
            batch = self.run(prefix + 'collect', {'key': original['bound_key'](self.engine, self.m), 'sourceId': self.record['source_id'], 'batchId': self.record['batch_id'], 'accountId': int(self.record['account_id']), 'from': (today - datetime.timedelta(days=6)).isoformat(), 'to': today.isoformat()}, timeout=60)
            require(batch.get('batch_id') == self.record['batch_id'] and batch.get('record_type') == 'financial_capture' and len(batch.get('records', [])) == 1, 'capture_response_contract')
            counts = batch.get('scope', {})
            require(all(type(counts.get(name)) is int and 0 <= counts[name] <= 1000 for name in ['transaction_count', 'settled_count', 'pending_count']) and counts['settled_count'] + counts['pending_count'] == counts['transaction_count'], 'capture_count_contract')
            self.record['counts'] = {name: counts[name] for name in ['transaction_count', 'settled_count', 'pending_count']}
            self.context()
            self.check_workflow(workflow)
            self.record['persistence_attempted'] = True
            self.save('capture_staging')
            ack = self.n8n(prefix + 'execute', {'action': 'execute', 'workflowId': self.record['workflow_id'], 'batch': batch})
            require(ack == {'ok': True, 'stage': 'observations_staged', 'outcome': 'success', 'record_count': 1, 'replayed': False, 'error_class': None}, 'capture_acknowledgement_failed')
            del batch
            row = self.coverage()
            require(row == {'capture_id': self.record['batch_id'], **self.record['counts']}, 'new_capture_not_current')
            self.check_workflow(workflow)
            self.verify_endpoint()
            self.preserved_services()
            self.save('complete')
            return {'ok': True, 'stage': 'complete', 'application_preserved': True, 'account_count': 37, 'financial_accounts': 1, 'balance_observations': 1, **self.record['counts'], 'new_capture_verified': True, 'private_sql_verified_from_alan': True, 'mcp_url_and_token_preserved': True, 'financial_data_ingested': True, 'workflow_active': False, 'execution_data_retained': False, 'ingestion_credential_verified': True, 'source_freshness': 'unknown', 'balance_pending_inclusion': 'unknown', 'historical_coverage_verified': False, 'pending_reconciliation_verified': False, 'account_pot_relationships_verified': False, 'currency_precision_verified': False, 'expenditure_model_enabled': False}

        def perform(self, revision, operation_id, backup_date):
            require(self.record is None, 'capture_operation_exists')
            try:
                self.prepare(revision, operation_id, backup_date)
                return self.execute()
            except BaseException as error:
                if self.record:
                    self.record['failed_stage'] = self.record['stage']
                    self.record['failure_code'] = getattr(error, 'code', type(error).__name__)
                    try:
                        self.stop()
                        self.preserved_services()
                        self.save('stopped_after_failure')
                    except BaseException:
                        self.save('inspection_required')
                raise

    return RepeatCapture


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--revision', required=True)
    parser.add_argument('--operation-id', required=True)
    parser.add_argument('--backup-date', required=True)
    parser.add_argument('--approve-repeat-capture', action='store_true')
    args = parser.parse_args()
    require(os.geteuid() == 0 and sys.stdin.isatty() and args.approve_repeat_capture, 'repeat_capture_approval_required')
    capture = load_capture()
    capture['accepted_backup'](args.backup_date)
    previous = capture['load_probe']()
    original, working = previous['load_activation'](), previous['load_activation']()
    m = original['load_installer']()
    lock = Path('/var/lib/alan-operations/operations.lock')
    m['trusted'](lock, private=True)
    with lock.open('r') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused('operation_busy') from None
        engine = m['Installation'](Path('/opt/alan-personal-data'), Path('/etc/alan-personal-data'), Path('/var/lib/alan-personal-data'))
        engine.load(original['INSTALLATION'])
        operation = repeat_class(capture, working, original, previous)(m, engine)
        try:
            return operation.perform(args.revision, args.operation_id, args.backup_date)
        except BaseException as error:
            error.persistence_attempted = bool(getattr(error, 'persistence_attempted', False) or (operation.record and operation.record['persistence_attempted']))
            error.failed_stage = operation.record.get('failed_stage') if operation.record else None
            raise


if __name__ == '__main__':
    def interrupted(signum, frame):
        raise Refused('interrupted')
    for number in [signal.SIGHUP, signal.SIGTERM, signal.SIGINT]:
        signal.signal(number, interrupted)
    try:
        print(json.dumps(main(), sort_keys=True), flush=True)
    except BaseException as error:
        result = {'ok': False, 'code': getattr(error, 'code', type(error).__name__), 'automatic_retry_supported': False, 'credentials_and_data_retained': True, 'financial_data_may_be_stored': bool(getattr(error, 'persistence_attempted', False))}
        if getattr(error, 'failed_stage', None) in {'capture_reserved', 'capture_workflow_verifying', 'capture_credential_verifying', 'capture_collection_attempting', 'capture_staging'}:
            result['failed_stage'] = error.failed_stage
        for field in ['worker_code', 'http_status', 'sqlstate', 'exit_status']:
            if getattr(error, field, None) is not None:
                result[field] = getattr(error, field)
        print(json.dumps(result, sort_keys=True), flush=True)
        raise SystemExit(1)
