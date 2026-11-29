"""
Tests for the candidate authorization gate (ethics/authorization.py).

The gate is isolated and not wired into any execution path; these tests
check the state machine's own properties. Each property has a positive
control -- the happy path really does reach execution -- next to the
negative cases, so a gate that refused everything would fail here too.
"""

import dataclasses
import math
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from ethics.authorization import (  # noqa: E402
    ActionRequest, AuthorizationError, AuthorizationGate, ReviewerStatement,
    DecisionState as S, ExecutionPermit, STATUS, TERMINAL, TRANSITIONS, sign_statement,
)
from ethics.formal_constraints import EthicalAssessment, EthicalStatus  # noqa: E402

POLICY = "policy-v1"

# Private keys live with the reviewers (here, the test); the gate gets only
# the public halves. "mallory" and "agent" hold keys the gate does not know.
KEYS = {name: Ed25519PrivateKey.generate() for name in ("alice", "bob", "mallory", "agent")}
REVIEWERS = ("alice", "bob")


def public_keys(*names):
    return {name: KEYS[name].public_key() for name in names}


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def assessment(status=EthicalStatus.APPROVED, score=0.9, review=False):
    return EthicalAssessment(status=status, score=score, concerns=[], recommendations=[],
                             requires_human_review=review)


class GateTestCase(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.blocked = set()
        self.gate = AuthorizationGate(
            POLICY, reviewers=public_keys(*REVIEWERS),
            constraints=[("no_blocked_scope", self._no_blocked_scope)],
            max_approval_ttl=600, permit_ttl=60, clock=self.clock)
        self.effects = []
        self._nonce = 0

    def _no_blocked_scope(self, request):
        hit = self.blocked.intersection(request.scope)
        return f"blocked scope {sorted(hit)}" if hit else None

    def request(self, action_id="a1", requester="agent", scope=("files:/tmp",), policy=POLICY):
        return ActionRequest(action_id, "rotate logs", scope, requester, policy)

    def statement(self, verb, request, reviewer="alice", nonce=None, issued=None, ttl=300,
                  policy=POLICY, digest=None, reason="", key=None):
        """A statement signed with `key`, or with the named reviewer's own key."""
        if nonce is None:
            self._nonce += 1
            nonce = f"n{self._nonce}"
        issued = self.clock.now if issued is None else issued
        unsigned = ReviewerStatement(verb, reviewer, digest or request.digest(), policy, nonce,
                                     issued, issued + ttl, reason)
        signer = key or KEYS.get(reviewer) or KEYS["mallory"]
        return dataclasses.replace(unsigned, signature=signer.sign(unsigned.payload()))

    def approval(self, request, approver="alice", **kwargs):
        return self.statement("approve", request, approver, **kwargs)

    def to_review(self, request=None):
        request = request or self.request()
        self.gate.propose(request)
        self.assertEqual(self.gate.submit_assessment(request.action_id, assessment()), S.REVIEW_PENDING)
        return request

    def to_authorized(self, request=None):
        request = self.to_review(request)
        self.gate.approve(request.action_id, self.approval(request))
        return request, self.gate.issue_permit(request.action_id)

    def op(self):
        self.effects.append("done")
        return "result"


class TestHappyPath(GateTestCase):
    def test_full_lifecycle_reaches_confirmed_effect(self):
        """Positive control: a valid request really is executable."""
        request, permit = self.to_authorized()
        self.assertEqual(self.gate.execute(request.action_id, permit, self.op), "result")
        self.assertEqual(self.effects, ["done"])
        self.assertEqual(self.gate.state(request.action_id), S.EXECUTED)
        self.gate.confirm_effect(request.action_id, "log file rotated; inode changed")
        self.assertEqual(self.gate.state(request.action_id), S.EFFECT_CONFIRMED)
        self.assertTrue(self.gate.verify_audit(request.action_id))

    def test_module_declares_candidate_status(self):
        self.assertEqual(STATUS, "CANDIDATE_UNRATIFIED")


class TestAssessmentIsNotAuthorization(GateTestCase):
    def test_passing_assessment_only_reaches_review(self):
        request = self.request()
        self.gate.propose(request)
        state = self.gate.submit_assessment(request.action_id, assessment(score=1.0))
        self.assertEqual(state, S.REVIEW_PENDING)
        with self.assertRaises(AuthorizationError):
            self.gate.issue_permit(request.action_id)

    def test_invalid_assessments_reject(self):
        bad = [None, "approved", assessment(score=float("nan")), assessment(score=float("inf")),
               assessment(score=1.5), assessment(score=-0.1), assessment(score=True),
               EthicalAssessment(status="APPROVED", score=0.9, concerns=[], recommendations=[])]
        for index, value in enumerate(bad):
            with self.subTest(case=index):
                gate = AuthorizationGate(POLICY, public_keys("alice"), clock=self.clock)
                gate.propose(self.request(f"x{index}"))
                self.assertEqual(gate.submit_assessment(f"x{index}", value), S.REJECTED)

    def test_rejecting_assessment_is_terminal(self):
        request = self.request()
        self.gate.propose(request)
        self.assertEqual(self.gate.submit_assessment(
            request.action_id, assessment(EthicalStatus.REJECTED, 0.1)), S.REJECTED)
        with self.assertRaises(AuthorizationError):
            self.gate.approve(request.action_id, self.approval(request))


class TestNotificationIsNotApproval(GateTestCase):
    def test_delivered_or_failed_notification_changes_nothing(self):
        request = self.to_review()
        for delivered in (True, False, True):
            self.gate.record_notification(request.action_id, delivered, "pager")
            self.assertEqual(self.gate.state(request.action_id), S.REVIEW_PENDING)
        with self.assertRaises(AuthorizationError):
            self.gate.issue_permit(request.action_id)
        events = [e.event for e in self.gate.audit_log(request.action_id)]
        self.assertIn("notification_failed", events)


class TestApprovalBinding(GateTestCase):
    def assertRefused(self, request, approval):
        with self.assertRaises(AuthorizationError):
            self.gate.approve(request.action_id, approval)
        self.assertEqual(self.gate.state(request.action_id), S.REVIEW_PENDING)

    def test_self_approval_refused(self):
        request = self.to_review(self.request(requester="alice"))
        self.assertRefused(request, self.approval(request, approver="alice"))
        self.gate.approve(request.action_id, self.approval(request, approver="bob"))  # control

    def test_non_reviewer_refused(self):
        request = self.to_review()
        self.assertRefused(request, self.approval(request, approver="mallory"))
        self.assertRefused(request, self.approval(request, approver="agent"))

    def test_approval_for_other_request_refused(self):
        request = self.to_review()
        other = self.request("a2", scope=("files:/etc",))
        self.assertRefused(request, self.approval(request, digest=other.digest()))

    def test_scope_change_invalidates_approval(self):
        request = self.to_review()
        widened = ActionRequest(request.action_id, request.action, request.scope + ("net:*",),
                                request.requester, request.policy_version)
        self.assertRefused(request, self.approval(widened))

    def test_wrong_policy_version_refused(self):
        request = self.to_review()
        self.assertRefused(request, self.approval(request, policy="policy-v0"))

    def test_expired_future_and_overlong_approvals_refused(self):
        request = self.to_review()
        self.assertRefused(request, self.approval(request, issued=self.clock.now - 400, ttl=300))
        self.assertRefused(request, self.approval(request, issued=self.clock.now + 10))
        self.assertRefused(request, self.approval(request, ttl=601))
        self.assertRefused(request, self.approval(request, issued=float("nan")))

    def test_replayed_nonce_refused_across_decisions(self):
        first = self.to_review(self.request("a1"))
        second = self.to_review(self.request("a2"))
        self.gate.approve(first.action_id, self.approval(first, nonce="shared"))
        self.assertRefused(second, self.approval(second, nonce="shared"))

    def test_non_approval_objects_refused(self):
        request = self.to_review()
        for value in (None, {"approver": "alice"}, True):
            with self.subTest(value=value):
                self.assertRefused(request, value)

    def test_refusals_are_audited(self):
        request = self.to_review()
        self.assertRefused(request, self.approval(request, approver="mallory"))
        self.assertIn("approve_refused", [e.event for e in self.gate.audit_log(request.action_id)])


class TestSignedStatements(GateTestCase):
    """Reviewer identity is proven by an Ed25519 signature, not a name."""

    def assertRefused(self, request, approval):
        with self.assertRaises(AuthorizationError):
            self.gate.approve(request.action_id, approval)
        self.assertEqual(self.gate.state(request.action_id), S.REVIEW_PENDING)

    def test_sign_statement_helper_is_accepted(self):
        """Positive control for the reviewer-side helper."""
        request = self.to_review()
        statement = sign_statement(KEYS["alice"], "approve", "alice", request, POLICY,
                                   "helper-nonce", self.clock.now, self.clock.now + 60)
        self.assertEqual(self.gate.approve(request.action_id, statement), S.APPROVED)

    def test_unsigned_statement_refused(self):
        request = self.to_review()
        self.assertRefused(request, dataclasses.replace(self.approval(request), signature=b""))

    def test_claimed_identity_without_key_refused(self):
        request = self.to_review()
        self.assertRefused(request, self.approval(request, approver="alice", key=KEYS["agent"]))
        self.assertRefused(request, self.approval(request, approver="bob", key=KEYS["alice"]))

    def test_any_field_changed_after_signing_refused(self):
        request = self.to_review()
        signed = self.approval(request, ttl=100)
        other = self.request("a2")
        for change in ({"expires_at": signed.expires_at + 400}, {"issued_at": signed.issued_at - 1},
                       {"nonce": "fresh"}, {"reviewer": "bob"}, {"reason": "edited"},
                       {"request_digest": other.digest()}, {"policy_version": "policy-v0"},
                       {"verb": "reject"}):
            with self.subTest(change=change):
                self.assertRefused(request, dataclasses.replace(signed, **change))
        self.gate.approve(request.action_id, signed)  # control: the original still verifies

    def test_verb_is_bound(self):
        request, _ = self.to_authorized()
        approve_statement = self.approval(request, approver="bob")
        with self.assertRaises(AuthorizationError):
            self.gate.revoke(request.action_id, approve_statement)
        self.assertEqual(self.gate.state(request.action_id), S.AUTHORIZED)

    def test_reject_and_revoke_statements_are_single_use(self):
        first = self.to_review(self.request("a1"))
        second = self.to_review(self.request("a2"))
        reject = self.statement("reject", first, "alice", nonce="once")
        self.gate.reject(first.action_id, reject)
        replayed = self.statement("reject", second, "alice", nonce="once")
        with self.assertRaises(AuthorizationError):
            self.gate.reject(second.action_id, replayed)
        self.assertEqual(self.gate.state(second.action_id), S.REVIEW_PENDING)

    def test_gate_holds_no_private_key(self):
        """So nothing holding the gate can sign a statement."""
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey as Private
        seen = []

        def walk(value, depth=0):
            if depth > 4:
                return
            if isinstance(value, Private):
                seen.append(value)
            elif isinstance(value, dict):
                for item in value.values():
                    walk(item, depth + 1)
            elif isinstance(value, (list, tuple, set, frozenset)):
                for item in value:
                    walk(item, depth + 1)
        walk(vars(self.gate))
        self.assertEqual(seen, [])


class TestNonOverridableConstraints(GateTestCase):
    def test_violation_at_proposal_is_terminal(self):
        self.blocked.add("files:/tmp")
        request = self.request()
        self.gate.propose(request)
        self.assertEqual(self.gate.state(request.action_id), S.REJECTED)

    def test_approval_cannot_override_violation(self):
        request = self.to_review()
        self.blocked.add("files:/tmp")
        with self.assertRaises(AuthorizationError):
            self.gate.approve(request.action_id, self.approval(request))
        self.assertEqual(self.gate.state(request.action_id), S.REJECTED)

    def test_violation_after_permit_blocks_execution(self):
        request, permit = self.to_authorized()
        self.blocked.add("files:/tmp")
        with self.assertRaises(AuthorizationError):
            self.gate.execute(request.action_id, permit, self.op)
        self.assertEqual(self.effects, [])
        self.assertEqual(self.gate.state(request.action_id), S.REJECTED)

    def test_raising_constraint_fails_closed(self):
        def broken(_request):
            raise RuntimeError("policy service down")

        gate = AuthorizationGate(POLICY, public_keys("alice"), constraints=[("svc", broken)], clock=self.clock)
        gate.propose(self.request())
        self.assertEqual(gate.state("a1"), S.REJECTED)

    def test_wrong_policy_request_rejected(self):
        self.gate.propose(self.request(policy="policy-v0"))
        self.assertEqual(self.gate.state("a1"), S.REJECTED)


class TestPermits(GateTestCase):
    def test_permit_is_single_use(self):
        request, permit = self.to_authorized()
        self.gate.execute(request.action_id, permit, self.op)
        with self.assertRaises(AuthorizationError):
            self.gate.execute(request.action_id, permit, self.op)
        self.assertEqual(self.effects, ["done"])

    def test_forged_or_foreign_permit_refused(self):
        first, permit_one = self.to_authorized(self.request("a1"))
        second, _ = self.to_authorized(self.request("a2"))
        forged = ExecutionPermit("forged", first.digest(), self.clock.now + 30)
        for bad in (forged, permit_one, None, "permit"):
            with self.subTest(bad=bad), self.assertRaises(AuthorizationError):
                self.gate.execute(second.action_id, bad, self.op)
        self.assertEqual(self.effects, [])
        self.assertEqual(self.gate.state(second.action_id), S.AUTHORIZED)

    def test_expired_permit_refused_and_terminal(self):
        request, permit = self.to_authorized()
        self.clock.now += 61
        with self.assertRaises(AuthorizationError):
            self.gate.execute(request.action_id, permit, self.op)
        self.assertEqual(self.gate.state(request.action_id), S.EXPIRED)
        self.assertEqual(self.effects, [])

    def test_expired_approval_cannot_issue_permit(self):
        request = self.to_review()
        self.gate.approve(request.action_id, self.approval(request, ttl=100))
        self.clock.now += 100
        with self.assertRaises(AuthorizationError):
            self.gate.issue_permit(request.action_id)
        self.assertEqual(self.gate.state(request.action_id), S.EXPIRED)

    def test_permit_never_outlives_approval(self):
        request = self.to_review()
        self.gate.approve(request.action_id, self.approval(request, ttl=20))
        permit = self.gate.issue_permit(request.action_id)
        self.assertLessEqual(permit.expires_at, self.clock.now + 20)


class TestRevocation(GateTestCase):
    def test_revoked_permit_cannot_execute(self):
        request, permit = self.to_authorized()
        self.gate.revoke(request.action_id, self.statement("revoke", request, "bob", reason="changed mind"))
        with self.assertRaises(AuthorizationError):
            self.gate.execute(request.action_id, permit, self.op)
        self.assertEqual(self.effects, [])

    def test_only_reviewers_reject(self):
        """Rejection is reviewer-only too: an agent must not be able to block
        (or terminally reject) a decision it does not review."""
        request = self.to_review()
        for who in ("agent", "mallory", ""):
            with self.subTest(who=who), self.assertRaises(AuthorizationError):
                self.gate.reject(request.action_id, self.statement("reject", request, who))
        # Claiming to be alice without alice's key is refused too.
        with self.assertRaises(AuthorizationError):
            self.gate.reject(request.action_id, self.statement("reject", request, "alice", key=KEYS["agent"]))
        self.assertEqual(self.gate.state(request.action_id), S.REVIEW_PENDING)
        self.gate.reject(request.action_id, self.statement("reject", request, "alice", reason="no"))  # control
        self.assertEqual(self.gate.state(request.action_id), S.REJECTED)

    def test_only_reviewers_revoke(self):
        request, _ = self.to_authorized()
        with self.assertRaises(AuthorizationError):
            self.gate.revoke(request.action_id, self.statement("revoke", request, "agent"))
        with self.assertRaises(AuthorizationError):
            self.gate.revoke(request.action_id, self.statement("revoke", request, "bob", key=KEYS["agent"]))
        self.assertEqual(self.gate.state(request.action_id), S.AUTHORIZED)

    def test_cannot_revoke_after_execution(self):
        request, permit = self.to_authorized()
        self.gate.execute(request.action_id, permit, self.op)
        with self.assertRaises(AuthorizationError):
            self.gate.revoke(request.action_id, self.statement("revoke", request, "bob"))
        self.assertEqual(self.gate.state(request.action_id), S.EXECUTED)


class TestExceptionalExecution(GateTestCase):
    def test_raising_operation_is_terminal_failure(self):
        request, permit = self.to_authorized()

        def boom():
            raise OSError("disk full")

        with self.assertRaises(OSError):
            self.gate.execute(request.action_id, permit, boom)
        self.assertEqual(self.gate.state(request.action_id), S.EXECUTION_FAILED)
        with self.assertRaises(AuthorizationError):
            self.gate.execute(request.action_id, permit, self.op)
        self.assertEqual(self.effects, [])

    def test_keyboard_interrupt_cannot_leave_executing(self):
        request, permit = self.to_authorized()

        def interrupted():
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            self.gate.execute(request.action_id, permit, interrupted)
        self.assertEqual(self.gate.state(request.action_id), S.EXECUTION_FAILED)

    def test_execution_is_not_effect_confirmation(self):
        request, permit = self.to_authorized()
        self.gate.execute(request.action_id, permit, self.op)
        self.assertNotEqual(self.gate.state(request.action_id), S.EFFECT_CONFIRMED)
        with self.assertRaises(AuthorizationError):
            self.gate.confirm_effect(request.action_id, "   ")


class TestStructure(GateTestCase):
    def test_terminal_states_have_no_exits(self):
        for state in TERMINAL:
            self.assertNotIn(state, TRANSITIONS)

    def test_transition_table_is_enforced_directly(self):
        """The table is a backstop for every public method's own state check;
        exercise it directly so a method that forgets its check is caught."""
        from ethics.authorization import _Decision
        for source in S:
            for target in S:
                if target in TRANSITIONS.get(source, frozenset()):
                    continue
                decision = _Decision(request=self.request(), state=source)
                with self.subTest(source=source, target=target):
                    with self.assertRaises(AuthorizationError):
                        self.gate._move(decision, target, "illegal")
                    self.assertIs(decision.state, source)
                    self.assertEqual(decision.audit, [])

    def test_rejection_is_terminal(self):
        request = self.to_review()
        self.gate.reject(request.action_id, self.statement("reject", request, "alice"))
        for attempt in (lambda: self.gate.approve(request.action_id, self.approval(request)),
                        lambda: self.gate.issue_permit(request.action_id),
                        lambda: self.gate.revoke(request.action_id, self.statement("revoke", request, "bob")),
                        lambda: self.gate.reject(request.action_id, self.statement("reject", request, "bob"))):
            with self.assertRaises(AuthorizationError):
                attempt()
        self.assertEqual(self.gate.state(request.action_id), S.REJECTED)

    def test_duplicate_proposal_refused(self):
        self.to_review()
        with self.assertRaises(AuthorizationError):
            self.gate.propose(self.request())
        self.assertEqual(self.gate.state("a1"), S.REVIEW_PENDING)

    def test_no_api_grants_authority(self):
        """There is no way to add reviewers or relax constraints after construction."""
        public = {name for name in dir(self.gate) if not name.startswith("_")}
        self.assertEqual(public, {
            "approval", "approve", "audit_log", "confirm_effect", "execute", "issue_permit",
            "policy_version", "propose", "record_notification", "reject", "request", "reviewers",
            "revoke", "state", "submit_assessment", "verify_audit"})
        with self.assertRaises(AttributeError):
            self.gate.reviewers = frozenset({"agent"})
        with self.assertRaises(AttributeError):
            self.gate.reviewers.add("agent")

    def test_audit_tampering_detected(self):
        request, permit = self.to_authorized()
        self.gate.execute(request.action_id, permit, self.op)
        self.assertTrue(self.gate.verify_audit(request.action_id))
        log = self.gate._decisions[request.action_id].audit
        entry = log[2]
        log[2] = entry.__class__(entry.seq, entry.at, entry.event, entry.from_state,
                                 "approved", "edited", entry.prev_hash, entry.hash)
        self.assertFalse(self.gate.verify_audit(request.action_id))
        del log[2]
        self.assertFalse(self.gate.verify_audit(request.action_id))

    def test_constructor_rejects_unsafe_configuration(self):
        ok = public_keys("alice")
        for kwargs in ({"policy_version": "", "reviewers": ok},
                       {"policy_version": POLICY, "reviewers": {}},
                       {"policy_version": POLICY, "reviewers": ["alice"]},
                       {"policy_version": POLICY, "reviewers": {"": KEYS["alice"].public_key()}},
                       {"policy_version": POLICY, "reviewers": {"alice": b"\x00" * 32}},
                       {"policy_version": POLICY, "reviewers": {"alice": KEYS["alice"]}},  # private key
                       {"policy_version": POLICY, "reviewers": ok, "permit_ttl": math.inf},
                       {"policy_version": POLICY, "reviewers": ok, "max_approval_ttl": 0}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                AuthorizationGate(**kwargs)


if __name__ == "__main__":
    unittest.main()
