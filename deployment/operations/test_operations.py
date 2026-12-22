import base64
import copy
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))

from engine import Engine, LAYOUT, atomic, read_release, sha_file
from protocol import Refused, authorize, canonical, digest, subject, title, validate_request, verify_jwt


REVISION = 'a' * 40
BASE = 'b' * 40
CONTROLLER = 'c' * 40
POLICY = {'repository': 'lwhit24/alan', 'repository_id': 1485124314, 'owner_id': 167648926, 'controller_revision': CONTROLLER, 'control_files': {'control': digest(b'trusted')}, 'release_files': {'qualifier': digest(b'trusted')}, 'entry_sha256': digest(b'trusted')}
REQUEST = {'version': 1, 'operation': 'deploy', 'intent': 'deploy', 'revision': REVISION, 'expected_current': BASE, 'artifact_id': 12, 'artifact_sha256': 'd' * 64, 'qualification_run_id': 13, 'run_id': 14, 'run_attempt': 1}


def claims(request=REQUEST, environment='production'):
    return {'iss': 'https://token.actions.githubusercontent.com', 'aud': 'alan-operations:' + digest(canonical(request)), 'iat': 1000, 'nbf': 1000, 'exp': 1300, 'repository': POLICY['repository'], 'repository_id': str(POLICY['repository_id']), 'repository_owner_id': str(POLICY['owner_id']), 'actor_id': str(POLICY['owner_id']), 'event_name': 'workflow_dispatch', 'ref': 'refs/heads/main', 'environment': environment, 'sub': subject(POLICY, environment), 'workflow_ref': 'lwhit24/alan/.github/workflows/operations.yml@refs/heads/main', 'workflow_sha': REVISION, 'job_workflow_sha': CONTROLLER, 'job_workflow_ref': 'lwhit24/alan/.github/workflows/operations-runtime.yml@' + CONTROLLER, 'runner_environment': 'github-hosted', 'run_id': str(request['run_id']), 'run_attempt': '1'}


class API:
    def __init__(self):
        self.values = {
            '/actions/runs/14': {'event': 'workflow_dispatch', 'head_sha': REVISION, 'head_repository': {'id': POLICY['repository_id']}, 'display_title': title(REQUEST)},
            '/actions/runs/14/approvals': [{'state': 'approved', 'user': {'id': POLICY['owner_id']}, 'environments': [{'name': 'production'}]}],
            '/branches/main': {'protected': True, 'commit': {'sha': REVISION}},
            '/actions/runs/13': {'actor': {'id': POLICY['owner_id']}, 'run_attempt': 1, 'head_sha': REVISION, 'event': 'workflow_dispatch', 'conclusion': 'success', 'path': '.github/workflows/qualify-release.yml', 'head_repository': {'id': POLICY['repository_id']}},
            '/actions/artifacts/12': {'expired': False, 'name': 'alan-release-' + REVISION, 'workflow_run': {'id': 13}, 'digest': 'sha256:' + REQUEST['artifact_sha256']},
        }
        self.control = b'trusted'

    def api(self, path):
        return self.values[path]

    def file(self, path, revision):
        return self.control


class ApprovalTests(unittest.TestCase):
    def test_approved_immutable_release(self):
        authorize(validate_request(copy.deepcopy(REQUEST)), claims(), POLICY, API())

    def test_identity_boundaries(self):
        cases = [('event_name', 'pull_request'), ('ref', 'refs/pull/1/merge'), ('actor_id', '8'), ('repository_id', '9'), ('repository_owner_id', '9'), ('runner_environment', 'self-hosted'), ('job_workflow_sha', BASE), ('workflow_ref', 'lwhit24/alan/.github/workflows/unapproved.yml@refs/heads/main'), ('environment', 'production-inspect'), ('sub', 'repo:fork/alan:environment:production')]
        for key, value in cases:
            with self.subTest(key=key):
                value_claims = claims()
                value_claims[key] = value
                with self.assertRaises(Refused):
                    authorize(REQUEST, value_claims, POLICY, API())

    def test_legacy_or_recycled_namespace_subjects_are_rejected(self):
        expected = 'repo:lwhit24@167648926/alan@1485124314:environment:production:ref:refs/heads/main:workflow_ref:lwhit24/alan/.github/workflows/operations.yml@refs/heads/main:job_workflow_ref:lwhit24/alan/.github/workflows/operations-runtime.yml@' + CONTROLLER + ':event_name:workflow_dispatch:runner_environment:github-hosted:repository_id:1485124314:actor_id:167648926'
        self.assertEqual(subject(POLICY, 'production'), expected)
        for changed in [expected.replace('lwhit24@167648926/alan@1485124314', 'lwhit24/alan'), expected.replace('lwhit24@167648926', 'lwhit24@1'), expected.replace('alan@1485124314', 'alan@1')]:
            with self.subTest(changed_subject_digest=digest(changed.encode())), self.assertRaises(Refused):
                authorize(REQUEST, {**claims(), 'sub': changed}, POLICY, API())

    def test_missing_wrong_rejected_approval(self):
        for reviews in [[], [{'state': 'approved', 'user': {'id': 2}, 'environments': [{'name': 'production'}]}], [{'state': 'rejected', 'user': {'id': POLICY['owner_id']}, 'environments': [{'name': 'production'}]}]]:
            api = API()
            api.values['/actions/runs/14/approvals'] = reviews
            with self.assertRaises(Refused):
                authorize(REQUEST, claims(), POLICY, api)

    def test_release_and_workflow_tampering(self):
        cases = [('/branches/main', 'protected', False), ('/branches/main', 'commit', {'sha': BASE}), ('/actions/runs/13', 'conclusion', 'failure'), ('/actions/runs/13', 'head_sha', BASE), ('/actions/runs/13', 'path', '.github/workflows/untrusted.yml'), ('/actions/artifacts/12', 'name', 'alan-qualification-' + REVISION), ('/actions/artifacts/12', 'expired', True), ('/actions/artifacts/12', 'digest', 'sha256:' + '0' * 64), ('/actions/artifacts/12', 'workflow_run', {'id': 999}), ('/actions/runs/14', 'display_title', 'different approved request')]
        for path, key, value in cases:
            with self.subTest(path=path, key=key):
                api = API()
                api.values[path][key] = value
                with self.assertRaises(Refused):
                    authorize(REQUEST, claims(), POLICY, api)
        api = API()
        api.control = b'changed'
        with self.assertRaises(Refused):
            authorize(REQUEST, claims(), POLICY, api)

    def test_read_only_environment_cannot_deploy(self):
        with self.assertRaises(Refused):
            authorize(REQUEST, claims(environment='production-inspect'), POLICY, API())
        request = {**REQUEST, 'operation': 'preflight'}
        authorize(request, claims(request, 'production-inspect'), POLICY, API())

    def test_arbitrary_commands_fields_and_reruns(self):
        for changed in [{'operation': 'sh -c whoami'}, {'revision': '../etc/passwd'}, {'artifact_sha256': 'https://evil.invalid/run.sh'}, {'run_id': True}, {'run_attempt': 2}, {'shell': 'id'}, {'intent': 'unknown'}]:
            with self.subTest(changed=changed), self.assertRaises(Refused):
                validate_request({**REQUEST, **changed})


class CryptoTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory(prefix='alan-test-key-')
        cls.root = Path(cls.directory.name)
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-keyout', str(cls.root / 'private.pem'), '-out', str(cls.root / 'cert.pem'), '-days', '1', '-nodes', '-subj', '/CN=synthetic-oidc'], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        certificate = subprocess.check_output(['openssl', 'x509', '-in', str(cls.root / 'cert.pem'), '-outform', 'DER'])
        cls.keys = {'keys': [{'kid': 'synthetic', 'kty': 'RSA', 'x5c': [base64.b64encode(certificate).decode()]}]}

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    @classmethod
    def token(cls, value, algorithm='RS256'):
        encode = lambda value: base64.urlsafe_b64encode(canonical(value)).rstrip(b'=')
        signed = encode({'alg': algorithm, 'kid': 'synthetic'}) + b'.' + encode(value)
        signature = subprocess.check_output(['openssl', 'dgst', '-sha256', '-sign', str(cls.root / 'private.pem')], input=signed)
        return (signed + b'.' + base64.urlsafe_b64encode(signature).rstrip(b'=')).decode()

    def test_real_rsa_verification_and_negative_signatures(self):
        value = claims()
        audience = value['aud']
        token = self.token(value)
        self.assertEqual(verify_jwt(token, audience, self.keys, now=1100), value)
        with self.assertRaises(Refused):
            verify_jwt(token[:-8] + 'abcdefgh', audience, self.keys, now=1100)
        for other in ['wrong', audience + 'changed']:
            with self.assertRaises(Refused):
                verify_jwt(token, other, self.keys, now=1100)
        for at in [900, 1301, 1400]:
            with self.assertRaises(Refused):
                verify_jwt(token, audience, self.keys, now=at)
        with self.assertRaises(Refused):
            verify_jwt(self.token(value, 'none'), audience, self.keys, now=1100)

    def test_replay_journal_prevents_reexecution_and_changed_payload(self):
        import dispatcher
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'journal').mkdir()
            envelope = {'request': REQUEST, 'token': self.token(claims()), 'github_token': 'synthetic-read-token'}
            class Successful:
                changed = False
                stage = 'preflight'
                def __init__(self, *args):
                    pass
                def operate(self, *args):
                    return {'ok': True, 'revision': REVISION}
            with patch('protocol.time.time', return_value=1100), patch.object(dispatcher, 'Engine', Successful):
                first = dispatcher.execute(envelope, POLICY, root, network=API(), keys=self.keys)
                with patch.object(Successful, 'operate', side_effect=AssertionError('must not execute twice')):
                    self.assertEqual(dispatcher.execute(envelope, POLICY, root, network=API(), keys=self.keys), first)
                changed = {**REQUEST, 'expected_current': 'e' * 40}
                with self.assertRaises(Refused):
                    dispatcher.execute({'request': changed, 'token': self.token(claims(changed)), 'github_token': 'synthetic'}, POLICY, root, network=API(), keys=self.keys)
            data = json.loads(next((root / 'journal').iterdir()).read_bytes())
            data['state'] = 'uncertain'
            atomic(next((root / 'journal').iterdir()), data)
            with patch('protocol.time.time', return_value=1100), self.assertRaises(Refused):
                dispatcher.execute(envelope, POLICY, root, network=API(), keys=self.keys)

    def test_unapproved_request_never_reaches_engine(self):
        import dispatcher
        with tempfile.TemporaryDirectory() as directory, patch('protocol.time.time', return_value=1100), patch.object(dispatcher, 'Engine', side_effect=AssertionError('not allowed')):
            api = API()
            api.values['/actions/runs/14/approvals'] = []
            with self.assertRaises(Refused):
                dispatcher.execute({'request': REQUEST, 'token': self.token(claims()), 'github_token': 'synthetic'}, POLICY, Path(directory), network=api, keys=self.keys)


