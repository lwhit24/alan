import gzip
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tarfile
import time
import zipfile
from pathlib import Path

from protocol import Refused, canonical, digest, require


LAYOUT = ['deployment/self-host/compose.yaml', 'deployment/self-host/docker-proxy.mjs', 'deployment/self-host/Caddyfile', 'deployment/self-host/healthcheck.mjs']
RUNTIME = ['Dockerfile.browser', 'Dockerfile.workspace', 'package.json', 'pnpm-lock.yaml', 'pnpm-workspace.yaml', 'patches/', 'src/providers/agent-browser/', 'src/providers/container-browser/', 'src/providers/docker/', 'src/providers/process.ts', 'src/ports/', 'src/shared/']
SERVICES = ['server', 'browser', 'workspace', 'postgres', 'runtime', 'workspace-network']


def atomic(path, value):
    temporary = path.with_suffix('.new')
    with temporary.open('wb') as output:
        os.chmod(temporary, 0o600)
        output.write(canonical(value))
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, path)
    descriptor = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def sha_file(path):
    value = hashlib.sha256()
    with path.open('rb') as stream:
        while chunk := stream.read(1024 * 1024):
            value.update(chunk)
    return value.hexdigest()


def read_release(archive, destination, revision, identities=None):
    with zipfile.ZipFile(archive) as package:
        require(len(package.infolist()) == 2 and set(package.namelist()) == {'release.json', 'images.tar.gz'}, 'release_members')
        require(all(not item.flag_bits & 1 and item.file_size <= 7 * 1024**3 for item in package.infolist()), 'release_size')
        require(package.getinfo('release.json').file_size <= 32768, 'release_manifest_size')
        release = json.loads(package.read('release.json'))
        require(set(release) == {'version', 'revision', 'images', 'images_sha256', 'layout', 'runtime_fingerprint', 'schema'}, 'release_fields')
        require(release['version'] == 1 and release['revision'] == revision and release['schema'] in {'none', 'additive'}, 'release_revision')
        require(type(release['images']) is dict and set(release['images']) in ({'server'}, {'server', 'browser', 'workspace'}), 'release_images')
        require(set(release['layout']) == set(LAYOUT), 'release_layout')
        for value in [release['images_sha256'], release['runtime_fingerprint'], *release['layout'].values()]:
            require(type(value) is str and re.fullmatch('[a-f0-9]{64}', value), 'release_hash')
        for value in release['images'].values():
            require(type(value) is str and re.fullmatch('sha256:[a-f0-9]{64}', value), 'image_identity')
        with package.open('images.tar.gz') as source, (destination / 'images.tar.gz').open('xb') as target:
            shutil.copyfileobj(source, target, 1024 * 1024)
    require(sha_file(destination / 'images.tar.gz') == release['images_sha256'], 'image_archive_checksum')
    verified = image_identities(destination / 'images.tar.gz', revision, release['images'])
    if identities is not None:
        identities.update(verified)
    return release


