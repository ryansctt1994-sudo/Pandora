"""
automerge_script.py used to merge feature/autoboost into main and `git push`
whenever three log files lacked four error words. It must now refuse
without running any git command, whatever the health check says.
"""

import io
import os
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import automerge_script  # noqa: E402


class TestAutomergeDisabled(unittest.TestCase):
    def test_merge_refuses_without_running_git(self):
        with mock.patch.object(automerge_script.subprocess, "run") as run, \
                redirect_stdout(io.StringIO()) as out:
            self.assertFalse(automerge_script.merge_to_production_branch("~/Pandora"))
        run.assert_not_called()
        self.assertIn("Refused", out.getvalue())

    def test_healthy_boot_still_does_not_merge(self):
        with mock.patch.object(automerge_script, "all_systems_healthy", return_value=True), \
                mock.patch.object(automerge_script.time, "sleep"), \
                mock.patch.object(automerge_script.subprocess, "run") as run, \
                redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as stop:
                automerge_script.run_boot_merge()
        run.assert_not_called()
        self.assertNotEqual(stop.exception.code, 0)

    def test_status_declared(self):
        self.assertEqual(automerge_script.STATUS, "DISABLED_REQUIRES_HUMAN_REVIEW")


if __name__ == "__main__":
    unittest.main()