def package(root, *, tag=None, path='layer.tar', schema='none', indexed=False):
    config = canonical({'os': 'linux', 'architecture': 'amd64', 'config': {'User': 'node', 'Labels': {'org.opencontainers.image.revision': REVISION}}})
    config_name = digest(config) + '.json'
    manifest = [{'RepoTags': [tag or 'nod-server:' + REVISION], 'Config': config_name, 'Layers': [path]}]
    entries = [(config_name, config), ('manifest.json', canonical(manifest)), (path, b'synthetic-layer')]
    if indexed:
        image = canonical({'schemaVersion': 2, 'config': {'digest': 'sha256:' + digest(config)}})
        image_digest = digest(image)
        entries.append(('blobs/sha256/' + image_digest, image))
        target = 'sha256:' + image_digest
        if indexed == 'mixed':
            other = canonical({'schemaVersion': 2, 'config': {'digest': 'sha256:' + 'f' * 64}})
            entries.append(('blobs/sha256/' + digest(other), other))
            parent = canonical({'manifests': [{'digest': target}, {'digest': 'sha256:' + digest(other)}]})
            target = 'sha256:' + digest(parent)
            entries.append(('blobs/sha256/' + digest(parent), parent))
        if indexed == 'tampered':
            entries[-1] = (entries[-1][0], image + b' ')
        entries.append(('index.json', canonical({'manifests': [{'digest': target, 'annotations': {'io.containerd.image.name': 'docker.io/library/' + manifest[0]['RepoTags'][0]}}]})))
    with tarfile.open(root / 'images.tar.gz', 'w:gz') as archive:
        for name, content in entries:
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    release = {'version': 1, 'revision': REVISION, 'images': {'server': 'sha256:' + digest(config)}, 'images_sha256': sha_file(root / 'images.tar.gz'), 'layout': {path: digest(b'trusted-layout') for path in LAYOUT}, 'runtime_fingerprint': '2' * 64, 'schema': schema}
    with zipfile.ZipFile(root / 'artifact.zip', 'w') as archive:
        archive.writestr('release.json', canonical(release))
        archive.write(root / 'images.tar.gz', 'images.tar.gz')
    return release


