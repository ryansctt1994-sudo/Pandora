# Changelog

All notable changes. Finding IDs (`PAN-*`) refer to
`assurance/findings.json`, which records the evidence for each.

## Unreleased: branch `ccr-1522613d-bocrc6` (pull request #8)

### Security and authority

- **`wsl_access_terminal.py`** (PAN-024 to PAN-026)
  - Binds 127.0.0.1 by default. Other hosts print a warning.
  - The auth token is no longer written to the world-readable `/tmp` log.
  - The log is opened `0600` with `O_NOFOLLOW`.
  - Pre-authentication messages are capped at 16 MiB.
  - Frames are read completely.
  - Tokens are compared in constant time.
- **`automerge_script.py`** (PAN-027): no longer merges to `main` or pushes.
- **`ethics/formal_constraints.py`** (PAN-002 to PAN-004, PAN-007 to PAN-010)
  - Non-finite and out-of-range inputs and parameters fail closed to
    `REJECTED` with mandatory review.
  - Scores are bounded to [0, 1].
  - Review delivery is recorded per reviewer, and the success status is
    renamed `pending` to `notified`.
- **`universal_compatibility.py`** (PAN-028): package names are validated and
  installed without a shell.
- **New `ethics/authorization.py`** (PAN-011): candidate fail-closed decision
  state machine, **not wired into any execution path**.
- **`ethics/core_principles.py`** (PAN-012): `check_action` is declared
  advisory only. Its behavior is unchanged.

### Correctness and reliability

- **`pandora_aios/kernel.py`** (PAN-001, PAN-005, PAN-006): memory is
  validated, allocation is atomic under a lock, and PIDs are unique.
- **`rust_modules/ouroboros_sync`** (PAN-014 to PAN-016): non-finite ergotropy,
  check-disabling configurations and index wrap-around are rejected.
- **`startup/`** (PAN-022, PAN-023): the launcher imports correctly from
  `startup/`, and safe mode exits instead of busy-looping without a terminal.

### Dependencies and build

- **pyo3 0.20 to 0.30** (PAN-018): clears RUSTSEC-2025-0020 and
  RUSTSEC-2026-0177. CI no longer needs `PYO3_USE_ABI3_FORWARD_COMPATIBILITY`.
- **Rust formatting and linting:** `cargo fmt` applied, and
  `clippy -D warnings` is clean.
- **CI requires the native tests:** it sets `PANDORA_REQUIRE_NATIVE=1`, so
  they fail rather than skip if the built module does not import.

### Assurance

- **Rust unit tests:** 11 added, where there were 0.
- **Python tests:** 11 new files, 136 new tests in all. The suite went from
  149 to 285 passing (1 skipped, as before), with no pytest warnings.
- **`formal/authorization_bmc.py`:** bounded model check of the candidate
  gate, with no violation to depth 10.
- **`assurance/`:** findings register, invariant registry, implemented
  architecture map, static inventory, mutation campaign and evidence manifest.

### Decisions acted on (HD-1 to HD-9)

- **Ouroboros block hash version 2** (PAN-017): a domain tag, fixed-width
  numbers and length-prefixed strings. Altered blocks no longer verify, and
  the encoding is cross-checked against an independent Python
  implementation. Every block hash changes.
- **Committed `ouroboros_sync.so` rebuilt** (PAN-019, PAN-020): a stable-ABI
  build for Python 3.10+ from tracked source and a now-tracked `Cargo.lock`,
  with provenance in `assurance/native_binary_provenance.json`. CI tests the
  committed binary before rebuilding.
- **Signed reviewer statements** (PAN-038): approve, reject and revoke are
  Ed25519-signed. The gate holds only public keys, which adds the
  `cryptography` dependency.
- **Self-learning agent** (PAN-013, PAN-011): rewritten to run, and its
  outward actions go through the gate. The self-exemption flag is removed,
  and the duplicate copy in `aios_pandora/` is deleted.
- **`launch.sh`** (PAN-031): no longer starts the antivirus installer or the
  iptables firewall at boot.
- **Packaging** (PAN-033): `pip install` now provides a working `pandora`
  command; `python_requires` is `>=3.10`.
- **Small fixes** (PAN-034 to PAN-036): no `logging.basicConfig` at import
  time; the health check no longer reports NaN as healthy; lint and test
  warnings fixed.

### Governed execution vertical slice

- **`governed/`:** `ProtectedFileExecutor` (one root, content bound by
  SHA-256, path re-checked at execution, atomic write, read-back) and
  `EvidenceLedger` (hash-chained, append-only JSON Lines).
- **`examples/governed_file_change.py`:** the end-to-end experiment. An agent
  proposes, a human signs, the change is executed, verified and recorded.
  It then runs every replay, forgery, content-swap, escape and ledger-tamper
  attempt, with 21 checks and exit 1 on any failure.
- **`assurance/ROADMAP.md`:** phases P0 to P7, each with an acceptance gate and
  its current status.

### Reviewer keys (roadmap P1)

- **`python -m governed.reviewer`:** commands `keygen`, `show`, `sign`,
  `verify` and `fingerprint`. Private keys are encrypted by default, stored
  `0600` and never overwritten, and they stay in the reviewer's process.
  `sign` requires typing the request digest prefix.
- **Request and statement serialization:** strict JSON round-trips for
  `ActionRequest` (with an embedded digest) and `ReviewerStatement`.
- **`assurance/REVIEWER_KEYS.md`:** the key lifecycle, covering generation,
  out-of-band fingerprint registration, signing, rotation, revocation and
  compromise.

### Gate persistence (roadmap step 2)

- **`AuthorizationGate(state_path=...)`:** atomic, `0600`, saved after every
  audited change and before any operation runs. A restart keeps used nonces,
  pending decisions and consumed permits.
- **Crash recovery fails closed:** a decision interrupted mid-operation becomes
  `EXECUTION_FAILED` ("effect unknown"). Inconsistent or foreign state files
  stop the gate from starting.
- **The experiment adds a restart step:** 23 checks.

### Integrated open fixes (PR #12)

- **#11, executor race fixed** (PAN-039): a path swapped to a symlink after
  validation could redirect a write out of the protected root. Operations
  now happen relative to directories opened without following symlinks.
- **#4, quantum simulator input validation:** zero or non-finite states and
  negative qubit indices are rejected.
- **#5, firewall prototypes and AV autostart disabled** (PAN-029): they
  changed host firewalls unsafely.

### Repository presentation

- **README rewritten** around governed execution, with an honest status
  table and a one-command demo.
- **`SECURITY.md` added.**
- **Documents moved:** 21 loose documents, transcripts and notes are now in
  `docs/` with an index (`git mv`, so history is kept). The root went from
  115 entries to 89.

### Still open

- **HD-4:** the WSL terminal has no TLS.
- **HD-10:** the merge order of the open pull requests is the maintainer's
  decision.
- **PAN-030:** latent defects behind draft PR #5's disabled entry points.
- **Operational ratification of the gate (HD-1):** who the real reviewers
  are, and whether operator tools should go through it, is also still a
  human decision.
