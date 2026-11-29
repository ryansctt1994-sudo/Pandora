"""
Tests for governed/ (the protected file executor and the evidence ledger)
and for the end-to-end experiment in examples/governed_file_change.py.
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from governed.file_executor import ExecutorError, FileChange, ProtectedFileExecutor  # noqa: E402
from governed.ledger import GENESIS, EvidenceLedger, LedgerError  # noqa: E402


class TempDirCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.addCleanup(self._tmp.cleanup)


class TestFileChange(unittest.TestCase):
    def test_round_trip_is_canonical(self):
        change = FileChange.from_content("a/b.txt", b"hello")
        self.assertEqual(FileChange.parse(change.action()), change)

    def test_non_canonical_or_foreign_actions_refused(self):
        change = FileChange.from_content("a.txt", b"x")
        fields = json.loads(change.action())
        for bad in ("rotate logs", "", json.dumps(fields, indent=2), json.dumps({**fields, "op": "delete"}),
                    json.dumps({**fields, "extra": 1}), "[]"):
            with self.subTest(bad=bad), self.assertRaises(ExecutorError):
                FileChange.parse(bad)


class TestProtectedFileExecutor(TempDirCase):
    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.tmp, "root")
        os.makedirs(os.path.join(self.root, "sub"))
        self.outside = os.path.join(self.tmp, "outside")
        os.makedirs(self.outside)
        self.executor = ProtectedFileExecutor(self.root)

    def test_writes_exactly_the_approved_bytes(self):
        """Positive control."""
        change = FileChange.from_content("sub/f.txt", b"v1")
        result = self.executor.operation(change, b"v1")()
        self.assertEqual(result["sha256"], change.sha256)
        self.assertEqual(self.executor.observe(change), change.sha256)
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, "sub"))), ["f.txt"],
                         "no temporary files left behind")

    def test_paths_that_leave_or_confuse_the_root_are_refused(self):
        os.symlink(self.outside, os.path.join(self.root, "link"))
        os.symlink(os.path.join(self.outside, "x"), os.path.join(self.root, "filelink"))
        os.makedirs(os.path.join(self.root, "dir_target"))
        for path in ("../outside/x", "/etc/passwd", "sub/../../outside/x", "./sub/f", "sub//f", "",
                     "link/x", "filelink", "dir_target", "missing/x", "a\\b", "nul\x00", None, 7):
            with self.subTest(path=path), self.assertRaises(ExecutorError):
                self.executor.check_path(path)
        self.assertEqual(os.listdir(self.outside), [])

    def test_content_must_match(self):
        change = FileChange.from_content("sub/f.txt", b"approved")
        for bad in (b"other", b"approved ", "approved", None):
            with self.subTest(bad=bad), self.assertRaises(ExecutorError):
                self.executor.operation(change, bad)

    def test_path_rechecked_at_execution_time(self):
        """A directory swapped for a symlink after approval is still refused."""
        change = FileChange.from_content("sub/f.txt", b"v1")
        write = self.executor.operation(change, b"v1")
        sub = os.path.join(self.root, "sub")
        os.rmdir(sub)
        os.symlink(self.outside, sub)
        with self.assertRaises(ExecutorError):
            write()
        self.assertEqual(os.listdir(self.outside), [])


class TestEvidenceLedger(TempDirCase):
    def setUp(self):
        super().setUp()
        self.ledger = EvidenceLedger(os.path.join(self.tmp, "ledger.jsonl"))

    def test_empty_ledger_verifies(self):
        self.assertEqual(self.ledger.verify(), (True, [], GENESIS))

    def test_chain_verifies_and_links(self):
        first = self.ledger.append("a", {"n": 1})
        second = self.ledger.append("b", {"n": 2})
        ok, problems, head = self.ledger.verify()
        self.assertTrue(ok, problems)
        self.assertEqual(head, second)
        self.assertEqual(self.ledger.entries()[1]["prev"], first)

    def test_edits_reorders_and_deletions_detected(self):
        for n in range(3):
            self.ledger.append("k", {"n": n})
        with open(self.ledger.path) as handle:
            lines = handle.readlines()
        variants = {
            "edit": [lines[0].replace('"n":0', '"n":9')] + lines[1:],
            "reorder": [lines[1], lines[0], lines[2]],
            "delete middle": [lines[0], lines[2]],
        }
        for name, content in variants.items():
            with self.subTest(name=name):
                copy = EvidenceLedger(os.path.join(self.tmp, f"{name}.jsonl"))
                with open(copy.path, "w") as handle:
                    handle.writelines(content)
                self.assertFalse(copy.verify()[0])

    def test_truncation_needs_an_external_head(self):
        self.ledger.append("k", {"n": 0})
        head = self.ledger.append("k", {"n": 1})
        with open(self.ledger.path) as handle:
            first = handle.readline()
        with open(self.ledger.path, "w") as handle:
            handle.write(first)
        self.assertTrue(self.ledger.verify()[0], "a shorter chain is internally valid (documented)")
        self.assertFalse(self.ledger.verify(expected_head=head)[0])

    def test_concurrent_appends_keep_one_chain(self):
        def worker(i):
            for j in range(20):
                self.ledger.append("t", {"thread": i, "j": j})
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        ok, problems, _ = self.ledger.verify()
        self.assertTrue(ok, problems[:3])
        self.assertEqual(len(self.ledger.entries()), 160)

    def test_malformed_input_refused(self):
        with self.assertRaises(LedgerError):
            self.ledger.append("", {})
        with self.assertRaises(TypeError):
            self.ledger.append("k", {"bad": object()})
        with open(self.ledger.path, "a") as handle:
            handle.write("not json\n")
        self.assertFalse(self.ledger.verify()[0])


class TestEndToEndExperiment(unittest.TestCase):
    def test_demo_passes_every_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "result.json")
            result = subprocess.run([sys.executable, os.path.join(ROOT, "examples", "governed_file_change.py"),
                                     "--json", out], capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout[-2000:] + result.stderr[-2000:])
            report = json.load(open(out))
        self.assertTrue(report["all_passed"])
        self.assertGreaterEqual(len(report["checks"]), 21)


if __name__ == "__main__":
    unittest.main()