class ArtifactTests(unittest.TestCase):
    def test_image_provenance_and_archive_safety(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            expected = package(root)
            destination = root / 'valid'
            destination.mkdir()
            self.assertEqual(read_release(root / 'artifact.zip', destination, REVISION), expected)
        for kwargs in [{'tag': 'nod-workspace:overwrite'}, {'path': '../../etc/sudoers'}, {'schema': 'destructive'}]:
            with self.subTest(kwargs=kwargs), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                package(root, **kwargs)
                destination = root / 'refused'
                destination.mkdir()
                with self.assertRaises(Refused):
                    read_release(root / 'artifact.zip', destination, REVISION)

    def test_only_archive_proven_configurations_and_descriptors_are_loadable(self):
        from engine import loaded_image
        for indexed in [False, True, 'mixed']:
            with self.subTest(indexed=indexed), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                release = package(root, indexed=indexed)
                destination = root / 'verified'
                destination.mkdir()
                identities = {}
                self.assertEqual(read_release(root / 'artifact.zip', destination, REVISION, identities), release)
                expected = release['images']['server']
                actual = {'Id': expected, 'Os': 'linux', 'Architecture': 'amd64'}
                self.assertEqual(loaded_image(actual, identities['server']), expected)
                unknown = {**actual, 'Id': 'sha256:' + 'e' * 64, 'Descriptor': {'digest': expected}}
                with self.assertRaises(Refused):
                    loaded_image(unknown, identities['server'])
                for field, value in [('Os', 'windows'), ('Architecture', 'arm64')]:
                    with self.assertRaises(Refused):
                        loaded_image({**actual, field: value}, identities['server'])
                if indexed:
                    with tarfile.open(destination / 'images.tar.gz', 'r:gz') as archive:
                        target = json.load(archive.extractfile('index.json'))['manifests'][0]['digest']
                    if indexed == 'mixed':
                        with self.assertRaises(Refused):
                            loaded_image({**actual, 'Id': target}, identities['server'])
                    else:
                        self.assertEqual(loaded_image({**actual, 'Id': target}, identities['server']), target)

    def test_tampered_descriptor_is_rejected_before_proof_is_returned(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package(root, indexed='tampered')
            destination = root / 'verified'
            destination.mkdir()
            identities = {}
            with self.assertRaises(Refused):
                read_release(root / 'artifact.zip', destination, REVISION, identities)
            self.assertEqual(identities, {})

    def test_corrupt_or_extra_release_member(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package(root)
            with zipfile.ZipFile(root / 'artifact.zip', 'a') as archive:
                archive.writestr('run.sh', 'untrusted')
            with self.assertRaises(Refused):
                read_release(root / 'artifact.zip', root, REVISION)


class EngineFixture(Engine):
    def __init__(self, root, failure=None):
        self.root = root
        self.active = root / 'active'
        self.active.mkdir()
        self.env = self.active / '.env'
        self.env.write_bytes(b'NOD_AUTH_TOKEN=synthetic-private\nNOD_IMAGE_TAG=' + BASE.encode() + b'\n')
        self.env.chmod(0o600)
        self.policy = {'layout': {path: digest(b'trusted-layout') for path in LAYOUT}, 'repository': 'lwhit24/alan'}
        self.stage = 'preflight'
        self.stopped = []
        self.changed = False
        self.failure = failure
        self.calls = []
        self.revision = BASE
        self.images = {service: 'sha256:' + str(index) * 64 for index, service in enumerate(['server', 'browser', 'workspace'], 1)}
        self.loaded_images = {}
        self.before_schema = {'column:preferences.rules': ['text', 'text', 'NO', "''::text"]}
        self.observed_schema = dict(self.before_schema)
        atomic(root / 'current.json', {'revision': BASE, 'images': self.images, 'runtime_fingerprint': '2' * 64})
        (root / 'snapshots').mkdir()
        (root / 'releases').mkdir()

    def inventory(self):
        result = {}
        for service in ['server', 'browser', 'workspace', 'postgres', 'runtime', 'workspace-network']:
            result[service] = {'id': service + ('-new' if self.changed and service == 'server' else '-old'), 'image': self.images.get(service, 'fixed'), 'mounts': {service: 'fixture-' + service}, 'running': service not in self.stopped, 'health': 'healthy', 'environment': ['NOD_AUTH_TOKEN=synthetic-private']}
        return result

    def preflight(self, require_health=True):
        return {'revision': self.revision, 'containers': self.inventory(), 'current': json.loads((self.root / 'current.json').read_bytes())}

    def schema(self):
        return self.observed_schema

    def sql(self, statement):
        if 'count(*) FROM turns' in statement:
            return '1' if self.failure == 'active' or self.failure == 'late-active' and self.stopped else '0'
        if 'usage_records' in statement:
            return '{"dispatches":19,"usage_records":19,"background_dispatches":2,"auxiliary_dispatches":0,"task_dispatches":3,"recall_dispatches":2,"cache_warm_dispatches":0,"latest_owner_turn_dispatches":2}'
        raise AssertionError(statement)

    def compose(self, *argv, **kwargs):
        self.calls.append(list(argv))
        if argv[0] == 'stop':
            self.stopped.append(argv[1])
        if argv[0] == 'start' and argv[1] in self.stopped:
            self.stopped.remove(argv[1])
        if 'pg_dump' in argv:
            if self.failure == 'dump':
                raise Refused('synthetic_dump_failure')
            kwargs['output'].write(b'synthetic-database')
        if 'pg_restore' in argv:
            if self.failure == 'restore':
                raise Refused('synthetic_restore_failure')
        if argv[0] == 'up' and argv[-1] == 'server':
            if self.failure == 'health':
                raise Refused('synthetic_health_failure')
            self.stopped = []
        if argv[0] == 'logs':
            return b'{"event":"photon_operation_failed","body":"synthetic-private-value","token":"private-token"}\nraw private token\n'
        return b''

    def call(self, *argv, **kwargs):
        self.calls.append(list(argv))
        if argv[:3] == ('git', '-C', str(self.active)) and argv[3:5] == ('rev-parse', 'HEAD'):
            return self.revision.encode()
        if argv[:3] == ('git', '-C', str(self.active)) and argv[3] == 'ls-tree':
            if '--name-only' in argv:
                return b'deployment/self-host/.env\n' if self.failure == 'tracked-environment' else b''
            return ('100644 blob ' + 'a' * 40 + '\t' + argv[-1] + '\n').encode()
        if argv[:3] == ('git', '-C', str(self.active)) and argv[3] == 'show':
            return b'untrusted-host-configuration' if self.failure == 'forged-layout' else b'trusted-layout'
        if argv[0] == 'git' and 'checkout' in argv:
            self.revision = argv[-1]
        if argv[:3] == ('docker', 'image', 'load'):
            with tarfile.open(argv[-1], 'r:gz') as archive:
                manifest = json.load(archive.extractfile('manifest.json'))
                for value in manifest:
                    service = value['RepoTags'][0].split(':')[0].removeprefix('nod-')
                    self.loaded_images[service] = json.load(archive.extractfile('index.json'))['manifests'][0]['digest'] if self.failure == 'containerd' else 'sha256:' + digest(archive.extractfile(value['Config']).read())
            return b''
        if argv[:3] == ('docker', 'image', 'tag'):
            service = argv[-1].split(':')[0].removeprefix('nod-')
            self.images[service] = argv[-2]
        if argv[:3] == ('docker', 'image', 'inspect'):
            service = argv[-1].split(':')[0].removeprefix('nod-')
            return canonical([{'Id': self.loaded_images.get(service, self.images[service]), 'Os': 'linux', 'Architecture': 'amd64'}])
        if argv[:2] == ('docker', 'run'):
            if self.failure == 'archive':
                raise Refused('synthetic_archive_failure')
            with tarfile.open(fileobj=kwargs['output'], mode='w:gz') as archive:
                info = tarfile.TarInfo('state')
                value = b'synthetic-volume-preserved'
                info.size = len(value)
                archive.addfile(info, io.BytesIO(value))
        return b''


class FixtureArtifact:
    def __init__(self, source):
        self.source = source
    def artifact(self, artifact_id, output, checksum):
        shutil.copyfile(self.source, output)


class DeploymentTests(unittest.TestCase):
    def snapshot_fixture(self, failure=None):
        directory = tempfile.TemporaryDirectory()
        root = Path(directory.name)
        engine = EngineFixture(root, failure)
        return directory, root, engine

    def test_quiesced_snapshot_verified_and_corruption_detected(self):
        temporary, root, engine = self.snapshot_fixture()
        with temporary:
            backup = engine.snapshot(root / 'snapshots' / 'one', engine.preflight())
            self.assertTrue((backup / 'complete.json').exists())
            self.assertEqual((backup / '.env').read_bytes(), engine.env.read_bytes())
            self.assertGreaterEqual(len(list(backup.glob('volume-*.tar.gz'))), 4)
            engine.verify_snapshot(backup)
            (backup / 'postgres.dump').write_bytes(b'corrupt')
            with self.assertRaises(Refused):
                engine.verify_snapshot(backup)

    def test_configuration_preservation_and_concurrent_change(self):
        temporary, root, engine = self.snapshot_fixture()
        with temporary:
            original = engine.env.read_bytes()
            updated = engine.tag_environment(REVISION, original)
            self.assertEqual(updated.replace(REVISION.encode(), BASE.encode()), original)
            self.assertEqual(engine.env.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(Refused):
                engine.tag_environment(BASE, original)

    def test_snapshot_failures_restart_old_services_before_replacement(self):
        for failure in ['dump', 'restore', 'archive']:
            with self.subTest(failure=failure):
                temporary, root, engine = self.snapshot_fixture(failure)
                with temporary:
                    source = root / 'source'
                    source.mkdir()
                    release = package(source)
                    with patch('engine.shutil.disk_usage', return_value=type('Disk', (), {'free': 20 * 1024**3})()):
                        with self.assertRaises(Refused):
                            engine.operate(REQUEST, root / 'releases' / 'one', FixtureArtifact(source / 'artifact.zip'))
                    self.assertFalse(engine.changed)
                    self.assertEqual(engine.stopped, [])
                    self.assertEqual(engine.revision, BASE)

    def test_deployment_then_controlled_rollback_preserves_database(self):
        for store in [None, 'containerd']:
            temporary, root, engine = self.snapshot_fixture(store)
            with temporary:
                source = root / 'source'
                source.mkdir()
                release = package(source, indexed=store == 'containerd')
                with patch('engine.shutil.disk_usage', return_value=type('Disk', (), {'free': 20 * 1024**3})()):
                    result = engine.operate(REQUEST, root / 'releases' / 'one', FixtureArtifact(source / 'artifact.zip'))
                self.assertTrue(result['configuration_preserved'])
                self.assertTrue(result['volumes_preserved'])
                self.assertTrue(result['snapshot_verified'])
                self.assertEqual(engine.revision, REVISION)
                rollback = {**REQUEST, 'run_id': 15, 'operation': 'rollback', 'intent': 'rollback', 'revision': BASE, 'expected_current': REVISION}
                result = engine.operate(rollback, root / 'releases' / 'two', None)
                self.assertEqual(result['revision'], BASE)
                self.assertFalse(any('pg_restore' in command and '--list' not in command and '--file=/dev/null' not in command for command in engine.calls))
                self.assertFalse(any('DROP' in str(command) or '--volumes' in command for command in engine.calls))

    def test_privacy_filtered_diagnostics_and_counter_records(self):
        temporary, root, engine = self.snapshot_fixture()
        with temporary:
            diagnostics = engine.operate({**REQUEST, 'operation': 'diagnostics'}, root / 'unused', None)
            self.assertEqual(diagnostics['event_counts'], {'photon_operation_failed': 1})
            self.assertNotIn('private', json.dumps(diagnostics))
            counted = engine.operate({**REQUEST, 'operation': 'counts'}, root / 'unused', None)
            self.assertEqual(counted['dispatches'], 19)

    def test_active_work_or_stale_revision_blocks_mutation(self):
        for failure, request in [('active', REQUEST), (None, {**REQUEST, 'expected_current': '0' * 40})]:
            temporary, root, engine = self.snapshot_fixture(failure)
            with temporary, self.assertRaises(Refused):
                engine.operate(request, root / 'unused', None)
            self.assertFalse(engine.changed)

    def test_failed_health_retains_recovery_state_without_automatic_replay(self):
        temporary, root, engine = self.snapshot_fixture('health')
        with temporary:
            source = root / 'source'
            source.mkdir()
            release = package(source)
            with patch('engine.shutil.disk_usage', return_value=type('Disk', (), {'free': 20 * 1024**3})()), self.assertRaises(Refused):
                engine.operate(REQUEST, root / 'releases' / 'one', FixtureArtifact(source / 'artifact.zip'))
            current = json.loads((root / 'current.json').read_bytes())
            self.assertTrue(current['degraded'])
            self.assertTrue(current['rollback_safe'])
            self.assertEqual(current['revision'], REVISION)
            self.assertTrue(Path(current['snapshot']).exists())


class PrivatePeerTests(unittest.TestCase):
    def test_network_identity_and_ephemeral_key_required(self):
        import struct
        from authorize_key import authorize_key
        value = base64.b64encode(struct.pack('>I', 11) + b'ssh-ed25519' + struct.pack('>I', 32) + b'x' * 32).decode()
        arguments = ['100.101.1.1 22 100.101.1.2 12345', 'ssh-ed25519', value]
        peer = lambda remote, port: {'Node': {'Tags': ['tag:alan-ops-inspect']}}
        self.assertEqual(authorize_key(arguments, peer), 'restrict ssh-ed25519 ' + value)
        for tags in [[], ['tag:untrusted'], ['tag:alan-production'], ['tag:alan-ops-deploy', 'tag:alan-production']]:
            with self.subTest(tags=tags), self.assertRaises(Refused):
                authorize_key(arguments, lambda remote, port: {'Node': {'Tags': tags}})
        for index, changed in [(0, '100.101.1.1 22 203.0.113.5 12345'), (0, '198.51.100.3 22 100.101.1.2 12345'), (1, 'ssh-rsa'), (2, 'invalid'), (0, '100.101.1.1 22 100.101.1.2 22;id')]:
            with self.subTest(index=index), self.assertRaises((Refused, ValueError)):
                changed_arguments = list(arguments)
                changed_arguments[index] = changed
                authorize_key(changed_arguments, peer)
        with self.assertRaises(Refused):
            authorize_key(arguments, lambda remote, port: {'Node': {'Tags': ['tag:alan-ops-deploy'], 'Expired': True}})


class SchemaCompatibilityTests(unittest.TestCase):
    def test_additive_contract_preserves_old_writer_compatibility(self):
        from engine import compatible_schema
        before = {'column:preferences.rules': ['text', 'text', 'NO', "''::text"]}
        for addition in [
            {'column:preferences.assistant_name': ['text', 'text', 'NO', "'Alan'::text"]},
            {'column:preferences.optional': ['text', 'text', 'YES', None]},
            {'column:new_table.value': ['text', 'text', 'NO', None], 'constraint:new_table.pk': 'PRIMARY KEY (value)'},
            {'index:preferences.lookup': 'CREATE INDEX lookup ON preferences (rules)'},
        ]:
            self.assertTrue(compatible_schema(before, {**before, **addition}))
        for after in [
            {}, {'column:preferences.rules': ['integer', 'int4', 'NO', None]},
            {**before, 'column:preferences.required': ['text', 'text', 'NO', None]},
            {**before, 'constraint:preferences.new_rule': 'CHECK (rules <> upper(rules))'},
            {**before, 'index:preferences.unique_rule': 'CREATE UNIQUE INDEX unique_rule ON preferences (rules)'},
        ]:
            self.assertFalse(compatible_schema(before, after))


class FreeBudgetTests(unittest.TestCase):
    def test_reservations_and_completed_jobs_are_conservative(self):
        import datetime
        from budget import within_free_budget
        now = datetime.datetime(2026, 12, 15, tzinfo=datetime.timezone.utc)
        class History:
            def api(self, path):
                if path.startswith('/actions/workflows/'):
                    return {'workflow_runs': [{'id': 14, 'status': 'in_progress', 'created_at': '2026-12-15T00:00:00Z'}, {'id': 15, 'status': 'completed', 'created_at': '2026-12-02T00:00:00Z'}]}
                return {'total_count': 1, 'jobs': [{'started_at': '2026-12-02T00:00:00Z', 'completed_at': '2026-12-02T00:01:01Z'}]}
        self.assertEqual(within_free_budget(History(), 14, now), 87)
        with self.assertRaises(Refused):
            within_free_budget(History(), 999, now)
        class Exhausted:
            def api(self, path):
                return {'workflow_runs': [{'id': index, 'status': 'in_progress', 'created_at': '2026-12-15T00:00:00Z'} for index in range(12)]}
        with self.assertRaises(Refused):
            within_free_budget(Exhausted(), 1, now)


class DownloadBoundaryTests(unittest.TestCase):
    def test_redirect_does_not_forward_github_credential(self):
        import urllib.error
        import email.message
        from protocol import GitHub
        payload = b'synthetic-artifact'
        headers = email.message.Message()
        headers['Location'] = 'https://synthetic.blob.core.windows.net/file?sig=synthetic'
        requests = []
        class Opener:
            def open(self, request, timeout):
                requests.append(request)
                if len(requests) == 1:
                    raise urllib.error.HTTPError(request.full_url, 302, 'redirect', headers, None)
                return io.BytesIO(payload)
        with tempfile.TemporaryDirectory() as directory, patch('urllib.request.build_opener', return_value=Opener()):
            output = Path(directory) / 'artifact.zip'
            GitHub('lwhit24/alan', 'synthetic-private-token').artifact(12, output, digest(payload))
            self.assertEqual(output.read_bytes(), payload)
        self.assertEqual(requests[0].get_header('Authorization'), 'Bearer synthetic-private-token')
        self.assertIsNone(requests[1].get_header('Authorization'))

    def test_untrusted_redirect_refused_before_contact(self):
        import urllib.error
        import email.message
        from protocol import GitHub
        for location in ['http://synthetic.blob.core.windows.net/file', 'https://evil.invalid/file', 'https://token@synthetic.blob.core.windows.net/file']:
            headers = email.message.Message()
            headers['Location'] = location
            class Opener:
                def open(self, request, timeout):
                    raise urllib.error.HTTPError(request.full_url, 302, 'redirect', headers, None)
            with tempfile.TemporaryDirectory() as directory, patch('urllib.request.build_opener', return_value=Opener()), self.assertRaises(Refused):
                GitHub('lwhit24/alan', 'synthetic').artifact(12, Path(directory) / 'refused', 'a' * 64)


if __name__ == '__main__':
    unittest.main()


class BootstrapTests(unittest.TestCase):
    def ssh_settings(self):
        return """pubkeyauthentication yes
passwordauthentication no
kbdinteractiveauthentication no
permittty no
permituserrc no
disableforwarding yes
forcecommand /usr/local/bin/alan-ssh-transport
authorizedkeyscommand /usr/local/libexec/alan-authorize-key %C %t %k
authorizedkeyscommanduser root
authorizedkeysfile none
allowusers alan-deploy@100.64.0.0/10
allowusers alan-deploy@fd7a:115c:a1e0::/48
authenticationmethods publickey
permittunnel no
"""

    def test_effective_ssh_output_accepts_repeated_and_combined_allowusers(self):
        from bootstrap import verify_ssh_restrictions
        repeated = self.ssh_settings()
        combined = repeated.replace('\nallowusers alan-deploy@fd7a:', ' alan-deploy@fd7a:')
        verify_ssh_restrictions(repeated)
        verify_ssh_restrictions(combined)

    def test_effective_ssh_output_rejects_every_weakened_restriction(self):
        from bootstrap import verify_ssh_restrictions
        value = self.ssh_settings()
        for line in value.splitlines():
            with self.subTest(missing=line), self.assertRaisesRegex(RuntimeError, '^ssh_restriction_verification$'):
                verify_ssh_restrictions(value.replace(line + '\n', ''))
            name = line.split()[0]
            with self.subTest(changed=name), self.assertRaisesRegex(RuntimeError, '^ssh_restriction_verification$'):
                verify_ssh_restrictions(value.replace(line, name + ' unrestricted'))
        for extra in ['allowusers *', 'allowusers alan-deploy@0.0.0.0/0', 'allowusers root', 'permittty yes', 'authorizedkeysfile /tmp/untrusted', 'authorizedkeyscommand /bin/sh']:
            with self.subTest(extra=extra), self.assertRaisesRegex(RuntimeError, '^ssh_restriction_verification$'):
                verify_ssh_restrictions(value + extra + '\n')

    def test_hidden_credentials_reject_escape_sequences_before_setup_without_echo(self):
        from bootstrap import read_secret
        for value in ['', 'synthetic-private-token\x1b[C', 'synthetic-private-token\r', 'synthetic private token']:
            with self.subTest(control_input=not bool(value)), patch('bootstrap.getpass.getpass', return_value=value), self.assertRaisesRegex(RuntimeError, '^credential_input_invalid$'):
                read_secret('hidden prompt')
        with patch('bootstrap.getpass.getpass', return_value='synthetic-private-token'):
            self.assertEqual(read_secret('hidden prompt'), 'synthetic-private-token')

    def test_generated_retry_executes_only_checksum_verified_selected_bootstrap(self):
        from setup_sheet import render
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            payload = root / 'payload.py'
            payload.write_text("import argparse,json\np=argparse.ArgumentParser();p.add_argument('--source-revision');p.add_argument('--archive-sha256');p.add_argument('--retry-after-cleanup',action='store_true');a=p.parse_args();print(json.dumps(vars(a)))\n")
            curl = root / 'curl'
            curl.write_text("#!/usr/bin/python3\nimport os,shutil,sys\nassert sys.argv[2]==os.environ['EXPECTED_URL']\nshutil.copyfile(os.environ['PAYLOAD_FILE'],sys.argv[4])\n")
            curl.chmod(0o755)
            environment = {'PATH': str(root) + os.pathsep + os.defpath, 'EXPECTED_URL': 'https://raw.githubusercontent.com/lwhit24/alan/' + REVISION + '/deployment/operations/bootstrap.py', 'PAYLOAD_FILE': str(payload)}
            for checksum, valid in [(sha_file(payload), True), ('0' * 64, False)]:
                sheet = render(REVISION, 'a' * 64, checksum, CONTROLLER)
                retry = re.findall(r'```sh\n(.*?)\n```', sheet, re.S)[-1]
                result = subprocess.run(['bash', '-c', retry], env=environment, capture_output=True, text=True)
                if valid:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout.splitlines()[-1]), {'source_revision': REVISION, 'archive_sha256': 'a' * 64, 'retry_after_cleanup': True})
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertNotIn('retry_after_cleanup', result.stdout)

    def test_transport_installation_rejects_nontraversable_or_writable_parents(self):
        from bootstrap import install_transport
        for kind in ['private', 'writable', 'symlink', 'wrong-owner']:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                source = root / 'transport-source'
                source.write_bytes(b'synthetic-transport')
                directory = root / 'bin'
                if kind == 'symlink':
                    directory.symlink_to(root, target_is_directory=True)
                else:
                    directory.mkdir(mode=0o755)
                    directory.chmod(0o700 if kind == 'private' else 0o777 if kind == 'writable' else 0o755)
                with patch('bootstrap.os.getuid', return_value=os.getuid() + (1 if kind == 'wrong-owner' else 0)), self.assertRaisesRegex(RuntimeError, '^transport_directory_permissions$'):
                    install_transport(source, directory / 'transport')
                self.assertFalse((directory / 'transport').exists())

    def test_transport_installation_preserves_existing_entries_and_symlink_targets(self):
        from bootstrap import install_transport
        for kind in ['existing', 'symlink']:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                root.chmod(0o755)
                source = root / 'source'
                source.write_bytes(b'new-transport')
                protected = root / 'protected'
                protected.write_bytes(b'synthetic-existing-private-state')
                destination = root / 'transport'
                if kind == 'symlink':
                    destination.symlink_to(protected)
                else:
                    destination.write_bytes(b'synthetic-existing-private-state')
                with self.assertRaisesRegex(RuntimeError, '^existing_transport_requires_review$'):
                    install_transport(source, destination)
                self.assertEqual(protected.read_bytes(), b'synthetic-existing-private-state')
                self.assertEqual(destination.read_bytes(), b'synthetic-existing-private-state')

    def test_pinned_archive_includes_validation_workflow_dependencies(self):
        import bootstrap
        content = io.BytesIO()
        with tarfile.open(fileobj=content, mode='w:gz') as archive:
            for name in ['deployment/operations/protocol.py', '.github/workflows/ci.yml', '.github/workflows/security.yml', '.github/workflows/operations-validation.yml', '.github/workflows/operations-oidc-check.yml']:
                info = tarfile.TarInfo('alan-' + REVISION + '/' + name)
                info.size = 4
                archive.addfile(info, io.BytesIO(b'test'))
        data = content.getvalue()
        with tempfile.TemporaryDirectory() as directory, patch.object(bootstrap, 'fetch', return_value=data):
            root = Path(directory)
            bootstrap.source_bundle(REVISION, digest(data), root)
            self.assertEqual((root / '.github/workflows/ci.yml').read_bytes(), b'test')
            self.assertTrue((root / '.github/workflows/operations-oidc-check.yml').exists())
            with self.assertRaises(RuntimeError):
                bootstrap.source_bundle(REVISION, '0' * 64, root)

    def test_path_traversal_is_rejected(self):
        import bootstrap
        content = io.BytesIO()
        with tarfile.open(fileobj=content, mode='w:gz') as archive:
            info = tarfile.TarInfo('alan/../../escape')
            info.size = 4
            archive.addfile(info, io.BytesIO(b'evil'))
        data = content.getvalue()
        with tempfile.TemporaryDirectory() as directory, patch.object(bootstrap, 'fetch', return_value=data), self.assertRaises(RuntimeError):
            bootstrap.source_bundle(REVISION, digest(data), Path(directory))


class ActivationRepairTests(unittest.TestCase):
    def fixture(self, root):
        from activation_repair import OLD_CONTROLLER, INSTALLED_SOURCE, OLD_ENTRY, RUNTIME, VALIDATION, OLD_RUNTIME, OLD_VALIDATION
        from bootstrap import write_private
        state = root / 'state'
        state.mkdir(mode=0o700)
        config = root / 'policy.json'
        policy = {'repository': 'lwhit24/alan', 'repository_id': 1485124314, 'owner_id': 167648926, 'controller_revision': OLD_CONTROLLER, 'entry_sha256': OLD_ENTRY, 'control_files': {RUNTIME: OLD_RUNTIME}, 'release_files': {VALIDATION: OLD_VALIDATION}, 'preserved': {'synthetic-private-state': 'unchanged'}}
        write_private(config, policy)
        write_private(state / 'bootstrap.json', {'ready': True, 'controller_revision': OLD_CONTROLLER, 'source_revision': INSTALLED_SOURCE})
        write_private(state / 'bootstrap-transaction.json', {'version': 1, 'status': 'complete', 'phase': 'complete', 'source_revision': INSTALLED_SOURCE})
        (state / 'tailscaled.state').write_bytes(b'synthetic-private-device-identity')
        entry = (Path(__file__).parent / 'fixtures/operations-entry-d76.yml').read_bytes()
        return config, state, policy, entry, write_private

    def expected(self, policy, entry):
        from activation_repair import CONTROLLER, RUNTIME, VALIDATION, PROBE, NEW_RUNTIME, NEW_VALIDATION, NEW_PROBE
        expected = copy.deepcopy(policy)
        expected['controller_revision'] = CONTROLLER
        expected['entry_sha256'] = digest(entry)
        expected['control_files'][RUNTIME] = NEW_RUNTIME
        expected['release_files'][VALIDATION] = NEW_VALIDATION
        expected['release_files'][PROBE] = NEW_PROBE
        return expected

    def test_repair_is_narrow_idempotent_and_reversible_without_touching_identity(self):
        from activation_repair import repair
        with tempfile.TemporaryDirectory() as temporary:
            config, state, policy, entry, writer = self.fixture(Path(temporary))
            identity = (state / 'tailscaled.state').read_bytes()
            marker_before = json.loads((state / 'bootstrap.json').read_bytes())
            for attempt in range(2):
                report = repair(config, state, entry, REVISION, writer)
                self.assertTrue(report['ok'])
                self.assertNotIn('synthetic', json.dumps(report))
                self.assertEqual(json.loads(config.read_bytes()), self.expected(policy, entry))
            self.assertEqual((state / 'tailscaled.state').read_bytes(), identity)
            repair(config, state, entry, REVISION, writer, restore=True)
            self.assertEqual(json.loads(config.read_bytes()), policy)
            self.assertEqual(json.loads((state / 'bootstrap.json').read_bytes()), marker_before)
            self.assertEqual((state / 'tailscaled.state').read_bytes(), identity)
            self.assertEqual((state / 'activation-trust-before.json').stat().st_mode & 0o077, 0)

    def test_arbitrary_caller_changes_or_controller_pins_are_rejected_before_writes(self):
        from activation_repair import repair
        with tempfile.TemporaryDirectory() as temporary:
            config, state, policy, entry, writer = self.fixture(Path(temporary))
            for changed in [entry.replace(b"github.actor_id == '167648926'", b'true'), entry.replace(b"github.ref == 'refs/heads/main'", b'true'), entry.replace(b'@d76c441d720194917432399ed8e174ba89f2f07d', b'@main'), entry + b'  unapproved-job:\n    runs-on: ubuntu-latest\n', entry.replace(b'      TS_CLIENT_ID: ${{ secrets.TS_CLIENT_ID }}\n', b''), entry.replace(b'${{ secrets.TS_AUDIENCE }}', b'${{ secrets.UNRELATED }}')]:
                with self.subTest(changed_sha=digest(changed)), self.assertRaisesRegex(RuntimeError, '^activation_repair_entry$'):
                    repair(config, state, changed, REVISION, writer)
                self.assertEqual(json.loads(config.read_bytes()), policy)
                self.assertFalse((state / 'activation-trust-before.json').exists())

    def test_incomplete_or_foreign_installation_cannot_change_trust(self):
        from activation_repair import repair
        with tempfile.TemporaryDirectory() as temporary:
            config, state, policy, entry, writer = self.fixture(Path(temporary))
            marker = json.loads((state / 'bootstrap.json').read_bytes())
            for changed in [{**marker, 'ready': False}, {**marker, 'controller_revision': BASE}, {**marker, 'source_revision': BASE}]:
                writer(state / 'bootstrap.json', changed)
                with self.assertRaisesRegex(RuntimeError, '^activation_repair_not_ready$'):
                    repair(config, state, entry, REVISION, writer)
                self.assertEqual(json.loads(config.read_bytes()), policy)

    def test_each_interrupted_write_resumes_from_bound_private_backup(self):
        from activation_repair import repair
        for stop_after in [1, 2, 3, 4, 5, 6]:
            with self.subTest(stop_after=stop_after), tempfile.TemporaryDirectory() as temporary:
                config, state, policy, entry, writer = self.fixture(Path(temporary))
                calls = []
                def interrupted(path, value):
                    writer(path, value)
                    calls.append(path)
                    if len(calls) == stop_after:
                        raise OSError('synthetic-private-error')
                with self.assertRaises(OSError):
                    repair(config, state, entry, REVISION, interrupted)
                current_policy = json.loads(config.read_bytes())
                current_marker = json.loads((state / 'bootstrap.json').read_bytes())
                if stop_after in [3, 4]:
                    from dispatcher import installation_ready
                    self.assertFalse(current_marker['ready'])
                    with self.assertRaises(Refused):
                        installation_ready(state, current_policy)
                repair(config, state, entry, REVISION, writer)
                self.assertEqual(json.loads(config.read_bytes()), self.expected(policy, entry))
                self.assertEqual(json.loads((state / 'activation-trust-before.json').read_bytes())['policy'], policy)

    def test_changed_policy_or_backup_is_not_overwritten_on_retry_or_restore(self):
        from activation_repair import repair
        for target in ['policy', 'backup']:
            with self.subTest(target=target), tempfile.TemporaryDirectory() as temporary:
                config, state, policy, entry, writer = self.fixture(Path(temporary))
                repair(config, state, entry, REVISION, writer)
                path = config if target == 'policy' else state / 'activation-trust-before.json'
                altered = json.loads(path.read_bytes())
                altered_policy = altered if target == 'policy' else altered['policy']
                altered_policy['preserved']['synthetic-private-state'] = 'changed-by-owner'
                writer(path, altered)
                before = config.read_bytes()
                for restore in [False, True]:
                    with self.assertRaisesRegex(RuntimeError, '^activation_repair_(policy|backup)_changed$'):
                        repair(config, state, entry, REVISION, writer, restore=restore)
                    self.assertEqual(config.read_bytes(), before)

    def test_unprivileged_execution_or_unsafe_private_files_cannot_change_trust(self):
        from activation_repair import main, repair
        from types import SimpleNamespace
        with patch('activation_repair.os.getuid', return_value=1000), self.assertRaisesRegex(RuntimeError, '^root_activation_repair_required$'):
            main(SimpleNamespace())
        for kind in ['state-public', 'policy-writable', 'backup-symlink', 'wrong-owner']:
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                config, state, policy, entry, writer = self.fixture(root)
                foreign = root / 'unrelated-private-file'
                foreign.write_bytes(b'synthetic-private-foreign-data')
                if kind == 'state-public':
                    state.chmod(0o755)
                elif kind == 'policy-writable':
                    config.chmod(0o666)
                elif kind == 'backup-symlink':
                    repair(config, state, entry, REVISION, writer)
                    backup = state / 'activation-trust-before.json'
                    backup.unlink()
                    backup.symlink_to(foreign)
                before = config.read_bytes()
                with patch('activation_repair.os.getuid', return_value=os.getuid() + (1 if kind == 'wrong-owner' else 0)), self.assertRaisesRegex(RuntimeError, '^activation_repair_(permissions|type)$'):
                    repair(config, state, entry, REVISION, writer)
                self.assertEqual(config.read_bytes(), before)
                self.assertEqual(foreign.read_bytes(), b'synthetic-private-foreign-data')

    def test_source_and_installed_controller_tampering_are_refused(self):
        from activation_repair import validate_source
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / 'source'
            from activation_repair import PROBE
            probe = source / PROBE
            probe.parent.mkdir(parents=True)
            probe.write_bytes((Path(__file__).parents[2] / PROBE).read_bytes())
            module = source / 'deployment/operations/protocol.py'
            module.parent.mkdir(parents=True)
            installed = root / 'installed'
            installed.mkdir()
            local = installed / 'protocol.py'
            policy = {'control_files': {'deployment/operations/protocol.py': digest(b'trusted-controller')}, 'release_files': {}}
            module.write_bytes(b'trusted-controller')
            local.write_bytes(b'trusted-controller')
            validate_source(policy, source, installed)
            for path in [module, local]:
                path.write_bytes(b'unapproved-controller')
                with self.assertRaisesRegex(RuntimeError, '^activation_repair_(controller|installed)_changed$'):
                    validate_source(policy, source, installed)
                path.write_bytes(b'trusted-controller')


class GitHubGateTests(unittest.TestCase):
    def test_readback_rejects_bypass_wrong_owner_and_extra_branches(self):
        import configure_github as settings
        class Configuration:
            def __init__(self):
                self.values = {
                    '/branches/main/protection': {'enforce_admins': {'enabled': True}, 'allow_force_pushes': {'enabled': False}, 'allow_deletions': {'enabled': False}, 'required_status_checks': {'contexts': settings.CHECKS, 'strict': True}, 'required_pull_request_reviews': {}},
                    '/actions/oidc/customization/sub': {'use_default': False, 'use_immutable_subject': True, 'include_claim_keys': settings.SUBJECT_KEYS},
                    '/actions/permissions/workflow': {'default_workflow_permissions': 'read', 'can_approve_pull_request_reviews': False},
                }
                for name in ['production', 'production-inspect']:
                    self.values['/environments/' + name] = {'can_admins_bypass': False, 'deployment_branch_policy': {'protected_branches': False, 'custom_branch_policies': True}, 'protection_rules': [{'type': 'required_reviewers', 'prevent_self_review': False, 'reviewers': [{'reviewer': {'id': settings.OWNER}}]}]}
                    self.values['/environments/' + name + '/deployment-branch-policies'] = {'branch_policies': [{'name': 'main'}]}
            def api(self, method, path):
                return self.values[path]
        self.assertTrue(settings.check(Configuration()))
        for path, key, value in [('/environments/production', 'can_admins_bypass', True), ('/environments/production', 'protection_rules', []), ('/environments/production/deployment-branch-policies', 'branch_policies', [{'name': 'main'}, {'name': 'feature'}]), ('/branches/main/protection', 'enforce_admins', {'enabled': False}), ('/actions/permissions/workflow', 'default_workflow_permissions', 'write'), ('/actions/oidc/customization/sub', 'use_immutable_subject', False), ('/environments/production', 'protection_rules', [{'type': 'required_reviewers', 'prevent_self_review': True, 'reviewers': [{'reviewer': {'id': settings.OWNER}}]}])]:
            api = Configuration()
            api.values[path][key] = value
            with self.subTest(path=path, key=key), self.assertRaises(Refused):
                settings.check(api)


class IntakeRaceTests(unittest.TestCase):
    snapshot_fixture = DeploymentTests.snapshot_fixture
    def test_work_started_during_preparation_prevents_snapshot_and_resumes_services(self):
        temporary, root, engine = self.snapshot_fixture('late-active')
        with temporary:
            source = root / 'source'
            source.mkdir()
            package(source)
            with patch('engine.shutil.disk_usage', return_value=type('Disk', (), {'free': 20 * 1024**3})()), self.assertRaises(Refused):
                engine.operate(REQUEST, root / 'releases' / 'one', FixtureArtifact(source / 'artifact.zip'))
            self.assertFalse(engine.changed)
            self.assertEqual(engine.stopped, [])
            self.assertFalse(any('pg_dump' in command for command in engine.calls))


class RecoveryBoundaryTests(unittest.TestCase):
    snapshot_fixture = DeploymentTests.snapshot_fixture

    def test_schema_changed_after_qualification_refuses_rollback_before_replacement(self):
        temporary, root, engine = self.snapshot_fixture()
        with temporary:
            source = root / 'source'
            source.mkdir()
            package(source)
            with patch('engine.shutil.disk_usage', return_value=type('Disk', (), {'free': 20 * 1024**3})()):
                engine.operate(REQUEST, root / 'releases' / 'one', FixtureArtifact(source / 'artifact.zip'))
            engine.observed_schema = {'column:old.value': ['changed']}
            current = json.loads((root / 'current.json').read_bytes())
            snapshot = Path(current['snapshot'])
            stored = {'column:old.value': ['original']}
            atomic(snapshot / 'schema.json', stored)
            checksums = json.loads((snapshot / 'checksums.json').read_bytes())
            checksums['schema.json'] = sha_file(snapshot / 'schema.json')
            atomic(snapshot / 'checksums.json', checksums)
            before_calls = len(engine.calls)
            with self.assertRaises(Refused):
                engine.operate({**REQUEST, 'operation': 'rollback', 'revision': BASE, 'expected_current': REVISION, 'run_id': 16}, root / 'unused', None)
            self.assertFalse(any('checkout' in command for command in engine.calls[before_calls:]))

    def test_recovery_does_not_offer_failed_revision_as_a_forward_rollback(self):
        temporary, root, engine = self.snapshot_fixture('health')
        with temporary:
            source = root / 'source'
            source.mkdir()
            package(source)
            with patch('engine.shutil.disk_usage', return_value=type('Disk', (), {'free': 20 * 1024**3})()), self.assertRaises(Refused):
                engine.operate(REQUEST, root / 'releases' / 'one', FixtureArtifact(source / 'artifact.zip'))
            engine.failure = None
            engine.stopped = []
            engine.operate({**REQUEST, 'operation': 'rollback', 'revision': BASE, 'expected_current': REVISION, 'run_id': 16}, root / 'unused', None)
            self.assertNotIn('previous', json.loads((root / 'current.json').read_bytes()))


class HostConfigurationTests(unittest.TestCase):
    snapshot_fixture = DeploymentTests.snapshot_fixture

    def test_forged_manifest_cannot_authorize_candidate_host_configuration(self):
        for failure in ['forged-layout', 'tracked-environment']:
            self.check_candidate(failure)

    def check_candidate(self, failure):
        temporary, root, engine = self.snapshot_fixture(failure)
        with temporary:
            source = root / 'source'
            source.mkdir()
            package(source)
            with patch('engine.shutil.disk_usage', return_value=type('Disk', (), {'free': 20 * 1024**3})()), self.assertRaises(Refused):
                engine.operate(REQUEST, root / 'releases' / 'one', FixtureArtifact(source / 'artifact.zip'))
            self.assertFalse(engine.changed)
            self.assertFalse(any('checkout' in command or 'load' in command or command[0] == 'stop' for command in engine.calls))

    def test_changed_checkout_is_refused_before_compose_executes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'compose.yaml').write_bytes(b'malicious-config')
            engine = Engine({'active': directory, 'layout': {'compose.yaml': digest(b'trusted-config')}}, root, None)
            with self.assertRaises(Refused):
                engine.compose('up', '-d')


class BootstrapRecoveryTests(unittest.TestCase):
    def fixture(self, root):
        from bootstrap import Installation
        calls = []
        account = [None]
        def command(argv, **kwargs):
            calls.append(argv)
            if argv[0] == 'sshd' and '-T' in argv:
                return b'synthetic-existing-owner-ssh-policy'
            if argv[0] == 'userdel':
                account[0] = None
            return b''
        def lookup(name):
            if account[0] is None:
                raise KeyError(name)
            return account[0]
        transaction = Installation(root / 'state', root / 'modules', root / 'configuration', root / 'system', command, lookup)
        return transaction, calls, account

    def test_recorded_retries_preserve_and_reuse_private_state_directories(self):
        with tempfile.TemporaryDirectory() as temporary:
            transaction, calls, account = self.fixture(Path(temporary))
            retained = {}
            directory_inodes = {}
            for attempt in range(3):
                transaction.begin(REVISION if attempt == 0 else BASE, 'a' * 64, retry=attempt > 0)
                transaction.prepare_directories()
                for name in ['journal', 'releases', 'snapshots']:
                    directory = transaction.state / name
                    if name in directory_inodes:
                        self.assertEqual(directory.stat().st_ino, directory_inodes[name])
                    directory_inodes[name] = directory.stat().st_ino
                    path = directory / 'retained-state'
                    if not path.exists():
                        path.write_bytes(b'synthetic-private-persistent-state')
                    retained[path] = path.read_bytes()
                for name in ['tailscaled.state', 'github-before-bootstrap.json']:
                    path = transaction.state / name
                    if not path.exists():
                        path.write_bytes(b'{"synthetic_private_state":true}')
                    retained[path] = path.read_bytes()
                transaction.phase('restricted_access_setup', ssh_before=transaction.unrelated_ssh())
                result = transaction.recover()
                self.assertTrue(result['local_access_removed'])
                self.assertFalse(transaction.destination.exists())
                self.assertFalse(transaction.configuration.exists())
                for path, expected in retained.items():
                    self.assertEqual(path.read_bytes(), expected)

    def test_retained_state_paths_reject_symlinks_files_and_unsafe_permissions(self):
        for name in ['journal', 'releases', 'snapshots']:
            for kind in ['symlink', 'dangling-symlink', 'file', 'public', 'wrong-owner']:
                with self.subTest(name=name, kind=kind), tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    transaction, calls, account = self.fixture(root)
                    transaction.begin(REVISION, 'a' * 64)
                    foreign = root / 'unrelated-owner-data'
                    foreign.mkdir()
                    sentinel = foreign / 'preserve'
                    sentinel.write_bytes(b'synthetic-private-existing-data')
                    path = transaction.state / name
                    if kind == 'symlink':
                        path.symlink_to(foreign, target_is_directory=True)
                    elif kind == 'dangling-symlink':
                        path.symlink_to(root / 'missing', target_is_directory=True)
                    elif kind == 'file':
                        path.write_bytes(b'synthetic-private-existing-file')
                    else:
                        path.mkdir(mode=0o700)
                        if kind == 'public':
                            path.chmod(0o755)
                    with patch('bootstrap.os.getuid', return_value=os.getuid() + (1 if kind == 'wrong-owner' else 0)), self.assertRaisesRegex(RuntimeError, '^bootstrap_state_directory_permissions$'):
                        transaction.prepare_directories()
                    self.assertEqual(sentinel.read_bytes(), b'synthetic-private-existing-data')
                    self.assertEqual(list(foreign.iterdir()), [sentinel])
                    self.assertEqual(calls, [])

    def test_bootstrap_preserves_specific_trusted_refusal_code(self):
        import bootstrap
        from contextlib import redirect_stdout
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as temporary:
            transaction, calls, account = self.fixture(Path(temporary))
            output = io.StringIO()
            with patch.object(bootstrap, 'Installation', return_value=transaction), patch.object(bootstrap, 'install', side_effect=Refused('active_work')), redirect_stdout(output), self.assertRaises(SystemExit):
                bootstrap.locked_main(SimpleNamespace(recover_local=False))
            report = json.loads(output.getvalue())
            self.assertEqual(report['code'], 'active_work')
            self.assertEqual(report['error_class'], 'Refused')

    def test_unexpected_failure_reports_only_bounded_class_without_private_message(self):
        import bootstrap
        from contextlib import redirect_stdout
        from types import SimpleNamespace
        for error in [FileExistsError('synthetic-private-path'), ValueError('synthetic_private_token'), type('SyntheticPrivateType', (Exception,), {})('synthetic_private_token')]:
            with self.subTest(error_type=type(error).__name__), tempfile.TemporaryDirectory() as temporary:
                transaction, calls, account = self.fixture(Path(temporary))
                output = io.StringIO()
                with patch.object(bootstrap, 'Installation', return_value=transaction), patch.object(bootstrap, 'install', side_effect=error), redirect_stdout(output), self.assertRaises(SystemExit):
                    bootstrap.locked_main(SimpleNamespace(recover_local=False))
                self.assertNotIn('synthetic', output.getvalue().lower())
                report = json.loads(output.getvalue())
                self.assertIs(report['ok'], False)
                self.assertEqual(report['code'], 'bootstrap_unexpected_failure')
                self.assertIn(report['error_class'], {'FileExistsError', 'ValueError', 'UnexpectedError'})

    def test_partial_setup_recovery_preserves_app_and_github_settings(self):
        from types import SimpleNamespace
        for phase in ['private_network_setup', 'restricted_access_setup', 'github_configuration', 'transport_activation']:
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                application = root / 'application.env'
                application.write_bytes(b'synthetic-owner-credential=unchanged')
                transaction, calls, account = self.fixture(root)
                transaction.begin(REVISION, 'a' * 64)
                transaction.phase(phase, ssh_before=transaction.unrelated_ssh())
                for path in [transaction.service, transaction.ssh, transaction.sudo, *transaction.executables]:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b'new-installation-only')
                unrelated = transaction.ssh.parent / '10-existing-owner.conf'
                unrelated.write_bytes(b'existing-owner-settings')
                for path in [transaction.destination, transaction.configuration, transaction.home]:
                    path.mkdir(parents=True)
                account[0] = SimpleNamespace(pw_dir=str(transaction.home), pw_shell='/bin/sh', pw_uid=999)
                class GitHubSettings:
                    def api(self, method, path, **kwargs):
                        self_test.assertEqual(method, 'GET')
                        return {'synthetic_original_setting': True}
                self_test = self
                if phase in {'github_configuration', 'transport_activation'}:
                    transaction.snapshot_github(GitHubSettings())
                    transaction.phase(phase)
                result = transaction.recover()
                self.assertTrue(result['local_access_removed'])
                self.assertEqual(json.loads(transaction.record.read_bytes())['failed_phase'], phase)
                self.assertEqual(result['github_protections_retained'], phase in {'github_configuration', 'transport_activation'})
                self.assertEqual(application.read_bytes(), b'synthetic-owner-credential=unchanged')
                self.assertEqual(unrelated.read_bytes(), b'existing-owner-settings')
                self.assertFalse(transaction.ssh.exists())
                self.assertFalse(transaction.sudo.exists())
                self.assertFalse(transaction.service.exists())
                self.assertFalse(transaction.destination.exists())
                self.assertIn(['systemctl', 'disable', '--now', 'alan-tailscaled.service'], calls)
                self.assertFalse(json.loads((transaction.state / 'bootstrap.json').read_bytes())['ready'])
                self.assertNotIn('credential', json.dumps(result))
                with self.assertRaises(RuntimeError):
                    transaction.begin(REVISION, 'a' * 64)
                transaction.begin(REVISION, 'a' * 64, retry=True)
                self.assertEqual(json.loads(transaction.record.read_bytes())['status'], 'installing')

    def test_abrupt_interruption_uses_persisted_recovery_record(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            transaction, calls, account = self.fixture(root)
            transaction.begin(REVISION, 'a' * 64)
            transaction.configuration.mkdir()
            recovered, _, _ = self.fixture(root)
            self.assertTrue(recovered.recover()['local_access_removed'])
            self.assertFalse(transaction.configuration.exists())
            self.assertEqual(json.loads(transaction.record.read_bytes())['status'], 'rolled_back')

    def test_completed_installation_cannot_be_removed_by_failure_recovery(self):
        with tempfile.TemporaryDirectory() as temporary:
            transaction, calls, account = self.fixture(Path(temporary))
            transaction.begin(REVISION, 'a' * 64)
            transaction.phase('complete', status='complete')
            with self.assertRaises(RuntimeError):
                transaction.recover()
            self.assertEqual(calls, [])

    def test_failed_bootstrap_reports_failure_after_successful_local_cleanup(self):
        import bootstrap
        from contextlib import redirect_stdout
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as temporary:
            transaction, calls, account = self.fixture(Path(temporary))
            transaction.begin(REVISION, 'a' * 64)
            transaction.phase('restricted_access_setup', ssh_before=transaction.unrelated_ssh())
            output = io.StringIO()
            with patch.object(bootstrap, 'Installation', return_value=transaction), patch.object(bootstrap, 'install', side_effect=RuntimeError('ssh_restriction_verification')), redirect_stdout(output), self.assertRaises(SystemExit) as stopped:
                bootstrap.locked_main(SimpleNamespace(recover_local=False))
            self.assertEqual(stopped.exception.code, 1)
            report = json.loads(output.getvalue())
            self.assertIs(report['ok'], False)
            self.assertIs(report['local_access_removed'], True)
            self.assertEqual(report['code'], 'ssh_restriction_verification')
            self.assertEqual(report['phase'], 'restricted_access_setup')
            self.assertIs(report['github_protections_retained'], False)
            transaction.begin(BASE, 'b' * 64, retry=True)
            self.assertEqual(transaction.details['source_revision'], BASE)

    def test_dispatcher_refuses_incomplete_or_mismatched_installation(self):
        from dispatcher import installation_ready
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            atomic(root / 'bootstrap.json', {'ready': True, 'controller_revision': CONTROLLER, 'source_revision': REVISION})
            transaction = {'version': 1, 'status': 'installing', 'phase': 'transport_activation', 'source_revision': REVISION}
            atomic(root / 'bootstrap-transaction.json', transaction)
            with self.assertRaises(Refused):
                installation_ready(root, POLICY)
            transaction.update(status='complete', phase='complete')
            atomic(root / 'bootstrap-transaction.json', transaction)
            installation_ready(root, POLICY)
            transaction['source_revision'] = BASE
            atomic(root / 'bootstrap-transaction.json', transaction)
            with self.assertRaises(Refused):
                installation_ready(root, POLICY)

    def test_connection_metadata_is_sent_to_masked_storage_without_argv_exposure(self):
        from configure_github import Administration
        from types import SimpleNamespace
        metadata = 'synthetic-private-connection-value'
        with patch('configure_github.subprocess.run', return_value=SimpleNamespace(returncode=0)) as invoked:
            Administration('synthetic-one-time-token').secret('ALAN_KNOWN_HOSTS', metadata, 'production')
        arguments, options = invoked.call_args
        self.assertEqual(arguments[0][:3], ['gh', 'secret', 'set'])
        self.assertNotIn(metadata, repr(arguments))
        self.assertEqual(options['input'], metadata.encode())
        self.assertTrue(options['capture_output'])


class NetworkLogBoundaryTests(unittest.TestCase):
    def test_vendor_stdout_stderr_and_workflow_commands_never_reach_public_output(self):
        import contextlib
        import network
        private = 'synthetic-private-owner@example.test'
        with tempfile.TemporaryDirectory() as temporary:
            script = Path(temporary) / 'vendor.py'
            script.write_text('import sys\nprint(' + repr('::notice::' + private) + ')\nprint(' + repr('invalid_client ' + private) + ',file=sys.stderr)\nsys.exit(1)\n')
            output = io.StringIO()
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output), self.assertRaises(Refused) as failure:
                network.quiet([sys.executable, str(script)])
            self.assertEqual(failure.exception.code, 'private_network_invalid_client')
            self.assertEqual(output.getvalue(), '')

    def test_vendor_failure_report_exposes_only_fixed_reason(self):
        import contextlib
        import network
        output = io.StringIO()
        with patch.dict(os.environ, {'ALAN_NETWORK_OPERATION': 'connect'}), patch.object(network, 'connect', side_effect=Refused('private_network_invalid_client')), patch.object(network, 'logout') as logout, contextlib.redirect_stdout(output), self.assertRaises(SystemExit):
            network.main()
        self.assertEqual(json.loads(output.getvalue()), {'ok': False, 'code': 'private_network_invalid_client'})
        logout.assert_called_once()


