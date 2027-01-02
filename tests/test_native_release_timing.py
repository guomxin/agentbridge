from io import BytesIO
import json
from pathlib import Path
import sys
from urllib.error import HTTPError
import urllib.request

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts/native'))
import release_timing as timing


COMMIT = 'c' * 40
REPO = 'guomxin/agentbridge'
PUBLICATION = '2026-12-10T04:04:05+00:00'


def success_receipt(tmp_path, **changes):
    path = tmp_path / 'release.json'
    path.write_text(json.dumps({
        'command': 'publish', 'status': 'succeeded', 'pushed': True,
        'exitCode': 0, 'commit': COMMIT, 'checkedAt': PUBLICATION, **changes,
    }))
    path.chmod(0o600)
    return path


def ci_run(**changes):
    return {'id': 45, 'run_number': 70, 'run_attempt': 1, 'head_sha': COMMIT,
            'head_branch': 'main', 'event': 'push', 'path': '.github/workflows/validate.yml',
            'head_repository': {'full_name': REPO}, 'status': 'completed', 'conclusion': 'success',
            'updated_at': '2026-12-10T04:09:53Z', **changes}


def test_recheck_and_resume_preserve_both_release_milestones(tmp_path):
    first = timing.release_times(tmp_path, start=True)
    assert first['publishedAt'] is None
    assert first == timing.release_times(tmp_path, start=True)
    final = timing.release_times(tmp_path, published=True)
    assert final['preparationStartedAt'] == first['preparationStartedAt']
    assert final['preparationToPublishedSeconds'] >= 0
    assert timing.release_times(tmp_path, published=True) == final


def test_ci_status_uses_latest_main_attempt_even_if_it_failed(poll):
    records = [ci_run(), ci_run(run_attempt=2, conclusion='failure'),
               ci_run(id=47, run_number=80, head_branch='other'),
               ci_run(id=51, run_number=79, head_sha='e' * 40)]
    result, _ = poll((200, {}, records), wait=False)
    assert result['published'] and result['status'] == 'ci_failed'
    assert result['ci']['attempt'] == 2
    assert result['timing']['publishedToCiCompletedSeconds'] == 348
    assert 'preparationToPublishedSeconds' not in result['timing']


def test_ci_status_waits_for_its_own_commit(poll):
    result, _ = poll((200, {}, [ci_run(event='pull_request')]), (200, {}, [ci_run(status='queued')]), DONE,
                     timing={'publishedAt': PUBLICATION, 'preparationToPublishedSeconds': 200})
    assert result['status'] == 'succeeded' and result['timing']['preparationToPublishedSeconds'] == 200
    assert result['timing']['publishedToCiCompletedSeconds'] == 348


def test_ci_status_pending_and_unpublished(tmp_path, poll):
    result, _ = poll((200, {}, [ci_run(head_repository={'full_name': 'other/fork'})]), wait=False)
    assert result['status'] == 'pending'
    with pytest.raises(ValueError, match='successful main'):
        timing.publication_status(success_receipt(tmp_path, pushed=False))


def test_ci_unavailable_still_reports_successful_publication(tmp_path, monkeypatch):
    def unavailable(*args, **kwargs):
        raise OSError('network unavailable')
    monkeypatch.setattr(urllib.request, 'urlopen', unavailable)
    result = timing.publication_status(success_receipt(tmp_path))
    assert result['published'] and result['status'] == 'ci_unavailable'
    assert result['timing']['publishedToCiCompletedSeconds'] is None


NOW = 1_800_000_000


@pytest.fixture
def poll(tmp_path, monkeypatch):
    """Drive the real page reader with a fake clock and no network."""
    monkeypatch.delenv('GH_TOKEN', raising=False)

    class Clock:
        elapsed = 0

        def time(self):
            return NOW + self.elapsed

        def monotonic(self):
            return self.elapsed

        def sleep(self, seconds):
            assert 0 < seconds <= 2700 - self.elapsed
            self.elapsed += seconds

    clock = Clock()
    monkeypatch.setattr(timing, 'time', clock)

    def run(*responses, wait=True, **receipt_fields):
        receipt = success_receipt(tmp_path, **receipt_fields)
        calls = []
        queue = iter(responses)

        def open_page(request, *, timeout):
            assert request.host == 'api.github.com'
            assert request.full_url.startswith(f'https://api.github.com/repos/{REPO}/actions/runs?head_sha={COMMIT}&event=push&')
            assert 0 < timeout <= min(30, 2700 - clock.elapsed)
            calls.append(clock.elapsed)
            code, headers, data = next(queue)
            if code != 200:
                body = BytesIO(json.dumps({'message': data}).encode())
                raise HTTPError(request.full_url, code, 'private error', headers, body)
            response = BytesIO(json.dumps({'workflow_runs': data}).encode())
            response.headers = headers
            return response

        monkeypatch.setattr(urllib.request, 'urlopen', open_page)
        result = timing.publication_status(receipt, wait=wait)
        assert result['published']
        assert 'private' not in json.dumps(result)
        return result, calls

    return run


DONE = (200, {}, [ci_run()])
PENDING = (200, {}, [ci_run(status='in_progress')])


def test_anonymous_wait_handles_a_25_minute_run_within_one_hourly_budget(poll):
    result, calls = poll(*([PENDING] * 25), DONE)
    assert result['status'] == 'succeeded'
    assert calls == list(range(0, 1501, 60))


