import json
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "Resources"))
import mentionbar_herdr_worker as worker


ITEM = {"id": "a3" * 32, "repository": "owner/repo", "number": 71}
PANE = {"tab_id": "w8:t1", "workspace_id": "w8", "pane_id": "w8:p2", "terminal_id": "t1"}
SID = worker.worker_session_id(ITEM["id"])
LABEL = "repo #71"
STARTING = LABEL + " · starting " + ITEM["id"][:12]


class WorkerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.state = patch.object(worker, "STATE", self.home / "state.sqlite3")
        self.state.start()
        self.addCleanup(self.state.stop)

    def list_worker_tools(self):
        with closing(worker.startup_db()) as db, db:
            db.execute("INSERT INTO herdr_worker_startups(id) VALUES (?)", (ITEM["id"],))
        worker.mark_tools_listed(ITEM["id"])

    def test_cli_restricts_tools_and_waits_for_mcp_before_first_turn(self):
        args = worker.claude_arguments(ITEM["id"], SID, LABEL)
        cfg = json.loads(args[args.index("--mcp-config") + 1])["mcpServers"]
        self.assertEqual(list(cfg), ["mentionbar"])
        self.assertIs(cfg["mentionbar"]["alwaysLoad"], True)
        self.assertEqual(cfg["mentionbar"]["args"][-2:], ["--worker", ITEM["id"]])
        self.assertEqual(args[args.index("--tools") + 1], "")
        self.assertEqual(args[args.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(set(args[args.index("--allowedTools") + 1].split(",")), {
            "mcp__mentionbar__get_review_context", "mcp__mentionbar__submit_review_findings",
            "mcp__mentionbar__acknowledge_review", "mcp__mentionbar__post_held_review",
            "mcp__mentionbar__get_graded_review", "mcp__mentionbar__read_review_file",
            "mcp__mentionbar__search_review_source"})
        hook = json.loads(args[args.index("--settings")+1])["hooks"]["Stop"][0]["hooks"][0]["command"]
        self.assertIn("mentionbar_review_stop.py", hook)
        self.assertIn(ITEM["id"], hook)
        self.assertIn("--strict-mcp-config", args)
        self.assertFalse(any(arg.startswith("Review MentionBar request") for arg in args))

    def test_worker_identity_is_stable_and_each_new_request_has_a_distinct_uuid(self):
        self.assertEqual(SID, worker.worker_session_id(ITEM["id"]))
        self.assertNotEqual(SID, worker.worker_session_id("96" * 32))
        with self.assertRaises(ValueError):
            worker.worker_session_id("abc --fake")

    @patch.object(worker.nav, "herdr")
    def test_first_request_uses_root_pane_of_new_unfocused_workspace(self, cli):
        cli.side_effect = [{"workspaces": []}, {"tab": {"tab_id": "w8:t1"}, "root_pane": PANE}, {}]
        self.assertEqual(worker.worker_pane("default", STARTING, Path("/Code")), PANE)
        self.assertIn("--no-focus", cli.call_args_list[1].args)
        self.assertEqual(cli.call_args_list[-1].args[-3:], ("rename", "w8:t1", STARTING))

    @patch.object(worker.nav, "herdr")
    def test_human_named_tab_never_receives_another_request(self, cli):
        cli.side_effect = [{"workspaces": [{"label": "MentionBar", "workspace_id": "w8"}]},
                           {"tabs": [{"label": LABEL, "tab_id": "user-owned"}]}, {"root_pane": PANE}]
        self.assertEqual(worker.worker_pane("default", STARTING, Path("/Code")), PANE)
        self.assertIn("create", cli.call_args.args)
        self.assertIn("--no-focus", cli.call_args.args)

    @patch.object(worker.nav, "herdr")
    def test_recover_reserved_tab_only_when_unambiguous(self, cli):
        workspaces = {"workspaces": [{"label": "MentionBar", "workspace_id": "w8"}]}
        tabs = {"tabs": [{"label": STARTING, "tab_id": "w8:t1"}]}
        cli.side_effect = [workspaces, tabs, {"panes": [PANE]}]
        self.assertEqual(worker.worker_pane("default", STARTING, Path("/Code")), PANE)
        cli.side_effect = [workspaces, tabs, {"panes": [PANE, dict(PANE, pane_id="w8:p9")]}]
        with self.assertRaises(worker.nav.NavigationError):
            worker.worker_pane("default", STARTING, Path("/Code"))

    @patch.object(worker.nav, "herdr")
    @patch.object(worker, "time")
    def test_rerequest_has_a_readable_time_but_user_renames_are_preserved(self, clock, cli):
        clock.strftime.return_value = " · Dec 10 16:27"
        cli.side_effect = [{"tabs": [{"tab_id": "w8:t2", "label": LABEL}, {"tab_id": "w8:t1", "label": STARTING}]}, {}]
        self.assertEqual(worker.finish_launch("default", PANE, SID, STARTING, LABEL)["claude_session"], SID)
        self.assertEqual(cli.call_args.args[-1], "repo #71 · Dec 10 16:27")
        cli.reset_mock()
        cli.side_effect = [{"tabs": [{"tab_id": "w8:t1", "label": "My review"}]}]
        worker.finish_launch("default", PANE, SID, STARTING, LABEL)
        self.assertEqual(cli.call_count, 1)

    @patch.object(worker.subprocess, "run")
    @patch.object(worker, "worker_pane")
    @patch.object(worker, "deliver")
    @patch.object(worker.nav, "herdr", return_value={"tabs": []})
    @patch.object(worker, "owns_session", return_value=True)
    @patch.object(worker.nav, "candidates", return_value=[PANE])
    def test_existing_verified_session_wins_after_a_move_or_restart(self, candidates, owns, cli, deliver, new, launch):
        self.assertEqual(worker.ensure_worker(ITEM)["pane"], "w8:p2")
        owns.assert_called_once_with("default", PANE, SID)
        new.assert_not_called()
        launch.assert_not_called()

    @patch.object(worker.nav, "herdr")
    @patch.object(worker.nav, "session_id", return_value=SID)
    def test_mcp_readiness_matches_server_pid_request_and_foreground_claude(self, registry, cli):
        t = worker.nav.destination("default", PANE, SID)
        cli.side_effect = [{"process_info": {"foreground_process_group_id": 11,
                           "foreground_processes": [{"pid": 14, "argv": ["python", "--worker", ITEM["id"]]}]}},
                           {"agent": {**PANE, "agent_status": "idle"}}]
        self.assertTrue(worker.ready_agent(t, ITEM["id"], 14))
        cli.side_effect = [{"process_info": {"foreground_process_group_id": 11,
                           "foreground_processes": [{"pid": 15, "argv": ["python", "--worker", ITEM["id"]]}]}}]
        self.assertFalse(worker.ready_agent(t, ITEM["id"], 14))
        registry.return_value = worker.worker_session_id("18" * 32)
        cli.side_effect = [{"process_info": {"foreground_process_group_id": 11,
                           "foreground_processes": [{"pid": 14, "argv": ["python", "--worker", ITEM["id"]]}]}}]
        self.assertFalse(worker.ready_agent(t, ITEM["id"], 14))

    @patch.object(worker.nav, "herdr")
    @patch.object(worker, "ready_agent", return_value=True)
    @patch.object(worker, "first_turn", return_value=None)
    def test_only_one_prompt_even_if_user_closes_the_delivered_tab(self, turn, ready, cli):
        target = worker.nav.destination("default", PANE, SID)
        self.list_worker_tools()
        cli.side_effect = [{}, {"agent": PANE}, {}]
        worker.deliver(target, ITEM["id"], self.home)
        self.assertEqual(cli.call_args.args[2:4], ("agent", "prompt"))
        self.assertIn("post_held_review", cli.call_args.args[-1])
        cli.reset_mock()
        self.assertEqual(worker.ensure_worker(ITEM), target)
        cli.assert_not_called()

    @patch.object(worker.nav, "herdr")
    @patch.object(worker, "first_turn")
    def test_crash_after_admission_and_manual_conversation_are_never_prompted_again(self, first, cli):
        target = worker.nav.destination("default", PANE, SID)
        self.list_worker_tools()
        first.return_value = "occupied"
        with self.assertRaisesRegex(worker.nav.NavigationError, "already started"):
            worker.deliver(target, ITEM["id"], self.home)
        first.return_value = "sent"
        worker.deliver(target, ITEM["id"], self.home)
        self.assertEqual(worker.ensure_worker(ITEM), target)
        cli.assert_not_called()

    def test_missing_state_directory_never_breaks_tools_list_handshake(self):
        self.state.stop()
        with patch.object(worker, "STATE", Path("/dev/null/no-directory")):
            worker.mark_tools_listed(ITEM["id"])
            worker.mark_tools_listed("invalid")

    def test_unassigned_mcp_process_cannot_record_startup(self):
        worker.mark_tools_listed(ITEM["id"])
        self.assertFalse(worker.STATE.exists())
        with closing(worker.startup_db()) as db:
            worker.mark_tools_listed(ITEM["id"])
            self.assertEqual(db.execute("SELECT count(*) FROM herdr_worker_startups").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