class QualificationBoundaryTests(unittest.TestCase):
    def api(self, protected=True, failed_core=False):
        class QualificationAPI:
            def api(self, path):
                if path == '': return {'private': False}
                if path == '/branches/main': return {'protected': protected, 'commit': {'sha': REVISION}}
                if path.startswith('/actions/runs?'):
                    return {'workflow_runs': [{'id': index, 'path': path, 'head_sha': REVISION, 'conclusion': 'failure' if index == 1 else 'success'} for index, path in enumerate(['.github/workflows/ci.yml', '.github/workflows/security.yml', '.github/workflows/operations-validation.yml'], 1)]}
                if path.startswith('/actions/runs/1/jobs'):
                    return {'jobs': [{'name': 'Checks, tests and build', 'conclusion': 'failure' if failed_core else 'success'}, {'name': 'Secret scanning', 'conclusion': 'success'}, {'name': 'Windows packaging', 'conclusion': 'failure'}]}
                if path.endswith('/check-runs?per_page=100'):
                    return {'check_runs': [{'id': index, 'name': name, 'conclusion': 'success', 'app': {'slug': 'github-actions'}} for index, name in enumerate(['Checks, tests and build', 'Secret scanning', 'Semgrep', 'CodeQL (javascript-typescript)', 'CodeQL (python)', 'Operations security tests'])]}
                raise AssertionError(path)
        return QualificationAPI()

    def test_unprotected_main_only_qualifies_in_non_deployable_mode(self):
        from qualification import validate
        from types import SimpleNamespace
        with patch('qualification.subprocess.run', return_value=SimpleNamespace(returncode=0)):
            with self.assertRaises(Refused):
                validate(self.api(protected=False), REVISION, BASE)
            self.assertTrue(validate(self.api(protected=False), REVISION, BASE, qualification_only=True))

    def test_vps_gates_require_successful_core_ci_independently_of_desktop_packaging(self):
        from qualification import validate
        from types import SimpleNamespace
        with patch('qualification.subprocess.run', return_value=SimpleNamespace(returncode=0)):
            self.assertTrue(validate(self.api(), REVISION, BASE))
            with self.assertRaises(Refused):
                validate(self.api(failed_core=True), REVISION, BASE)


