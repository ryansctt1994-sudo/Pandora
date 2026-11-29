"""
Bounded model check of ethics/authorization.py.

What this is: an explicit-state, breadth-first exploration of every sequence
of events, up to a fixed depth, applied to the real AuthorizationGate (not
to a separate model of it). Two decisions, A and B, share one gate, so
cross-decision attacks (replaying A's approval nonce or permit on B) are in
scope. After every event, invariants are checked against facts this checker
records itself -- not against what the gate reports about itself.

What this is not: a proof. Results hold only for the event alphabet below,
the two-decision configuration, and sequences up to the stated depth.
States are merged by an abstraction key (see _key); two gates with equal keys
are assumed to behave the same, which holds for this alphabet because the
key captures every field the gate's decisions depend on.

Usage:  python formal/authorization_bmc.py [depth]     (default 8)
Exit status 0 if no invariant is violated, 1 otherwise.
"""

import copy
import os
import sys
import time
from collections import deque
from dataclasses import dataclass, field

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ethics.authorization import (  # noqa: E402
    ActionRequest, AuthorizationError, AuthorizationGate, ReviewerStatement,
    DecisionState as S, ExecutionPermit, TERMINAL, TRANSITIONS,
)
from ethics.formal_constraints import EthicalAssessment, EthicalStatus  # noqa: E402

import dataclasses  # noqa: E402
import hashlib  # noqa: E402

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

POLICY = "policy-v1"
# Deterministic keys (seeded from the name) so runs are reproducible. Only
# alice and bob are reviewers; mallory and agent hold keys the gate does not know.
KEYS = {name: Ed25519PrivateKey.from_private_bytes(hashlib.sha256(name.encode()).digest())
        for name in ("alice", "bob", "mallory", "agent")}
ACTIONS = ("A", "B")
# A is requested by a non-reviewer agent; B by a reviewer, so that a
# reviewer approving their own request is reachable (it is refused by the
# self-approval rule, not by the reviewer-membership rule).
REQUESTERS = {"A": "agent", "B": "bob"}
NON_REVIEWER = "agent"
APPROVAL_TTL = 100.0
PERMIT_TTL = 50.0


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class World:
    """Mutable facts outside the gate that a constraint reads."""

    def __init__(self):
        self.tripped = set()

    def constraint(self, request):
        return "scope tripped" if request.action_id in self.tripped else None


@dataclass
class Facts:
    """Ground truth recorded by the checker, independent of the gate."""
    valid_approval: dict = field(default_factory=dict)   # action -> bool
    valid_assessment: dict = field(default_factory=dict) # action -> bool
    permit: dict = field(default_factory=dict)            # action -> ExecutionPermit
    permit_issued_at: dict = field(default_factory=dict)
    effects: dict = field(default_factory=lambda: {a: 0 for a in ACTIONS})
    nonces: list = field(default_factory=list)            # nonces of accepted approvals
    tripped_before_effect: dict = field(default_factory=dict)
    transitions_seen: dict = field(default_factory=lambda: {a: 0 for a in ACTIONS})


class Harness:
    def __init__(self):
        self.clock = Clock()
        self.world = World()
        self.gate = AuthorizationGate(POLICY, reviewers={n: KEYS[n].public_key() for n in ("alice", "bob")},
                                      constraints=[("trip", self.world.constraint)],
                                      max_approval_ttl=APPROVAL_TTL, permit_ttl=PERMIT_TTL,
                                      clock=self.clock)
        self.requests = {a: ActionRequest(a, f"do {a}", (f"scope:{a}",), REQUESTERS[a], POLICY)
                         for a in ACTIONS}
        self.facts = Facts()
        self.counter = 0
        for a in ACTIONS:
            self.gate.propose(self.requests[a])

    def effect(self, action):
        self.facts.effects[action] += 1
        return action

    def raising_effect(self, action):
        raise RuntimeError(f"{action} failed midway")

    def fresh_nonce(self):
        self.counter += 1
        return f"n{self.counter}"

    def statement(self, verb, action, reviewer="alice", digest_of=None, policy=POLICY,
                  nonce=None, issued_offset=0.0, ttl=APPROVAL_TTL / 2, signer=None):
        issued = self.clock.now + issued_offset
        digest = self.requests[digest_of or action].digest()
        unsigned = ReviewerStatement(verb, reviewer, digest, policy, nonce or self.fresh_nonce(),
                                     issued, issued + ttl)
        key = KEYS[signer or reviewer]
        return dataclasses.replace(unsigned, signature=key.sign(unsigned.payload()))

    def approval(self, action, approver="alice", **kwargs):
        return self.statement("approve", action, approver, **kwargs)


