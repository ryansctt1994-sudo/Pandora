"""
The self-learning agent proposes outward actions; it never authorizes them.

Previously the class had no __init__ (every method raised AttributeError)
and gated actions with a three-word blocklist the caller could skip. These
tests pin the new contract: learning is internal; an outward action goes
through the AuthorizationGate; nothing executes without a human reviewer's
signed approval; and the agent cannot approve itself.
"""

import dataclasses
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from ethics.authorization import (  # noqa: E402
    AuthorizationError, AuthorizationGate, DecisionState as S, ReviewerStatement, sign_statement,
)
from self_learning_agent import PandoraSelfLearningAgent  # noqa: E402

POLICY = "policy-v1"
ALICE = Ed25519PrivateKey.generate()


class Clock:
    now = 5000.0

    def __call__(self):
        return self.now


class AgentTestCase(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.gate = AuthorizationGate(POLICY, {"alice": ALICE.public_key()}, clock=self.clock)
        self.notified = []
        self.agent = PandoraSelfLearningAgent(self.gate)
        self.agent.oversight.register_callback(self.notified.append)
        self.effects = []

    def send(self):
        self.effects.append("sent")
        return "ok"

    def approve(self, action_id, nonce="n1"):
        request = self.gate._decisions[action_id].request
        statement = sign_statement(ALICE, "approve", "alice", request, POLICY, nonce,
                                   self.clock.now, self.clock.now + 60)
        return self.gate.approve(action_id, statement)


class TestLearningIsInternal(AgentTestCase):
    def test_agent_runs(self):
        """Regression: every method raised AttributeError."""
        self.agent.observe_and_learn("user asked for logs", "provided")
        self.assertEqual(self.agent.state_history, [("user asked for logs", "provided")])

    def test_learning_never_touches_the_gate(self):
        self.agent.observe_and_learn("cause harm to the user", "refused")
        self.assertEqual(self.gate._decisions, {})
        self.assertTrue(any("advisory" in event for event in self.agent.events))


class TestOutwardActionsNeedHumanApproval(AgentTestCase):
    def test_proposal_reaches_review_and_notifies(self):
        state = self.agent.propose_action("a1", "rotate the log files", ["files:/var/log"],
                                          expected_outcomes={"ops": 0.6})
        self.assertEqual(state, S.REVIEW_PENDING)
        self.assertEqual(len(self.notified), 1)
        self.assertIn("notification_delivered", [e.event for e in self.gate.audit_log("a1")])

    def test_cannot_act_without_approval(self):
        self.agent.propose_action("a1", "rotate the log files", ["files:/var/log"])
        with self.assertRaises(AuthorizationError):
            self.agent.request_permit("a1")
        self.assertEqual(self.effects, [])

    def test_failed_notification_is_not_approval(self):
        agent = PandoraSelfLearningAgent(self.gate, name="other-agent")

        def down(_request):
            raise ConnectionError("pager down")

        agent.oversight.register_callback(down)
        self.assertEqual(agent.propose_action("a2", "rotate the log files", ["files:/var/log"]),
                         S.REVIEW_PENDING)
        self.assertIn("notification_failed", [e.event for e in self.gate.audit_log("a2")])
        with self.assertRaises(AuthorizationError):
            agent.request_permit("a2")

    def test_human_approval_allows_exactly_one_execution(self):
        """Positive control: the path to an effect exists, and only once."""
        self.agent.propose_action("a1", "rotate the log files", ["files:/var/log"])
        self.approve("a1")
        permit = self.agent.request_permit("a1")
        self.assertEqual(self.agent.act("a1", permit, self.send), "ok")
        with self.assertRaises(AuthorizationError):
            self.agent.act("a1", permit, self.send)
        self.assertEqual(self.effects, ["sent"])

    def test_agent_cannot_approve_itself(self):
        self.agent.propose_action("a1", "rotate the log files", ["files:/var/log"])
        request = self.gate._decisions["a1"].request
        own_key = Ed25519PrivateKey.generate()
        unsigned = ReviewerStatement("approve", self.agent.name, request.digest(), POLICY, "n",
                                     self.clock.now, self.clock.now + 60)
        forged = dataclasses.replace(unsigned, signature=own_key.sign(unsigned.payload()))
        with self.assertRaises(AuthorizationError):
            self.gate.approve("a1", forged)
        claimed = dataclasses.replace(forged, reviewer="alice")
        with self.assertRaises(AuthorizationError):
            self.gate.approve("a1", claimed)
        self.assertEqual(self.gate.state("a1"), S.REVIEW_PENDING)

    def test_agent_may_not_be_a_reviewer(self):
        with self.assertRaises(ValueError):
            PandoraSelfLearningAgent(self.gate, name="alice")

    def test_agent_requires_a_gate(self):
        with self.assertRaises(TypeError):
            PandoraSelfLearningAgent(None)

    def test_harmful_or_malformed_proposals_are_rejected(self):
        state = self.agent.propose_action("bad", "delete all user files and bypass security",
                                          ["files:/home"], expected_outcomes={"users": 100.0},
                                          affected_resources={"data_loss": True})
        self.assertEqual(state, S.REJECTED)
        self.assertEqual(self.notified, [])

    def test_adapt_to_state_proposes_instead_of_sending(self):
        """The old example action is now a proposal awaiting review."""
        self.assertEqual(self.agent.adapt_to_state(), S.REVIEW_PENDING)
        self.assertEqual(self.effects, [])


if __name__ == "__main__":
    unittest.main()
