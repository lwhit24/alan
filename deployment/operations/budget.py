import datetime
import math
import os

from protocol import GitHub, Refused, require


LIMIT_MINUTES = 800
RESERVATION_MINUTES = 80


def timestamp(value):
    return datetime.datetime.fromisoformat(value.replace('Z', '+00:00'))


def within_free_budget(github, current_run, now=None):
    now = now or datetime.datetime.now(datetime.timezone.utc)
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    earliest = start - datetime.timedelta(days=35)
    minutes = 0
    seen = set()
    found_current = False
    for page in range(1, 21):
        rows = github.api('/actions/workflows/operations.yml/runs?per_page=100&page=' + str(page))['workflow_runs']
        for run in rows:
            if timestamp(run['created_at']) < earliest:
                continue
            require(run['id'] not in seen, 'budget_duplicate_run')
            seen.add(run['id'])
            found_current = found_current or run['id'] == current_run
            if run['status'] != 'completed':
                minutes += RESERVATION_MINUTES
            else:
                jobs = github.api('/actions/runs/' + str(run['id']) + '/jobs?per_page=100')
                require(jobs.get('total_count', len(jobs['jobs'])) <= 100, 'budget_job_limit')
                for job in jobs['jobs']:
                    if job.get('conclusion') == 'skipped':
                        continue
                    require(job.get('started_at') and job.get('completed_at'), 'budget_job_time')
                    seconds = (min(timestamp(job['completed_at']), now) - max(timestamp(job['started_at']), start)).total_seconds()
                    minutes += max(0, math.ceil(seconds / 60)) + 5
            require(minutes <= LIMIT_MINUTES, 'free_network_budget_exhausted')
        if len(rows) < 100:
            require(found_current, 'budget_current_run_missing')
            return minutes
    raise Refused('budget_history_limit')


if __name__ == '__main__':
    try:
        minutes = within_free_budget(GitHub('lwhit24/alan', os.environ['GH_TOKEN']), int(os.environ['GITHUB_RUN_ID']))
        print(f'Conservative monthly network reservation: {minutes}/{LIMIT_MINUTES} minutes. No paid fallback.')
    except BaseException:
        print('Free network budget could not be verified; no Tailscale connection will be created.')
        raise SystemExit(1)