def test_authenticated_wait_keeps_normal_interval(poll, monkeypatch):
    monkeypatch.setenv('GH_TOKEN', 'private-test-value')
    result, calls = poll(PENDING, DONE)
    assert result['status'] == 'succeeded' and calls == [0, 20]


def test_successful_response_paces_against_remaining_budget(poll):
    headers = {'X-RateLimit-Remaining': '2', 'X-RateLimit-Reset': str(NOW + 600)}
    result, calls = poll((200, headers, []), DONE)
    assert result['status'] == 'succeeded' and 300 <= calls[1] <= 301


@pytest.mark.parametrize('code', [200, 403, 429])
def test_exhausted_quota_respects_reset_even_with_shorter_retry_after(poll, code):
    headers = {'x-ratelimit-remaining': '0', 'x-ratelimit-reset': str(NOW + 130),
               'Retry-After': '75', 'X-Other': 'private'}
    result, calls = poll((code, headers, [] if code == 200 else 'private'), DONE)
    assert result['status'] == 'succeeded' and 130 <= calls[1] <= 132


@pytest.mark.parametrize('code', [403, 429, 503])
def test_retry_after_is_a_minimum(poll, code):
    result, calls = poll((code, {'retry-after': '140'}, 'private'), DONE)
    assert result['status'] == 'succeeded' and calls == [0, 140]


def test_secondary_limits_back_off_and_reset_after_progress(poll):
    limited = (403, {'X-RateLimit-Remaining': '25'}, 'You have exceeded a secondary rate limit. private')
    result, calls = poll(limited, limited, PENDING, limited, DONE)
    assert result['status'] == 'succeeded' and calls == [0, 60, 180, 240, 300]
    assert result['ci']['rateLimitHits'] == 3


def test_repeated_limits_stop_after_five_retries(poll):
    result, calls = poll(*([(429, {}, 'private')] * 6))
    assert calls == [0, 60, 180, 420, 900, 1860]
    assert result['status'] == 'ci_unavailable' and result['ci']['rateLimitHits'] == 6


def test_plain_forbidden_is_not_retried(poll):
    result, calls = poll((403, {'X-RateLimit-Remaining': '17'}, 'Resource not accessible. private'))
    assert calls == [0] and result['status'] == 'ci_unavailable'
    assert result['ci']['reason'] == 'forbidden' and result['ci']['httpStatus'] == 403


@pytest.mark.parametrize('wait', [False, True])
def test_limit_diagnostic_is_numeric_and_never_sleeps_past_deadline(poll, wait):
    headers = {'X-RateLimit-Limit': '60', 'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': str(NOW + 3300),
               'Retry-After': 'private', 'X-Other': 'private'}
    result, calls = poll((403, headers, 'private'), wait=wait)
    assert calls == [0] and result['status'] == 'ci_unavailable'
    assert result['ci']['reason'] == 'rate_limited'
    assert result['ci']['rateLimit'] == {'limit': 60, 'remaining': 0, 'resetEpoch': NOW + 3300}


def test_no_wait_does_not_retry_a_short_limit(poll):
    result, calls = poll((429, {}, 'private'), wait=False)
    assert calls == [0] and result['ci']['reason'] == 'rate_limited'


def test_malformed_limits_do_not_cause_a_tight_loop_or_unbounded_sleep(poll):
    error = (429, {'Retry-After': '-1', 'X-RateLimit-Reset': '1' * 5000}, 'private')
    result, calls = poll(error, error, DONE)
    assert result['status'] == 'succeeded' and calls == [0, 60, 180]


def test_45_minute_deadline_does_not_start_an_extra_request(poll):
    result, calls = poll(*([PENDING] * 45))
    assert result['status'] == 'pending' and calls == list(range(0, 2700, 60))


def test_incomplete_page_never_becomes_a_success_when_out_of_quota(poll):
    headers = {'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': str(NOW + 300)}
    result, calls = poll((200, headers, [ci_run()] * 100), wait=False)
    assert calls == [0] and result['status'] == 'ci_unavailable'
    assert result['ci']['reason'] == 'rate_limited'


def test_retry_restarts_the_lookup_and_uses_the_newest_attempt(poll):
    headers = {'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': str(NOW + 100)}
    result, calls = poll((200, headers, [ci_run()] * 100), (200, {}, [ci_run()] * 100),
                         (200, {}, [ci_run(run_attempt=2, conclusion='failure')]))
    assert calls == [0, 101, 101]
    assert result['status'] == 'ci_failed' and result['ci']['attempt'] == 2


def test_pacing_counts_all_pages_in_one_lookup(poll):
    headers = {'X-RateLimit-Remaining': '4', 'X-RateLimit-Reset': str(NOW + 600)}
    result, calls = poll((200, {}, [ci_run(status='queued')] * 100), (200, headers, []), DONE)
    assert result['status'] == 'succeeded' and calls == [0, 0, 301]


def test_finishing_on_last_allowed_request_does_not_wait_for_reset(poll):
    result, calls = poll((200, {'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': str(NOW + 500)}, [ci_run()]))
    assert result['status'] == 'succeeded' and calls == [0]


def test_last_request_timeout_is_capped_by_remaining_wait(poll):
    result, calls = poll((429, {'Retry-After': '2695'}, 'private'), DONE)
    assert result['status'] == 'succeeded' and calls == [0, 2695]
