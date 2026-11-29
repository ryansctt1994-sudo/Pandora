"""
Run the bounded model check (formal/authorization_bmc.py) as a test.

Depth 6 keeps the suite fast (a few seconds); the evidence manifest records
deeper runs. The second test checks that the checker itself can fail: a
model check that cannot report a violation would prove nothing.
"""

import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "formal"))

import authorization_bmc  # noqa: E402
from ethics import authorization  # noqa: E402


class TestBoundedModelCheck(unittest.TestCase):
    def test_no_invariant_violated_to_depth_6(self):
        stats, violations = authorization_bmc.explore(6)
        self.assertEqual(violations, [], violations[:3])
        # The bound must actually reach execution, or the EXEC invariants
        # were never exercised.
        self.assertGreater(stats["effects_reached"], 0)
        self.assertIn("effect_confirmed", stats["states_by_decision_state"])

    def test_checker_detects_a_seeded_defect(self):
        """Self-approval allowed: the checker must find the violating trace."""
        original = authorization.AuthorizationGate._statement_problem

        def allow_self_approval(gate, decision, statement, verb):
            problem = original(gate, decision, statement, verb)
            return None if problem == "a requester cannot approve their own request" else problem

        with mock.patch.object(authorization.AuthorizationGate, "_statement_problem", allow_self_approval):
            _, violations = authorization_bmc.explore(3)
        self.assertTrue(any("approve_self(B)" in trace[-1] for trace, _ in violations))


if __name__ == "__main__":
    unittest.main()
