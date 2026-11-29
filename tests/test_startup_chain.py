"""
Regression tests for the boot chain launch.sh runs (startup/).

Reproduced on the previous source:
  * startup/pandora_launcher.py failed with ModuleNotFoundError
    (core_principles), so every boot fell through to safe mode;
  * startup/safe_mode.py with stdin=/dev/null -- how systemd starts it --
    caught EOFError as a generic error and printed 735,424 lines in 2
    seconds without stopping.

The scripts are run as subprocesses with stdin closed and a hard timeout,
as systemd would run them. They only print; they touch nothing else.
"""

import io
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STARTUP = os.path.join(ROOT, "startup")


def run(script, stdin=subprocess.DEVNULL, input_text=None, timeout=10):
    return subprocess.run(
        [sys.executable, script], cwd=STARTUP, stdin=None if input_text else stdin,
        input=input_text, capture_output=True, text=True, timeout=timeout)


class TestStartupChain(unittest.TestCase):
    def test_launcher_starts_from_startup_dir(self):
        result = run("pandora_launcher.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Pandora Orchestrator Starting", result.stdout)

    def test_safe_mode_exits_without_a_terminal(self):
        result = run("safe_mode.py")  # raises TimeoutExpired if it loops
        self.assertEqual(result.returncode, 0)
        self.assertLess(len(result.stdout.splitlines()), 50)
        self.assertIn("no interactive input", result.stdout)

    def test_safe_mode_hands_off_to_launcher(self):
        result = run("safe_mode.py", input_text="hello\npandora\nexit\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("heard: hello", result.stdout)
        self.assertIn("launching from Safe Mode", result.stdout)

    def test_repeated_errors_stop_the_loop(self):
        sys.path.insert(0, STARTUP)
        try:
            import safe_mode
        finally:
            sys.path.remove(STARTUP)
        calls = []

        class Runaway(BaseException):
            """Not an Exception, so the loop's `except Exception` cannot
            swallow it the way it swallowed every error before the fix."""

        def failing_input(_prompt):
            calls.append(1)
            if len(calls) > 100:
                raise Runaway("loop did not stop after 100 errors")
            raise RuntimeError("terminal glitch")

        with mock.patch("builtins.input", failing_input), redirect_stdout(io.StringIO()):
            try:
                with self.assertRaises(SystemExit) as stop:
                    safe_mode.main()
            except Runaway as runaway:
                self.fail(str(runaway))
        self.assertEqual(stop.exception.code, 1)
        self.assertEqual(len(calls), safe_mode.MAX_CONSECUTIVE_ERRORS)



class TestLaunchScript(unittest.TestCase):
    def test_boot_does_not_start_host_security_scripts(self):
        """Regression (PAN-031): launch.sh started the AV installer and the
        iptables firewall in the background on every boot."""
        with open(os.path.join(ROOT, "launch.sh")) as handle:
            commands = [line.split("#")[0] for line in handle]
        executed = " ".join(commands)
        self.assertNotIn("security/", executed)
        self.assertIn("python3 pandora_launcher.py", executed)  # control: the boot chain is intact

    def test_launch_script_parses(self):
        result = subprocess.run(["bash", "-n", os.path.join(ROOT, "launch.sh")],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

if __name__ == "__main__":
    unittest.main()
