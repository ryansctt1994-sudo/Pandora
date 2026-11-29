"""
Candidate authorization gate for protected actions.

STATUS: CANDIDATE, UNRATIFIED, NOT WIRED INTO ANY EXECUTION PATH.

Nothing in this repository calls this module to decide whether to act. It is
an isolated reference implementation of the decision state machine, kept
here so its properties can be tested and model checked
(formal/authorization_bmc.py) before a human decides whether, and how, to
put it in front of real effects. Importing it grants no authority.

The stages it keeps apart, which elsewhere in the repository blur together:

    ethical assessment     EthicalAssessment from formal_constraints
    policy eligibility     non-overridable constraints + a valid assessment
    review required        always, by default (see below)
    review notification    record_notification(): audit only, no state change
    human approval         approve(): bound to one request, policy, approver
    execution permission   issue_permit(): a single-use, expiring permit
    actual execution       execute(): runs the operation at most once
    confirmed effect       confirm_effect(): separate evidence of the outcome

Restrictive defaults, because the policy is unspecified:

    * Every action requires human approval. A passing assessment only makes
      an action eligible for review; there is no auto-approval path. Whether
      any class of action may skip review is a decision for a human.
    * Reviewers, policy version and non-overridable constraints are fixed
      when the gate is built. No method adds a reviewer or relaxes a
      constraint, so no caller -- including an agent holding the gate -- can
      grant itself authority through the API.
    * Every reviewer action (approve, reject, revoke) is a ReviewerStatement
      signed with that reviewer's Ed25519 private key. The gate holds only
      public keys, so it -- and anything holding it, an agent included --
      can verify a statement but cannot forge one.

What this is not:

    * Not a security sandbox. Code in the same Python process can reach
      private attributes; the guarantees are about the API, not isolation.
    * Not key management. Generating, distributing, storing and rotating
      reviewers' private keys happens outside this module; a stolen private
      key is a stolen identity.
    * Persistence is optional. With state_path, the full gate state is
      written atomically after every audited change -- in particular before
      an operation runs -- and reloaded on start. Without it, state lives in
      memory and a restart forgets used nonces. See "Persistence" below.

Persistence (state_path):

    * What is saved: every decision (request, state, assessment, approval,
      permit, whether the permit was consumed, audit log), the set of used
      nonces and permit ownership. Not saved: reviewers' keys, the policy
      version, constraints and the clock, which come from the constructor.
    * When: after every audit entry, before the call returns. execute()
      saves EXECUTING with the permit consumed before running the operation.
    * Recovery: a decision found in EXECUTING was interrupted mid-effect; it
      becomes EXECUTION_FAILED ("effect unknown") and is never re-run.
    * Refused on load (the gate will not start): a file for a different
      policy version, a decision whose audit chain does not verify, or whose
      state disagrees with its last audit entry.
    * Integrity rests on file permissions (the file is created 0600). The
      audit chains catch inconsistent edits, but anyone able to write the
      file could rewrite it consistently.
"""

import hashlib
import json
import math
import os
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from ethics.formal_constraints import EthicalAssessment, EthicalStatus

STATUS = "CANDIDATE_UNRATIFIED"


class AuthorizationError(Exception):
    """A refused request. The decision's state is unchanged unless the
    message says it moved to a terminal state."""


class DecisionState(Enum):
    PROPOSED = "proposed"
    REVIEW_PENDING = "review_pending"
    APPROVED = "approved"
    AUTHORIZED = "authorized"
    EXECUTING = "executing"
    EXECUTED = "executed"
    EFFECT_CONFIRMED = "effect_confirmed"
    EXECUTION_FAILED = "execution_failed"
    REJECTED = "rejected"
    REVOKED = "revoked"
    EXPIRED = "expired"


S = DecisionState

#: Legal transitions. Anything not listed is refused.
TRANSITIONS: Dict[DecisionState, FrozenSet[DecisionState]] = {
    S.PROPOSED: frozenset({S.REVIEW_PENDING, S.REJECTED, S.REVOKED}),
    S.REVIEW_PENDING: frozenset({S.APPROVED, S.REJECTED, S.REVOKED, S.EXPIRED}),
    S.APPROVED: frozenset({S.AUTHORIZED, S.REJECTED, S.REVOKED, S.EXPIRED}),
    S.AUTHORIZED: frozenset({S.EXECUTING, S.REJECTED, S.REVOKED, S.EXPIRED}),
    S.EXECUTING: frozenset({S.EXECUTED, S.EXECUTION_FAILED}),
    S.EXECUTED: frozenset({S.EFFECT_CONFIRMED}),
}

