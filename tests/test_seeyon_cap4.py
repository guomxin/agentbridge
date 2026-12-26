import unittest
from unittest.mock import Mock, patch

from agentbridge.adapters.seeyon_cap4 import wait_for_cap4_interactive, wait_for_saved_draft_page


class Cap4DraftNavigationTests(unittest.TestCase):
    def test_fast_redirect_waits_for_document_without_waiting_for_another_navigation(self):
        page = Mock(url="https://oa.example.test/collaboration.do?from=waitSend")
        self.assertTrue(wait_for_saved_draft_page(page, timeout_seconds=2))
        page.wait_for_load_state.assert_called_once_with("domcontentloaded", timeout=5000)
        page.wait_for_url.assert_not_called()
        page.wait_for_timeout.assert_not_called()

    def test_delayed_redirect_uses_exact_url_condition_and_checks_final_document(self):
        page = Mock(url="https://oa.example.test/collaboration.do?from=templateNewColl")

        def navigate(predicate, *, wait_until, timeout):
            self.assertFalse(predicate(page.url))
            self.assertFalse(predicate("https://oa.example.test/?other=waitSend"))
            self.assertTrue(predicate("https://oa.example.test/?method=newColl&from=waitSend"))
            self.assertEqual((wait_until, timeout), ("domcontentloaded", 9000))
            page.url = "https://oa.example.test/?method=login"

        page.wait_for_url.side_effect = navigate
        self.assertFalse(wait_for_saved_draft_page(page, timeout_seconds=9))
        page.wait_for_url.assert_called_once()
        page.wait_for_timeout.assert_not_called()


class Cap4InteractiveWaitTests(unittest.TestCase):
    def test_unblocked_form_checks_both_roots_once_per_poll(self):
        page, frame = FakePage(), FakeRoot()
        wait_for_cap4_interactive(page, frame)
        self.assertEqual((page.probes, frame.probes, page.wait_count), (6, 6, 5))
        wait_for_cap4_interactive(page, frame, already_settled=True)
        self.assertEqual((page.probes, frame.probes, page.wait_count), (7, 7, 5))

    def test_new_interruptions_restart_full_wait_after_read_only_checks(self):
        page, frame = FakePage(), FakeRoot(button=True, mask=True)
        wait_for_cap4_interactive(page, frame, already_settled=True)
        self.assertEqual(frame.click_count, 1)
        self.assertEqual(page.wait_count, 6)

    def test_dismisses_message_and_waits_for_loading_overlay(self):
        page = FakePage()
        frame = FakeRoot(button=True, mask=True, loading=True)
        page.frame = frame

        wait_for_cap4_interactive(
            page,
            frame,
            timeout_seconds=1,
            settle_polls=1,
        )

        self.assertEqual(frame.click_count, 1)
        self.assertEqual(page.wait_count, 1)

    def test_raises_requested_contract_error_when_overlay_stays_visible(self):
        page = FakePage()
        frame = FakeRoot(mask=True)

        with (
            patch(
                "agentbridge.adapters.seeyon_cap4.time.monotonic",
                side_effect=[0, 0, 2],
            ),
            self.assertRaisesRegex(FakeContractError, "business-trip form"),
        ):
            wait_for_cap4_interactive(
                page,
                frame,
                error_type=FakeContractError,
                context="The OA business-trip form",
                timeout_seconds=1,
                settle_polls=1,
            )


class FakeContractError(RuntimeError):
    pass


class FakePage:
    def __init__(self):
        self.frame = None
        self.wait_count = 0
        self.probes = 0

    def locator(self, selector):
        return FakeLocator(self, selector)

    def wait_for_timeout(self, _milliseconds):
        self.wait_count += 1
        if self.frame is not None:
            self.frame.loading = False


class FakeRoot:
    def __init__(self, *, button=False, mask=False, loading=False):
        self.button = button
        self.mask = mask
        self.loading = loading
        self.click_count = 0
        self.probes = 0

    def locator(self, selector):
        return FakeLocator(self, selector)


class FakeLocator:
    def __init__(self, root, selector):
        self.root = root
        self.selector = selector

    @property
    def first(self):
        return self

    def count(self):
        self.root.probes += 1
        controls = {
            '[id$="ok_msg_btn_first"]:visible': "button",
            ".mask.mask_msg:visible": "mask",
            ".cap4-loading:visible": "loading",
        }
        return sum(getattr(self.root, controls[item.strip()], False) for item in self.selector.split(","))

    def click(self, **_kwargs):
        self.root.click_count += 1
        self.root.button = False
        self.root.mask = False


if __name__ == "__main__":
    unittest.main()
