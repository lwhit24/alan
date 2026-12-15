import gzip
import hashlib
import json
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


def read_release(archive, destination, revision):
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
    expected = {f'nod-{service}:{revision}': identity for service, identity in release['images'].items()}
    with tarfile.open(destination / 'images.tar.gz', 'r:gz') as images:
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
            require('sha256:' + digest(content) == expected[tag], 'image_config_checksum')
            details = json.loads(content)
            require(details.get('config', {}).get('User') in {'node', '1000', '1000:1000'} and not details.get('config', {}).get('Volumes'), 'image_privilege_boundary')
            require(details.get('os') == 'linux' and details.get('architecture') == 'amd64' and details.get('config', {}).get('Labels', {}).get('org.opencontainers.image.revision') == revision, 'image_platform_revision')
        if 'index.json' in names:
            require(images.getmember('index.json').size <= 32768, 'image_index_size')
            index = json.load(images.extractfile('index.json'))
            require(len(index['manifests']) == len(expected), 'image_index_count')
            observed_index = set()
            def contains(checksum, config, depth=0):
                require(depth <= 8 and re.fullmatch('sha256:[a-f0-9]{64}', checksum), 'image_index_depth')
                path = 'blobs/sha256/' + checksum[7:]
                require(path in names and images.getmember(path).size <= 1024 * 1024, 'image_index_blob')
                content = images.extractfile(path).read()
                require('sha256:' + digest(content) == checksum, 'image_index_checksum')
                value = json.loads(content)
                return value.get('config', {}).get('digest') == config or any(contains(child['digest'], config, depth + 1) for child in value.get('manifests', []))
            for target in index['manifests']:
                reference = target.get('annotations', {}).get('io.containerd.image.name', '').removeprefix('docker.io/library/')
                require(reference in expected and reference not in observed_index, 'image_index_reference')
                observed_index.add(reference)
                require(contains(target['digest'], expected[reference]), 'image_index_config')
    return release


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
        atomic(backup / 'schema.json', self.schema())
        for service in ['server', 'browser', 'workspace', 'https']:
            if service in before['containers'] and before['containers'][service]['running']:
                self.stopped.append(service)
                self.compose('stop', service)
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
        self.verify_snapshot(backup)
        atomic(backup / 'complete.json', {'revision': before['revision'], 'version': 1})
        return backup

    def verify_snapshot(self, backup):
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
            rows = self.sql("SELECT jsonb_build_object('dispatches',COALESCE(sum((details->>'dispatchedRequests')::int),0),'usage_records',count(*) FILTER (WHERE NOT details ? 'dispatchedRequests')) FROM model_usage WHERE owner_id='local-development' AND created_at>=now()-interval '10 minutes'")
            counts = json.loads(rows)
            require(set(counts) == {'dispatches', 'usage_records'} and all(type(value) is int and 0 <= value < 10**9 for value in counts.values()), 'count_response')
            return {'ok': True, 'revision': current['revision'], 'window_minutes': 10, **counts}
        if operation == 'diagnostics':
            rows = self.compose('logs', '--since', '10m', '--tail', '300', '--no-color', '--no-log-prefix', 'server').decode(errors='replace')
            totals = {}
            events = {'photon_operation_failed', 'photon_operation_timing', 'channel_processing_timing', 'channel_inbound_dropped', 'turn_failed', 'channel_acknowledgement_failed'}
            for line in rows.splitlines():
                try:
                    event = json.loads(line).get('event')
                    if event in events:
                        totals[event] = totals.get(event, 0) + 1
                except (ValueError, AttributeError):
                    pass
            return {'ok': True, 'revision': current['revision'], 'window_minutes': 10, 'event_counts': totals}
        before = self.preflight(require_health=operation == 'verify')
        if operation in {'preflight', 'verify'}:
            return {'ok': True, 'revision': before['revision'], 'healthy': all(item['running'] and item['health'] in {'healthy', 'none'} for item in before['containers'].values())}
        require(request['expected_current'] == before['revision'], 'stale_production_revision')
        require(all(info['running'] and info['health'] in {'healthy', 'none'} for service, info in before['containers'].items() if service != 'server'), 'runtime_health')
        self.quiet()
        if operation == 'rollback':
            previous = before['current'].get('previous')
            require(previous and previous['revision'] == request['revision'] and before['current'].get('rollback_safe') is True, 'rollback_not_qualified')
            self.verify_snapshot(Path(before['current']['snapshot']))
            images = previous['images'] if any(previous['images'][service] != before['containers'][service]['image'] for service in ['browser', 'workspace']) else {'server': previous['images']['server']}
            release = {'schema': 'additive', 'runtime_fingerprint': previous['runtime_fingerprint']}
        else:
            require(operation == 'deploy', 'operation')
            directory.mkdir(mode=0o700)
            require(shutil.disk_usage(directory).free >= 12 * 1024**3, 'free_space')
            self.stage = 'artifact'
            github.artifact(request['artifact_id'], directory / 'release.zip', request['artifact_sha256'])
            release = read_release(directory / 'release.zip', directory, request['revision'])
            require(release['layout'] == self.policy['layout'], 'project_layout_changed')
            require(release['runtime_fingerprint'] == before['current']['runtime_fingerprint'] or set(release['images']) == {'server', 'browser', 'workspace'}, 'runtime_artifacts_required')
            self.call('git', '-c', 'core.hooksPath=/dev/null', '-C', str(self.active), 'fetch', '--no-tags', 'https://github.com/' + self.policy['repository'] + '.git', request['revision'])
            self.call('git', '-C', str(self.active), 'merge-base', '--is-ancestor', before['revision'], request['revision'])
            self.call('docker', 'image', 'load', '--input', str(directory / 'images.tar.gz'), timeout=1200)
            images = release['images']
            for service, image in images.items():
                actual = json.loads(self.call('docker', 'image', 'inspect', f"nod-{service}:{request['revision']}"))[0]
                require(actual['Id'] == image and actual['Os'] == 'linux' and actual['Architecture'] == 'amd64', 'loaded_image_identity')
        snapshot_directory = self.root / 'snapshots' / str(request['run_id'])
        backup = None
        try:
            backup = self.snapshot(snapshot_directory, before)
            after = self.replace(request['revision'], images, before, (backup / '.env').read_bytes())
            old_schema = json.loads((backup / 'schema.json').read_bytes())
            new_schema = self.schema()
            safe = all(new_schema.get(key) == value for key, value in old_schema.items())
            require(safe and (release['schema'] == 'additive' or old_schema == new_schema), 'migration_contract')
            current = {'revision': request['revision'], 'images': {service: info['image'] for service, info in after.items() if service in {'server', 'browser', 'workspace'}}, 'runtime_fingerprint': release['runtime_fingerprint'], 'snapshot': str(backup), 'rollback_safe': safe, 'previous': {key: before['current'][key] for key in ['revision', 'images', 'runtime_fingerprint']}}
            atomic(self.root / 'current.json', current)
            return {'ok': True, 'revision': request['revision'], 'previous_revision': before['revision'], 'snapshot_verified': True, 'configuration_preserved': True, 'volumes_preserved': True, 'healthy': True, 'schema_additions': len(new_schema) - len(old_schema), 'rollback_safe': safe}
        except BaseException:
            if self.changed and backup:
                safe = False
                try:
                    old_schema = json.loads((backup / 'schema.json').read_bytes())
                    observed_schema = self.schema()
                    safe = all(observed_schema.get(key) == value for key, value in old_schema.items())
                except BaseException:
                    pass
                observed_revision = self.call('git', '-C', str(self.active), 'rev-parse', 'HEAD').decode().strip()
                require(observed_revision in {before['revision'], request['revision']}, 'recovery_revision')
                atomic(self.root / 'current.json', {'revision': observed_revision, 'images': before['current']['images'], 'runtime_fingerprint': release['runtime_fingerprint'], 'snapshot': str(backup), 'rollback_safe': safe, 'degraded': True, 'previous': {key: before['current'][key] for key in ['revision', 'images', 'runtime_fingerprint']}})
            raise
        finally:
            if not self.changed:
                self.resume()
