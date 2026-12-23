import shlex
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import codex_restore as restore


class RestoreTests(unittest.TestCase):
    def test_round_trip(self):
        thread = "12345678-1234-1234-1234-123456789abc"
        layout = """launch 'kitty-unserialize-data={"id": 1}' --cwd=/tmp bash"""
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            db = sqlite3.connect(home / "state_5.sqlite")
            db.execute("CREATE TABLE threads (id, cwd, archived)")
            db.execute("INSERT INTO threads VALUES (?, ?, 0)", (thread, directory))
            db.commit()
            db.close()
            for binary in ("codex", restore.DEBUG):
                for args, expected in [
                    ([], []),
                    (["--yolo", "-m", "example", "prompt"], ["--yolo", "--model=example"]),
                    (["resume", thread, "--dangerously-bypass-approvals-and-sandbox"],
                     ["--dangerously-bypass-approvals-and-sandbox"]),
                    (["-a", "on-request", "-s", "workspace-write", "-p", "work"],
                     ["--ask-for-approval=on-request", "--sandbox=workspace-write", "--profile=work"]),
                    (["--config", "key=secret", "--", "--yolo"], []),
                ]:
                    saved = restore.identify(home, thread, "", [binary, *args])
                    line = shlex.split(restore.rewrite(layout, {1: saved}, ["0", "-"]))
                    params = line[line.index(restore.HELPER) + 1:]
                    self.assertEqual(params[4:], ["0", "-", *expected])
                    with patch.object(restore.os, "execvpe") as launch, patch.object(
                            restore.os, "chdir"), patch.object(Path, "is_file", return_value=True):
                        restore.resume(*params)
                    _, argv, env = launch.call_args.args
                    self.assertEqual(argv, [binary, "resume", *expected, thread])
                    self.assertEqual(env["CODEX_HOME"], directory)
                    self.assertEqual(restore.resume_options(argv[1:]), expected)

    def test_reject_unexpected_snapshot_arguments(self):
        with self.assertRaisesRegex(ValueError, "options"):
            restore.resume("", "", "", "normal", "0", "-", "--config", "key=value")
