import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


RESOURCES = Path(__file__).resolve().parents[1] / "Resources"


class LauncherTests(unittest.TestCase):
    def launch(self, *args):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "project"
            project.mkdir()
            fake = root / "claude"
            fake.write_text("#!/usr/bin/python3\nimport json, os, sys\nprint(json.dumps([os.getcwd(), sys.argv[1:]]))\n")
            fake.chmod(0o700)
            launcher = root / "mentionbar-claude"
            launcher.symlink_to(RESOURCES / "Claude PR Listener.command")
            result = subprocess.run([launcher, *args], cwd=project, check=True, capture_output=True,
                                    env={**os.environ, "HOME": directory, "PATH": directory})
            cwd, flags = json.loads(result.stdout)
            config = json.loads(flags[flags.index("--mcp-config") + 1])["mcpServers"]["mentionbar"]
            self.assertEqual(config["args"], ["-I", str(RESOURCES / "mentionbar_mcp.py"), "--channel"])
            self.assertEqual(flags[flags.index("--dangerously-load-development-channels") + 1], "server:mentionbar")
            self.assertNotIn("--dangerously-skip-permissions", flags)
            return Path(cwd).relative_to(root.resolve()).as_posix(), flags

    def test_existing_session_keeps_its_tools_and_directory(self):
        for args in [("--continue",), ("--resume",), ("--resume", "existing-session")]:
            cwd, flags = self.launch(*args)
            self.assertEqual(cwd, "project")
            self.assertEqual(flags[-len(args):], list(args))
            self.assertNotIn("--strict-mcp-config", flags)

    def test_new_listener_only_uses_review_tools(self):
        cwd, flags = self.launch()
        self.assertEqual(cwd, "Library/Application Support/MentionBar/Claude Reviews")
        self.assertIn("--strict-mcp-config", flags)
        self.assertEqual(flags[flags.index("--tools") + 1], "")
