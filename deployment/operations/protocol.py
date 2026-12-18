import base64
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


class Refused(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def require(condition, code):
    if not condition:
        raise Refused(code)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()


def digest(value):
    return hashlib.sha256(value).hexdigest()


def title(request):
    return f"{request['intent']} {request['revision']} artifact {request['artifact_id']} sha256 {request['artifact_sha256']}"


def validate_request(value):
    fields = {'version', 'intent', 'operation', 'revision', 'expected_current', 'artifact_id', 'artifact_sha256', 'qualification_run_id', 'run_id', 'run_attempt'}
    require(type(value) is dict and set(value) == fields, 'request_fields')
    require(value['version'] == 1 and type(value['version']) is int, 'request_version')
    require(value['operation'] in {'preflight', 'deploy', 'verify', 'diagnostics', 'counts', 'rollback', 'status'}, 'operation')
    require(value['intent'] in {'preflight', 'deploy', 'verify', 'diagnostics', 'counts', 'rollback', 'status'} and (value['intent'] == value['operation'] or value['operation'] == 'preflight'), 'operation_intent')
    for field in ['revision', 'expected_current']:
        require(type(value[field]) is str and re.fullmatch('[a-f0-9]{40}', value[field]), 'revision')
    for field in ['artifact_id', 'qualification_run_id', 'run_id', 'run_attempt']:
        require(type(value[field]) is int and 0 < value[field] < 10**18, 'request_identity')
    require(type(value['artifact_sha256']) is str and re.fullmatch('[a-f0-9]{64}', value['artifact_sha256']), 'artifact_digest')
    require(value['run_attempt'] == 1, 'rerun_refused')
    return value


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, url):
        return None


