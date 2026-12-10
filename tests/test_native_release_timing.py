import json
from pathlib import Path
import sys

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


def test_ci_status_uses_latest_main_attempt_even_if_it_failed(tmp_path, monkeypatch):
    receipt = success_receipt(tmp_path)
    records = [ci_run(), ci_run(run_attempt=2, conclusion='failure'),
               ci_run(id=47, run_number=80, head_branch='other'),
               ci_run(id=51, run_number=79, head_sha='e' * 40)]
    monkeypatch.setattr(timing, 'github_runs', lambda repo, commit: records)
    result = timing.publication_status(receipt)
    assert result['published'] and result['status'] == 'ci_failed'
    assert result['ci']['attempt'] == 2
    assert result['timing']['publishedToCiCompletedSeconds'] == 348
    assert 'preparationToPublishedSeconds' not in result['timing']


def test_ci_status_waits_for_its_own_commit(tmp_path, monkeypatch):
    receipt = success_receipt(tmp_path, timing={'publishedAt': PUBLICATION, 'preparationToPublishedSeconds': 200})
    batches = iter([[ci_run(event='pull_request')], [ci_run(status='queued')], [ci_run()]])
    monkeypatch.setattr(timing, 'github_runs', lambda repo, commit: next(batches))
    monkeypatch.setattr(timing.time, 'sleep', lambda _: None)
    result = timing.publication_status(receipt, wait=True)
    assert result['status'] == 'succeeded' and result['timing']['preparationToPublishedSeconds'] == 200
    assert result['timing']['publishedToCiCompletedSeconds'] == 348


def test_ci_status_pending_and_unpublished(tmp_path, monkeypatch):
    monkeypatch.setattr(timing, 'github_runs', lambda repo, commit: [ci_run(head_repository={'full_name': 'other/fork'})])
    assert timing.publication_status(success_receipt(tmp_path))['status'] == 'pending'
    with pytest.raises(ValueError, match='successful main'):
        timing.publication_status(success_receipt(tmp_path, pushed=False))


def test_ci_unavailable_still_reports_successful_publication(tmp_path, monkeypatch):
    def unavailable(*args):
        raise OSError('network unavailable')
    monkeypatch.setattr(timing, 'github_runs', unavailable)
    result = timing.publication_status(success_receipt(tmp_path))
    assert result['published'] and result['status'] == 'ci_unavailable'
    assert result['timing']['publishedToCiCompletedSeconds'] is None
