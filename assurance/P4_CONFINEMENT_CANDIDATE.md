# P4 confinement candidate — review required

Baseline: 7b5e61f0f1388a0e2c32d71ee6ff17047030ed05.
Disposition: DRAFT / no evidence promotion / production HOLD.

## Finding and narrow mitigation

The existing pre-execution path swap test does not cover substitution after
the final pathname validation. In a disposable local fixture using the exact
baseline file_executor.py (Git blob 458877019548cf5967b2b329ba3cca4cd8bd8edf),
a directory changed to a symlink immediately after check_path returned caused
a write outside the protected root. A deterministic test hook models that
interleaving; no production systems or data were involved.

The candidate opens directory components with O_NOFOLLOW and O_DIRECTORY,
then uses descriptor-relative temporary creation, target checks, replacement,
cleanup and readback. Unsupported platforms must fail closed, not fall back
to pathname operations. Candidate blob bfd1bf50523f40cf5b0f41c42f5dc98e05d47e20
passed local focused checks: normal write/readback, the demonstrated write
race, and a final-target symlink substitution during observation. Full suite
and actual deployment-boundary tests remain pending.

Reproduce from repository root:
    python -m pytest -q tests/test_descriptor_confinement.py tests/test_governed_execution.py
    python examples/governed_file_change.py

## Limits and next acceptance gates

This is not OS isolation or universal path confinement. Root ancestors
must be trusted, and directory descriptors do not stop a privileged or
same-owner actor from moving a pinned directory outside the root, mutating
a temporary file, changing mounts, or changing the observed effect.
Native Windows is not a supported backend for the candidate. Validate
the supported platform matrix before merge.

The agent, gate and executor currently share privileges, and gate.execute
accepts an arbitrary callable. confirm_effect accepts a nonempty evidence
string. Signatures bind request bytes, not arbitrary callable behavior.
Therefore the next P4/P2 candidate should:

1. Separate untrusted proposal process from a trusted gate/dispatcher
   and dedicated executor identity; no agent access to the write root,
   gate persistence, evidence custody or privileged IPC.
2. Allow only typed, canonical file-write messages, with root identity,
   request digest, policy, content digest and one-use permit bound to
   dispatch. Do not accept arbitrary callables from the agent.
3. Provision a trusted, fixed root and ancestry; enforce filesystem and
   network restrictions at OS level, including hostile direct-write tests.
4. Use a separate observation authority; distinguish confirmed, rejected,
   and unknown effects. A crash after the write but before recording it
   is UNKNOWN, not proof that no effect happened.
5. Test replay after rollback, concurrent dispatch, root replacement,
   pinned-directory rename, temporary-file interference, and forged
   observation. Independently retain a freshness/ledger anchor.
6. Keep real reviewer appointments (HD-1) and deployment authorization
   with the human owner. No integration or independent verification claimed.

The roadmap and historical evidence are not overwritten by this candidate.