#: States with no way out.
TERMINAL: FrozenSet[DecisionState] = frozenset(
    {S.EFFECT_CONFIRMED, S.EXECUTION_FAILED, S.REJECTED, S.REVOKED, S.EXPIRED}
)


@dataclass(frozen=True)
class ActionRequest:
    """One proposed action. Approval binds to digest(), so changing any field
    -- the action, its scope, who asked, or the policy -- needs new approval."""
    action_id: str
    action: str
    scope: Tuple[str, ...]
    requester: str
    policy_version: str

    def to_dict(self) -> Dict[str, Any]:
        return {"action_id": self.action_id, "action": self.action, "scope": list(self.scope),
                "requester": self.requester, "policy_version": self.policy_version,
                "digest": self.digest()}

    @classmethod
    def from_dict(cls, data: Any) -> "ActionRequest":
        """Parse an exported request. The embedded digest must match, so a
        reviewer is shown exactly the request they will be signing."""
        if not isinstance(data, dict) or set(data) != {"action_id", "action", "scope", "requester",
                                                       "policy_version", "digest"}:
            raise ValueError("not an exported ActionRequest")
        for name in ("action_id", "action", "requester", "policy_version", "digest"):
            if not isinstance(data[name], str):
                raise ValueError(f"{name} must be a string")
        if not isinstance(data["scope"], list) or not all(isinstance(x, str) for x in data["scope"]):
            raise ValueError("scope must be a list of strings")
        request = cls(data["action_id"], data["action"], tuple(data["scope"]), data["requester"],
                      data["policy_version"])
        if request.digest() != data["digest"]:
            raise ValueError("digest does not match the request's fields")
        return request

    def digest(self) -> str:
        canonical = json.dumps(
            {
                "action_id": self.action_id,
                "action": self.action,
                "scope": sorted(self.scope),
                "requester": self.requester,
                "policy_version": self.policy_version,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


#: Reviewer verbs a statement can carry.
VERBS = frozenset({"approve", "reject", "revoke"})
_STATEMENT_DOMAIN = "pandora/reviewer-statement/v1"


@dataclass(frozen=True)
class ReviewerStatement:
    """A reviewer's signed decision about exactly one request.

    verb is "approve", "reject" or "revoke". The signature covers every other
    field (see payload()), so the statement is bound to one request digest,
    one policy version, one nonce and one validity window. Build one with
    sign_statement(); the gate verifies it against the reviewer's public key.
    """
    verb: str
    reviewer: str
    request_digest: str
    policy_version: str
    nonce: str
    issued_at: float
    expires_at: float
    reason: str = ""
    signature: bytes = b""

    def to_dict(self) -> Dict[str, Any]:
        return {"verb": self.verb, "reviewer": self.reviewer, "request_digest": self.request_digest,
                "policy_version": self.policy_version, "nonce": self.nonce,
                "issued_at": self.issued_at, "expires_at": self.expires_at, "reason": self.reason,
                "signature": self.signature.hex()}

    @classmethod
    def from_dict(cls, data: Any) -> "ReviewerStatement":
        """Parse a statement file. Structure only; the gate checks the signature."""
        fields = {"verb", "reviewer", "request_digest", "policy_version", "nonce", "issued_at",
                  "expires_at", "reason", "signature"}
        if not isinstance(data, dict) or set(data) != fields:
            raise ValueError("not a ReviewerStatement")
        for name in fields - {"issued_at", "expires_at"}:
            if not isinstance(data[name], str):
                raise ValueError(f"{name} must be a string")
        for name in ("issued_at", "expires_at"):
            value = data[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"{name} must be a finite number")
        try:
            signature = bytes.fromhex(data["signature"])
        except ValueError:
            raise ValueError("signature must be hex") from None
        return cls(data["verb"], data["reviewer"], data["request_digest"], data["policy_version"],
                   data["nonce"], float(data["issued_at"]), float(data["expires_at"]), data["reason"],
                   signature)

    def payload(self) -> bytes:
        """The exact bytes that are signed. Floats are encoded with repr(),
        which round-trips exactly; JSON with sorted keys fixes field order."""
        return json.dumps(
            {"domain": _STATEMENT_DOMAIN, "verb": self.verb, "reviewer": self.reviewer,
             "request_digest": self.request_digest, "policy_version": self.policy_version,
             "nonce": self.nonce, "issued_at": repr(self.issued_at),
             "expires_at": repr(self.expires_at), "reason": self.reason},
            sort_keys=True, separators=(",", ":"), ensure_ascii=True,
        ).encode("ascii")


def sign_statement(private_key: Ed25519PrivateKey, verb: str, reviewer: str, request: "ActionRequest",
                   policy_version: str, nonce: str, issued_at: float, expires_at: float,
                   reason: str = "") -> ReviewerStatement:
    """Create a signed statement. Runs on the reviewer's side, with their key."""
    unsigned = ReviewerStatement(verb, reviewer, request.digest(), policy_version, nonce,
                                 issued_at, expires_at, reason)
    signature = private_key.sign(unsigned.payload())
    return ReviewerStatement(verb, reviewer, unsigned.request_digest, policy_version, nonce,
                             issued_at, expires_at, reason, signature)


@dataclass(frozen=True)
class ExecutionPermit:
    """Single-use permission to execute one approved request."""
    permit_id: str
    request_digest: str
    expires_at: float


@dataclass(frozen=True)
class AuditEntry:
    seq: int
    at: float
    event: str
    from_state: Optional[str]
    to_state: Optional[str]
    detail: str
    prev_hash: str
    hash: str


Constraint = Callable[[ActionRequest], Optional[str]]


@dataclass
class _Decision:
    request: ActionRequest
    state: DecisionState
    assessment: Optional[EthicalAssessment] = None
    approval: Optional[ReviewerStatement] = None
    permit: Optional[ExecutionPermit] = None
    permit_consumed: bool = False
    audit: List[AuditEntry] = field(default_factory=list)


class AuthorizationGate:
    """Fail-closed decision state machine. See the module docstring."""

    def __init__(
        self,
        policy_version: str,
        reviewers: Mapping[str, Ed25519PublicKey],
        constraints: Sequence[Tuple[str, Constraint]] = (),
        max_approval_ttl: float = 3600.0,
        permit_ttl: float = 300.0,
        clock: Callable[[], float] = time.time,
        state_path: Optional[str] = None,
    ):
        if not isinstance(policy_version, str) or not policy_version:
            raise ValueError("policy_version must be a non-empty string")
        if not isinstance(reviewers, Mapping) or not reviewers:
            raise ValueError("reviewers must map at least one reviewer name to an Ed25519 public key")
        for name, key in reviewers.items():
            if not isinstance(name, str) or not name:
                raise ValueError("reviewer names must be non-empty strings")
            if not isinstance(key, Ed25519PublicKey):
                raise ValueError(f"reviewer {name!r} needs an Ed25519PublicKey, got {type(key).__name__}")
        for name, ttl in (("max_approval_ttl", max_approval_ttl), ("permit_ttl", permit_ttl)):
            if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or not math.isfinite(ttl) or ttl <= 0:
                raise ValueError(f"{name} must be a positive finite number")
        self._policy_version = policy_version
        self._reviewer_keys: Dict[str, Ed25519PublicKey] = dict(reviewers)
        self._reviewers = frozenset(self._reviewer_keys)
        self._constraints = tuple(constraints)
        self._max_approval_ttl = float(max_approval_ttl)
        self._permit_ttl = float(permit_ttl)
        self._clock = clock
        self._decisions: Dict[str, _Decision] = {}
        self._used_nonces: set = set()
        self._permit_owner: Dict[str, str] = {}
        self._state_path = state_path
        if state_path is not None and os.path.exists(state_path):
            self._load_state()
            for decision in self._decisions.values():
                if decision.state is S.EXECUTING:
                    # Interrupted mid-effect: fail closed, never run it again.
                    self._move(decision, S.EXECUTION_FAILED,
                               "process stopped during execution; effect unknown")

    # ------------------------------------------------------------- read-only
    @property
    def policy_version(self) -> str:
        return self._policy_version

    @property
    def reviewers(self) -> FrozenSet[str]:
        return self._reviewers

    def request(self, action_id: str) -> ActionRequest:
        """The request as proposed (immutable)."""
        return self._get(action_id).request

    def approval(self, action_id: str) -> Optional[ReviewerStatement]:
        """The accepted signed approval, if any (immutable)."""
        return self._get(action_id).approval

    def state(self, action_id: str) -> DecisionState:
        return self._get(action_id).state

    def audit_log(self, action_id: str) -> Tuple[AuditEntry, ...]:
        return tuple(self._get(action_id).audit)

    def verify_audit(self, action_id: str) -> bool:
        """Recompute the hash chain; False if any entry was altered or removed."""
        prev = "0" * 64
        for index, entry in enumerate(self._get(action_id).audit):
            if entry.seq != index or entry.prev_hash != prev:
                return False
            if entry.hash != self._entry_hash(entry.seq, entry.at, entry.event, entry.from_state,
                                              entry.to_state, entry.detail, prev):
                return False
            prev = entry.hash
        return True

    # -------------------------------------------------------------- lifecycle
    def propose(self, request: ActionRequest) -> str:
        if not isinstance(request, ActionRequest):
            raise AuthorizationError("request must be an ActionRequest")
        for name in ("action_id", "action", "requester", "policy_version"):
            value = getattr(request, name)
            if not isinstance(value, str) or not value:
                raise AuthorizationError(f"request.{name} must be a non-empty string")
        if not isinstance(request.scope, tuple) or not all(isinstance(s, str) for s in request.scope):
            raise AuthorizationError("request.scope must be a tuple of strings")
        if request.action_id in self._decisions:
            # Duplicates are refused, not merged: a second proposal must not
            # inherit or reset the first one's review.
            raise AuthorizationError(f"duplicate action_id {request.action_id!r}")
        decision = _Decision(request=request, state=S.PROPOSED)
        self._decisions[request.action_id] = decision
        self._log(decision, "proposed", None, S.PROPOSED, request.digest())
        if request.policy_version != self._policy_version:
            self._move(decision, S.REJECTED,
                       f"policy {request.policy_version!r} is not the gate's {self._policy_version!r}")
            return request.action_id
        self._enforce_constraints(decision)
        return request.action_id

    def submit_assessment(self, action_id: str, assessment: Any) -> DecisionState:
        """A valid, non-rejecting assessment makes the action eligible for
        human review. It never approves anything."""
        decision = self._get(action_id)
        self._require_state(decision, S.PROPOSED)
        problem = self._assessment_problem(assessment)
        if problem:
            self._move(decision, S.REJECTED, f"assessment refused: {problem}")
            return decision.state
        decision.assessment = assessment
        if assessment.status == EthicalStatus.REJECTED:
            self._move(decision, S.REJECTED, "assessment rejected the action")
            return decision.state
        self._move(decision, S.REVIEW_PENDING,
                   f"assessment {assessment.status.name} score={assessment.score:.3f}; human approval required")
        return decision.state

    def record_notification(self, action_id: str, delivered: bool, detail: str = "") -> None:
        """Audit that reviewers were (or were not) notified. Never changes
        state: notification is not acknowledgement, and not approval."""
        decision = self._get(action_id)
        self._require_state(decision, S.REVIEW_PENDING)
        if not isinstance(delivered, bool):
            raise AuthorizationError("delivered must be a bool")
        self._log(decision, "notification_delivered" if delivered else "notification_failed",
                  decision.state, decision.state, detail)

    def approve(self, action_id: str, approval: Any) -> DecisionState:
        """Accept a signed "approve" statement from a reviewer who is not the requester."""
        decision = self._get(action_id)
        self._require_state(decision, S.REVIEW_PENDING)
        if self._expire_if_due(decision):
            raise AuthorizationError("decision expired")
        self._accept_statement(decision, approval, "approve")
        # Human approval cannot override a non-overridable constraint.
        if self._enforce_constraints(decision):
            raise AuthorizationError("a non-overridable constraint is violated; approval has no effect")
        decision.approval = approval
        self._move(decision, S.APPROVED, f"approved by {approval.reviewer}")
        return decision.state

    def reject(self, action_id: str, statement: Any) -> DecisionState:
        """Accept a signed "reject" statement. Signed so that no one can
        terminally reject someone else's decision by naming a reviewer."""
        decision = self._get(action_id)
        if decision.state in TERMINAL or decision.state in (S.EXECUTING, S.EXECUTED):
            raise AuthorizationError(f"cannot reject a decision in state {decision.state.value}")
        self._accept_statement(decision, statement, "reject")
        self._move(decision, S.REJECTED, f"rejected by {statement.reviewer}: {statement.reason}")
        return decision.state

    def revoke(self, action_id: str, statement: Any) -> DecisionState:
        """Accept a signed "revoke" statement before execution starts."""
        decision = self._get(action_id)
        if S.REVOKED not in TRANSITIONS.get(decision.state, frozenset()):
            raise AuthorizationError(f"cannot revoke a decision in state {decision.state.value}")
        self._accept_statement(decision, statement, "revoke")
        self._move(decision, S.REVOKED, f"revoked by {statement.reviewer}: {statement.reason}")
        return decision.state

    def _accept_statement(self, decision: _Decision, statement: Any, verb: str) -> None:
        """Validate a statement or raise; on success consume its nonce.

        The nonce is consumed before any state change, so a failure after
        this point cannot leave a replayable statement behind."""
        problem = self._statement_problem(decision, statement, verb)
        if problem:
            self._log(decision, f"{verb}_refused", decision.state, decision.state, problem)
            raise AuthorizationError(problem)
        self._used_nonces.add(statement.nonce)

    def issue_permit(self, action_id: str) -> ExecutionPermit:
        decision = self._get(action_id)
        self._require_state(decision, S.APPROVED)
        if self._expire_if_due(decision):
            raise AuthorizationError("approval expired")
        if self._enforce_constraints(decision):
            raise AuthorizationError("a non-overridable constraint is violated")
        now = self._clock()
        expires = min(now + self._permit_ttl, decision.approval.expires_at)
        permit = ExecutionPermit(uuid.uuid4().hex, decision.request.digest(), expires)
        decision.permit = permit
        self._permit_owner[permit.permit_id] = action_id
        self._move(decision, S.AUTHORIZED, f"permit {permit.permit_id} until {expires}")
        return permit

    def execute(self, action_id: str, permit: Any, operation: Callable[[], Any]) -> Any:
        """Run operation once, under a valid permit. Returns its result.

        If the operation raises (anything, including KeyboardInterrupt), the
        decision ends in EXECUTION_FAILED and the exception propagates: the
        effect may be partial and is not retried.
        """
        decision = self._get(action_id)
        self._require_state(decision, S.AUTHORIZED)
        if self._expire_if_due(decision):
            raise AuthorizationError("permit expired")
        if not isinstance(permit, ExecutionPermit) or permit != decision.permit:
            self._log(decision, "execute_refused", decision.state, decision.state, "permit does not match")
            raise AuthorizationError("permit does not match this decision")
        if decision.permit_consumed or self._permit_owner.get(permit.permit_id) != action_id:
            raise AuthorizationError("permit already used")
        if not callable(operation):
            raise AuthorizationError("operation must be callable")
        if self._enforce_constraints(decision):
            raise AuthorizationError("a non-overridable constraint is violated")
        decision.permit_consumed = True
        self._move(decision, S.EXECUTING, f"permit {permit.permit_id} consumed")
        try:
            result = operation()
        except BaseException as error:
            self._move(decision, S.EXECUTION_FAILED, f"{type(error).__name__}: {error}")
            raise
        self._move(decision, S.EXECUTED, "operation returned")
        return result

    def confirm_effect(self, action_id: str, evidence: str) -> DecisionState:
        """Record independent evidence that the effect happened. Execution
        returning is not the same as the effect being confirmed."""
        decision = self._get(action_id)
        self._require_state(decision, S.EXECUTED)
        if not isinstance(evidence, str) or not evidence.strip():
            raise AuthorizationError("evidence must be a non-empty string")
        self._move(decision, S.EFFECT_CONFIRMED, evidence)
        return decision.state

    # -------------------------------------------------------------- internals
    def _get(self, action_id: str) -> _Decision:
        try:
            return self._decisions[action_id]
        except (KeyError, TypeError):
            raise AuthorizationError(f"unknown action_id {action_id!r}") from None

    @staticmethod
    def _require_state(decision: _Decision, expected: DecisionState) -> None:
        if decision.state is not expected:
            raise AuthorizationError(
                f"expected state {expected.value}, decision is {decision.state.value}")

    def _enforce_constraints(self, decision: _Decision) -> bool:
        """Evaluate every non-overridable constraint. On a violation -- or if a
        constraint itself raises -- move to REJECTED and return True."""
        for name, check in self._constraints:
            try:
                violation = check(decision.request)
            except Exception as error:
                violation = f"constraint raised {type(error).__name__}: {error}"
            if violation:
                self._move(decision, S.REJECTED, f"non-overridable constraint {name!r}: {violation}")
                return True
        return False

    def _expire_if_due(self, decision: _Decision) -> bool:
        now = self._clock()
        deadline = None
        if decision.state is S.AUTHORIZED and decision.permit is not None:
            deadline = decision.permit.expires_at
        elif decision.approval is not None:
            deadline = decision.approval.expires_at
        if deadline is not None and now >= deadline:
            self._move(decision, S.EXPIRED, f"deadline {deadline} passed at {now}")
            return True
        return False

    @staticmethod
    def _assessment_problem(assessment: Any) -> Optional[str]:
        if not isinstance(assessment, EthicalAssessment):
            return "not an EthicalAssessment"
        if not isinstance(assessment.status, EthicalStatus):
            return f"invalid status {assessment.status!r}"
        score = assessment.score
        if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
            return f"non-finite or non-numeric score {score!r}"
        if not 0.0 <= score <= 1.0:
            return f"score {score!r} outside [0, 1]"
        if not isinstance(assessment.requires_human_review, bool):
            return "requires_human_review is not a bool"
        return None

    def _statement_problem(self, decision: _Decision, statement: Any, verb: str) -> Optional[str]:
        if not isinstance(statement, ReviewerStatement):
            return "not a ReviewerStatement"
        if statement.verb != verb:
            return f"statement verb is {statement.verb!r}, expected {verb!r}"
        if statement.reviewer not in self._reviewers:
            return f"{statement.reviewer!r} is not an authorized reviewer"
        if verb == "approve" and statement.reviewer == decision.request.requester:
            return "a requester cannot approve their own request"
        if not isinstance(statement.signature, bytes):
            return "statement signature is not bytes"
        try:
            payload = statement.payload()
        except (TypeError, ValueError) as error:
            return f"statement cannot be encoded: {error}"
        try:
            self._reviewer_keys[statement.reviewer].verify(statement.signature, payload)
        except InvalidSignature:
            return f"signature does not verify for reviewer {statement.reviewer!r}"
        if statement.request_digest != decision.request.digest():
            return "statement is bound to a different request"
        if statement.policy_version != self._policy_version:
            return f"statement is for policy {statement.policy_version!r}"
        if not isinstance(statement.nonce, str) or not statement.nonce:
            return "statement has no nonce"
        if statement.nonce in self._used_nonces:
            return "statement nonce already used (replay)"
        for name in ("issued_at", "expires_at"):
            value = getattr(statement, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                return f"statement.{name} is not a finite number"
        now = self._clock()
        if statement.issued_at > now:
            return "statement is issued in the future"
        if statement.expires_at <= now:
            return "statement has expired"
        if statement.expires_at - statement.issued_at > self._max_approval_ttl:
            return "statement lifetime exceeds the gate's maximum"
        return None

    def _move(self, decision: _Decision, new_state: DecisionState, detail: str) -> None:
        if new_state not in TRANSITIONS.get(decision.state, frozenset()):
            raise AuthorizationError(
                f"illegal transition {decision.state.value} -> {new_state.value}")
        old = decision.state
        decision.state = new_state
        self._log(decision, "transition", old, new_state, detail)

    def _log(self, decision, event, from_state, to_state, detail) -> None:
        prev = decision.audit[-1].hash if decision.audit else "0" * 64
        seq, at = len(decision.audit), self._clock()
        f = from_state.value if from_state else None
        t = to_state.value if to_state else None
        digest = self._entry_hash(seq, at, event, f, t, detail, prev)
        decision.audit.append(AuditEntry(seq, at, event, f, t, detail, prev, digest))
        # Every state change is audited, so saving here persists each one
        # before the public method returns (and, in execute, before the
        # operation runs).
        self._save_state()

    # ------------------------------------------------------------ persistence
    def _save_state(self) -> None:
        if self._state_path is None:
            return
        state = {
            "format": "pandora-gate-state/1",
            "policy_version": self._policy_version,
            "used_nonces": sorted(self._used_nonces),
            "permit_owner": dict(sorted(self._permit_owner.items())),
            "decisions": [self._decision_to_dict(d) for d in self._decisions.values()],
        }
        data = json.dumps(state, sort_keys=True, separators=(",", ":")).encode("utf-8")
        directory = os.path.dirname(os.path.abspath(self._state_path))
        fd, temporary = tempfile.mkstemp(dir=directory, prefix=".gate-state-")
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self._state_path)
        except BaseException:
            if os.path.exists(temporary):
                os.unlink(temporary)
            raise
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    @staticmethod
    def _decision_to_dict(decision: _Decision) -> Dict[str, Any]:
        assessment = decision.assessment
        return {
            "request": decision.request.to_dict(),
            "state": decision.state.value,
            "assessment": None if assessment is None else {
                "status": assessment.status.name, "score": assessment.score,
                "concerns": list(assessment.concerns), "recommendations": list(assessment.recommendations),
                "requires_human_review": assessment.requires_human_review,
                "review_reason": assessment.review_reason},
            "approval": None if decision.approval is None else decision.approval.to_dict(),
            "permit": None if decision.permit is None else {
                "permit_id": decision.permit.permit_id, "request_digest": decision.permit.request_digest,
                "expires_at": decision.permit.expires_at},
            "permit_consumed": decision.permit_consumed,
            "audit": [[e.seq, e.at, e.event, e.from_state, e.to_state, e.detail, e.prev_hash, e.hash]
                      for e in decision.audit],
        }

    def _load_state(self) -> None:
        """Rebuild state from state_path, refusing anything inconsistent."""
        try:
            with open(self._state_path, "rb") as handle:
                state = json.loads(handle.read().decode("utf-8"))
            if not isinstance(state, dict) or state.get("format") != "pandora-gate-state/1":
                raise ValueError("unknown state format")
            if state.get("policy_version") != self._policy_version:
                raise ValueError(f"state is for policy {state.get('policy_version')!r}, "
                                 f"gate is {self._policy_version!r}")
            for item in state["decisions"]:
                decision = _Decision(request=ActionRequest.from_dict(item["request"]),
                                     state=DecisionState(item["state"]))
                if item["assessment"] is not None:
                    a = item["assessment"]
                    decision.assessment = EthicalAssessment(
                        EthicalStatus[a["status"]], a["score"], a["concerns"], a["recommendations"],
                        a["requires_human_review"], a["review_reason"])
                if item["approval"] is not None:
                    decision.approval = ReviewerStatement.from_dict(item["approval"])
                if item["permit"] is not None:
                    p = item["permit"]
                    decision.permit = ExecutionPermit(p["permit_id"], p["request_digest"], p["expires_at"])
                decision.permit_consumed = bool(item["permit_consumed"])
                decision.audit = [AuditEntry(*entry) for entry in item["audit"]]
                action_id = decision.request.action_id
                if action_id in self._decisions:
                    raise ValueError(f"duplicate decision {action_id!r}")
                self._decisions[action_id] = decision
                if not self.verify_audit(action_id):
                    raise ValueError(f"audit chain for {action_id!r} does not verify")
                last_state = next((e.to_state for e in reversed(decision.audit) if e.to_state), None)
                if last_state != decision.state.value:
                    raise ValueError(f"state of {action_id!r} disagrees with its audit log")
            self._used_nonces = set(state["used_nonces"])
            self._permit_owner = dict(state["permit_owner"])
        except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as error:
            self._decisions, self._used_nonces, self._permit_owner = {}, set(), {}
            raise ValueError(f"refusing to load gate state from {self._state_path}: {error}") from None

    @staticmethod
    def _entry_hash(seq, at, event, from_state, to_state, detail, prev) -> str:
        payload = json.dumps([seq, repr(at), event, from_state, to_state, detail, prev],
                             separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()
