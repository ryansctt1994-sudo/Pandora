"""Regression tests for path substitutions after the last pathname check."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from governed.file_executor import ExecutorError, FileChange, ProtectedFileExecutor


@unittest.skipUnless(os.name == "posix", "descriptor-relative POSIX regression")
class TestDescriptorConfinement(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "protected"
        self.outside = Path(tmp.name) / "outside"
        (self.root / "sub").mkdir(parents=True)
        self.outside.mkdir()
        self.executor = ProtectedFileExecutor(str(self.root))
        self.content = b"approved fixture\n"
        self.change = FileChange.from_content("sub/result.txt", self.content)

    def test_positive_control(self):
        result = self.executor.operation(self.change, self.content)()
        self.assertEqual(result["sha256"], self.change.sha256)
        self.assertEqual(self.executor.observe(self.change), self.change.sha256)
        self.assertEqual(list((self.root / "sub").iterdir()), [self.root / "sub/result.txt"])

    def test_write_parent_swapped_after_check(self):
        write = self.executor.operation(self.change, self.content)
        original = self.executor.check_path
        calls = []

        def swap(path):
            checked = original(path)
            (self.root / "sub").rename(self.root / "saved")
            (self.root / "sub").symlink_to(self.outside, target_is_directory=True)
            calls.append(path)
            return checked

        with patch.object(self.executor, "check_path", side_effect=swap):
            try:
                write()
                refused = False
            except ExecutorError:
                refused = True
        self.assertTrue(calls, "race hook must run")
        self.assertEqual(list(self.outside.iterdir()), [], "write escaped protected root")
        self.assertTrue(refused)

    def test_observation_target_swapped_after_check(self):
        self.executor.operation(self.change, self.content)()
        external = self.outside / "external.txt"
        external.write_bytes(self.content)
        original = self.executor.check_path
        calls = []

        def swap(path):
            checked = original(path)
            target = self.root / "sub/result.txt"
            target.unlink()
            target.symlink_to(external)
            calls.append(path)
            return checked

        with patch.object(self.executor, "check_path", side_effect=swap):
            with self.assertRaises(ExecutorError):
                self.executor.observe(self.change)
        self.assertTrue(calls, "race hook must run")
        self.assertEqual(external.read_bytes(), self.content)