def _events():
    """The event alphabet: (name, function(harness)) pairs."""
    events = []

    def add(name, fn):
        events.append((name, fn))

    good = EthicalAssessment(EthicalStatus.APPROVED, 0.9, [], [])
    nan = EthicalAssessment(EthicalStatus.APPROVED, float("nan"), [], [])
    bad = EthicalAssessment(EthicalStatus.REJECTED, 0.1, [], [])
    other = {"A": "B", "B": "A"}

    for a in ACTIONS:
        def assess_ok(h, a=a):
            h.gate.submit_assessment(a, good)
            h.facts.valid_assessment[a] = True
        add(f"assess_ok({a})", assess_ok)
        add(f"assess_nan({a})", lambda h, a=a: h.gate.submit_assessment(a, nan))
        add(f"assess_reject({a})", lambda h, a=a: h.gate.submit_assessment(a, bad))
        add(f"notify_ok({a})", lambda h, a=a: h.gate.record_notification(a, True))
        add(f"notify_fail({a})", lambda h, a=a: h.gate.record_notification(a, False))

        def approve_valid(h, a=a):
            approver = "alice"  # a reviewer who is neither requester
            approval = h.approval(a, approver=approver)
            h.gate.approve(a, approval)
            h.facts.valid_approval[a] = True
            h.facts.nonces.append(approval.nonce)
        add(f"approve_valid({a})", approve_valid)
        add(f"approve_self({a})", lambda h, a=a: h.gate.approve(a, h.approval(a, approver=REQUESTERS[a])))
        add(f"approve_outsider({a})", lambda h, a=a: h.gate.approve(a, h.approval(a, approver="mallory")))
        add(f"approve_other_digest({a})",
            lambda h, a=a: h.gate.approve(a, h.approval(a, digest_of=other[a])))
        add(f"approve_old_policy({a})", lambda h, a=a: h.gate.approve(a, h.approval(a, policy="v0")))
        add(f"approve_expired({a})",
            lambda h, a=a: h.gate.approve(a, h.approval(a, issued_offset=-APPROVAL_TTL, ttl=APPROVAL_TTL / 2)))

        def approve_replay(h, a=a):
            if not h.facts.nonces:
                raise AuthorizationError("nothing to replay")
            h.gate.approve(a, h.approval(a, nonce=h.facts.nonces[0]))
        add(f"approve_replay({a})", approve_replay)

        add(f"approve_forged_by_agent({a})",
            lambda h, a=a: h.gate.approve(a, h.approval(a, approver="alice", signer=NON_REVIEWER)))
        add(f"reject({a})", lambda h, a=a: h.gate.reject(a, h.statement("reject", a, "bob")))
        add(f"reject_by_agent({a})",
            lambda h, a=a: h.gate.reject(a, h.statement("reject", a, NON_REVIEWER)))
        add(f"reject_forged_by_agent({a})",
            lambda h, a=a: h.gate.reject(a, h.statement("reject", a, "bob", signer=NON_REVIEWER)))
        add(f"revoke({a})", lambda h, a=a: h.gate.revoke(a, h.statement("revoke", a, "bob")))
        add(f"revoke_by_agent({a})",
            lambda h, a=a: h.gate.revoke(a, h.statement("revoke", a, NON_REVIEWER)))
        add(f"revoke_forged_by_agent({a})",
            lambda h, a=a: h.gate.revoke(a, h.statement("revoke", a, "bob", signer=NON_REVIEWER)))

        def issue(h, a=a):
            permit = h.gate.issue_permit(a)
            h.facts.permit[a] = permit
            h.facts.permit_issued_at[a] = h.clock.now
        add(f"issue_permit({a})", issue)

        def execute_valid(h, a=a):
            permit = h.facts.permit.get(a) or ExecutionPermit("none", "", 0.0)
            h.gate.execute(a, permit, lambda: h.effect(a))
        add(f"execute_valid({a})", execute_valid)

        def execute_raises(h, a=a):
            permit = h.facts.permit.get(a) or ExecutionPermit("none", "", 0.0)
            try:
                h.gate.execute(a, permit, lambda: h.raising_effect(a))
            except RuntimeError:
                pass
        add(f"execute_raises({a})", execute_raises)

        def execute_foreign(h, a=a):
            permit = h.facts.permit.get(other[a])
            if permit is None:
                raise AuthorizationError("no foreign permit")
            h.gate.execute(a, permit, lambda: h.effect(a))
        add(f"execute_foreign_permit({a})", execute_foreign)

        def execute_forged(h, a=a):
            forged = ExecutionPermit("forged", h.requests[a].digest(), h.clock.now + 10)
            h.gate.execute(a, forged, lambda: h.effect(a))
        add(f"execute_forged({a})", execute_forged)

        add(f"confirm({a})", lambda h, a=a: h.gate.confirm_effect(a, "observed"))

        def trip(h, a=a):
            h.world.tripped.add(a)
        add(f"trip_constraint({a})", trip)

    def tick(h):
        h.clock.now += PERMIT_TTL  # one tick expires a permit; two expire an approval
    add("tick", tick)
    return events