class GitHub:
    def __init__(self, repository, token=''):
        require(re.fullmatch('[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository), 'repository')
        self.repository = repository
        self.token = token

    def api(self, suffix):
        require(type(suffix) is str and (suffix == '' or suffix.startswith('/')) and not any(c in suffix for c in '\r\n'), 'api_path')
        headers = {'Accept': 'application/vnd.github+json', 'User-Agent': 'alan-operations', 'X-GitHub-Api-Version': '2022-11-28'}
        if self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        request = urllib.request.Request('https://api.github.com/repos/' + self.repository + suffix, headers=headers)
        try:
            with urllib.request.build_opener(NoRedirect()).open(request, timeout=30) as response:
                data = response.read(4 * 1024 * 1024 + 1)
            require(len(data) <= 4 * 1024 * 1024, 'github_response_size')
            return json.loads(data)
        except (OSError, ValueError, urllib.error.URLError):
            raise Refused('github_read_failed') from None

    def file(self, path, revision):
        require(re.fullmatch('[a-f0-9]{40}', revision), 'control_revision')
        data = self.api('/contents/' + path + '?ref=' + revision)
        require(data.get('encoding') == 'base64', 'control_encoding')
        try:
            return base64.b64decode(data['content'], validate=False)
        except (KeyError, ValueError):
            raise Refused('control_content') from None

    def artifact(self, artifact_id, output, expected_digest):
        headers = {'Accept': 'application/vnd.github+json', 'Authorization': 'Bearer ' + self.token, 'User-Agent': 'alan-operations'}
        request = urllib.request.Request(f'https://api.github.com/repos/{self.repository}/actions/artifacts/{artifact_id}/zip', headers=headers)
        try:
            try:
                urllib.request.build_opener(NoRedirect()).open(request, timeout=30)
                raise Refused('artifact_redirect_missing')
            except urllib.error.HTTPError as error:
                require(error.code == 302, 'artifact_download')
                location = error.headers.get('Location', '')
            url = urllib.parse.urlsplit(location)
            require(url.scheme == 'https' and not url.username and not url.password and url.port in (None, 443), 'artifact_host')
            require(url.hostname.endswith(('.blob.core.windows.net', '.actions.githubusercontent.com')) or url.hostname == 'productionresultssa0.blob.core.windows.net', 'artifact_host')
            checksum = hashlib.sha256()
            total = 0
            with urllib.request.build_opener(NoRedirect()).open(urllib.request.Request(location), timeout=120) as response, output.open('xb') as target:
                while chunk := response.read(1024 * 1024):
                    total += len(chunk)
                    require(total <= 8 * 1024**3, 'artifact_size')
                    checksum.update(chunk)
                    target.write(chunk)
                target.flush()
                os.fsync(target.fileno())
            require(checksum.hexdigest() == expected_digest, 'artifact_checksum')
        except (OSError, urllib.error.URLError):
            raise Refused('artifact_download_failed') from None


def verify_jwt(token, audience, jwks, now=None):
    now = time.time() if now is None else now
    require(type(token) is str and len(token) <= 20000, 'token_size')
    try:
        parts = token.split('.')
        require(len(parts) == 3, 'token_format')
        decode = lambda value: base64.urlsafe_b64decode(value + '=' * (-len(value) % 4))
        header, claims = [json.loads(decode(part)) for part in parts[:2]]
        signature = decode(parts[2])
        require(header.get('alg') == 'RS256' and type(header.get('kid')) is str, 'token_algorithm')
        keys = [key for key in jwks['keys'] if key.get('kid') == header['kid'] and key.get('kty') == 'RSA']
        require(len(keys) == 1 and keys[0].get('x5c'), 'token_key')
        certificate = base64.b64decode(keys[0]['x5c'][0], validate=True)
        with tempfile.TemporaryDirectory(prefix='alan-oidc-') as directory:
            directory = Path(directory)
            (directory / 'cert.der').write_bytes(certificate)
            (directory / 'signature').write_bytes(signature)
            (directory / 'signed').write_bytes((parts[0] + '.' + parts[1]).encode('ascii'))
            public = subprocess.run(['/usr/bin/openssl', 'x509', '-inform', 'DER', '-in', str(directory / 'cert.der'), '-pubkey', '-noout'], capture_output=True, check=False, timeout=10)
            require(public.returncode == 0, 'token_certificate')
            (directory / 'public.pem').write_bytes(public.stdout)
            checked = subprocess.run(['/usr/bin/openssl', 'dgst', '-sha256', '-verify', str(directory / 'public.pem'), '-signature', str(directory / 'signature'), str(directory / 'signed')], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, timeout=10)
            require(checked.returncode == 0, 'token_signature')
        require(claims.get('iss') == 'https://token.actions.githubusercontent.com' and claims.get('aud') == audience, 'token_audience')
        for field in ['exp', 'iat', 'nbf']:
            require(type(claims.get(field)) in (int, float), 'token_time')
        require(claims['nbf'] <= now + 30 and claims['iat'] <= now + 30 and now < claims['exp'] and now - claims['iat'] <= 300, 'token_expired')
        return claims
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError):
        raise Refused('token_invalid') from None


def jwks():
    try:
        with urllib.request.build_opener(NoRedirect()).open('https://token.actions.githubusercontent.com/.well-known/jwks', timeout=30) as response:
            value = response.read(128 * 1024 + 1)
        require(len(value) <= 128 * 1024, 'jwks_size')
        return json.loads(value)
    except (OSError, ValueError):
        raise Refused('jwks_unavailable') from None


SUBJECT_KEYS = ['repo', 'context', 'ref', 'workflow_ref', 'job_workflow_ref', 'event_name', 'runner_environment', 'repository_id', 'actor_id']


def repository_subject(policy):
    owner, repository = policy['repository'].split('/', 1)
    return f"{owner}@{policy['owner_id']}/{repository}@{policy['repository_id']}"


def subject(policy, environment):
    return f"repo:{repository_subject(policy)}:environment:{environment}:ref:refs/heads/main:workflow_ref:{policy['repository']}/.github/workflows/operations.yml@refs/heads/main:job_workflow_ref:{policy['repository']}/.github/workflows/operations-runtime.yml@{policy['controller_revision']}:event_name:workflow_dispatch:runner_environment:github-hosted:repository_id:{policy['repository_id']}:actor_id:{policy['owner_id']}"


def authorize(request, claims, policy, github):
    write = request['operation'] in {'deploy', 'rollback'}
    environment = claims.get('environment')
    require(environment == 'production' if write else environment in {'production', 'production-inspect'}, 'environment')
    expected = {
        'repository': policy['repository'], 'repository_id': str(policy['repository_id']),
        'repository_owner_id': str(policy['owner_id']), 'actor_id': str(policy['owner_id']),
        'event_name': 'workflow_dispatch', 'ref': 'refs/heads/main', 'environment': environment,
        'sub': subject(policy, environment),
        'workflow_ref': f"{policy['repository']}/.github/workflows/operations.yml@refs/heads/main",
        'job_workflow_ref': f"{policy['repository']}/.github/workflows/operations-runtime.yml@{policy['controller_revision']}", 'job_workflow_sha': policy['controller_revision'],
        'runner_environment': 'github-hosted', 'run_id': str(request['run_id']), 'run_attempt': '1',
    }
    require(all(claims.get(key) == value for key, value in expected.items()), 'workflow_identity')
    workflow_sha = claims.get('workflow_sha', '')
    for path, checksum in policy['control_files'].items():
        require(digest(github.file(path, policy['controller_revision'])) == checksum, 'workflow_changed')
    require(digest(github.file('.github/workflows/operations.yml', workflow_sha)) == policy['entry_sha256'], 'entry_workflow_changed')
    run = github.api(f"/actions/runs/{request['run_id']}")
    require(run.get('event') == 'workflow_dispatch' and run.get('head_sha') == workflow_sha and run.get('head_repository', {}).get('id') == policy['repository_id'], 'workflow_run')
    require(run.get('display_title') == title(request), 'approval_request_changed')
    if write:
        reviews = github.api(f"/actions/runs/{request['run_id']}/approvals")
        relevant = [review for review in reviews if any(item.get('name') == 'production' for item in review.get('environments', []))]
        require(any(review.get('state') == 'approved' and review.get('user', {}).get('id') == policy['owner_id'] for review in relevant), 'owner_approval_required')
        require(not any(review.get('state') == 'rejected' for review in relevant), 'approval_rejected')
    if request['operation'] == 'deploy':
        branch = github.api('/branches/main')
        require(branch.get('protected') is True and branch.get('commit', {}).get('sha') == request['revision'], 'unapproved_revision')
        qualification = github.api(f"/actions/runs/{request['qualification_run_id']}")
        require(qualification.get('actor', {}).get('id') == policy['owner_id'] and qualification.get('run_attempt') == 1 and qualification.get('head_sha') == request['revision'] and qualification.get('event') == 'workflow_dispatch' and qualification.get('conclusion') == 'success' and qualification.get('path') == '.github/workflows/qualify-release.yml' and qualification.get('head_repository', {}).get('id') == policy['repository_id'], 'qualification_required')
        for path, checksum in policy['release_files'].items():
            require(digest(github.file(path, request['revision'])) == checksum, 'qualification_changed')
        artifact = github.api(f"/actions/artifacts/{request['artifact_id']}")
        require(not artifact.get('expired') and artifact.get('name') == 'alan-release-' + request['revision'] and artifact.get('workflow_run', {}).get('id') == request['qualification_run_id'], 'artifact_provenance')
        require(artifact.get('digest') == 'sha256:' + request['artifact_sha256'], 'artifact_digest')
