"""Release timing is observational. Deployment and CI never use it to authorize a step."""
from datetime import datetime, timezone
import re
import time
from urllib.error import HTTPError

from common import ROOT, private_file, read, sha
from scripts.ci_validation_plan import github_runs, latest_main_push


def instant(value):
    if not isinstance(value, str):
        raise ValueError('Missing release timestamp')
    observed = datetime.fromisoformat(value)
    if observed.tzinfo is None:
        raise ValueError('A release timestamp needs an explicit timezone')
    return observed


def seconds_between(start, end):
    return round((instant(end) - instant(start)).total_seconds(), 3)


def mark(directory, name, create=False):
    path = directory / name
    if create:
        directory.mkdir(parents=True, exist_ok=True)
        try:
            path.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            pass
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat()
    except FileNotFoundError:
        return None


def timing_directory(publisher):
    target = sha((publisher.args.host + '\n' + publisher.args.remote_root).encode())
    return ROOT / 'output/release-validation/timing' / target / publisher.commit


def release_times(directory, *, start=False, published=False):
    try:
        first = mark(directory, 'started', create=start)
        end = mark(directory, 'published', create=published)
    except OSError:
        return {'timingAvailable': False}
    return {'preparationStartedAt': first, 'publishedAt': end,
            'preparationToPublishedSeconds': seconds_between(first, end) if first and end else None}


def publication_status(filename, *, wait=False):
    report = read(private_file(filename))
    if not isinstance(report, dict):
        raise ValueError('A publication receipt must be a JSON object')
    commit = report.get('commit')
    if (report.get('command') != 'publish' or report.get('status') != 'succeeded'
            or report.get('exitCode') != 0 or report.get('pushed') is not True
            or re.fullmatch(r'[a-f0-9]{40}', str(commit)) is None):
        raise ValueError('A successful main publication receipt is required')
    timing = report.get('timing', {})
    if not isinstance(timing, dict):
        raise ValueError('Invalid timing in the publication receipt')
    published = timing.get('publishedAt') or report.get('checkedAt')
    instant(published)
    repository = 'guomxin/agentbridge'
    deadline = time.monotonic() + 45 * 60
    while True:
        try:
            row = latest_main_push(github_runs(repository, commit), commit, repository)
        except (OSError, RuntimeError, ValueError) as error:
            ci = {'status': 'unavailable'}
            if isinstance(error, HTTPError):
                ci['httpStatus'] = error.code
            retryable = not isinstance(error, HTTPError) or error.code in {429, 500, 502, 503, 504}
            if not (wait and retryable and time.monotonic() < deadline):
                break
            time.sleep(20)
            continue
        ci = {'status': 'pending'}
        if row:
            ci = {'status': row['status'], 'runId': int(row['id']), 'attempt': row.get('run_attempt', 1),
                  'url': f"https://github.com/{repository}/actions/runs/{int(row['id'])}"}
        if not wait or ci['status'] == 'completed' or time.monotonic() >= deadline:
            break
        time.sleep(20)
    result = {'status': 'pending', 'commit': commit, 'published': True, 'ci': ci,
              'timing': {**timing, 'publishedAt': published, 'publishedToCiCompletedSeconds': None}}
    if ci['status'] == 'unavailable':
        result['status'] = 'ci_unavailable'
    if ci['status'] == 'completed':
        elapsed = seconds_between(published, row['updated_at'])
        ci['conclusion'] = row['conclusion']
        result['status'] = 'succeeded' if ci['conclusion'] == 'success' else 'ci_failed'
        result['timing']['ciCompletedAt'] = row['updated_at']
        if elapsed >= 0:
            result['timing']['publishedToCiCompletedSeconds'] = elapsed
    return result
