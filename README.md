# Pandora

[![CI](https://github.com/ryansctt1994-sudo/Pandora/actions/workflows/ci.yml/badge.svg)](https://github.com/ryansctt1994-sudo/Pandora/actions/workflows/ci.yml)

**An experimental runtime for governed AI-agent execution.** An agent may
*propose* an action. Only a human reviewer's cryptographically signed approval
of that exact action lets it run. The effect is then verified and recorded in
a tamper-evident ledger.

Pandora started as an ambitious exploration of an "AI operating system". Its
most solid part turned out to be the machinery that decides whether an AI may
act. That machinery is the focus now.

> Intelligence may propose. Authority must authorize. Reality must verify.
> Execution must remain accountable.

## Try it in one minute

```bash
git clone https://github.com/ryansctt1994-sudo/Pandora.git
cd Pandora
python -m pip install "cryptography>=42"
python examples/governed_file_change.py
```

The experiment walks an agent through one protected file change:

1. The agent proposes the change.
2. A human signs it.
3. The executor writes the file.
4. The file is read back.
5. The decision is recorded in the ledger.

It then tries to break every step: acting before approval, self-approval,
forged signatures, replayed approvals, swapped content, escaping the protected
folder, tampering with the ledger, and replaying an approval after a restart.

```
1. Agent proposes a protected file modification
  [PASS] proposal waits for human review -- review_pending
  [PASS] agent cannot act before approval -- refused: expected state approved, decision is review_pending
3. Human reviewer signs; the executor performs only the approved change
  [PASS] file contains exactly the approved bytes
  [PASS] effect confirmed by reading the file back
  [PASS] executor refuses bytes other than the approved ones -- refused: content does not match the approved change
...
23/23 checks passed
```

It exits non-zero if any check fails, so anyone can reproduce the result.

## How it works

```
  agent ──proposes──▶ ActionRequest (action, scope, content SHA-256, policy)
                           │
                  ethical assessment (advisory scoring, fail-closed on bad input)
                           │
                    REVIEW_PENDING ──notify──▶ human reviewer
                           │                        │ signs with an Ed25519 key
                           │◀──── signed approval ──┘ (python -m governed.reviewer)
                           ▼
              AuthorizationGate checks the signature, request digest,
              policy version, single-use nonce and expiry
                           │
                  single-use, expiring permit
                           ▼
         ProtectedFileExecutor: writes only the approved bytes,
         only inside one root, without following symlinks
                           │
              read back ▶ confirmed effect ▶ hash-chained evidence ledger
```

Properties the tests and checks demonstrate:

- **Approvals are signed.** The agent holds no reviewer key, and the gate
  holds only public keys, so neither can forge an approval.
- **Approvals are bound to one request.** Changing the action, its scope, the
  content or the policy version needs a new approval.
- **Approvals and permits are single-use.** This holds across restarts when
  the gate persists its state.
- **It fails closed.** Malformed input, an expired or revoked approval, or a
  violated constraint stops the action. A crash mid-action leaves it marked
  failed, never re-run.

## What's in the repository

| Area | What it is | Status |
|---|---|---|
| `ethics/authorization.py`, `governed/`, `self_learning_agent.py` | Authorization gate, signed reviewer statements, scoped file executor, evidence ledger, and an agent that acts only through them | **Working core.** Unit tests, a bounded model check and a mutation campaign. |
| `governed/reviewer.py` | Reviewer command-line tool: keys, `show`, `sign`, `verify` | Working |
| `ethics/formal_constraints.py` | Ethical scoring of proposed actions | Advisory, with validated inputs |
| `pandora_aios/` (`main.py`) | A toy operating system: processes, memory and files in memory, with a shell | Educational simulation |
| `rust_modules/ouroboros_sync` | A Rust hash-chain ledger with a stability rule, used from Python | Working; single process, not distributed consensus |
| `quantum_*`, `quantum_profiles/` | Quantum-processor simulations on numpy | Classical simulation for experiments. Gates and measurement currently use separate state models ([design review](docs/design/quantum-state-semantics.md)). |
| `geometric_learning/`, `benchmarks/` | Numerical optimizers and attention masks | Working, with tests |
| `security/` | Firewall and antivirus prototypes | **Disabled.** They changed host firewalls unsafely. |
| `startup/`, launchers | Boot chain and menus | The boot chain works; the orchestrator is a stub |
| `docs/` | The original vision, research notes and earlier summaries | Background reading |

## Install and test

Python 3.10 or newer. The core uses only the standard library. The gate needs
`cryptography`, and some simulations need `numpy`.

```bash
python -m pip install "numpy>=1.24,<3" "scikit-learn>=1.3,<2" "pytest>=8,<9" "cryptography>=42"
PANDORA_REQUIRE_NATIVE=1 python -m pytest -q
```

The suite has over 350 tests. CI runs it on Python 3.11, 3.12 and 3.13, and
also checks the committed Rust module. To rebuild that module from source,
run `bash build_ouroboros_sync.sh` (needs a Rust toolchain).

## The toy OS shell

```
$ python main.py
pandora> create myprocess 30 ai
Process created: e6d4b59b (myprocess)
pandora> mem
Memory Information:
  Total:  1024MB
  Used:   55MB
  Free:   969MB
  Usage:  5.4%
```

The shell's commands are `ps`, `create`, `kill`, `mem`, `health`, `ai`, `ls`,
`touch`, `cat`, `echo … > file`, `rm` and `exit`. Type `help` for the full
list.

## Project status

Pandora is an early research prototype. **Nothing in it is approved for
production use.** The evidence is reproducible but self-generated: no one
else has reproduced it yet, and nothing is formally proven.

Next steps (see [`assurance/ROADMAP.md`](assurance/ROADMAP.md)):

- **Isolate the executor.** Run it as its own OS user that can only write the
  protected folder.
- **Build a real orchestrator.** Replace the stub with a loop that runs one
  governed agent.
- **Get independent reproduction.** Someone else runs the experiment and the
  test suite.

The audit trail is in [`assurance/`](assurance/README.md): every finding,
every invariant and the evidence for each.

## Documentation

- [`assurance/ROADMAP.md`](assurance/ROADMAP.md): phases, acceptance gates and status
- [`assurance/REVIEWER_KEYS.md`](assurance/REVIEWER_KEYS.md): how reviewer keys are created, used, rotated and revoked
- [`assurance/IMPLEMENTED_ARCHITECTURE.md`](assurance/IMPLEMENTED_ARCHITECTURE.md): what the code actually does
- [`docs/`](docs/README.md): the original vision, guides and research notes
- [`SECURITY.md`](SECURITY.md): reporting issues; components that are disabled
- [`CHANGELOG.md`](CHANGELOG.md)

## License

MIT. See [LICENSE](LICENSE).
