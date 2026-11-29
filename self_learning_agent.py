"""
Pandora self-learning agent: learns from interactions, proposes actions,
and never authorizes its own outward effects.

Capability is not authority. The agent can decide what it would like to do;
whether it may do it is decided elsewhere:

    observe_and_learn()  records an interaction in the agent's own memory.
                         No outward effect, so no authorization is needed.
    propose_action()     submits an outward action to an AuthorizationGate,
                         with an ethical assessment and a reviewer
                         notification. The result is at best REVIEW_PENDING.
    act()                runs the operation only with a permit the gate
                         issued after a human reviewer's signed approval.

The agent holds no reviewer keys and is the requester of everything it
proposes, so the gate refuses any approval it could produce for itself.

History: the previous version of this file had no __init__ (every method
raised AttributeError), gated actions with CorePrinciples.check_action, a
three-word substring blocklist, and let the caller skip even that check by
passing is_external_effect=False. That flag is gone: whether an action has
an outward effect is now a property of how it is carried out (only act()
can cause one), not something the proposer declares.

The gate (ethics/authorization.py) is still a candidate. Using it here does
not authorize anything operationally: reviewers, their keys and the policy
version are supplied by whoever constructs the gate.
"""

from typing import Any, Callable, Dict, List, Optional, Sequence

from ethics.authorization import ActionRequest, AuthorizationGate, DecisionState, ExecutionPermit
from ethics.core_principles import CorePrinciples
from ethics.formal_constraints import EthicalConstraintEnforcer, EthicalContext, HumanOversightHook


class PandoraSelfLearningAgent:
    def __init__(self, gate: AuthorizationGate, name: str = "pandora-agent",
                 enforcer: Optional[EthicalConstraintEnforcer] = None,
                 oversight: Optional[HumanOversightHook] = None):
        if not isinstance(gate, AuthorizationGate):
            raise TypeError("the agent needs an AuthorizationGate; it has no other way to act")
        if name in gate.reviewers:
            # A reviewer identity would let the agent sit on both sides.
            raise ValueError(f"agent name {name!r} must not be a reviewer")
        self.gate = gate
        self.name = name
        self.enforcer = enforcer or EthicalConstraintEnforcer()
        self.oversight = oversight or HumanOversightHook()
        self.state_history: List[tuple] = []
        self.events: List[str] = []

    def log_event(self, message: str) -> None:
        self.events.append(message)

    def observe_and_learn(self, interaction: str, outcome: Any) -> None:
        """Record an interaction. Internal only: nothing leaves the agent."""
        self.state_history.append((interaction, outcome))
        # Advisory signal only (see CorePrinciples.ADVISORY_ONLY); it neither
        # blocks learning nor authorizes anything.
        if not CorePrinciples.check_action(f"{interaction} => {outcome}"):
            self.log_event(f"advisory: keyword filter flagged learning from {interaction!r}")
        self.log_event(f"learned from {interaction!r}")

    def propose_action(self, action_id: str, action: str, scope: Sequence[str],
                       expected_outcomes: Optional[Dict[str, float]] = None,
                       affected_resources: Optional[Dict[str, Any]] = None,
                       reversible: bool = True, action_type: str = "outward") -> DecisionState:
        """Ask for an outward action. Returns the decision's state, which is
        REVIEW_PENDING at best: only a human reviewer can approve it."""
        request = ActionRequest(action_id, action, tuple(scope), self.name, self.gate.policy_version)
        self.gate.propose(request)
        if self.gate.state(action_id) is not DecisionState.PROPOSED:
            self.log_event(f"proposal {action_id!r} refused at proposal: {self.gate.state(action_id).value}")
            return self.gate.state(action_id)

        outcomes = dict(expected_outcomes or {})
        context = EthicalContext(actor=self.name, affected_parties=list(outcomes), action_type=action_type)
        assessment = self.enforcer.assess_action(action, context, expected_outcomes=outcomes,
                                                 affected_resources=affected_resources, reversible=reversible)
        state = self.gate.submit_assessment(action_id, assessment)
        if state is DecisionState.REVIEW_PENDING:
            delivered = self.oversight.request_review(action, context, assessment)
            self.gate.record_notification(action_id, delivered,
                                          "reviewers notified" if delivered else "reviewer notification failed")
        self.log_event(f"proposed {action_id!r}: {state.value}")
        return state

    def request_permit(self, action_id: str) -> ExecutionPermit:
        """Obtain the permit for an action a human has approved. Raises
        AuthorizationError if it has not been approved."""
        return self.gate.issue_permit(action_id)

    def act(self, action_id: str, permit: ExecutionPermit, operation: Callable[[], Any]) -> Any:
        """The only path to an outward effect. The gate checks the permit,
        re-checks constraints and runs the operation at most once."""
        result = self.gate.execute(action_id, permit, operation)
        self.log_event(f"executed {action_id!r}")
        return result

    def adapt_to_state(self, action_id: str = "alert-1") -> DecisionState:
        """The previous example action, now proposed rather than performed."""
        return self.propose_action(action_id, "send_alert_to_all_users", ["notify:all-users"],
                                   expected_outcomes={"users": 0.2}, action_type="notification")