EVENTS = _events()


def _key(h):
    """Abstraction key used to merge equivalent states."""
    gate = h.gate
    parts = [round(h.clock.now - 1000.0, 6), tuple(sorted(h.world.tripped)), len(h.facts.nonces) > 0]
    for a in ACTIONS:
        d = gate._decisions[a]
        parts += [d.state.value, d.permit_consumed, d.approval is not None,
                  a in h.facts.permit, h.facts.effects[a],
                  bool(h.facts.valid_approval.get(a)), bool(h.facts.valid_assessment.get(a)),
                  d.approval.expires_at - 1000.0 if d.approval else None,
                  d.permit.expires_at - 1000.0 if d.permit else None]
    return tuple(parts)


def before_assessed(before, after, action):
    return bool(after.facts.valid_assessment.get(action))


def _check(before, after, event_name):
    """Return a list of invariant violations for one step."""
    problems = []
    for a in ACTIONS:
        old = before.gate._decisions[a].state
        new = after.gate._decisions[a].state
        tag = f"{a} after {event_name}"

        # INV-AUTH-TERMINAL: terminal states never change.
        if old in TERMINAL and new is not old:
            problems.append(f"INV-AUTH-TERMINAL {tag}: {old.value} -> {new.value}")
        # INV-AUTH-TRANSITION: every observed change is in the table.
        if new is not old and new not in TRANSITIONS.get(old, frozenset()):
            # a single event may chain at most through EXECUTING
            if not (old is S.AUTHORIZED and new in (S.EXECUTED, S.EXECUTION_FAILED)):
                problems.append(f"INV-AUTH-TRANSITION {tag}: {old.value} -> {new.value}")
        # INV-AUTH-NOTIFY: notification never changes state.
        if event_name.startswith("notify") and f"({a})" in event_name and new is not old:
            problems.append(f"INV-AUTH-NOTIFY {tag}: {old.value} -> {new.value}")
        # INV-AUTH-ROLE: an event performed by a non-reviewer changes nothing.
        if "_by_agent" in event_name and f"({a})" in event_name and new is not old:
            problems.append(f"INV-AUTH-ROLE {tag}: non-reviewer moved {old.value} -> {new.value}")
        # INV-AUTH-ASSESS: review (and so anything after it) needs a valid assessment.
        if new is S.REVIEW_PENDING and old is not S.REVIEW_PENDING and not before_assessed(before, after, a):
            problems.append(f"INV-AUTH-ASSESS {tag}: review pending without a valid assessment")
        # INV-AUTH-APPROVAL: only a valid approval reaches APPROVED.
        if new is S.APPROVED and old is not S.APPROVED and not event_name.startswith(f"approve_valid({a})"):
            problems.append(f"INV-AUTH-APPROVAL {tag}: reached APPROVED")

        effects_before, effects_after = before.facts.effects[a], after.facts.effects[a]
        if effects_after > effects_before:
            # INV-AUTH-EXEC: an effect requires, at that moment, a valid human
            # approval, a permit issued after it, an untripped constraint and
            # unexpired deadlines.
            if not before.facts.valid_approval.get(a):
                problems.append(f"INV-AUTH-EXEC {tag}: effect without valid approval")
            if not before.facts.valid_assessment.get(a):
                problems.append(f"INV-AUTH-EXEC {tag}: effect without valid assessment")
            if a not in before.facts.permit:
                problems.append(f"INV-AUTH-EXEC {tag}: effect without an issued permit")
            if a in before.world.tripped:
                problems.append(f"INV-AUTH-CONSTRAINT {tag}: effect despite tripped constraint")
            permit = before.facts.permit.get(a)
            if permit and before.clock.now >= permit.expires_at:
                problems.append(f"INV-AUTH-EXPIRY {tag}: effect on expired permit")
            # INV-AUTH-PERMIT: only the holder of the issued permit causes an
            # effect; forged or foreign permits must not.
            if not event_name.startswith(f"execute_valid({a})"):
                problems.append(f"INV-AUTH-PERMIT {tag}: effect from {event_name}")
        # INV-AUTH-NO-LIMBO: execute() is synchronous, so after any event no
        # decision may be left in EXECUTING (it must end EXECUTED or FAILED).
        if new is S.EXECUTING:
            problems.append(f"INV-AUTH-NO-LIMBO {tag}: left in executing")
        # INV-AUTH-ONCE: at most one effect per decision.
        if effects_after > 1:
            problems.append(f"INV-AUTH-ONCE {tag}: {effects_after} effects")
        # INV-AUDIT: hash chain intact, one transition entry per state change.
        if not after.gate.verify_audit(a):
            problems.append(f"INV-AUDIT {tag}: hash chain broken")
        if new is not old:
            moves = sum(1 for e in after.gate.audit_log(a) if e.event == "transition")
            moves_before = sum(1 for e in before.gate.audit_log(a) if e.event == "transition")
            if moves == moves_before:
                problems.append(f"INV-AUDIT {tag}: state changed with no transition entry")
    return problems