def image_identities(path, revision, requested):
    expected = {f'nod-{service}:{revision}': identity for service, identity in requested.items()}
    verified = {}
    with tarfile.open(path, 'r:gz') as images:
        names = set()
        for member in images:
            require(not member.name.startswith('/') and '..' not in Path(member.name).parts and (member.isfile() or member.isdir()), 'image_archive_path')
            require(member.name not in names, 'image_archive_duplicate')
            names.add(member.name)
        member = images.getmember('manifest.json')
        require(member.isfile() and member.size <= 32768, 'image_manifest')
        manifest = json.load(images.extractfile(member))
        require(len(manifest) == len(expected), 'image_manifest_count')
        observed = set()
        for image in manifest:
            require(type(image.get('RepoTags')) is list and len(image['RepoTags']) == 1, 'image_tags')
            tag = image['RepoTags'][0]
            require(tag in expected and tag not in observed, 'image_reference')
            observed.add(tag)
            require(type(image.get('Layers')) is list and all(layer in names and images.getmember(layer).isfile() for layer in image['Layers']), 'image_layers')
            require(image['Config'] in names, 'image_config')
            config = images.getmember(image['Config'])
            require(config.isfile() and config.size <= 1024 * 1024, 'image_config')
            content = images.extractfile(config).read()
            config_id = 'sha256:' + digest(content)
            require(expected[tag] is None or config_id == expected[tag], 'image_config_checksum')
            expected[tag] = config_id
            verified[tag.removeprefix('nod-').rsplit(':', 1)[0]] = {'config': config_id, 'ids': {config_id}}
            details = json.loads(content)
            require(details.get('config', {}).get('User') in {'node', '1000', '1000:1000'} and not details.get('config', {}).get('Volumes'), 'image_privilege_boundary')
            require(details.get('os') == 'linux' and details.get('architecture') == 'amd64' and details.get('config', {}).get('Labels', {}).get('org.opencontainers.image.revision') == revision, 'image_platform_revision')
        if 'index.json' in names:
            require(images.getmember('index.json').size <= 32768, 'image_index_size')
            index = json.load(images.extractfile('index.json'))
            require(len(index['manifests']) == len(expected), 'image_index_count')
            observed_index = set()
            def contains(checksum, config, accepted, depth=0):
                require(depth <= 8 and re.fullmatch('sha256:[a-f0-9]{64}', checksum), 'image_index_depth')
                path = 'blobs/sha256/' + checksum[7:]
                require(path in names and images.getmember(path).size <= 1024 * 1024, 'image_index_blob')
                content = images.extractfile(path).read()
                require('sha256:' + digest(content) == checksum, 'image_index_checksum')
                value = json.loads(content)
                if 'config' in value:
                    matched = value['config'].get('digest') == config
                    if matched:
                        accepted.add(checksum)
                    return matched
                children = [contains(child['digest'], config, accepted, depth + 1) for child in value.get('manifests', [])]
                if children and all(children):
                    accepted.add(checksum)
                return any(children)
            for target in index['manifests']:
                reference = target.get('annotations', {}).get('io.containerd.image.name', '').removeprefix('docker.io/library/')
                require(reference in expected and reference not in observed_index, 'image_index_reference')
                observed_index.add(reference)
                require(contains(target['digest'], expected[reference], verified[reference.removeprefix('nod-').rsplit(':', 1)[0]]['ids']), 'image_index_config')
    return verified


def loaded_image(actual, verified):
    require(actual.get('Id') in verified['ids'], 'loaded_image_identity')
    require(actual.get('Os') == 'linux' and actual.get('Architecture') == 'amd64', 'loaded_image_platform')
    return actual['Id']


def compatible_schema(before, after):
    if not all(after.get(key) == value for key, value in before.items()):
        return False
    tables = {key.split(':', 1)[1].split('.', 1)[0] for key in before if key.startswith('column:')}
    for key in after.keys() - before.keys():
        category, identity = key.split(':', 1)
        table = identity.split('.', 1)[0]
        if table not in tables:
            continue
        value = after[key]
        if category == 'column' and not (value[2] == 'YES' or value[3] is not None):
            return False
        if category == 'constraint' or (category == 'index' and re.search(r'CREATE\s+UNIQUE\s+INDEX', value, re.I)):
            return False
    return True


