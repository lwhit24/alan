import os
import re
import subprocess

from protocol import GitHub, require


def validate(github, revision, previous, qualification_only=False):
    require(re.fullmatch('[a-f0-9]{40}', revision) and re.fullmatch('[a-f0-9]{40}', previous), 'qualification_revision')
    require(github.api('').get('private') is False, 'public_repository_required')
    branch = github.api('/branches/main')
    require(branch['commit']['sha'] == revision and (branch.get('protected') is True or qualification_only is True), 'qualification_main')
    require(subprocess.run(['git', 'merge-base', '--is-ancestor', previous, revision], check=False).returncode == 0, 'qualification_base')
    runs = github.api('/actions/runs?head_sha=' + revision + '&event=push&per_page=100')['workflow_runs']
    for path in ['.github/workflows/ci.yml', '.github/workflows/security.yml', '.github/workflows/operations-validation.yml']:
        candidates = [run for run in runs if run.get('path') == path and run.get('head_sha') == revision]
        require(bool(candidates), 'qualification_workflow_runs')
        latest_run = max(candidates, key=lambda run: run['id'])
        if path == '.github/workflows/ci.yml':
            jobs = github.api('/actions/runs/' + str(latest_run['id']) + '/jobs?filter=latest&per_page=100')
            require(jobs.get('total_count', len(jobs['jobs'])) <= 100 and all(any(job.get('name') == name and job.get('conclusion') == 'success' for job in jobs['jobs']) for name in ['Checks, tests and build', 'Secret scanning']), 'qualification_core_ci')
        else:
            require(latest_run.get('conclusion') == 'success', 'qualification_workflow_runs')
    checks = github.api('/commits/' + revision + '/check-runs?per_page=100')['check_runs']
    required = {'Checks, tests and build', 'Secret scanning', 'Semgrep', 'CodeQL (javascript-typescript)', 'CodeQL (python)', 'Operations security tests'}
    latest = {}
    for check in checks:
        name = check['name']
        if name not in latest or check['id'] > latest[name]['id']:
            latest[name] = check
    require(all(name in latest and latest[name]['conclusion'] == 'success' and latest[name].get('app', {}).get('slug') == 'github-actions' for name in required), 'qualification_checks')
    return True


if __name__ == '__main__':
    validate(GitHub('lwhit24/alan', os.environ['GH_TOKEN']), os.environ['ALAN_REVISION'], os.environ['ALAN_PREVIOUS_REVISION'], os.environ.get('ALAN_QUALIFICATION_ONLY') == 'true')
    print('Exact main revision and required VPS checks verified; production artifacts additionally require branch protection.')
