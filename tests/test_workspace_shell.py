from html.parser import HTMLParser
from pathlib import Path
import re
import unittest


_STATIC = Path(__file__).resolve().parents[1] / "agentbridge" / "workspace" / "static"


class _WorkspaceShell(HTMLParser):
    def __init__(self, page):
        super().__init__()
        self.ids = set()
        self.chat_header_buttons = []
        self.host_selectors = []
        self.form = None
        self.chat_section = False
        self.chat_header = False
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if attrs.get("id"):
            self.ids.add(attrs["id"])
        if tag == "section" and attrs.get("id") == "view-chat":
            self.chat_section = True
        if tag == "header" and self.chat_section:
            self.chat_header = True
        if tag == "button" and self.chat_header:
            self.chat_header_buttons.append(attrs.get("id"))
        if tag == "form":
            self.form = attrs.get("id")
        if tag == "select" and attrs.get("id") == "workspace-host":
            self.host_selectors.append((self.form, attrs.get("aria-label")))

    def handle_endtag(self, tag):
        if tag == "form":
            self.form = None
        if tag == "header":
            self.chat_header = False
        if tag == "section":
            self.chat_section = False


class WorkspaceShellTests(unittest.TestCase):
    def test_header_keeps_current_actions_separate_from_defaults(self):
        shell = _WorkspaceShell((_STATIC / "index.html").read_text(encoding="utf-8"))
        self.assertEqual(shell.chat_header_buttons, [
            "thread-drawer-open", "thread-rename", "thread-inline-save", "thread-inline-back",
            "conversation-open", "memory-open", "refresh-chat",
        ])
        self.assertTrue({"thread-settings", "thread-defaults", "thread-sync-state", "thread-edit"} <= shell.ids)
        page = (_STATIC / "index.html").read_text(encoding="utf-8")
        menu = page.split('id="thread-edit"', 1)[1].split("</dialog>", 1)[0]
        self.assertNotIn("同步", menu)
        self.assertNotIn("template-mode", menu)
        self.assertIn('id="thread-telegram" hidden', page)
        self.assertIn('id="thread-settings"', page.split('id="thread-new"', 1)[1].split('</aside>', 1)[0])
        self.assertEqual(shell.host_selectors, [("chat-form", "选择宿主")])
        self.assertTrue({"chat-form", "chat-messages", "attach-image", "refresh-chat"} <= shell.ids)

    def test_initialization_does_not_reference_removed_controls(self):
        shell = _WorkspaceShell((_STATIC / "index.html").read_text(encoding="utf-8"))
        script = (_STATIC / "workspace.js").read_text(encoding="utf-8")
        reset = script.split("function resetWorkspaceState(", 1)[1].split("async function bootstrap()", 1)[0]
        bindings = script.split("function bindActions() {", 1)[1].split("function showAuth()", 1)[0]
        # A stale synchronous selector here would prevent login or workspace
        # initialization, even if the removed button no longer appears in HTML.
        for control_id in re.findall(r'\$\(["\']#([a-zA-Z0-9_-]+)["\']\)', reset + bindings):
            with self.subTest(control_id=control_id):
                self.assertIn(control_id, shell.ids)


if __name__ == "__main__":
    unittest.main()
