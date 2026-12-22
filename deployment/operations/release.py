import argparse
import gzip
import hashlib
import json
import subprocess
from pathlib import Path

from engine import LAYOUT, RUNTIME, sha_file, image_identities
from protocol import canonical, digest, require


def git(*args):
    return subprocess.check_output(['git', *args]).strip()


def fingerprint(revision):
    return digest(git('ls-tree', '-r', revision, '--', *RUNTIME))


def build_manifest(revision, previous, output):
    require(git('rev-parse', 'HEAD').decode() == revision, 'release_checkout')
    require(git('merge-base', '--is-ancestor', previous, revision) == b'', 'release_ancestry')
    output.mkdir(parents=True, exist_ok=False)
    services = ['server'] if fingerprint(previous) == fingerprint(revision) else ['server', 'browser', 'workspace']
    references = []
    for service in services:
        reference = f'nod-{service}:{revision}'
        value = json.loads(subprocess.check_output(['docker', 'image', 'inspect', reference]))[0]
        require(value['Os'] == 'linux' and value['Architecture'] == 'amd64' and value['Config']['Labels']['org.opencontainers.image.revision'] == revision, 'release_image')
        references.append(reference)
    with (output / 'images.tar.gz').open('xb') as archive:
        with subprocess.Popen(['docker', 'image', 'save', '--platform', 'linux/amd64', *references], stdout=subprocess.PIPE) as process:
            with gzip.GzipFile(fileobj=archive, mode='wb', compresslevel=1, mtime=0) as zipped:
                while chunk := process.stdout.read(1024 * 1024):
                    zipped.write(chunk)
            require(process.wait() == 0, 'image_export')
    images = {service: identity['config'] for service, identity in image_identities(output / 'images.tar.gz', revision, {service: None for service in services}).items()}
    policy = json.loads(Path('deployment/operations/release-policy.json').read_bytes())
    require(set(policy) == {'schema'} and policy['schema'] in {'none', 'additive'}, 'schema_policy')
    release = {'version': 1, 'revision': revision, 'images': images, 'images_sha256': sha_file(output / 'images.tar.gz'), 'layout': {path: sha_file(Path(path)) for path in LAYOUT}, 'runtime_fingerprint': fingerprint(revision), 'schema': policy['schema']}
    (output / 'release.json').write_bytes(canonical(release))
    print(json.dumps({'revision': revision, 'images': list(images), 'schema': policy['schema'], 'runtime_changed': len(images) > 1}))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('revision')
    parser.add_argument('previous')
    parser.add_argument('output', type=Path)
    arguments = parser.parse_args()
    build_manifest(arguments.revision, arguments.previous, arguments.output)
