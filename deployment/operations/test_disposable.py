import json
import os
import subprocess
import tempfile
import time
import unittest
import uuid
from pathlib import Path

from engine import Commands, Engine, atomic
from protocol import Refused


IMAGE = 'postgres:17-alpine@sha256:eee6c6e1b0894fa4fe0075eb054af9fd1cf39a35321c2d4110626cfe506411fb'


@unittest.skipUnless(os.environ.get('NOD_TEST_OPS_DOCKER') == '1', 'requires disposable Docker fixture')
class RealSnapshotTests(unittest.TestCase):
    def test_real_volumes_postgresql_restore_and_checksum_refusal(self):
        name = 'alan-ops-test-' + uuid.uuid4().hex
        volumes = [name + '-' + str(index) for index in range(4)]
        execute = lambda argv, **kwargs: subprocess.run(argv, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs).stdout
        with tempfile.TemporaryDirectory(prefix='alan-real-snapshot-') as temporary:
            root = Path(temporary)
            try:
                execute(['docker', 'pull', IMAGE])
                execute(['docker', 'run', '-d', '--name', name, '--network', 'none', '--tmpfs', '/var/lib/postgresql/data', '-e', 'POSTGRES_USER=nod', '-e', 'POSTGRES_DB=nod', '-e', 'POSTGRES_PASSWORD=synthetic-test-only', IMAGE])
                for attempt in range(80):
                    ready = subprocess.run(['docker', 'exec', name, 'pg_isready', '-h', '127.0.0.1', '-U', 'nod', '-d', 'nod'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    if ready.returncode == 0:
                        break
                    time.sleep(0.1)
                self.assertEqual(ready.returncode, 0)
                execute(['docker', 'exec', name, 'psql', '-X', '-U', 'nod', '-d', 'nod', '-v', 'ON_ERROR_STOP=1', '-c', "CREATE TABLE turns(id uuid,owner_id text,status text,source text,background boolean,task_id uuid,created_at timestamptz DEFAULT now());CREATE TABLE model_usage(owner_id text,turn_id uuid,details jsonb,created_at timestamptz DEFAULT now());CREATE TABLE approvals(status text);CREATE TABLE channel_outbox(state text);CREATE TABLE fixture(value text);INSERT INTO fixture VALUES ('synthetic-preserved-secret');"])
                for volume in volumes:
                    execute(['docker', 'volume', 'create', volume])
                    execute(['docker', 'run', '--rm', '--network', 'none', '--mount', f'type=volume,src={volume},dst=/data', '--entrypoint', 'sh', IMAGE, '-c', 'printf synthetic-volume-state > /data/state'])
                engine = Engine({'active': str(root)}, root, Commands(root / 'private.log'))
                engine.env = root / '.env'
                engine.env.write_bytes(b'SYNTHETIC_SECRET=preserved\n')
                stopped = []
                def compose(*argv, **kwargs):
                    if argv[0] == 'stop':
                        stopped.append(argv[1])
                        return b''
                    if argv[0] == 'exec':
                        return engine.call('docker', 'exec', '-i', name, *argv[3:], **kwargs)
                    raise AssertionError(argv)
                engine.compose = compose
                atomic(root / 'current.json', {'revision': 'a' * 40})
                execute(['docker', 'exec', name, 'psql', '-X', '-U', 'nod', '-d', 'nod', '-v', 'ON_ERROR_STOP=1', '-c', "INSERT INTO turns(id,owner_id,status,source,background) VALUES ('00000000-0000-0000-0000-000000000001','local-development','completed','user',false);INSERT INTO model_usage(owner_id,turn_id,details) VALUES ('local-development','00000000-0000-0000-0000-000000000001','{\"dispatchedRequests\":1}'),('local-development',null,'{\"dispatchedRequests\":1,\"requestPurpose\":\"recall\"}'),('local-development','00000000-0000-0000-0000-000000000001','{\"status\":\"succeeded\"}'),('another-owner',null,'{\"dispatchedRequests\":50}');"])
                counts = engine.operate({'operation': 'counts'}, root / 'unused', None)
                self.assertEqual(counts['dispatches'], 2)
                self.assertEqual(counts['usage_records'], 1)
                self.assertEqual(counts['auxiliary_dispatches'], 1)
                self.assertEqual(counts['recall_dispatches'], 1)
                self.assertEqual(counts['latest_owner_turn_dispatches'], 1)
                before = {'revision': 'a' * 40, 'containers': {'server': {'running': True, 'image': IMAGE, 'mounts': {'/var/lib/nod': volumes[0]}}, 'workspace': {'running': True, 'image': IMAGE, 'mounts': {'/workspace': volumes[1], '/home/node': volumes[2]}}, 'browser': {'running': True, 'image': IMAGE, 'mounts': {'/data': volumes[3]}}, 'postgres': {'running': True, 'image': IMAGE, 'mounts': {'/var/lib/postgresql/data': name + '-database'}}}}
                backup = engine.snapshot(root / 'backup', before)
                self.assertEqual(set(stopped), {'server', 'browser', 'workspace'})
                self.assertTrue((backup / 'complete.json').is_file())
                self.assertEqual((backup / '.env').read_bytes(), engine.env.read_bytes())
                execute(['docker', 'exec', name, 'createdb', '-U', 'nod', 'restored'])
                with (backup / 'postgres.dump').open('rb') as data:
                    execute(['docker', 'exec', '-i', name, 'pg_restore', '--exit-on-error', '-U', 'nod', '-d', 'restored'], stdin=data)
                self.assertEqual(execute(['docker', 'exec', name, 'psql', '-X', '-U', 'nod', '-d', 'restored', '-Atqc', 'SELECT value FROM fixture']).strip(), b'synthetic-preserved-secret')
                restored = name + '-restored'
                volumes.append(restored)
                execute(['docker', 'volume', 'create', restored])
                with next(backup.glob('volume-*.tar.gz')).open('rb') as data:
                    execute(['docker', 'run', '--rm', '-i', '--network', 'none', '--mount', f'type=volume,src={restored},dst=/data', '--entrypoint', 'tar', IMAGE, '-C', '/data', '-xzf', '-'], stdin=data)
                self.assertEqual(execute(['docker', 'run', '--rm', '--network', 'none', '--mount', f'type=volume,src={restored},dst=/data,readonly', '--entrypoint', 'cat', IMAGE, '/data/state']), b'synthetic-volume-state')
                (backup / 'postgres.dump').write_bytes(b'corrupt')
                with self.assertRaises(Refused):
                    engine.verify_snapshot(backup)
            finally:
                subprocess.run(['docker', 'rm', '-f', name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                for volume in volumes:
                    subprocess.run(['docker', 'volume', 'rm', volume], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


@unittest.skipUnless(os.environ.get('NOD_TEST_OPS_DOCKER') == '1', 'requires disposable Docker fixture')
class RealImageTests(unittest.TestCase):
    def test_actual_docker_archive_identity_graph(self):
        import zipfile
        from contextlib import nullcontext, chdir
        from engine import LAYOUT, read_release, loaded_image
        execute = lambda argv, **kwargs: subprocess.run(argv, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs).stdout
        retained = os.environ.get('NOD_TEST_OPS_IMAGE_ARCHIVE')
        temporary = nullcontext(retained) if retained else tempfile.TemporaryDirectory(prefix='alan-oci-fixture-')
        with temporary as directory:
            root = Path(directory)
            root.mkdir(parents=True, exist_ok=True)
            if not (root / 'artifact.zip').exists():
                (root / 'probe').write_text(uuid.uuid4().hex)
                for path in LAYOUT:
                    target = root / path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text('synthetic-layout')
                (root / 'deployment/operations').mkdir(parents=True)
                (root / 'deployment/operations/release-policy.json').write_text('{"schema":"none"}')
                execute(['git', '-C', str(root), 'init', '--quiet'])
                execute(['git', '-C', str(root), 'add', '.'])
                execute(['git', '-c', 'core.hooksPath=/dev/null', '-c', 'user.name=Synthetic Fixture', '-c', 'user.email=fixture@example.invalid', '-C', str(root), 'commit', '--quiet', '-m', 'Synthetic image fixture'])
                revision = execute(['git', '-C', str(root), 'rev-parse', 'HEAD']).decode().strip()
                reference = 'nod-server:' + revision
                (root / 'Dockerfile').write_text('FROM scratch\nLABEL org.opencontainers.image.revision=' + revision + '\nUSER 1000\nCOPY probe /probe\n')
                try:
                    execute(['docker', 'build', '--platform', 'linux/amd64', '-t', reference, str(root)])
                    from release import build_manifest
                    with chdir(root):
                        build_manifest(revision, revision, root / 'export')
                    with zipfile.ZipFile(root / 'artifact.zip', 'w') as archive:
                        archive.write(root / 'export/release.json', 'release.json')
                        archive.write(root / 'export/images.tar.gz', 'images.tar.gz')
                    (root / 'revision').write_text(revision)
                finally:
                    subprocess.run(['docker', 'image', 'rm', reference], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            revision = (root / 'revision').read_text()
            reference = 'nod-server:' + revision
            try:
                with tempfile.TemporaryDirectory(dir=root) as extracted:
                    identities = {}
                    release = read_release(root / 'artifact.zip', Path(extracted), revision, identities)
                    execute(['docker', 'image', 'load', '--input', str(Path(extracted) / 'images.tar.gz')])
                    actual = json.loads(execute(['docker', 'image', 'inspect', reference]))[0]
                    print(json.dumps({'store': os.environ.get('NOD_TEST_OPS_STORE', 'local'), 'config_digest': release['images']['server'], 'loaded_id': actual['Id'], 'descriptor': (actual.get('Descriptor') or {}).get('digest'), 'os': actual['Os'], 'architecture': actual['Architecture']}), flush=True)
                    alias = 'alan-identity-alias:' + revision
                    native_id = loaded_image(actual, identities['server'])
                    execute(['docker', 'image', 'tag', native_id, alias])
                    container = execute(['docker', 'create', '--network', 'none', alias, '/probe']).decode().strip()
                    try:
                        observed = json.loads(execute(['docker', 'inspect', container]))[0]
                        print(json.dumps({'store': os.environ.get('NOD_TEST_OPS_STORE', 'local'), 'verified_identity': native_id == actual['Id'], 'container_image_matches_config': observed['Image'] == release['images']['server'], 'container_image_matches_inspect': observed['Image'] == actual['Id']}), flush=True)
                        self.assertEqual(observed['Image'], native_id)
                    finally:
                        subprocess.run(['docker', 'rm', container], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        subprocess.run(['docker', 'image', 'rm', alias], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    self.assertEqual(native_id, actual['Id'])
                    self.assertEqual(actual['Os'], 'linux')
                    self.assertEqual(actual['Architecture'], 'amd64')
            finally:
                subprocess.run(['docker', 'image', 'rm', reference], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


if __name__ == '__main__':
    unittest.main()
