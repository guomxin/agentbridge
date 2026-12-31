"""Cross-system read contracts with synthetic directory, log, telemetry and document pages."""
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

import pytest

from agentbridge.adapters import seeyon_addressbook as address, yuque
from agentbridge.core import conversation_tool_yuque
from tests.test_native_actions import _group
from tests.test_native_cross_endpoint import conversation  # noqa: F401
from tests.test_native_tool_field import MY, TEAM, binding  # noqa: F401
from tests.test_native_tool_oa import GROUPS, OPINIONS, PERSON, _new, _ok, lab  # noqa: F401
from tests.test_native_workflow_lists import setup, _seed, _hint, _query, LAST  # noqa: F401
from tests.test_yuque_adapter import FakeYuqueWorker


@pytest.mark.parametrize("total", [None, 2, 5])
def test_directory_counts_are_not_filled_from_a_page_and_same_names_stay_distinct(lab, total):
    rows = [dict(person_id=str(i), values={"姓名": "李甲", "部门": dept}) for i, dept in [(1, "甲部"), (2, "乙部")]]
    with patch.object(address, "_open_home", return_value=(object(), "42")), \
            patch.object(address, "_read_list", return_value=dict(rows=rows, total=total)):
        raw = address.person_search(object(), base_url="https://oa.invalid", arguments={"query": "李甲"})
    call, _, _ = _new(lab)
    with patch.object(lab[0], "invoke", return_value=_ok(**raw)):
        result = call(PERSON, query="李甲")["result"]
    assert result["count"] == 2 and result.get("source_total") == total
    assert (result["coverage"]["status"] == "complete") is (total == 2)
    assert result["truncated"] is (total != 2)
    first, second = result["items"]
    assert first["personRef"] != second["personRef"] and first["department"] != second["department"]


def test_directory_group_filter_with_missing_path_preserves_actual_match_count(lab):
    frame = Mock()
    frame.evaluate.return_value = [dict(id=str(i), name="巡检组", path=[]) for i in (11, 12)]
    args = dict(keyword="巡检", group_type="private", limit=1)
    with patch.object(address, "_open_home", return_value=(object(), "42")), \
            patch.object(address, "use_direct_reads", return_value=False), \
            patch.object(address, "_wait_for_frame", return_value=frame):
        raw = address.group_list(object(), base_url="https://oa.invalid", arguments=args)
    call, _, _ = _new(lab)
    with patch.object(lab[0], "invoke", return_value=_ok(**raw)):
        result = call(GROUPS, **args)["result"]
    assert result["count"] == 1 and result["matched_count"] == 2 and result["truncated"]


@pytest.mark.parametrize("last", ["one", "empty", "missing", "failure"])
def test_rtu_three_requested_pages_keep_actual_counts_and_failures_separate(binding, last):
    _, _, _, adapters, call = binding
    lighting = adapters["smartlight"]
    count = 6 if last == "empty" else 7
    rows = [dict(rtuId=i, rtuProductModelName="X" if i % 2 else "Y") for i in range(1, count + 1)]
    pages = [dict(total=count, list=rows[i:i+3]) for i in (0, 3, 6)]
    if last == "missing":
        pages[2] = dict(total=7)
    elif last == "failure":
        pages[2] = dict(success=False, list=[])
    with patch.object(lighting, "_principal_context", return_value={"organroleId": "owner"}), \
            patch.object(lighting, "_authorized_post_json", side_effect=pages) as transport:
        results = [call("smartlight_rtu_status_list", page=i, size=3) for i in (1, 2, 3)]
    assert [(c.args[2]["pageNum"], c.args[2]["pageSize"]) for c in transport.call_args_list] == [(1, 3), (2, 3), (3, 3)]
    assert all(r["result"]["count"] == 3 for r in results[:2])
    if last in ("missing", "failure"):
        assert results[-1]["status"] == "unavailable" and "result" not in results[-1]
    else:
        assert sum(r["result"]["count"] for r in results) == count
        returned = [item["model"] for r in results for item in r["result"]["items"]]
        assert returned == [r["rtuProductModelName"] for r in rows]


