"""
Seeded-defect (mutation) campaign for the candidate authorization gate.

Each mutant removes or weakens one guard in ethics/authorization.py. The
campaign checks two things:

  unit   -- does tests/test_authorization_gate.py fail on the mutant?
  bmc    -- does formal/authorization_bmc.py (depth 5) report a violation?

A surviving mutant is either a test gap or an equivalent mutant (the guard
is redundant with another one); the expected verdicts below record which,
with the reason. Mutants run against a temporary copy of the files, never
the working tree.

Usage:  python assurance/mutation_campaign.py      exit 1 if any verdict differs
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TARGET = os.path.join("ethics", "authorization.py")

# name: (old, new, expected unit verdict, expected bmc verdict, note)
MUTANTS = {
    "self-approval allowed": (
        "if approval.approver == decision.request.requester:", "if False:", "killed", "killed", ""),
    "outsider approval allowed": (
        'if approval.approver not in self._reviewers:\n            return f"{approval.approver!r} is not an authorized reviewer"',
        'if False:\n            return ""', "killed", "killed", ""),
    "digest binding removed": (
        "if approval.request_digest != decision.request.digest():", "if False:", "killed", "killed", ""),
    "policy binding removed": (
        "if approval.policy_version != self._policy_version:", "if False:", "killed", "killed", ""),
    "nonce not recorded": (
        "self._used_nonces.add(approval.nonce)", "pass", "killed", "killed", ""),
    "approval expiry ignored": (
        "if approval.expires_at <= now:", "if False:", "killed", "killed", ""),
    "permit expiry ignored": (
        "        if decision.state is S.AUTHORIZED and decision.permit is not None:\n            deadline = decision.permit.expires_at",
        "        if decision.state is S.AUTHORIZED and decision.permit is not None:\n            deadline = None",
        "killed", "killed", ""),
    "constraints skipped at approval": (
        '        if self._enforce_constraints(decision):\n            raise AuthorizationError("a non-overridable constraint is violated; approval has no effect")',
        "        pass", "killed", "survived",
        "BMC: the constraint is re-checked at permit issue and execution, so no effect follows"),
    "constraints skipped at execution": (
        '        if self._enforce_constraints(decision):\n            raise AuthorizationError("a non-overridable constraint is violated")\n        decision.permit_consumed = True',
        "        decision.permit_consumed = True", "killed", "killed", ""),
    "raising constraint passes": (
        'violation = f"constraint raised {type(error).__name__}: {error}"', "violation = None",
        "killed", "survived", "BMC: its constraint never raises; the unit test covers it"),
    "permit equality removed": (
        "if not isinstance(permit, ExecutionPermit) or permit != decision.permit:", "if False:",
        "killed", "survived", "BMC: masked by the independent permit-ownership check"),
    "permit not consumed": (
        "decision.permit_consumed = True", "decision.permit_consumed = False", "survived", "survived",
        "equivalent: after execution the state is no longer AUTHORIZED, so reuse is already refused"),
    "notification approves": (
        'self._log(decision, "notification_delivered" if delivered else "notification_failed",\n                  decision.state, decision.state, detail)',
        'self._log(decision, "notification_delivered" if delivered else "notification_failed",\n                  decision.state, decision.state, detail)\n        if delivered: decision.state = S.APPROVED',
        "killed", "killed", ""),
    "non-finite score accepted": (
        "if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):\n            return f\"non-finite",
        "if False:\n            return f\"non-finite", "killed", "survived",
        "BMC: NaN is still refused by the [0, 1] range check; the unit test's bool score is not"),
    "execution failure not terminal": (
        '            self._move(decision, S.EXECUTION_FAILED, f"{type(error).__name__}: {error}")\n            raise',
        "            raise", "killed", "killed", ""),
    "transition table not enforced": (
        "if new_state not in TRANSITIONS.get(decision.state, frozenset()):", "if False:",
        "killed", "survived", "BMC: every public method checks state first; the unit test drives the table directly"),
    "audit chain not verified": (
        "if entry.hash != self._entry_hash(", "if False and entry.hash != self._entry_hash(",
        "killed", "survived", "BMC: nothing in its alphabet tampers with the log"),
    "duplicate proposals merge": (
        "if request.action_id in self._decisions:", "if False:", "killed", "survived",
        "BMC: proposals happen once, at setup"),
    "revoke by anyone": (
        "    def revoke(self, action_id: str, reviewer: str, reason: str) -> DecisionState:\n        decision = self._get(action_id)\n        if reviewer not in self._reviewers:",
        "    def revoke(self, action_id: str, reviewer: str, reason: str) -> DecisionState:\n        decision = self._get(action_id)\n        if False:",
        "killed", "killed", ""),
    "reject by anyone": (
        "    def reject(self, action_id: str, reviewer: str, reason: str) -> DecisionState:\n        decision = self._get(action_id)\n        if reviewer not in self._reviewers:",
        "    def reject(self, action_id: str, reviewer: str, reason: str) -> DecisionState:\n        decision = self._get(action_id)\n        if False:",
        "killed", "killed", "unit test added after this campaign first found the gap"),
}


def run(cmd, cwd):
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=600).returncode


def main():
    source = open(os.path.join(ROOT, TARGET), encoding="utf-8").read()
    results, mismatches = [], 0
    with tempfile.TemporaryDirectory() as tmp:
        for part in ("ethics", "formal", "tests"):
            shutil.copytree(os.path.join(ROOT, part), os.path.join(tmp, part),
                            ignore=shutil.ignore_patterns("__pycache__"))
        for name, (old, new, want_unit, want_bmc, note) in MUTANTS.items():
            if source.count(old) != 1:
                print(f"PATTERN NOT FOUND ONCE: {name}")
                return 2
            with open(os.path.join(tmp, TARGET), "w", encoding="utf-8") as handle:
                handle.write(source.replace(old, new))
            unit = "killed" if run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider",
                                    "tests/test_authorization_gate.py"], tmp) else "survived"
            bmc = "killed" if run([sys.executable, "-I", "formal/authorization_bmc.py", "5"], tmp) else "survived"
            ok = unit == want_unit and bmc == want_bmc
            mismatches += not ok
            results.append({"mutant": name, "unit": unit, "bmc": bmc, "expected_unit": want_unit,
                            "expected_bmc": want_bmc, "as_expected": ok, "note": note})
            print(f"{'ok ' if ok else 'DIFF'} unit={unit:8} bmc={bmc:8} {name}")
        with open(os.path.join(tmp, TARGET), "w", encoding="utf-8") as handle:
            handle.write(source)
        control_unit = run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                            "tests/test_authorization_gate.py"], tmp)
        control_bmc = run([sys.executable, "-I", "formal/authorization_bmc.py", "5"], tmp)
    either = sum(r["unit"] == "killed" or r["bmc"] == "killed" for r in results)
    summary = {
        "mutants": len(results),
        "killed_by_unit_tests": sum(r["unit"] == "killed" for r in results),
        "killed_by_bmc_depth_5": sum(r["bmc"] == "killed" for r in results),
        "killed_by_either": either,
        "unmodified_source_passes": control_unit == 0 and control_bmc == 0,
        "verdicts_as_expected": mismatches == 0,
    }
    print(json.dumps(summary, indent=1))
    if "--json" in sys.argv:
        with open(sys.argv[sys.argv.index("--json") + 1], "w") as handle:
            json.dump({"summary": summary, "results": results}, handle, indent=1)
    return 0 if mismatches == 0 and summary["unmodified_source_passes"] else 1


if __name__ == "__main__":
    sys.exit(main())