class Commands:
    def __init__(self, log):
        self.log = log

    def run(self, argv, *, input=None, stdin=None, output=None, timeout=600, cwd=None):
        environment = {'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin', 'HOME': '/root', 'LANG': 'C.UTF-8', 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_TERMINAL_PROMPT': '0'}
        with self.log.open('ab') as errors:
            result = subprocess.run(argv, input=input, stdin=stdin, stdout=output if output else subprocess.PIPE, stderr=errors, timeout=timeout, cwd=cwd, env=environment, check=False)
        require(result.returncode == 0, 'command_failed')
        return result.stdout if output is None else b''


class Engine:
    def __init__(self, policy, state, commands):
        self.policy = policy
        self.root = state
        self.commands = commands
        self.active = Path(policy['active'])
        self.env = self.active / 'deployment/self-host/.env'
        self.stage = 'preflight'
        self.stopped = []
        self.changed = False

    def call(self, *argv, **kwargs):
        return self.commands.run(list(argv), **kwargs)

    def compose(self, *argv, **kwargs):
        for path, expected in self.policy['layout'].items():
            require(sha_file(self.active / path) == expected, 'project_layout_changed')
        wrapper = Path(self.policy['compose_wrapper'])
        require(sha_file(wrapper) == self.policy['compose_wrapper_sha256'], 'compose_wrapper_changed')
        return self.call(str(wrapper), *argv, **kwargs)

    def sql(self, statement):
        return self.compose('exec', '-T', 'postgres', 'psql', '-X', '-v', 'ON_ERROR_STOP=1', '-U', 'nod', '-d', 'nod', '-Atqc', statement).decode().strip()

    def inspect(self, container):
        return json.loads(self.call('docker', 'inspect', container))[0]

    def inventory(self):
        result = {}
        for service in SERVICES + ['https']:
            container = self.compose('ps', '--all', '--quiet', service).decode().strip()
            if service == 'https' and not container:
                continue
            require(bool(container) and '\n' not in container, 'container_missing')
            info = self.inspect(container)
            mounts = {item['Destination']: item['Name'] for item in info.get('Mounts', []) if item['Type'] == 'volume'}
            result[service] = {'id': info['Id'], 'image': info['Image'], 'mounts': mounts, 'running': info['State']['Running'], 'health': info['State'].get('Health', {}).get('Status', 'none'), 'environment': info.get('Config', {}).get('Env', []) if service == 'server' else []}
        return result

    def preflight(self, require_health=True):
        require(self.call('git', '-C', str(self.active), 'status', '--porcelain', '--untracked-files=no').strip() == b'', 'dirty_checkout')
        revision = self.call('git', '-C', str(self.active), 'rev-parse', 'HEAD').decode().strip()
        require(re.fullmatch('[a-f0-9]{40}', revision), 'installed_revision')
        current = json.loads((self.root / 'current.json').read_bytes())
        require(revision == current['revision'], 'installed_state_changed')
        require(self.compose('version', '--short').decode().strip().removeprefix('v') == '5.8.1', 'compose_version')
        self.compose('config', '--quiet')
        require(self.env.is_file() and not self.env.is_symlink() and self.env.stat().st_mode & 0o077 == 0, 'environment_permissions')
        text = self.env.read_text()
        require(not re.search(r'(?m)^\s*(?:export\s+)?(?:DATABASE_URL|NOD_ENV_FILE)\s*=\s*\S+', text), 'external_database_or_environment')
        inventory = self.inventory()
        if require_health:
            require(all(item['running'] and item['health'] in {'healthy', 'none'} for item in inventory.values()), 'container_health')
        for path, expected in self.policy['layout'].items():
            require(sha_file(self.active / path) == expected, 'project_layout_changed')
        return {'revision': revision, 'containers': inventory, 'current': current}

    def quiet(self):
        require(self.sql("SELECT (SELECT count(*) FROM turns WHERE status='running')+(SELECT count(*) FROM approvals WHERE status='executing')+(SELECT count(*) FROM channel_outbox WHERE state='sending')") == '0', 'active_work')

    def schema(self):
        return json.loads(self.sql("WITH entries AS (SELECT 'column:'||table_name||'.'||column_name AS key,jsonb_build_array(data_type,udt_name,is_nullable,column_default) AS value FROM information_schema.columns WHERE table_schema='public' UNION ALL SELECT 'constraint:'||c.relname||'.'||n.conname,to_jsonb(pg_get_constraintdef(n.oid)) FROM pg_constraint n JOIN pg_class c ON c.oid=n.conrelid JOIN pg_namespace s ON s.oid=c.relnamespace WHERE s.nspname='public' UNION ALL SELECT 'index:'||tablename||'.'||indexname,to_jsonb(indexdef) FROM pg_indexes WHERE schemaname='public') SELECT COALESCE(jsonb_object_agg(key,value),'{}') FROM entries"))

    def snapshot(self, directory, before):
        self.stage = 'snapshot'
        directory.mkdir(mode=0o700)
        backup = directory / 'snapshot'
        backup.mkdir(mode=0o700)
        shutil.copyfile(self.env, backup / '.env')
        os.chmod(backup / '.env', 0o600)
        atomic(backup / 'inventory.json', before)
        self.quiet()
        for service in ['server', 'browser', 'workspace', 'https']:
            if service in before['containers'] and before['containers'][service]['running']:
                self.stopped.append(service)
                self.compose('stop', service)
        self.quiet()
        atomic(backup / 'schema.json', self.schema())
        with (backup / 'postgres.dump').open('xb') as output:
            self.compose('exec', '-T', 'postgres', 'pg_dump', '-U', 'nod', '-d', 'nod', '--format=custom', output=output)
        for option in ['--list', '--file=/dev/null']:
            with (backup / 'postgres.dump').open('rb') as data:
                self.compose('exec', '-T', 'postgres', 'pg_restore', option, stdin=data)
        volumes = set()
        for service, info in before['containers'].items():
            if service != 'postgres':
                volumes.update(info['mounts'].values())
        require(len(volumes) >= 4, 'snapshot_volumes')
        for index, volume in enumerate(sorted(volumes)):
            require(re.fullmatch('[A-Za-z0-9][A-Za-z0-9_.-]*', volume), 'volume_identity')
            with (backup / f'volume-{index}.tar.gz').open('xb') as output:
                self.call('docker', 'run', '--rm', '--pull', 'never', '--network', 'none', '--read-only', '--user', '0:0', '--cap-drop', 'ALL', '--cap-add', 'DAC_OVERRIDE', '--security-opt', 'no-new-privileges:true', '--mount', f'type=volume,src={volume},dst=/data,readonly', '--entrypoint', 'tar', before['containers']['server']['image'], '-C', '/data', '-czf', '-', '.', output=output)
            with tarfile.open(backup / f'volume-{index}.tar.gz', 'r:gz') as archive:
                for member in archive:
                    if member.isfile():
                        with archive.extractfile(member) as content:
                            while content.read(1024 * 1024):
                                pass
        atomic(backup / 'volumes.json', sorted(volumes))
        for path in backup.iterdir():
            with path.open('rb') as stream:
                os.fsync(stream.fileno())
        checksums = {path.name: sha_file(path) for path in backup.iterdir()}
        atomic(backup / 'checksums.json', checksums)
        self.verify_snapshot(backup, require_complete=False)
        atomic(backup / 'complete.json', {'revision': before['revision'], 'version': 1})
        return backup

    def verify_snapshot(self, backup, require_complete=True):
        if require_complete:
            complete = json.loads((backup / 'complete.json').read_bytes())
            inventory = json.loads((backup / 'inventory.json').read_bytes())
            require(complete.get('version') == 1 and complete.get('revision') == inventory.get('revision'), 'snapshot_complete')
        checksums = json.loads((backup / 'checksums.json').read_bytes())
        require(set(checksums) == {path.name for path in backup.iterdir()} - {'checksums.json', 'complete.json'}, 'snapshot_members')
        require(all(sha_file(backup / name) == checksum for name, checksum in checksums.items()), 'snapshot_checksum')

    def resume(self):
        for service in ['browser', 'workspace', 'server', 'https']:
            if service in self.stopped:
                self.compose('start', service)
        self.stopped = []

    def tag_environment(self, revision, expected):
        value = self.env.read_bytes()
        require(value == expected, 'configuration_changed')
        pattern = rb'(?m)^NOD_IMAGE_TAG=[^\r\n]*'
        require(len(re.findall(pattern, value)) == 1, 'image_tag_setting')
        updated = re.sub(pattern, lambda _: b'NOD_IMAGE_TAG=' + revision.encode(), value)
        temporary = self.env.with_name('.env.operations-new')
        with temporary.open('xb') as output:
            os.chmod(temporary, 0o600)
            output.write(updated)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, self.env)
        return updated

    def replace(self, revision, images, before, expected_environment):
        self.stage = 'replace'
        self.changed = True
        for service, image in images.items():
            self.call('docker', 'image', 'tag', image, f'nod-{service}:{revision}')
        for service in ['browser', 'workspace']:
            if service not in images:
                self.call('docker', 'image', 'tag', before['containers'][service]['image'], f'nod-{service}:{revision}')
        self.call('git', '-c', 'core.hooksPath=/dev/null', '-C', str(self.active), 'checkout', '--detach', revision)
        updated = self.tag_environment(revision, expected_environment)
        if set(images) == {'server'}:
            self.compose('up', '-d', '--no-deps', '--no-build', '--pull', 'never', '--no-recreate', '--wait', '--wait-timeout', '180', 'browser', 'workspace')
            self.compose('up', '-d', '--no-deps', '--no-build', '--pull', 'never', '--force-recreate', '--wait', '--wait-timeout', '180', 'server')
        else:
            self.compose('up', '-d', '--no-build', '--pull', 'never', '--wait', '--wait-timeout', '180', 'workspace-network', 'workspace', 'browser', 'server')
        if 'https' in before['containers']:
            self.compose('start', 'https')
        self.stage = 'verify'
        require(self.env.read_bytes() == updated, 'configuration_preservation')
        after = self.inventory()
        for service, info in before['containers'].items():
            require(after[service]['mounts'] == info['mounts'], 'volume_preservation')
            if service not in images and not (service == 'workspace-network' and 'workspace' in images):
                require(after[service]['id'] == info['id'], 'runtime_preservation')
            require(after[service]['running'] and after[service]['health'] in {'healthy', 'none'}, 'container_health')
        normalize_environment = lambda values: sorted(value for value in values if not value.startswith('NOD_IMAGE_TAG='))
        require(normalize_environment(before['containers']['server']['environment']) == normalize_environment(after['server']['environment']), 'container_configuration_preservation')
        for service, image in images.items():
            require(after[service]['image'] == image, 'deployed_image')
        self.compose('exec', '-T', 'server', 'node', '/app/healthcheck.mjs')
        self.stopped = []
        return after

    def operate(self, request, directory, github):
        operation = request['operation']
        current = json.loads((self.root / 'current.json').read_bytes())
        if operation == 'status':
            records = []
            for path in sorted((self.root / 'journal').glob('*.json'))[-20:]:
                row = json.loads(path.read_bytes())
                records.append({key: row[key] for key in ['run_id', 'operation', 'state', 'stage'] if key in row})
            return {'ok': True, 'revision': current['revision'], 'degraded': current.get('degraded', False), 'operations': records}
        if operation == 'preflight' and request['intent'] in {'status', 'diagnostics', 'counts'}:
            return {'ok': True, 'revision': current['revision'], 'health_checked': False}
        if operation == 'counts':
            rows = self.sql("WITH recent AS (SELECT m.details,m.turn_id,COALESCE(u.background,false) AS background,u.task_id FROM model_usage m LEFT JOIN turns u ON u.id=m.turn_id AND u.owner_id=m.owner_id WHERE m.owner_id='local-development' AND m.created_at>=now()-interval '10 minutes') SELECT jsonb_build_object('dispatches',COALESCE(sum((details->>'dispatchedRequests')::int),0),'usage_records',count(*) FILTER (WHERE NOT details ? 'dispatchedRequests'),'background_dispatches',COALESCE(sum((details->>'dispatchedRequests')::int) FILTER (WHERE background),0),'auxiliary_dispatches',COALESCE(sum((details->>'dispatchedRequests')::int) FILTER (WHERE turn_id IS NULL),0),'task_dispatches',COALESCE(sum((details->>'dispatchedRequests')::int) FILTER (WHERE task_id IS NOT NULL),0),'recall_dispatches',COALESCE(sum((details->>'dispatchedRequests')::int) FILTER (WHERE details->>'requestPurpose'='recall'),0),'cache_warm_dispatches',COALESCE(sum((details->>'dispatchedRequests')::int) FILTER (WHERE details->>'operation'='cache_warm_dispatched'),0),'latest_owner_turn_dispatches',(SELECT COALESCE(sum((m.details->>'dispatchedRequests')::int),0) FROM model_usage m WHERE m.owner_id='local-development' AND m.turn_id=(SELECT id FROM turns WHERE owner_id='local-development' AND source='user' AND NOT background AND task_id IS NULL ORDER BY created_at DESC,id DESC LIMIT 1))) FROM recent")
            counts = json.loads(rows)
            require(set(counts) == {'dispatches', 'usage_records', 'background_dispatches', 'auxiliary_dispatches', 'task_dispatches', 'recall_dispatches', 'cache_warm_dispatches', 'latest_owner_turn_dispatches'} and all(type(value) is int and 0 <= value < 10**9 for value in counts.values()), 'count_response')
            return {'ok': True, 'revision': current['revision'], 'window_minutes': 10, **counts}
        if operation == 'diagnostics':
            rows = self.compose('logs', '--since', '10m', '--tail', '300', '--no-color', '--no-log-prefix', 'server').decode(errors='replace')
            totals = {}
            timings = {}
            events = {'photon_operation_failed', 'photon_operation_timing', 'channel_processing_timing', 'channel_inbound_dropped', 'turn_failed', 'channel_acknowledgement_failed'}
            for line in rows.splitlines():
                try:
                    value = json.loads(line)
                    event = value.get('event')
                    if event in events:
                        totals[event] = totals.get(event, 0) + 1
                    key = None
                    if event == 'channel_processing_timing' and value.get('channel') == 'imessage' and value.get('stage') in {'webhook', 'signature', 'durable_intake', 'model_execution', 'outbound'}:
                        key = 'channel:' + value['stage']
                    if event == 'photon_operation_timing' and value.get('operation') in {'message lookup', 'reply lookup', 'reaction lookup', 'read', 'send', 'reaction', 'attachment upload', 'attachment download', 'token exchange'} and value.get('outcome') in {'success', 'failure'}:
                        key = 'photon:' + value['operation'] + ':' + value['outcome']
                    duration = value.get('durationMs')
                    if key and type(duration) in (int, float) and math.isfinite(duration) and 0 <= duration <= 86400000:
                        record = timings.setdefault(key, {'count': 0, 'total_ms': 0, 'min_ms': duration, 'max_ms': duration})
                        record['count'] += 1
                        record['total_ms'] = round(record['total_ms'] + duration, 3)
                        record['min_ms'] = min(record['min_ms'], duration)
                        record['max_ms'] = max(record['max_ms'], duration)
                except (ValueError, AttributeError):
                    pass
            return {'ok': True, 'revision': current['revision'], 'window_minutes': 10, 'event_counts': totals, 'timings': timings}
        before = self.preflight(require_health=operation == 'verify')
        if operation in {'preflight', 'verify'}:
            return {'ok': True, 'revision': before['revision'], 'healthy': all(item['running'] and item['health'] in {'healthy', 'none'} for item in before['containers'].values()), 'image_identity_contract': 2}
        require(request['expected_current'] == before['revision'], 'stale_production_revision')
        require(all(info['running'] and info['health'] in {'healthy', 'none'} for service, info in before['containers'].items() if service != 'server'), 'runtime_health')
        self.quiet()
        if operation == 'rollback':
            previous = before['current'].get('previous')
            require(previous and previous['revision'] == request['revision'] and before['current'].get('rollback_safe') is True, 'rollback_not_qualified')
            previous_snapshot = Path(before['current']['snapshot'])
            self.verify_snapshot(previous_snapshot)
            require(compatible_schema(json.loads((previous_snapshot / 'schema.json').read_bytes()), self.schema()), 'rollback_schema_changed')
            images = previous['images'] if any(previous['images'][service] != before['containers'][service]['image'] for service in ['browser', 'workspace']) else {'server': previous['images']['server']}
            release = {'schema': 'additive', 'runtime_fingerprint': previous['runtime_fingerprint']}
        else:
            require(operation == 'deploy', 'operation')
            directory.mkdir(mode=0o700)
            require(shutil.disk_usage(directory).free >= 12 * 1024**3, 'free_space')
            self.stage = 'artifact'
            github.artifact(request['artifact_id'], directory / 'release.zip', request['artifact_sha256'])
            identities = {}
            release = read_release(directory / 'release.zip', directory, request['revision'], identities)
            require(release['layout'] == self.policy['layout'], 'project_layout_changed')
            require(release['runtime_fingerprint'] == before['current']['runtime_fingerprint'] or set(release['images']) == {'server', 'browser', 'workspace'}, 'runtime_artifacts_required')
            self.call('git', '-c', 'core.hooksPath=/dev/null', '-C', str(self.active), 'fetch', '--no-tags', 'https://github.com/' + self.policy['repository'] + '.git', request['revision'])
            self.call('git', '-C', str(self.active), 'merge-base', '--is-ancestor', before['revision'], request['revision'])
            require(self.call('git', '-C', str(self.active), 'ls-tree', '--name-only', request['revision'], '--', 'deployment/self-host/.env').strip() == b'', 'candidate_environment_tracked')
            for path, expected in self.policy['layout'].items():
                entry = self.call('git', '-C', str(self.active), 'ls-tree', request['revision'], '--', path).decode()
                require(re.fullmatch(r'100644 blob [a-f0-9]{40}\t' + re.escape(path) + r'\n', entry), 'candidate_layout_mode')
                require(digest(self.call('git', '-C', str(self.active), 'show', request['revision'] + ':' + path)) == expected, 'candidate_layout_changed')
            self.call('docker', 'image', 'load', '--input', str(directory / 'images.tar.gz'), timeout=1200)
            images = {}
            for service in release['images']:
                actual = json.loads(self.call('docker', 'image', 'inspect', f"nod-{service}:{request['revision']}"))[0]
                images[service] = loaded_image(actual, identities[service])
        snapshot_directory = self.root / 'snapshots' / str(request['run_id'])
        backup = None
        try:
            backup = self.snapshot(snapshot_directory, before)
            after = self.replace(request['revision'], images, before, (backup / '.env').read_bytes())
            old_schema = json.loads((backup / 'schema.json').read_bytes())
            new_schema = self.schema()
            safe = compatible_schema(old_schema, new_schema)
            require(safe and (release['schema'] == 'additive' or old_schema == new_schema), 'migration_contract')
            current = {'revision': request['revision'], 'images': {service: info['image'] for service, info in after.items() if service in {'server', 'browser', 'workspace'}}, 'runtime_fingerprint': release['runtime_fingerprint'], 'snapshot': str(backup), 'rollback_safe': safe, 'previous': {key: before['current'][key] for key in ['revision', 'images', 'runtime_fingerprint']}}
            if before['current'].get('degraded'):
                current.pop('previous', None)
            atomic(self.root / 'current.json', current)
            return {'ok': True, 'revision': request['revision'], 'previous_revision': before['revision'], 'snapshot_verified': True, 'configuration_preserved': True, 'volumes_preserved': True, 'healthy': True, 'schema_additions': len(new_schema) - len(old_schema), 'rollback_safe': safe}
        except BaseException:
            if self.changed and backup:
                safe = False
                try:
                    old_schema = json.loads((backup / 'schema.json').read_bytes())
                    observed_schema = self.schema()
                    safe = compatible_schema(old_schema, observed_schema)
                except BaseException:
                    pass
                observed_revision = self.call('git', '-C', str(self.active), 'rev-parse', 'HEAD').decode().strip()
                require(observed_revision in {before['revision'], request['revision']}, 'recovery_revision')
                atomic(self.root / 'current.json', {'revision': observed_revision, 'images': before['current']['images'], 'runtime_fingerprint': release['runtime_fingerprint'], 'snapshot': str(backup), 'rollback_safe': safe, 'degraded': True, 'previous': {key: before['current'][key] for key in ['revision', 'images', 'runtime_fingerprint']}})
            raise
        finally:
            if not self.changed:
                self.resume()