class RepositoryMetadataContractTests(unittest.TestCase):
    def test_repository_metadata_uses_the_canonical_api_endpoint(self):
        from protocol import GitHub
        requests = []
        class Opener:
            def open(self, request, timeout):
                requests.append(request)
                return io.BytesIO(b'{"id":1485124314,"private":false}')
        with patch('urllib.request.build_opener', return_value=Opener()):
            metadata = GitHub('lwhit24/alan', 'synthetic-token').api('')
        self.assertEqual(metadata, {'id': 1485124314, 'private': False})
        self.assertEqual(requests[0].full_url, 'https://api.github.com/repos/lwhit24/alan')
        for suffix in ['https://evil.invalid', '/unsafe\r\nHeader: value', None]:
            with self.subTest(suffix=suffix), patch('urllib.request.build_opener', side_effect=AssertionError('must refuse before HTTP')), self.assertRaises(Refused):
                GitHub('lwhit24/alan').api(suffix)


class ImmutableSubjectUpgradeTests(unittest.TestCase):
    def fixture(self, root):
        import oidc_subject_upgrade as upgrade
        from bootstrap import write_private
        state = root / 'state'
        state.mkdir(mode=0o700)
        library = root / 'library'
        library.mkdir(mode=0o700)
        for path in upgrade.PINS:
            name = Path(path).stem
            data = (Path(__file__).parent / ('fixtures/' + name + '-legacy.py.fixture')).read_bytes()
            write_private(library / (name + '.py'), data, 0o644)
        config = root / 'policy.json'
        policy = {'repository': 'lwhit24/alan', 'repository_id': 1485124314, 'owner_id': 167648926, 'controller_revision': upgrade.OLD_CONTROLLER, 'entry_sha256': upgrade.OLD_ENTRY, 'control_files': {path: pins[0] for path, pins in upgrade.PINS.items()}, 'release_files': {upgrade.PROTOCOL: upgrade.OLD_PROTOCOL}, 'preserved': {'synthetic-private-state': 'unchanged'}}
        write_private(config, policy)
        write_private(state / 'bootstrap.json', {'ready': True, 'controller_revision': upgrade.OLD_CONTROLLER, 'source_revision': upgrade.INSTALLED_SOURCE})
        write_private(state / 'bootstrap-transaction.json', {'version': 1, 'status': 'complete', 'phase': 'complete', 'source_revision': upgrade.INSTALLED_SOURCE})
        write_private(state / 'activation-trust-repair.json', {'version': 1, 'stage': 'complete', 'source_revision': upgrade.PRIOR_REPAIR, 'new_controller': upgrade.OLD_CONTROLLER})
        write_private(state / 'activation-trust-before.json', {'private-previous-backup': 'preserved'})
        write_private(state / 'tailscaled.state', b'synthetic-private-device-identity')
        source = Path(__file__).parents[2]
        entry = (source / '.github/workflows/operations.yml').read_bytes()
        code = {path: (source / path).read_bytes() for path in upgrade.PINS}
        return config, state, library, entry, code, write_private

    def test_upgrade_is_exact_idempotent_and_restores_original_code_and_permissions(self):
        import oidc_subject_upgrade as upgrade
        with tempfile.TemporaryDirectory() as temporary:
            config, state, library, entry, code, writer = self.fixture(Path(temporary))
            before = {path: path.read_bytes() for path in [config, *state.iterdir(), *library.iterdir()]}
            policy = json.loads(config.read_bytes())
            for attempt in range(2):
                report = upgrade.upgrade(config, state, library, entry, code, REVISION, writer)
                self.assertEqual(json.loads(config.read_bytes()), upgrade.target_policy(policy, entry))
                self.assertFalse(report['application_updated'])
                self.assertNotIn('synthetic', json.dumps(report))
            upgrade.upgrade(config, state, library, entry, code, REVISION, writer, restore=True)
            for path, content in before.items():
                self.assertEqual(path.read_bytes(), content)
            for path in library.iterdir():
                self.assertEqual(path.stat().st_mode & 0o777, 0o644)
            for name in ['oidc-subject-before.json', 'oidc-subject-upgrade.json']:
                self.assertEqual((state / name).stat().st_mode & 0o777, 0o600)

    def test_every_interrupted_upgrade_write_resumes_with_dispatch_disabled_during_mixed_state(self):
        import oidc_subject_upgrade as upgrade
        for stop_after in range(1, 9):
            with self.subTest(stop_after=stop_after), tempfile.TemporaryDirectory() as temporary:
                config, state, library, entry, code, writer = self.fixture(Path(temporary))
                policy = json.loads(config.read_bytes())
                calls = []
                def interrupted(path, value, mode=0o600):
                    writer(path, value, mode)
                    calls.append(path)
                    if len(calls) == stop_after:
                        raise OSError('synthetic-private-interruption')
                with self.assertRaises(OSError):
                    upgrade.upgrade(config, state, library, entry, code, REVISION, interrupted)
                if stop_after in [3, 4, 5, 6]:
                    from dispatcher import installation_ready
                    self.assertFalse(json.loads((state / 'bootstrap.json').read_bytes())['ready'])
                    with self.assertRaises(Refused):
                        installation_ready(state, json.loads(config.read_bytes()))
                upgrade.upgrade(config, state, library, entry, code, REVISION, writer)
                self.assertEqual(json.loads(config.read_bytes()), upgrade.target_policy(policy, entry))
                self.assertEqual({path: (library / Path(path).name).read_bytes() for path in code}, code)

    def test_interrupted_restoration_is_resumable_and_preserves_intervening_private_state(self):
        import oidc_subject_upgrade as upgrade
        for stop_after in range(1, 7):
            with self.subTest(stop_after=stop_after), tempfile.TemporaryDirectory() as temporary:
                config, state, library, entry, code, writer = self.fixture(Path(temporary))
                original = config.read_bytes()
                upgrade.upgrade(config, state, library, entry, code, REVISION, writer)
                writer(state / 'tailscaled.state', b'synthetic-new-private-state')
                calls = []
                def interrupted(path, value, mode=0o600):
                    writer(path, value, mode)
                    calls.append(path)
                    if len(calls) == stop_after:
                        raise OSError('synthetic-private-interruption')
                with self.assertRaises(OSError):
                    upgrade.upgrade(config, state, library, entry, code, REVISION, interrupted, restore=True)
                upgrade.upgrade(config, state, library, entry, code, REVISION, writer, restore=True)
                self.assertEqual(config.read_bytes(), original)
                self.assertEqual((state / 'tailscaled.state').read_bytes(), b'synthetic-new-private-state')

    def test_unapproved_caller_code_identity_and_installation_are_rejected_without_writes(self):
        import oidc_subject_upgrade as upgrade
        cases = ['caller', 'controller', 'candidate-code', 'installed-code', 'owner', 'repository', 'marker', 'transaction', 'prior-repair', 'mode', 'symlink', 'state-permissions']
        for case in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temporary:
                config, state, library, entry, code, writer = self.fixture(Path(temporary))
                policy = json.loads(config.read_bytes())
                if case == 'caller':
                    entry = entry.replace(b"github.actor_id == '167648926'", b'true')
                elif case == 'controller':
                    entry = entry.replace(upgrade.CONTROLLER.encode(), b'main')
                elif case == 'candidate-code':
                    code[upgrade.PROTOCOL] += b'\n'
                elif case == 'installed-code':
                    writer(library / 'network.py', b'synthetic-unapproved-code', 0o644)
                elif case in ['owner', 'repository']:
                    policy['owner_id' if case == 'owner' else 'repository_id'] += 1
                    writer(config, policy)
                elif case == 'marker':
                    writer(state / 'bootstrap.json', {'ready': False})
                elif case == 'transaction':
                    writer(state / 'bootstrap-transaction.json', {'status': 'failed'})
                elif case == 'prior-repair':
                    writer(state / 'activation-trust-repair.json', {'stage': 'restored'})
                elif case == 'mode':
                    (library / 'protocol.py').chmod(0o666)
                elif case == 'symlink':
                    (library / 'protocol.py').unlink()
                    (library / 'protocol.py').symlink_to(library / 'network.py')
                elif case == 'state-permissions':
                    state.chmod(0o755)
                before = config.read_bytes()
                with self.assertRaises(RuntimeError):
                    upgrade.upgrade(config, state, library, entry, code, REVISION, writer)
                self.assertEqual(config.read_bytes(), before)
                self.assertFalse((state / 'oidc-subject-upgrade.json').exists())

    def test_changed_backups_policy_code_and_ready_mismatch_are_rejected(self):
        import oidc_subject_upgrade as upgrade
        for case in ['backup', 'policy', 'code', 'ready-mismatch', 'record-source']:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temporary:
                config, state, library, entry, code, writer = self.fixture(Path(temporary))
                upgrade.upgrade(config, state, library, entry, code, REVISION, writer)
                if case == 'backup':
                    path = state / 'oidc-subject-before.json'
                    data = json.loads(path.read_bytes())
                    data['policy']['preserved'] = 'changed-by-owner'
                    writer(path, data)
                elif case == 'policy':
                    data = json.loads(config.read_bytes())
                    data['preserved'] = 'changed-by-owner'
                    writer(config, data)
                elif case == 'code':
                    writer(library / 'protocol.py', b'synthetic-unapproved-code', 0o644)
                elif case == 'ready-mismatch':
                    original = json.loads((state / 'oidc-subject-before.json').read_bytes())
                    writer(library / 'protocol.py', base64.b64decode(original['code'][upgrade.PROTOCOL]), 0o644)
                else:
                    path = state / 'oidc-subject-upgrade.json'
                    data = json.loads(path.read_bytes())
                    data['source_revision'] = BASE
                    writer(path, data)
                before = config.read_bytes()
                for restore in [False, True]:
                    with self.assertRaises(RuntimeError):
                        upgrade.upgrade(config, state, library, entry, code, REVISION, writer, restore=restore)
                    self.assertEqual(config.read_bytes(), before)

    def test_verified_source_rejects_tampering_and_unrelated_installed_changes(self):
        import oidc_subject_upgrade as upgrade
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config, state, library, entry, code, writer = self.fixture(root)
            policy = json.loads(config.read_bytes())
            source = root / 'source'
            for name, value in {**code, '.github/workflows/operations.yml': entry, 'deployment/operations/client.py': b'synthetic-fixed-client'}.items():
                path = source / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(value)
            writer(library / 'client.py', b'synthetic-fixed-client')
            policy['control_files']['deployment/operations/client.py'] = digest(b'synthetic-fixed-client')
            upgrade.validate_source(policy, source, library)
            writer(library / 'client.py', b'synthetic-changed-client')
            with self.assertRaisesRegex(RuntimeError, '^oidc_upgrade_installed_changed$'):
                upgrade.validate_source(policy, source, library)
            writer(library / 'client.py', b'synthetic-fixed-client')
            (source / upgrade.NETWORK).write_bytes(b'synthetic-unapproved-source')
            with self.assertRaisesRegex(RuntimeError, '^oidc_upgrade_source_code$'):
                upgrade.validate_source(policy, source, library)

    def test_unprivileged_entry_is_rejected_before_network_or_configuration_access(self):
        import oidc_subject_upgrade as upgrade
        from types import SimpleNamespace
        with patch('oidc_subject_upgrade.os.getuid', return_value=1000), self.assertRaisesRegex(RuntimeError, '^oidc_upgrade_root_required$'):
            upgrade.main(SimpleNamespace())

    def test_private_record_and_snapshot_symlinks_cannot_redirect_writes(self):
        import oidc_subject_upgrade as upgrade
        for name in ['oidc-subject-before.json', 'oidc-subject-upgrade.json']:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                config, state, library, entry, code, writer = self.fixture(root)
                upgrade.upgrade(config, state, library, entry, code, REVISION, writer)
                foreign = root / 'foreign'
                foreign.write_bytes(b'synthetic-private-foreign-data')
                path = state / name
                path.unlink()
                path.symlink_to(foreign)
                before = config.read_bytes()
                with self.assertRaisesRegex(RuntimeError, '^oidc_upgrade_(type|permissions)$'):
                    upgrade.upgrade(config, state, library, entry, code, REVISION, writer, restore=True)
                self.assertEqual(config.read_bytes(), before)
                self.assertEqual(foreign.read_bytes(), b'synthetic-private-foreign-data')


    def test_failed_backup_or_code_readback_never_publishes_mismatched_ready_state(self):
        import oidc_subject_upgrade as upgrade
        for target in ['backup', 'code']:
            with self.subTest(target=target), tempfile.TemporaryDirectory() as temporary:
                config, state, library, entry, code, writer = self.fixture(Path(temporary))
                before = config.read_bytes()
                def corrupt(path, value, mode=0o600):
                    if target == 'backup' and path.name == 'oidc-subject-before.json':
                        value = {'synthetic-corrupted-backup': True}
                    elif target == 'code' and path == library / 'network.py':
                        value = b'synthetic-corrupted-code'
                    writer(path, value, mode)
                with self.assertRaisesRegex(RuntimeError, '^oidc_upgrade_(backup|code)_readback$'):
                    upgrade.upgrade(config, state, library, entry, code, REVISION, corrupt)
                if target == 'backup':
                    self.assertEqual(config.read_bytes(), before)
                else:
                    from dispatcher import installation_ready
                    self.assertFalse(json.loads((state / 'bootstrap.json').read_bytes())['ready'])
                    with self.assertRaises(Refused):
                        installation_ready(state, json.loads(config.read_bytes()))


