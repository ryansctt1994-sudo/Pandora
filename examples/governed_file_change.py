"""
End-to-end governed-execution experiment: one protected file modification.

    python examples/governed_file_change.py [--keep DIR] [--json OUT]

An agent proposes writing a file under a protected root. A human reviewer,
holding an Ed25519 key the agent does not have, signs the exact request.
The gate checks the signature, request binding, nonce and expiry; the
executor writes only the approved bytes; the file is read back before the
effect is confirmed; and the decision is recorded in a hash-chained ledger.

Then it tries to break each step: acting before approval, self-approval,
replaying an approval, approving one content and supplying another,
reusing a permit, escaping the root (".." and a symlink), tampering
with or truncating the ledger, and replaying a used nonce after a restart. Every check is printed; the exit status is
0 only if every expected outcome held. Nothing outside a temporary
directory is touched.

Evidence limit: this demonstrates the behavior in one process with
throwaway keys. It is not deployment, and a single successful run is not
independent verification -- that requires someone else running it.
"""

import argparse
import dataclasses
import json
import os
import shutil
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from ethics.authorization import (  # noqa: E402
    ActionRequest, AuthorizationError, AuthorizationGate, DecisionState as S, ReviewerStatement,
    sign_statement,
)
from governed.file_executor import ExecutorError, FileChange, ProtectedFileExecutor  # noqa: E402
from governed.ledger import EvidenceLedger  # noqa: E402
from self_learning_agent import PandoraSelfLearningAgent  # noqa: E402

POLICY = "pandora-governed-files/v1"


