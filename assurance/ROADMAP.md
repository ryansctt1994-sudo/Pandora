# Roadmap: Pandora as a governed-execution prototype

Pandora's most developed and best-evidenced part is not its "AI". It is
the machinery that decides whether an AI-proposed action may run:
- the authorization gate
- signed human approval
- a scoped executor
- an evidence ledger

This roadmap treats that as the project's purpose. Each phase has an
acceptance gate, and a phase counts as done only when its gate is met with
evidence.

**The invariant every phase serves:** for every protected action `a`,
`Execute(a)` implies `ValidAuthorization(a)`. Having an authorization system
is not the same as having an authorized system. One unmediated execution
path breaks the property.

## Status

| Phase | Objective | Acceptance gate | Status | Evidence / what is missing |
|---|---|---|---|---|
| P0 | Evidence closure | Main-branch CI passes | **Done** | [Run 31](https://github.com/ryansctt1994-sudo/Pandora/actions/runs/46285063162) on `5c0fcfb` |
| P1 | Human authority (HD-1) | Reviewer identities and key lifecycle documented | **Tooling and lifecycle done; identities need a human** | `python -m governed.reviewer` generates encrypted keys and signs exported requests in a separate process. The lifecycle (generate, register with an out-of-band fingerprint, sign, rotate, revoke, compromise) is in `assurance/REVIEWER_KEYS.md`. Still open: who the reviewers are. |
| P2 | Mandatory authorization | No protected execution path bypasses the gate, within a defined scope | **Partial** | Mediated: the agent's actions and file writes through `ProtectedFileExecutor`. Not mediated: operator tools (the WSL terminal, the installers) and every other script. The scope still has to be defined (P1). |
| P3 | Real orchestration | One working end-to-end governed agent | **Partial** | `examples/governed_file_change.py` is a governed file change from proposal to ledger, 21/21 checks. The orchestrator (`startup/pandora_launcher.py`) is still a stub, and nothing constructs the agent at runtime. |
| P4 | Adversarial assurance | Replay, privilege escalation, crash and bypass testing | **Partial** | Done: replay, self-approval, forged identity, content swap, path escape, a time-of-check/time-of-use symlink swap, ledger tampering, a 20-mutant campaign, and a bounded model check to depth 10. Also done: crash recovery from a persisted state (a hard kill mid-operation is tested). Missing: process isolation for the executor, and fuzzing. |
| P5 | Independent reproduction | An external reviewer reproduces the evidence | **Ready, not done** | One command per claim; see "Reproducing" below. |
| P6 | Formal assurance | Machine-checked critical invariants | **Not started** | Only bounded checking of the implementation exists. A TLA+ or Lean model of the gate's state machine is the natural next step. |
| P7 | Restricted deployment | Explicit human approval and operational safeguards | **HOLD** | Nothing here is operationally authorized. |

## Next engineering steps, in order

1. ~~**P1 key lifecycle.**~~ Done: `governed/reviewer.py` and
   `assurance/REVIEWER_KEYS.md`.
2. ~~**P4 persistence.**~~ Done: `AuthorizationGate(state_path=...)` saves the
   full state atomically after every audited change, including before an
   operation runs. A restart keeps used nonces, pending decisions and
   consumed permits. A process killed mid-operation leaves the decision
   `EXECUTION_FAILED`, never re-run. Inconsistent or foreign state files are
   refused.
3. **P4 isolation.** Run `ProtectedFileExecutor` as a separate process under
   a dedicated OS user that can write only the protected root.
4. **P3 orchestration.** Replace the stub orchestrator with one loop that
   constructs the agent, gate and executor from configuration.
5. **P2 scope.** Define which actions are protected, and add a CI check that
   no code outside the executors performs them.

## Reproducing (for P5)

```
python -m pip install "numpy>=1.24,<3" "scikit-learn>=1.3,<2" "pytest>=8,<9" "cryptography>=42"
python examples/governed_file_change.py      # the governed-execution experiment; exit 0 = all checks held
PANDORA_REQUIRE_NATIVE=1 python -m pytest -q  # full suite against the committed native binary
python formal/authorization_bmc.py 8          # bounded model check
python assurance/mutation_campaign.py         # seeded defects in the gate
python assurance/collect_evidence.py          # everything, with a hashed manifest and a baseline re-run
```

A reproduction report should say who ran it, where, and what differed from
`assurance/evidence_manifest.json`.

## Related projects

Cathedral, Weaver, ZOREL/AEGIS, T81, Chronicle, LOGOS and MYTHOS were named
as possible neighbours. The only material for any of them in this repository
is two ZOREL text notes in `notes/`. No integration exists, and none is
claimed. If one is built, the split of responsibilities is:
- **Pandora:** authorized execution
- **an external system:** constitutional policy, independent enforcement or
  audit storage

That boundary only becomes real with an interface and a test across it.
