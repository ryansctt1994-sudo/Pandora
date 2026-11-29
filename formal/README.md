# Formal assurance

This repository had no formal tooling (no TLA+, Lean, Coq, SMT or Alloy
files). TLC, Lean and z3 are not installed in the environment this work was
done in. Rather than add a new toolchain, the checks here are a
lightweight, executable alternative written in plain Python.

## What is here

| File | Kind of assurance | What it covers |
|---|---|---|
| `authorization_bmc.py` | **Bounded model checking** of the implementation: explicit-state, breadth-first exploration of every event sequence up to a depth, run against the real `ethics/authorization.py` gate | Invariants `INV-AUTH-*` and `INV-AUDIT` in `assurance/invariants.json` |

The checker runs the actual `AuthorizationGate` code, not a separate model of
it. So there is no gap between model and implementation for the explored
states. The bound is the price: results say nothing about sequences longer
than the depth, events outside the alphabet, or more than two decisions.

## What it is not

- **Not a proof.** No result here is machine-checked for all inputs.
- **Not independent.** The checker, the gate and its tests were written in the
  same change by the same author. Independent reproduction has not happened.
- **Not about the rest of the system.** The gate is not wired into any
  execution path, so nothing here constrains what PANDORA actually does.

## Checking the checker

A model check that never reports a violation proves nothing. Seeded defects
were run against the checker at depth 5:

- **Detected 13 of 15.**
- **2 were masked** by an independent second guard. These are defense in depth,
  not a checker gap:
  - With the permit-equality check removed, the permit-ownership check still
    refuses forged and foreign permits. With both removed, the checker
    detects it.
  - With the finiteness check removed, the score range check still rejects
    NaN.

`tests/test_authorization_bmc.py` re-runs one seeded defect on every test run,
so a checker that has silently stopped failing is caught.

## Running it

```
python formal/authorization_bmc.py 8      # depth 8; exit 1 on any violation
python -m pytest tests/test_authorization_bmc.py
```

Depth 6 runs in the test suite. Deeper results, with state counts and timings,
are in `assurance/evidence_manifest.json`.
