import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Resources"))
import mentionbar_herdr as nav


SID = "00000000-0000-4000-8000-000000000001"
AGENT = {"workspace_id": "w1", "tab_id": "w1:t2", "pane_id": "w1:p3", "terminal_id": "term1"}
TARGET = nav.destination("default", AGENT, SID)


class NavigationTests(unittest.TestCase):
    def setUp(self):
        self.sessions = self.stub("sessions", {"default": {"name": "default"}})
        self.candidates = self.stub("candidates", [AGENT])
        self.processes = self.stub("pane_processes", [11])
        self.session = self.stub("session_id", SID)
        self.command = self.stub("herdr", {"agent": AGENT})
        self.activate = self.stub("activate_terminal", None)

    def stub(self, name, result):
        p = patch.object(nav, name, return_value=result)
        self.addCleanup(p.stop)
        return p.start()

    def test_exact_pane_and_session_are_raised(self):
        self.assertEqual(nav.jump(TARGET), {"ok": True})
        self.command.assert_called_once_with("--session", "default", "agent", "focus", "w1:p3")
        self.activate.assert_called_once_with({"name": "default"})

    def test_reused_pane_is_never_focused(self):
        self.session.return_value = "00000000-0000-4000-8000-000000000002"
        with self.assertRaises(nav.NavigationError):
            nav.jump(TARGET)
        self.command.assert_not_called()
        self.activate.assert_not_called()

    def test_resumed_session_can_be_in_a_different_tab(self):
        moved = dict(AGENT, pane_id="w1:p7", terminal_id="term7")
        self.candidates.return_value = [moved]
        self.command.return_value = {"agent": moved}
        self.assertEqual(nav.jump(TARGET), {"ok": True})
        self.command.assert_called_once_with("--session", "default", "agent", "focus", "w1:p7")

    def test_no_guess_when_several_resumed_panes_match(self):
        self.candidates.return_value = [dict(AGENT, pane_id=f"w1:p{i}", terminal_id=f"term{i}") for i in (8, 9)]
        with self.assertRaisesRegex(nav.NavigationError, "several"):
            nav.jump(TARGET)
        self.command.assert_not_called()

    def test_closed_server_or_invalid_id_cannot_change_focus(self):
        for target in (dict(TARGET, session="closed"), dict(TARGET, claude_session="invalid"), {}):
            with self.assertRaises(nav.NavigationError):
                nav.jump(target)
        self.command.assert_not_called()


class HostTests(unittest.TestCase):
    @patch.object(nav, "herdr_command", return_value=["herdr", "pane", "read"])
    @patch.object(nav, "run")
    def test_hidden_draft_has_specific_search_guidance_without_terminal_input(self, run, command):
        run.return_value = "Already handled PR #18001"
        self.assertIn("type 1800", nav.transcript_hint("default", "w1:p1", 1800))
        command.assert_called_once_with("--session", "default", "pane", "read", "w1:p1", "--source", "visible")
        run.return_value = "Post the feedback on pull request 1800 in org/repo?"
        self.assertIsNone(nav.transcript_hint("default", "w1:p1", 1800))

    def test_only_the_client_of_the_named_server_is_activated(self):
        sockets = """p10
f3
d0xA1
n/home/u/herdr/herdr-client.sock
p11
f3
d0xA2
n/home/u/herdr/sessions/other/herdr-client.sock
p31
f7
d0xB1
n->0xA1
p32
f7
d0xB2
n->0xA2"""
        rows = {31: (30, "ttys004", "herdr"), 30: (29, "ttys004", "zsh"),
                29: (1, "??", "/Applications/TopTerm.app/Contents/MacOS/TopTerm"),
                32: (28, "ttys007", "herdr"), 28: (1, "??", "/Applications/Terminal.app/Contents/MacOS/Terminal")}
        self.assertEqual(nav.client_hosts({"session_dir": "/home/u/herdr"}, rows, sockets),
                         {(29, "/Applications/TopTerm.app")})
        self.assertEqual(nav.client_hosts({"session_dir": "/home/u/unknown"}, rows, sockets), set())


if __name__ == "__main__":
    unittest.main()
