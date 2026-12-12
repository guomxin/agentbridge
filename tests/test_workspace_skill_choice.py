"""Workspace selections survive queueing and cannot replace the original question."""
from tempfile import TemporaryDirectory
from unittest.mock import patch
import unittest

from agentbridge.core.business_skills import skill_catalog
from agentbridge.workspace.application import WorkspaceApplication
from agentbridge.workspace.server import _chat_host_selection
from agentbridge.workspace.stores import WorkspaceConflictError
from tests.test_workspace import FakeGateway, _create_account, _service


class ChoiceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.service = _service(temp.name)
        self.account = _create_account(self.service, user_subject="user-a", username="alice",
                                       endpoint_key="telegram:*:alice")
        self.app = WorkspaceApplication(service=self.service, gateway=FakeGateway())
        self.addCleanup(self.app.close)
        self.service.skills.save("user:user-a", {"oa-work-log": {"profiles": ["preview"]}},
                                 expected_revision=0, actor="admin", reason="fixture")
        self.choice = {"skill_id": "oa-work-log", "profile": "preview",
                       "version": self.service.skills.current("oa-work-log")["manifest"]["version"]}

    def accept(self, choice, **kwargs):
        with patch.object(self.app, "_ensure_dispatch_worker"):
            self.app.send_chat_stream(self.account, message="把我的已办整理成草稿。", idempotency_key="choice",
                                      **_chat_host_selection({"skillChoice": choice}), **kwargs)
        return self.service.workspace.list_host_dispatches(user_subject="user-a")[0]

    def test_pinned_user_message_reuse_and_revocation(self):
        dispatch = self.accept(self.choice)
        self.assertEqual(self.app._host_dispatch_payload(dispatch)[0], "把我的已办整理成草稿。")
        self.assertEqual(self.app._host_dispatch_payload(dispatch, for_host=True)[0],
                         f"只使用技能 ID：oa-work-log@{self.choice['version']}，模式：preview，请求：把我的已办整理成草稿。")
        with self.assertRaises(WorkspaceConflictError):
            self.accept({"disabled": True})
        self.service.skills.save("user:user-a", {}, expected_revision=1, actor="admin", reason="revoke")
        self.assertEqual(self.accept(self.choice)["dispatch_id"], dispatch["dispatch_id"])
        with self.assertRaises(ValueError):
            self.app._host_dispatch_payload(dispatch, for_host=True)

    def test_no_fallback_on_invalid_or_unavailable_choice(self):
        for choice in (False, {}, {"disabled": 1}, {"disabled": True, **self.choice},
                       {**self.choice, "skill_id": "missing"}, {**self.choice, "profile": "fill"},
                       {**self.choice, "source_id": "other"}, {**self.choice, "version": "5.6.7"}):
            with self.subTest(choice=choice), self.assertRaises(ValueError):
                self.accept(choice)
        self.assertEqual(self.service.workspace.list_host_dispatches(user_subject="user-a"), [])
        with self.assertRaises(ValueError):
            self.accept(self.choice, skill_trial={"draft_id": "d", "expected_revision": 1, "profile": "use"})
        dispatch = self.accept({"disabled": True})
        self.assertTrue(self.app._host_dispatch_payload(dispatch, for_host=True)[0].startswith("本轮不使用任何助手，"))

    def test_source_display_and_selection_are_scoped(self):
        self.service.skills.save("user:user-a", {"log-review":{"profiles":["review"]}},
                                 expected_revision=1, actor="admin", reason="fixture")
        with patch("agentbridge.database.independent.IndependentDatabase.catalog", return_value={"sources":[
            {"source_id":"logs", "name":"日志", "capabilities":[{"name":"database.directory"},
                                                               {"name":"database.logs.query"}]},
            {"source_id":"other", "name":"其他", "capabilities":[]},
        ]}):
            names = skill_catalog(self.service, "user-a", source_names=True)["source_names"]
            self.assertEqual(names, {"logs":"日志"})
            choice = {"skill_id":"log-review", "version":self.service.skills.current("log-review")["manifest"]["version"]}
            with self.assertRaises(ValueError):
                self.accept({**choice, "source_id":"other"})
            dispatch = self.accept({**choice, "source_id":"logs"})
            self.assertIn("来源：logs，请求：", self.app._host_dispatch_payload(dispatch, for_host=True)[0])