@pytest.mark.parametrize("total", [None, 2])
def test_rtu_single_returned_candidate_cannot_prove_uniqueness(binding, total):
    _, _, _, adapters, call = binding
    lighting = adapters["smartlight"]
    with patch.object(lighting, "_principal_context", return_value={"organroleId": "owner"}), \
            patch.object(lighting, "_authorized_post_json", return_value=dict(total=total, list=[dict(rtuId=9)])) as api:
        result = call("smartlight_rtu_survey_records", rtu_keyword="东路")["result"]
    assert not result["resolved"] and result["candidateTotal"] == total and api.call_count == 1


@pytest.mark.parametrize("total", [None, 3])
def test_team_member_department_and_last_page_evidence(binding, total):
    _, _, _, adapters, call = binding
    departments = [dict(value=1, label="甲组"), dict(value=2, label="乙组")]
    members = [dict(userId=i, deptId=i, fullname="王甲", username="private-" + str(i)) for i in (1, 2)]
    row = dict(id=3, userId=2, deptId=2, logDate="2026-12-01", projectCode="T1",
               attachments=[dict(id=99, originalFileName="验收记录", url="hidden")])
    with patch.object(adapters["taihua"], "_authorized_json",
                      side_effect=[departments, members, dict(content=[row], totalElements=total)]) as api:
        result = call(TEAM, member="王甲", department="乙组", log_date=row["logDate"], page=2, size=2)["result"]
    params = parse_qs(urlparse(api.call_args.args[2]).query)
    assert params["userId"] == ["2"] and params["deptId"] == ["2"]
    assert result["returnedCount"] == 1 and result["total"] == total
    assert result["hasMore"] is (False if total else None) and not result["coverage"]["complete"]
    assert result["items"][0]["attachments"] == [{"id": "99", "name": "验收记录"}]
    assert "private-" not in str(result) and "hidden" not in str(result)


@pytest.mark.parametrize("extra", [{}, {"username": "other"}, {"userId": 1, "deptId": 8}])
def test_team_display_name_never_proves_member_filter(binding, extra):
    _, _, _, adapters, call = binding
    member = dict(userId=1, fullname="王甲", username="target", deptId=2)
    wrong = dict(id=21, fullname="王甲", content="not-authorized", **extra)
    with patch.object(adapters["taihua"], "_authorized_json",
                      side_effect=[[member], dict(content=[wrong], totalElements=1)]):
        assert call(TEAM, member="王甲") == {"status": "unavailable"}


def test_project_filter_missing_codes_cannot_be_claimed_complete(binding):
    _, _, state, adapters, call = binding
    state["route"] = dict(autonomy=True)
    logs = [dict(id=1, logDate="2026-12-01", projectCode="T1"), dict(id=2, logDate="2026-12-01")]
    with patch.object(adapters["taihua"], "_authorized_json", return_value=logs):
        result = call(MY, project_code="T1", start_date="2026-12-01")["result"]
    assert result["projectFilter"]["missingCode"] == 1 and result["returnedCount"] == 1
    assert result["coverage"]["status"] == "partial" and not result["coverage"]["complete"]


@pytest.fixture
def knowledge():
    return yuque.YuqueCentralAdapter(base_url="https://tc-aiot.yuque.com", organization_id=20020375)