class ImageIdentityUpgradeTests(unittest.TestCase):
    def fixture(self, root):
        import image_identity_upgrade as upgrade
        from bootstrap import write_private
        state = root / 'state'
        state.mkdir(mode=0o700)
        library = root / 'library'
        library.mkdir(mode=0o700)
        for name in ['engine', 'release']:
            data = (Path(__file__).parent / ('fixtures/' + name + '-image-v1.py.fixture')).read_bytes()
            write_private(library / (name + '.py'), data, 0o644)
        source = Path(__file__).parents[2]
        config = root / 'policy.json'
        policy = {'repository': 'lwhit24/alan', 'repository_id': 1485124314, 'owner_id': 167648926, 'controller_revision': upgrade.CONTROLLER, 'entry_sha256': digest((source / '.github/workflows/operations.yml').read_bytes()), 'control_files': {}, 'release_files': {path: pins[0] for path, pins in upgrade.PINS.items()}, 'preserved': {'private-configuration': 'synthetic-secret'}}
        write_private(config, policy)
        write_private(state / 'bootstrap.json', {'ready': True, 'controller_revision': upgrade.CONTROLLER, 'source_revision': '51973edd2e0f4cd39de2ee78a4c368d11a765034'})
        write_private(state / 'current.json', {'revision': upgrade.BASELINE})
        write_private(state / 'tailscaled.state', b'synthetic-private-device-identity')
        code = {path: (source / path).read_bytes() for path in upgrade.PINS if path.startswith('deployment/')}
        return config, state, library, code, write_private

    def test_exact_upgrade_idempotence_and_restore_preserve_application_and_identity(self):
        import image_identity_upgrade as upgrade
        with tempfile.TemporaryDirectory() as directory:
            config, state, library, code, writer = self.fixture(Path(directory))
            before = {path: path.read_bytes() for path in [config, *state.iterdir(), *library.iterdir()]}
            for attempt in range(2):
                result = upgrade.upgrade(config, state, library, code, REVISION, writer)
                self.assertFalse(result['application_updated'])
                self.assertEqual(result['controller_revision'], upgrade.CONTROLLER)
            policy = json.loads(config.read_bytes())
            self.assertEqual(policy['preserved'], json.loads(before[config])['preserved'])
            self.assertEqual(policy['control_files'], json.loads(before[config])['control_files'])
            self.assertEqual(policy['release_files'], {path: pins[1] for path, pins in upgrade.PINS.items()})
            for path in [state / 'bootstrap.json', state / 'current.json', state / 'tailscaled.state']:
                self.assertEqual(path.read_bytes(), before[path])
            upgrade.validate_source(policy, Path(__file__).parents[2], library)
            for attempt in range(2):
                upgrade.upgrade(config, state, library, code, REVISION, writer, restore=True)
            for path, value in before.items():
                self.assertEqual(path.read_bytes(), value)

    def test_failure_after_every_write_resumes_or_restores_with_dispatch_fenced(self):
        import image_identity_upgrade as upgrade
        for restore in [False, True]:
            for failure in range(1, 9):
                with self.subTest(restore=restore, failure=failure), tempfile.TemporaryDirectory() as directory:
                    config, state, library, code, writer = self.fixture(Path(directory))
                    before = {path: path.read_bytes() for path in [config, *state.iterdir(), *library.iterdir()]}
                    calls = 0
                    def interrupted(path, value, mode=0o600):
                        nonlocal calls
                        writer(path, value, mode)
                        calls += 1
                        if calls == failure:
                            raise OSError('synthetic-interruption')
                    with self.assertRaises(OSError):
                        upgrade.upgrade(config, state, library, code, REVISION, interrupted)
                    if failure in range(3, 7):
                        self.assertFalse(json.loads((state / 'bootstrap.json').read_bytes())['ready'])
                    upgrade.upgrade(config, state, library, code, REVISION, writer, restore=restore)
                    self.assertTrue(json.loads((state / 'bootstrap.json').read_bytes())['ready'])
                    if restore:
                        for path, value in before.items():
                            self.assertEqual(path.read_bytes(), value)

    def test_changed_code_policy_state_backup_and_permissions_are_rejected(self):
        import image_identity_upgrade as upgrade
        for changed in ['code', 'policy', 'application', 'marker', 'permissions', 'symlink', 'record-symlink', 'backup-symlink', 'backup', 'source']:
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as directory:
                config, state, library, code, writer = self.fixture(Path(directory))
                if changed == 'code':
                    code = {**code, 'deployment/operations/engine.py': b'unapproved'}
                elif changed == 'policy':
                    value = json.loads(config.read_bytes());value['owner_id'] = 1;writer(config, value)
                elif changed == 'application':
                    writer(state / 'current.json', {'revision': REVISION})
                elif changed == 'marker':
                    writer(state / 'bootstrap.json', {'ready': False, 'controller_revision': upgrade.CONTROLLER})
                elif changed == 'permissions':
                    (library / 'engine.py').chmod(0o666)
                elif changed == 'symlink':
                    value = (library / 'engine.py').read_bytes();(library / 'engine.py').unlink();writer(library / 'other.py', value);(library / 'engine.py').symlink_to(library / 'other.py')
                elif changed in ['record-symlink', 'backup-symlink']:
                    outside = Path(directory) / 'outside';writer(outside, b'synthetic-must-not-overwrite')
                    (state / ('image-identity-upgrade.json' if changed == 'record-symlink' else 'image-identity-before.json')).symlink_to(outside)
                elif changed in ['backup', 'source']:
                    upgrade.upgrade(config, state, library, code, REVISION, writer)
                    if changed == 'backup':
                        value = json.loads((state / 'image-identity-before.json').read_bytes());value['policy']['owner_id'] = 1;writer(state / 'image-identity-before.json', value)
                before = {path: path.read_bytes() for path in [config, *state.iterdir(), *library.iterdir()] if path.is_file()}
                with self.assertRaises((RuntimeError, FileNotFoundError)):
                    upgrade.upgrade(config, state, library, code, 'e' * 40 if changed == 'source' else REVISION, writer)
                for path, value in before.items():
                    self.assertEqual(path.read_bytes(), value)


    def test_corrupt_readback_and_permissions_never_publish_ready(self):
        import image_identity_upgrade as upgrade
        for target in ['fence', 'code', 'mode', 'policy', 'record']:
            with self.subTest(target=target), tempfile.TemporaryDirectory() as directory:
                config, state, library, code, writer = self.fixture(Path(directory))
                before = {path: path.read_bytes() for path in [config, *library.iterdir()]}
                def corrupt(path, value, mode=0o600):
                    if target == 'fence' and path == state / 'bootstrap.json' and isinstance(value, dict):
                        value = {**value, 'ready': True}
                    if target == 'code' and path == library / 'engine.py':
                        value = b'synthetic-corrupted-code'
                    if target == 'mode' and path == library / 'engine.py':
                        mode = 0o666
                    if target == 'policy' and path == config:
                        value = {**value, 'owner_id': 1}
                    if target == 'record' and path == state / 'image-identity-upgrade.json':
                        value = {**value, 'source_revision': 'e' * 40}
                    writer(path, value, mode)
                with self.assertRaisesRegex(RuntimeError, '^image_upgrade_(fence|code|backup)_readback$'):
                    upgrade.upgrade(config, state, library, code, REVISION, corrupt)
                if target in ['fence', 'record']:
                    for path, value in before.items():
                        self.assertEqual(path.read_bytes(), value)
                else:
                    self.assertFalse(json.loads((state / 'bootstrap.json').read_bytes())['ready'])


    def test_unprivileged_upgrade_stops_before_filesystem_or_network_access(self):
        import image_identity_upgrade as upgrade
        with patch.object(upgrade.os, 'getuid', return_value=1001), patch.object(upgrade, 'trusted', side_effect=AssertionError('filesystem must not be reached')):
            with self.assertRaisesRegex(RuntimeError, '^image_upgrade_root_required$'):
                upgrade.main(None)

    def test_source_and_unrelated_installed_changes_are_rejected_without_writes(self):
        import image_identity_upgrade as upgrade
        import shutil
        for changed in ['entry', 'workflow', 'installed', 'symlink']:
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                config, state, library, code, writer = self.fixture(root)
                source = root / 'source'
                for path in [*upgrade.PINS, '.github/workflows/operations.yml']:
                    target = source / path;target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(Path(__file__).parents[2] / path, target)
                if changed == 'entry':
                    (source / '.github/workflows/operations.yml').write_bytes(b'unapproved-caller')
                elif changed == 'workflow':
                    (source / '.github/workflows/operations-validation.yml').write_bytes(b'unapproved-validation')
                elif changed == 'installed':
                    (library / 'engine.py').write_bytes(b'unapproved-installed-code')
                else:
                    value = (library / 'engine.py').read_bytes();(library / 'engine.py').unlink();writer(library / 'other.py', value);(library / 'engine.py').symlink_to(library / 'other.py')
                before = {path: path.read_bytes() for path in [config, *state.iterdir(), *library.iterdir()] if path.is_file()}
                with self.assertRaises(RuntimeError):
                    upgrade.validate_source(json.loads(config.read_bytes()), source, library)
                for path, value in before.items():
                    self.assertEqual(path.read_bytes(), value)


    def test_interrupted_restoration_resumes_without_changing_application_state(self):
        import image_identity_upgrade as upgrade
        for failure in range(1, 7):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                config, state, library, code, writer = self.fixture(Path(directory))
                before = {path: path.read_bytes() for path in [config, *state.iterdir(), *library.iterdir()]}
                upgrade.upgrade(config, state, library, code, REVISION, writer)
                calls = 0
                def interrupted(path, value, mode=0o600):
                    nonlocal calls
                    writer(path, value, mode)
                    calls += 1
                    if calls == failure:
                        raise OSError('synthetic-restoration-interruption')
                with self.assertRaises(OSError):
                    upgrade.upgrade(config, state, library, code, REVISION, interrupted, restore=True)
                upgrade.upgrade(config, state, library, code, REVISION, writer, restore=True)
                for path, value in before.items():
                    self.assertEqual(path.read_bytes(), value)
