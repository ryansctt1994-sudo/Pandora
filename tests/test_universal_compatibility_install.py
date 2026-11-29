"""
universal_compatibility installed packages by formatting the name into a
shell=True command; the system path ran it under sudo. A name such as
"x; touch PWNED" therefore ran a second command (as root, for system
packages). Names are now validated and passed as an argument list.

subprocess.run is mocked throughout: nothing is installed.
"""

import io
import os
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import universal_compatibility as uc  # noqa: E402


def layer():
    with redirect_stdout(io.StringIO()):
        cls = next(getattr(uc, name) for name in dir(uc)
                   if isinstance(getattr(uc, name), type) and hasattr(getattr(uc, name), "install_dependency"))
        return cls()


class TestInstallDependency(unittest.TestCase):
    def setUp(self):
        self.layer = layer()

    def run_install(self, name, kind):
        ok = mock.Mock(returncode=0)
        with mock.patch.object(uc.subprocess, "run", return_value=ok) as run, \
                mock.patch.object(self.layer, "_check_command", return_value=True), \
                redirect_stdout(io.StringIO()):
            result = self.layer.install_dependency(name, kind)
        return result, run

    def test_injection_names_refused_without_running_anything(self):
        for name in ("x; touch PWNED", "x && rm -rf ~", "$(id)", "`id`", "x | sh",
                     "", " numpy", "numpy\n", "-e .", None, ["numpy"]):
            for kind in ("python", "system"):
                with self.subTest(name=name, kind=kind):
                    result, run = self.run_install(name, kind)
                    self.assertFalse(result)
                    run.assert_not_called()

    def test_valid_names_use_argument_lists(self):
        """Positive control: real package names still install."""
        for name in ("numpy", "scikit-learn", "zope.interface", "numpy>=1.24", "requests==2.31.0"):
            for kind in ("python", "system"):
                with self.subTest(name=name, kind=kind):
                    result, run = self.run_install(name, kind)
                    self.assertTrue(result)
                    args, kwargs = run.call_args
                    self.assertIsInstance(args[0], list)
                    self.assertEqual(args[0][-1] if kind == "python" or args[0][0] != "choco"
                                     else args[0][2], name)
                    self.assertFalse(kwargs.get("shell", False))


if __name__ == "__main__":
    unittest.main()
