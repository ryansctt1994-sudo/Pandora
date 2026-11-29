"""
Gate state persistence (AuthorizationGate(state_path=...)).

Without persistence a restarted gate forgets which approval nonces were used,
so a signed approval could be replayed after a restart; the first test shows
that, as the control. With persistence: nonces, pending decisions and
consumed permits survive a restart; a process killed mid-operation leaves the
decision EXECUTION_FAILED, never re-runnable; and an inconsistent or foreign
state file stops the gate from starting.
"""

import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from ethics.authorization import (  # noqa: E402
    ActionRequest, AuthorizationError, AuthorizationGate, DecisionState as S, sign_statement,
)
from ethics.formal_constraints import EthicalAssessment, EthicalStatus  # noqa: E402

POLICY = "policy-v1"
KEY = Ed25519PrivateKey.generate()


def gate(path=None, policy=POLICY):
    return AuthorizationGate(policy, {"alice": KEY.public_key()}, state_path=path)


def to_review(g, action_id):
    g.propose(ActionRequest(action_id, "rotate logs", ("files:/var/log",), "agent", POLICY))
    g.submit_assessment(action_id, EthicalAssessment(EthicalStatus.APPROVED, 0.9, [], []))


def approval(g, action_id, nonce):
    now = time.time()
    return sign_statement(KEY, "approve", "alice", g.request(action_id), POLICY, nonce, now - 1, now + 300)


class PersistenceCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, "gate-state.json")


class TestReplayAcrossRestart(PersistenceCase):
    def test_control_without_persistence_a_restart_forgets_nonces(self):
        """The risk this feature closes: a fresh in-memory gate accepts a nonce
        an earlier gate already consumed."""
        first = gate()
        to_review(first, "a1")
        first.approve("a1", approval(first, "a1", "shared"))
        second = gate()  # "restart" without state
        to_review(second, "a2")
        self.assertEqual(second.approve("a2", approval(second, "a2", "shared")), S.APPROVED)

    def test_used_nonce_survives_restart(self):
        first = gate(self.path)
        to_review(first, "a1")
        first.approve("a1", approval(first, "a1", "shared"))
        second = gate(self.path)
        self.assertEqual(second.state("a1"), S.APPROVED)
        to_review(second, "a2")
        with self.assertRaises(AuthorizationError):
            second.approve("a2", approval(second, "a2", "shared"))


class TestStateSurvivesRestart(PersistenceCase):
    def test_pending_decision_can_be_approved_after_restart(self):
        first = gate(self.path)
        to_review(first, "a1")
        second = gate(self.path)
        self.assertEqual(second.state("a1"), S.REVIEW_PENDING)
        self.assertEqual(second.approve("a1", approval(second, "a1", "n1")), S.APPROVED)
        self.assertTrue(second.verify_audit("a1"))

    def test_consumed_permit_stays_consumed(self):
        first = gate(self.path)
        to_review(first, "a1")
        first.approve("a1", approval(first, "a1", "n1"))
        permit = first.issue_permit("a1")
        effects = []
        first.execute("a1", permit, lambda: effects.append(1))
        second = gate(self.path)
        with self.assertRaises(AuthorizationError):
            second.execute("a1", permit, lambda: effects.append(2))
        self.assertEqual(effects, [1])

    def test_state_file_is_owner_only(self):
        g = gate(self.path)
        to_review(g, "a1")
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)


class TestCrashDuringExecution(PersistenceCase):
    def test_killed_mid_operation_is_failed_and_never_rerun(self):
        marker = os.path.join(self._tmp.name, "effect-started")
        key_pem = KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption()).decode()
        child = textwrap.dedent(f"""
            import os, sys, time
            sys.path.insert(0, {ROOT!r})
            from cryptography.hazmat.primitives import serialization
            from ethics.authorization import ActionRequest, AuthorizationGate, sign_statement
            from ethics.formal_constraints import EthicalAssessment, EthicalStatus
            key = serialization.load_pem_private_key({key_pem!r}.encode(), password=None)
            g = AuthorizationGate({POLICY!r}, {{"alice": key.public_key()}}, state_path={self.path!r})
            g.propose(ActionRequest("a1", "rotate logs", ("files:/var/log",), "agent", {POLICY!r}))
            g.submit_assessment("a1", EthicalAssessment(EthicalStatus.APPROVED, 0.9, [], []))
            now = time.time()
            g.approve("a1", sign_statement(key, "approve", "alice", g.request("a1"), {POLICY!r},
                                           "n1", now - 1, now + 300))
            permit = g.issue_permit("a1")
            def effect():
                open({marker!r}, "w").close()
                os._exit(9)  # hard crash mid-effect: no cleanup, no exception handling
            g.execute("a1", permit, effect)
        """)
        result = subprocess.run([sys.executable, "-c", child], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 9, result.stderr)
        self.assertTrue(os.path.exists(marker), "the effect started before the crash")

        recovered = gate(self.path)
        self.assertEqual(recovered.state("a1"), S.EXECUTION_FAILED)
        detail = recovered.audit_log("a1")[-1].detail
        self.assertIn("effect unknown", detail)
        with self.assertRaises(AuthorizationError):
            recovered.execute("a1", None, lambda: None)
        self.assertTrue(recovered.verify_audit("a1"))


class TestRefusedStateFiles(PersistenceCase):
    def setUp(self):
        super().setUp()
        g = gate(self.path)
        to_review(g, "a1")
        with open(self.path) as handle:
            self.state = json.load(handle)

    def write(self, state):
        with open(self.path, "w") as handle:
            json.dump(state, handle)

    def test_state_edited_to_approved_is_refused(self):
        self.state["decisions"][0]["state"] = "approved"
        self.write(self.state)
        with self.assertRaises(ValueError):
            gate(self.path)

    def test_edited_audit_is_refused(self):
        self.state["decisions"][0]["audit"][1][5] = "edited detail"
        self.write(self.state)
        with self.assertRaises(ValueError):
            gate(self.path)

    def test_other_policy_version_is_refused(self):
        with self.assertRaises(ValueError):
            gate(self.path, policy="policy-v2")

    def test_garbage_is_refused(self):
        for content in ("not json", "{}", "[]", json.dumps({**self.state, "format": "other"})):
            with self.subTest(content=content[:20]):
                with open(self.path, "w") as handle:
                    handle.write(content)
                with self.assertRaises(ValueError):
                    gate(self.path)


if __name__ == "__main__":
    unittest.main()
