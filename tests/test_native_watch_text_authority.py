"""Rendered watch answers require continuous access to the watch and its OA source."""
import json

import pytest

from agentbridge.core import conversation_tool_catalog as catalog, conversation_tool_store as store
from tests.authorization_fixtures import grant_permissions
from tests.support.native_tool_scenarios import OWNER, mark_rendered
from tests.test_business_watch_service import create
from tests.test_native_watches import GET, LIST, ROUTE, TITLE, lab  # noqa: F401


READ = "oa.workflow.read"
WATCH = "oa.workflow.watch"
OTHER = "yuque.content.read"
GRANTS = {READ, WATCH, OTHER}


def _finish_with_proof(client, monkeypatch, answer, legacy):
    # Reproduce the original source list before sealing so verification uses a real stored proof.
    seal = store.seal
    issued = []

    def issue(service, tid, proof):
        if tid.startswith("history/v1/"):
            if legacy:
                proof = dict(proof, sources=[source for source in proof["sources"] if source[1] != READ])
            issued.append({source[1] for source in proof["sources"]})
        return seal(service, tid, proof)

    with monkeypatch.context() as mp:
        mp.setattr(store, "seal", issue)
        client.finish(answer)
    requirements, = issued
    return requirements


@pytest.mark.parametrize("legacy", [False, True], ids=["current", "watch-only-proof"])
@pytest.mark.parametrize("missing", [READ, WATCH, OTHER])
def test_rendered_watch_text_requires_both_grants_without_interruption(lab, monkeypatch, legacy, missing):
    client, grants = lab.client, lab.service.user_grants
    grant_permissions(grants, OWNER, GRANTS)
    create(lab, subject=OWNER)
    monkeypatch.setenv(catalog.ROUTES, json.dumps([dict(client.rule, **ROUTE, autonomy=True)]))
    client.open("查看我的关注和最近核验状态")
    page, = client.call((LIST, {}))
    item, = page["result"]["items"]
    detail, = client.call((GET, {"watchRef": item["watchRef"]}))
    assert detail["result"]["watch"]["title"] == TITLE
    assert detail["result"]["watch"]["snapshot"]["observed_at"]
    answer = f"《{TITLE}》正在关注中。"
    requirements = _finish_with_proof(client, monkeypatch, answer, legacy)
    mark_rendered(client)
    assert answer in client.view()

    should_remain_visible = missing == OTHER
    grant_permissions(grants, OWNER, GRANTS - {missing})
    assert (answer in client.view()) == should_remain_visible
    grant_permissions(grants, OWNER, GRANTS)
    assert (answer in client.view()) == should_remain_visible
    assert requirements == ({WATCH} if legacy else {READ, WATCH})
    lab.observe.assert_called_once()