def test_scoped_document_resolution_uses_whole_catalog_and_stable_ties(knowledge):
    class Reordered(FakeYuqueWorker):
        def request(self, method, url, **kwargs):
            response = super().request(method, url, **kwargs)
            if urlparse(url).path == "/api/docs":
                first = response["json"]["data"][0]
                rows = [dict(first, id=i, slug="doc-" + str(i), title="常规文档") for i in range(1, 501)] + [first]
                rows[0]["title"] = first["title"]
                if len(self.urls) == 4:
                    rows.reverse()
                response["json"]["data"] = rows
            return response
    worker = Reordered()
    args = dict(book="共享文档", sort="title_asc", limit=500)
    pages = [knowledge.list_documents(worker, dict(args, page=i)) for i in (1, 2)]
    assert [p["count"] for p in pages] == [500, 1]
    assert len({item["id"] for page in pages for item in page["items"]}) == 501
    with pytest.raises(ValueError, match="ambiguous"):
        knowledge.read_document(worker, dict(book=args["book"], document="对接设备清单"))
    read = knowledge.read_document(worker, dict(book=args["book"], document="262116028"))
    assert read["document"]["id"] == "262116028" and "设备清单" in read["content"]


@pytest.mark.parametrize("change", [dict(id=777), dict(slug="other"), dict(book_id=777),
                                    dict(content_updated_at="2026-12-31T00:00:00Z")])
def test_yuque_rejects_changed_document_identity_or_revision_before_render(knowledge, change):
    class Changed(FakeYuqueWorker):
        def request(self, method, url, **kwargs):
            response = super().request(method, url, **kwargs)
            path = urlparse(url).path
            if path == "/api/docs":
                response["json"]["data"][0]["content_updated_at"] = "2026-12-30T00:00:00Z"
            elif path.startswith("/api/docs/"):
                response["json"]["data"].update(change)
            return response
    with patch.object(knowledge, "_render_document") as render, pytest.raises(yuque.YuqueSessionCheckUnavailable):
        knowledge.read_document(Changed(), dict(book="共享文档", document="对接设备清单"))
    render.assert_not_called()


def test_search_cannot_attach_a_same_name_book_or_expose_a_snippet(knowledge):
    class Ambiguous(FakeYuqueWorker):
        def request(self, method, url, **kwargs):
            response = super().request(method, url, **kwargs)
            if urlparse(url).path == "/api/zsearch":
                data = response["json"]["data"]
                data.pop("totalHits")
                data["hits"][0].pop("url")
            return response
    books = [dict(id=str(i), name="共享文档", slug="book-" + str(i)) for i in (1, 2)]
    with patch.object(knowledge, "_public_area", return_value=(dict(login="org"), books)):
        raw = knowledge.search_documents(Ambiguous(), {"query": "设备"})
    result = conversation_tool_yuque._result("yuque_document_search", raw)["result"]
    assert result["truncated"] and result.get("total") is None
    assert result["items"][0]["book"]["id"] == "" and "snippet" not in str(result)


@pytest.mark.parametrize("changed", [False, True])
def test_original_oa_row_opinions_continue_past_100_only_on_same_revision(setup, changed):
    _seed(setup, 2)
    _query(setup)
    op, view = setup.start(LAST, "单独查看第 2 条的全部审批意见")
    ref = _hint(view)["items"][1]["rowRef"]
    opinions = [dict(opinion=str(i)) for i in range(1, 102)]
    with patch.object(setup.service.adapter, "_render_workflow_source_detail",
                      return_value=dict(workflow=opinions)) as read:
        view, (out,) = _group(op, view, (OPINIONS, dict(rowRef=ref, limit=60)))
        first = out["result"]
        assert first["count"] == 60 and first["available_count"] == 101 and first["canContinueOpinions"]
        assert "opinion_revision" not in str(view) and "opinion_offset" not in str(view)
        if changed:
            opinions[-1]["opinion"] = "新版末项不得混入"
        view, (out,) = _group(op, view, (OPINIONS, dict(rowRef=ref, limit=60, continueOpinions=True)))
        assert read.call_count == 2
        if changed:
            assert "新版末项不得混入" not in str(view) and out["status"] != "succeeded"
        else:
            last = out["result"]
            assert last["count"] == 41 and last["offset"] == 60 and not last["has_more"]
            assert first["items"] + last["items"] == opinions
        with setup.service.tasks._connect() as db:
            assert not db.execute("SELECT 1 FROM conversation_actions").fetchone()
