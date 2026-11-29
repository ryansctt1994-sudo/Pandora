"""
The reviewer tool (governed/reviewer.py) runs as a separate process, so the
private key exists only there; the gate in this test process holds only the
public key it loads from the .pub file.
"""

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from ethics.authorization import (  # noqa: E402
    ActionRequest, AuthorizationError, AuthorizationGate, DecisionState as S, ReviewerStatement,
)
from ethics.formal_constraints import EthicalAssessment, EthicalStatus  # noqa: E402
from governed.reviewer import load_reviewer_keys  # noqa: E402

POLICY = "policy-v1"


def tool(*args, env=None, stdin=None):
    return subprocess.run([sys.executable, "-m", "governed.reviewer", *args], cwd=ROOT,
                          capture_output=True, text=True, timeout=60, input=stdin,
                          env={**os.environ, **(env or {})})


class ReviewerToolCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name
        self.keys = os.path.join(self.tmp, "keys")
        self.env = {"PANDORA_TEST_PASSPHRASE": "a long test passphrase"}
        result = tool("--passphrase-env", "PANDORA_TEST_PASSPHRASE", "keygen", "--name", "alice",
                      "--dir", self.keys, env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.gate = AuthorizationGate(POLICY, load_reviewer_keys(self.keys))

    def export_request(self, action_id="a1", action="rotate logs"):
        request = ActionRequest(action_id, action, ("files:/var/log",), "agent", POLICY)
        self.gate.propose(request)
        self.gate.submit_assessment(action_id, EthicalAssessment(EthicalStatus.APPROVED, 0.9, [], []))
        path = os.path.join(self.tmp, f"{action_id}.request.json")
        with open(path, "w") as handle:
            json.dump(self.gate.request(action_id).to_dict(), handle)
        return path

    def sign(self, request_path, out_name="approval.json", *extra, stdin=None, env=None):
        out = os.path.join(self.tmp, out_name)
        result = tool("--passphrase-env", "PANDORA_TEST_PASSPHRASE", "sign",
                      "--key", os.path.join(self.keys, "alice.key"), "--reviewer", "alice",
                      "--request", request_path, "--out", out, *extra, stdin=stdin,
                      env=self.env if env is None else env)
        return result, out

    def load_statement(self, path):
        with open(path) as handle:
            return ReviewerStatement.from_dict(json.load(handle))


class TestKeys(ReviewerToolCase):
    def test_private_key_is_encrypted_and_owner_only(self):
        path = os.path.join(self.keys, "alice.key")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        with open(path) as handle:
            self.assertIn("ENCRYPTED PRIVATE KEY", handle.readline())

    def test_keys_are_never_overwritten(self):
        before = open(os.path.join(self.keys, "alice.key")).read()
        result = tool("--passphrase-env", "PANDORA_TEST_PASSPHRASE", "keygen", "--name", "alice",
                      "--dir", self.keys, env=self.env)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(open(os.path.join(self.keys, "alice.key")).read(), before)

    def test_gate_loads_only_public_keys(self):
        self.assertEqual(self.gate.reviewers, frozenset({"alice"}))

    def test_fingerprint(self):
        result = tool("fingerprint", os.path.join(self.keys, "alice.pub"))
        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.stdout.startswith("SHA256:"))


class TestSigningFlow(ReviewerToolCase):
    def test_signed_file_is_accepted_by_the_gate(self):
        """Positive control: key in another process, approval accepted here."""
        request = self.export_request()
        result, out = self.sign(request, "approval.json", "--yes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.gate.approve("a1", self.load_statement(out)), S.APPROVED)

    def test_interactive_confirmation_requires_the_digest(self):
        request = self.export_request()
        digest = self.gate.request("a1").digest()
        wrong, out = self.sign(request, "wrong.json", stdin="yes\n")
        self.assertEqual(wrong.returncode, 2)
        self.assertFalse(os.path.exists(out), "nothing signed without the confirmation")
        right, out = self.sign(request, "right.json", stdin=digest[:12] + "\n")
        self.assertEqual(right.returncode, 0, right.stderr)
        self.assertIn(digest, right.stdout, "the reviewer is shown what they sign")

    def test_wrong_passphrase_signs_nothing(self):
        request = self.export_request()
        result, out = self.sign(request, "x.json", "--yes", env={"PANDORA_TEST_PASSPHRASE": "wrong"})
        self.assertEqual(result.returncode, 2)
        self.assertFalse(os.path.exists(out))

    def test_tampered_statement_or_request_refused(self):
        request = self.export_request()
        _, out = self.sign(request, "approval.json", "--yes")
        data = json.load(open(out))
        data["expires_at"] += 3600
        with self.assertRaises(AuthorizationError):
            self.gate.approve("a1", ReviewerStatement.from_dict(data))
        exported = json.load(open(request))
        exported["action"] = "delete all logs"
        with open(request, "w") as handle:
            json.dump(exported, handle)
        result, _ = self.sign(request, "y.json", "--yes")
        self.assertEqual(result.returncode, 2, "an edited request no longer matches its digest")

    def test_statement_is_single_use(self):
        first = self.export_request("a1")
        _, out = self.sign(first, "approval.json", "--yes")
        statement = self.load_statement(out)
        self.gate.approve("a1", statement)
        self.export_request("a2")
        with self.assertRaises(AuthorizationError):
            self.gate.approve("a2", statement)

    def test_offline_verify(self):
        request = self.export_request()
        _, out = self.sign(request, "approval.json", "--yes")
        pub = os.path.join(self.keys, "alice.pub")
        ok = tool("verify", "--pub", pub, "--request", request, "--statement", out)
        self.assertEqual(ok.returncode, 0, ok.stdout)
        other = tool("--passphrase-env", "PANDORA_TEST_PASSPHRASE", "keygen", "--name", "bob",
                     "--dir", self.keys, env=self.env)
        self.assertEqual(other.returncode, 0)
        bad = tool("verify", "--pub", os.path.join(self.keys, "bob.pub"), "--request", request,
                   "--statement", out)
        self.assertEqual(bad.returncode, 1)
        self.assertIn("signature does not verify", bad.stdout)


class TestSerialization(unittest.TestCase):
    def test_request_digest_must_match(self):
        request = ActionRequest("a", "act", ("s",), "agent", POLICY)
        data = request.to_dict()
        self.assertEqual(ActionRequest.from_dict(data), request)
        for change in ({"action": "other"}, {"digest": "0" * 64}, {"scope": "s"}, {"extra": 1}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                ActionRequest.from_dict({**data, **change})

    def test_statement_structure_is_strict(self):
        good = {"verb": "approve", "reviewer": "alice", "request_digest": "d", "policy_version": POLICY,
                "nonce": "n", "issued_at": 1.0, "expires_at": 2.0, "reason": "", "signature": "00"}
        ReviewerStatement.from_dict(good)
        for change in ({"signature": "zz"}, {"issued_at": float("nan")}, {"expires_at": True},
                       {"nonce": 5}, {"extra": 1}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                ReviewerStatement.from_dict({**good, **change})


if __name__ == "__main__":
    unittest.main()