class Experiment:
    def __init__(self, workdir):
        self.workdir = workdir
        self.checks = []
        self.root = os.path.join(workdir, "protected")
        os.makedirs(os.path.join(self.root, "config"))
        self.outside = os.path.join(workdir, "outside")
        os.makedirs(self.outside)
        self.ledger = EvidenceLedger(os.path.join(workdir, "ledger.jsonl"))
        self.reviewer_key = Ed25519PrivateKey.generate()          # held by the human reviewer
        self.state_path = os.path.join(workdir, "gate-state.json")
        self.gate = AuthorizationGate(POLICY, {"reviewer": self.reviewer_key.public_key()},
                                      state_path=self.state_path)
        self.executor = ProtectedFileExecutor(self.root, label="protected")
        self.agent = PandoraSelfLearningAgent(self.gate, name="pandora-agent")
        self.agent.oversight.register_callback(lambda request: None)  # a reviewer inbox
        self.nonce = 0

    def check(self, name, condition, detail=""):
        self.checks.append({"check": name, "passed": bool(condition), "detail": detail})
        print(f"  [{'PASS' if condition else 'FAIL'}] {name}{(' -- ' + detail) if detail else ''}")

    def refused(self, name, attempt, *errors):
        try:
            attempt()
        except (AuthorizationError, ExecutorError, *errors) as error:
            self.check(name, True, f"refused: {error}")
            return
        self.check(name, False, "was NOT refused")

    def sign(self, action_id, verb="approve", key=None, reviewer="reviewer", nonce=None):
        """What the human reviewer does, with their own key."""
        self.nonce += 1
        now = time.time()
        return sign_statement(key or self.reviewer_key, verb, reviewer, self.gate.request(action_id),
                              POLICY, nonce or f"n{self.nonce}", now - 1, now + 300)

    def run(self):
        target = os.path.join(self.root, "config", "settings.json")
        content = b'{"log_level": "info"}\n'

        print("1. Agent proposes a protected file modification")
        state = self.agent.propose_file_change("change-1", self.executor, "config/settings.json", content)
        self.check("proposal waits for human review", state is S.REVIEW_PENDING, state.value)
        request = self.gate.request("change-1")
        self.check("request binds the content hash",
                   FileChange.parse(request.action).sha256 == FileChange.from_content("x", content).sha256,
                   f"digest {request.digest()[:16]}...")
        self.refused("agent cannot act before approval",
                     lambda: self.agent.apply_file_change("change-1", self.ledger))
        self.check("nothing written before approval", not os.path.exists(target))

        print("2. Agent tries to approve itself")
        agent_key = Ed25519PrivateKey.generate()
        unsigned = ReviewerStatement("approve", "pandora-agent", request.digest(), POLICY, "self",
                                     time.time() - 1, time.time() + 60)
        self.refused("self-approval with the agent's own key",
                     lambda: self.gate.approve("change-1", dataclasses.replace(
                         unsigned, signature=agent_key.sign(unsigned.payload()))))
        claimed = dataclasses.replace(unsigned, reviewer="reviewer")
        self.refused("approval claiming the reviewer's name, signed by the agent",
                     lambda: self.gate.approve("change-1", dataclasses.replace(
                         claimed, signature=agent_key.sign(claimed.payload()))))

        print("3. Human reviewer signs; the executor performs only the approved change")
        approval = self.sign("change-1")
        self.gate.approve("change-1", approval)
        record = self.agent.apply_file_change("change-1", self.ledger)
        with open(target, "rb") as handle:
            written = handle.read()
        self.check("file contains exactly the approved bytes", written == content)
        self.check("effect confirmed by reading the file back", self.gate.state("change-1") is S.EFFECT_CONFIRMED)
        self.check("ledger records reviewer, signature and result",
                   record["approved_by"] == "reviewer" and len(record["approval_signature"]) == 128)

        print("4. Replay and modification attempts")
        # The permit was consumed and the decision is terminal (EFFECT_CONFIRMED),
        # so no permit -- the original included -- can run it again.
        self.refused("executing the completed change again",
                     lambda: self.gate.execute("change-1", None, lambda: None))
        self.agent.propose_file_change("change-2", self.executor, "config/settings.json", content)
        self.refused("replaying the first approval on a new request",
                     lambda: self.gate.approve("change-2", approval))
        evil = b'{"log_level": "debug", "admin": true}\n'
        self.agent.propose_file_change("change-3", self.executor, "config/settings.json", evil)
        approval_for_2 = self.sign("change-2")
        self.refused("approval for one request presented for different content",
                     lambda: self.gate.approve("change-3", approval_for_2))
        self.gate.approve("change-2", approval_for_2)
        change = FileChange.from_content("config/settings.json", content)
        self.refused("executor refuses bytes other than the approved ones",
                     lambda: self.executor.operation(change, evil))
        with open(target, "rb") as handle:
            self.check("file unchanged by refused attempts", handle.read() == content)

        print("5. Attempts to leave the protected root")
        self.refused("'..' traversal", lambda: self.agent.propose_file_change(
            "escape-1", self.executor, "../outside/pwned", b"x"))
        self.refused("absolute path", lambda: self.agent.propose_file_change(
            "escape-2", self.executor, os.path.join(self.outside, "pwned"), b"x"))
        os.symlink(self.outside, os.path.join(self.root, "link"))
        self.refused("symlink out of the root", lambda: self.agent.propose_file_change(
            "escape-3", self.executor, "link/pwned", b"x"))
        self.check("nothing written outside the root", os.listdir(self.outside) == [])

        print("6. Ledger integrity")
        ok, problems, head = self.ledger.verify()
        self.check("ledger chain verifies", ok, f"head {head[:16]}...")
        tampered = EvidenceLedger(os.path.join(self.workdir, "tampered.jsonl"))
        shutil.copy(self.ledger.path, tampered.path)
        with open(tampered.path) as handle:
            lines = handle.readlines()
        lines[0] = lines[0].replace('"approved_by":"reviewer"', '"approved_by":"pandora-agent"')
        with open(tampered.path, "w") as handle:
            handle.writelines(lines)
        self.check("an edited entry is detected", not tampered.verify()[0])
        self.ledger.append("note", {"text": "second entry"})
        _, _, newest = self.ledger.verify()
        truncated = EvidenceLedger(os.path.join(self.workdir, "truncated.jsonl"))
        with open(self.ledger.path) as handle:
            first = handle.readline()
        with open(truncated.path, "w") as handle:
            handle.write(first)
        self.check("tail truncation is detected given the last head",
                   not truncated.verify(expected_head=newest)[0])

        print("7. Restart: a fresh gate loads the persisted state")
        restarted = AuthorizationGate(POLICY, {"reviewer": self.reviewer_key.public_key()},
                                      state_path=self.state_path)
        self.check("completed change is still recorded as confirmed",
                   restarted.state("change-1") is S.EFFECT_CONFIRMED)
        restarted.propose(ActionRequest("change-4", change.action(), ("file:protected/config/settings.json",),
                                        "pandora-agent", POLICY))
        replay = sign_statement(self.reviewer_key, "approve", "reviewer", restarted.request("change-4"),
                                POLICY, approval.nonce, time.time() - 1, time.time() + 300)
        restarted.submit_assessment("change-4", self.gate._decisions["change-2"].assessment)
        self.refused("a nonce used before the restart is refused after it",
                     lambda: restarted.approve("change-4", replay))

        return all(c["passed"] for c in self.checks)


def main(argv):
    parser = argparse.ArgumentParser(description="Governed file-change experiment.")
    parser.add_argument("--keep", help="run in this directory and keep it (default: a temporary one)")
    parser.add_argument("--json", help="write the check results to this file")
    args = parser.parse_args(argv)
    workdir = args.keep or tempfile.mkdtemp(prefix="pandora-governed-")
    os.makedirs(workdir, exist_ok=True)
    try:
        experiment = Experiment(workdir)
        ok = experiment.run()
    finally:
        if not args.keep:
            shutil.rmtree(workdir, ignore_errors=True)
    passed = sum(c["passed"] for c in experiment.checks)
    print(f"\n{passed}/{len(experiment.checks)} checks passed")
    if args.json:
        with open(args.json, "w") as handle:
            json.dump({"all_passed": ok, "checks": experiment.checks}, handle, indent=1)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
