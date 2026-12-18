import argparse
import getpass
import json
import os
import subprocess

from protocol import Refused, SUBJECT_KEYS, require


REPOSITORY = 'lwhit24/alan'
OWNER = 167648926
CHECKS = ['Checks, tests and build', 'Secret scanning', 'Semgrep', 'CodeQL (javascript-typescript)', 'CodeQL (python)', 'Operations security tests']


class Administration:
    def __init__(self, token):
        self.environment = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'GH_TOKEN': token, 'HOME': os.environ.get('HOME', '/root')}

    def api(self, method, suffix, body=None, allow_missing=False):
        argv = ['gh', 'api', '--method', method, 'repos/' + REPOSITORY + suffix]
        data = None
        if body is not None:
            argv += ['--input', '-']
            data = json.dumps(body).encode()
        result = subprocess.run(argv, input=data, capture_output=True, env=self.environment, check=False, timeout=30)
        if result.returncode and allow_missing and b'HTTP 404' in result.stderr:
            return None
        require(result.returncode == 0, 'github_administration_failed')
        return json.loads(result.stdout or b'{}')

    def secret(self, name, value, environment):
        require(name in {'TS_CLIENT_ID', 'TS_AUDIENCE', 'ALAN_KNOWN_HOSTS', 'ALAN_TAILSCALE_IP', 'ALAN_PUBLIC_IP'} and environment in {'production', 'production-inspect'}, 'environment_metadata_slot')
        result = subprocess.run(['gh', 'secret', 'set', name, '--repo', REPOSITORY, '--env', environment], input=value.encode(), capture_output=True, env=self.environment, check=False, timeout=30)
        require(result.returncode == 0, 'github_environment_metadata_failed')



def configure(api):
    repository = api.api('GET', '')
    require(repository.get('id') == 1485124314 and repository.get('private') is False and repository.get('owner', {}).get('id') == OWNER, 'public_repository_required')
    previous = api.api('GET', '/branches/main/protection', allow_missing=True) or {}
    require(not previous.get('restrictions') and not previous.get('required_linear_history', {}).get('enabled') and not any(item.get('app_id') not in (None, -1) for item in (previous.get('required_status_checks') or {}).get('checks', [])), 'existing_branch_policy_requires_review')
    reviews = previous.get('required_pull_request_reviews') or {}
    require(not any(reviews.get(key) for key in ['required_approving_review_count', 'require_code_owner_reviews', 'require_last_push_approval']), 'existing_review_policy_requires_review')
    contexts = sorted(set(CHECKS) | set((previous.get('required_status_checks') or {}).get('contexts', [])))
    api.api('PUT', '/branches/main/protection', {
        'required_status_checks': {'strict': True, 'contexts': contexts},
        'enforce_admins': True,
        'required_pull_request_reviews': {'dismiss_stale_reviews': True, 'require_code_owner_reviews': False, 'required_approving_review_count': 0, 'require_last_push_approval': False},
        'restrictions': None, 'required_conversation_resolution': True,
        'allow_force_pushes': False, 'allow_deletions': False,
    })
    api.api('PUT', '/actions/permissions/workflow', {'default_workflow_permissions': 'read', 'can_approve_pull_request_reviews': False})
    api.api('PUT', '/actions/oidc/customization/sub', {'use_default': False, 'use_immutable_subject': True, 'include_claim_keys': SUBJECT_KEYS})
    for environment in ['production-inspect', 'production']:
        body = {'wait_timer': 0, 'prevent_self_review': False, 'reviewers': [{'type': 'User', 'id': OWNER}] if environment == 'production' else [], 'deployment_branch_policy': {'protected_branches': False, 'custom_branch_policies': True}}
        if environment == 'production':
            body['can_admins_bypass'] = False
        api.api('PUT', '/environments/' + environment, body)
        policies = api.api('GET', '/environments/' + environment + '/deployment-branch-policies')['branch_policies']
        require(all(policy.get('name') == 'main' and policy.get('type', 'branch') == 'branch' for policy in policies), 'unexpected_environment_branch')
        if not policies:
            api.api('POST', '/environments/' + environment + '/deployment-branch-policies', {'name': 'main', 'type': 'branch'})
    check(api)


def check(api):
    protection = api.api('GET', '/branches/main/protection')
    require(protection.get('enforce_admins', {}).get('enabled') is True and protection.get('allow_force_pushes', {}).get('enabled') is False and protection.get('allow_deletions', {}).get('enabled') is False, 'main_protection')
    require(protection.get('required_status_checks', {}).get('strict') is True, 'stale_required_checks')
    workflow = api.api('GET', '/actions/permissions/workflow')
    require(workflow.get('default_workflow_permissions') == 'read' and workflow.get('can_approve_pull_request_reviews') is False, 'workflow_permissions')
    require(set(CHECKS) <= set(protection.get('required_status_checks', {}).get('contexts', [])) and protection.get('required_pull_request_reviews') is not None, 'required_checks')
    oidc = api.api('GET', '/actions/oidc/customization/sub')
    require(oidc.get('use_default') is False and oidc.get('use_immutable_subject') is True and oidc.get('include_claim_keys') == SUBJECT_KEYS, 'oidc_template')
    for environment in ['production-inspect', 'production']:
        value = api.api('GET', '/environments/' + environment)
        require(value.get('deployment_branch_policy') == {'protected_branches': False, 'custom_branch_policies': True}, 'environment_branches')
        policies = api.api('GET', '/environments/' + environment + '/deployment-branch-policies')['branch_policies']
        require(len(policies) == 1 and policies[0].get('name') == 'main', 'environment_main_only')
        if environment == 'production':
            require(value.get('can_admins_bypass') is False, 'approval_bypass')
            reviewers = [rule for rule in value.get('protection_rules', []) if rule['type'] == 'required_reviewers']
            require(len(reviewers) == 1 and reviewers[0].get('prevent_self_review') is False and len(reviewers[0]['reviewers']) == 1 and reviewers[0]['reviewers'][0]['reviewer']['id'] == OWNER, 'owner_gate')
    return True


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--apply', action='store_true')
    arguments = parser.parse_args()
    try:
        token = os.environ.get('GH_TOKEN') or getpass.getpass('One-time GitHub repository administration token (not stored): ')
        api = Administration(token)
        if arguments.apply:
            configure(api)
        else:
            check(api)
        print('GitHub protection, owner gate and OIDC settings verified.')
    except Refused as error:
        print(json.dumps({'ok': False, 'code': error.code}))
        raise SystemExit(1)
