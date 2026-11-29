# Reviewer keys: lifecycle

The authorization gate (`ethics/authorization.py`) accepts an approval,
rejection or revocation only if it is signed with an Ed25519 key belonging
to a configured reviewer. The gate holds only public keys. This document
says how those keys should be created, shared, used, replaced and
withdrawn. The tool is `python -m governed.reviewer` (see its `--help`).

**Who the reviewers are is not decided here.** That is HD-1 and belongs to
the project owner. This procedure applies once they are chosen.

## 1. Generate: on the reviewer's own machine

```
python -m governed.reviewer keygen --name alice --dir ~/.pandora-reviewer
```

- **Where:** on the reviewer's own machine. Never in the agent's environment,
  never in CI, never in this repository. `.gitignore` excludes `*.key`.
- **Passphrase:** the private key `alice.key` is encrypted with it. It is
  stored `0600` and never overwritten. Use `--unencrypted` only for throwaway
  test keys.
- **Public key:** `alice.pub` holds the raw public key as hex. It is not
  secret.

## 2. Register: the public key, confirmed out of band

1. **Send the public key.** The reviewer sends `alice.pub` to whoever runs
   the gate.
2. **Confirm the fingerprint over a different channel,** for example in
   person or by phone. Both sides run
   `python -m governed.reviewer fingerprint alice.pub` and compare the
   output. A file and a fingerprint arriving over the same channel prove
   nothing.
3. **Install the key.** The operator places `alice.pub` in the gate's key
   directory. `governed.reviewer.load_reviewer_keys(dir)` maps each
   `NAME.pub` to the reviewer called `NAME`.
4. **Keep the reviewer separate from the requester.** A reviewer's name must
   not be an agent's name; the agent refuses to start with one. The gate also
   refuses self-approval.

## 3. Use: review what you sign

```
python -m governed.reviewer show request.json
python -m governed.reviewer sign --key ~/.pandora-reviewer/alice.key --reviewer alice \
    --request request.json --out approval.json
```

- **Confirmation:** `sign` prints the request, including its scope, action
  and digest. It signs only after the reviewer types the first 12 characters
  of the digest.
- **Binding:** a statement is bound to one request digest, one policy
  version and one random nonce, with a validity window of at most 24 hours
  (300 s by default). The gate accepts each nonce once, across all
  decisions.
- **Exported requests:** the request file embeds its digest. A request edited
  after export no longer matches, so `show` and `sign` refuse it.

## 4. Rotate: replace a key on a schedule

1. **Generate:** the reviewer generates a new key pair as in step 1.
2. **Register:** they register the new public key as in step 2.
3. **Restart:** the operator builds a new gate with a **new policy version**,
   using the new key in place of the old one.

The gate's keys and policy version are fixed at construction, by design: no
running process can add a reviewer. Statements bind the policy version, so
statements signed under the old key and version stop being accepted once
the new gate is in place.

## 5. Revoke: withdraw a reviewer

Remove `NAME.pub` from the key directory and rebuild the gate with a new
policy version. This is the same mechanism as rotation. Outstanding signed
statements for the old version become useless.

## 6. Compromise: a private key may have leaked

1. **Revoke immediately,** as in step 5.
2. **Review the ledger.** Read `governed.ledger.EvidenceLedger` entries for
   actions approved by that reviewer since the possible leak. Each entry
   records `approved_by`, the nonce and the signature.
3. **Decide what to undo.** That is a human judgment; the system does not do
   it automatically.

## What this does not cover yet

- **Hardware keys:** no smartcards or HSMs. The private key is a file
  protected by a passphrase.
- **Quorum:** no multi-reviewer approval. One reviewer's approval is enough.
- **State across restarts:** construct the gate with `state_path=` so used
  nonces survive a restart. Without it, a restarted gate forgets them, and
  bumping the policy version on every restart is the only protection
  against replay.
