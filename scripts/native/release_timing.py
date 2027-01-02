"""Release timing is observational. Deployment and CI never use it to authorize a step."""
from datetime import datetime, timezone
from http.client import HTTPException
import json
import math
import re
import time
from urllib.error import HTTPError
import urllib.request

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


def _quota(headers):
    """Persist only bounded numeric hints, never raw headers or error bodies."""
    fields = {'x-ratelimit-limit': 'limit', 'x-ratelimit-remaining': 'remaining',
              'x-ratelimit-reset': 'resetEpoch', 'retry-after': 'retryAfterSeconds'}
    return {fields[name.lower()]: int(value) for name, value in (headers or {}).items()
            if name.lower() in fields and isinstance(value, str) and re.fullmatch(r'[0-9]{1,12}', value.strip())}


def _rate_limited(error, quota):
    if error.code == 429:
        return True
    if error.code != 403:
        return False
    if quota.get('remaining') == 0 or 'retryAfterSeconds' in quota:
        return True
    # Secondary limits may leave the primary budget intact and omit Retry-After.
    try:
        body = json.loads(error.read(4096))
    except (ValueError, OSError, HTTPException):
        return False
    message = body.get('message') if isinstance(body, dict) else None
    return isinstance(message, str) and any(
        text in message.lower() for text in ('secondary rate limit', 'rate limit exceeded'))


class _OutOfQuota(RuntimeError):
    """The last page consumed the budget before the full history was read."""


class _Poll:
    """Quota and deadline for one complete, possibly paginated lookup."""

    def __init__(self, deadline):
        self.deadline = deadline
        self.pages = 0
        self.quota = {}
        self.interval = 60

    def open_page(self, request, *, timeout):
        if self.quota.get('remaining') == 0:
            raise _OutOfQuota
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        self.interval = 20 if request.has_header('Authorization') else 60
        response = urllib.request.urlopen(request, timeout=min(timeout, remaining))
        self.pages += 1
        self.quota = _quota(getattr(response, 'headers', None))
        return response

    def delay(self):
        # Spread complete polls across the remaining window, allowing for pagination.
        interval = self.interval
        remaining = self.quota.get('remaining')
        if remaining is not None and 'resetEpoch' in self.quota:
            polls = max(1, remaining // max(1, self.pages))
            window = self.quota['resetEpoch'] + 1 - time.time()
            interval = max(interval, math.ceil(window / polls))
        return max(interval, self.quota.get('retryAfterSeconds', 0))


def _watch_ci(repository, commit, wait):
    deadline = time.monotonic() + 45 * 60
    consecutive_limits = 0
    limit_hits = 0
    while True:
        poll = _Poll(deadline)
        row = None
        retryable = True
        try:
            runs = github_runs(repository, commit, opener=poll.open_page)
            row = latest_main_push(runs, commit, repository)
        except HTTPError as error:
            ci = {'status': 'unavailable', 'httpStatus': error.code}
            with error:
                poll.quota = _quota(error.headers)
                if _rate_limited(error, poll.quota):
                    ci['reason'] = 'rate_limited'
                else:
                    retryable = error.code in {500, 502, 503, 504}
                    if error.code == 403:
                        ci['reason'] = 'forbidden'
        except _OutOfQuota:
            ci = {'status': 'unavailable', 'reason': 'rate_limited'}
        except (OSError, RuntimeError, ValueError, HTTPException):
            ci = {'status': 'unavailable'}
        else:
            ci = {'status': 'pending'}
            if row:
                ci = {'status': row['status'], 'runId': int(row['id']), 'attempt': row.get('run_attempt', 1),
                      'url': f"https://github.com/{repository}/actions/runs/{int(row['id'])}"}
        if poll.quota:
            ci['rateLimit'] = poll.quota
        limited = ci.get('reason') == 'rate_limited'
        if limited:
            limit_hits += 1
            consecutive_limits += 1
        else:
            consecutive_limits = 0
        if not wait or not retryable or ci['status'] == 'completed':
            break
        delay = poll.delay()
        if limited:
            if consecutive_limits > 5:
                break
            delay = max(delay, 60 * 2 ** (consecutive_limits - 1))
        if time.monotonic() + delay >= deadline:
            break
        time.sleep(delay)
        if time.monotonic() >= deadline:
            break
    if limit_hits:
        ci['rateLimitHits'] = limit_hits
    return ci, row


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
    ci, row = _watch_ci('guomxin/agentbridge', commit, wait)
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