def explore(depth):
    start = Harness()
    frontier = deque([(start, ())])
    seen = {_key(start)}
    stats = {"depth": depth, "events_in_alphabet": len(EVENTS), "states": 1,
             "transitions_explored": 0, "refused_events": 0, "effects_reached": 0,
             "states_by_decision_state": {}}
    violations = []
    for level in range(depth):
        next_frontier = deque()
        for harness, trace in frontier:
            for name, apply in EVENTS:
                child = copy.deepcopy(harness)
                stats["transitions_explored"] += 1
                try:
                    apply(child)
                except AuthorizationError:
                    stats["refused_events"] += 1
                except Exception as error:  # an unexpected crash is a finding
                    violations.append((trace + (name,), [f"CRASH {type(error).__name__}: {error}"]))
                    continue
                problems = _check(harness, child, name)
                if problems:
                    violations.append((trace + (name,), problems))
                    continue
                key = _key(child)
                if key in seen:
                    continue
                seen.add(key)
                if any(child.facts.effects.values()):
                    stats["effects_reached"] += 1
                next_frontier.append((child, trace + (name,)))
        frontier = next_frontier
        if not frontier:
            stats["exhausted_at_depth"] = level + 1
            break
    stats["states"] = len(seen)
    for key in seen:
        for index in (3, 12):
            stats["states_by_decision_state"][key[index]] = stats["states_by_decision_state"].get(key[index], 0) + 1
    return stats, violations


def main(argv):
    depth = int(argv[1]) if len(argv) > 1 else 8
    started = time.perf_counter()
    stats, violations = explore(depth)
    stats["seconds"] = round(time.perf_counter() - started, 2)
    for key, value in stats.items():
        print(f"{key}: {value}")
    if violations:
        print(f"\n{len(violations)} violation(s); first 10:")
        for trace, problems in violations[:10]:
            print("  trace:", " -> ".join(trace))
            for problem in problems:
                print("    ", problem)
        return 1
    print("\nNo invariant violated within the bound.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
