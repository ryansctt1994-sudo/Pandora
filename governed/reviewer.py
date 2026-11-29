"""
Reviewer-side tool: keys and signatures stay with the human reviewer.

Run this on the reviewer's own machine, never in the agent's process:

    python -m governed.reviewer keygen --name alice --dir ~/.pandora-reviewer
    python -m governed.reviewer show request.json
    python -m governed.reviewer sign --key ~/.pandora-reviewer/alice.key --reviewer alice \\
        --request request.json --out approval.json
    python -m governed.reviewer verify --pub alice.pub --request request.json --statement approval.json
    python -m governed.reviewer fingerprint alice.pub

keygen writes NAME.key (private, PKCS#8 PEM, encrypted with a passphrase
unless --unencrypted, mode 0600, never overwritten) and NAME.pub (raw
32-byte Ed25519 public key, hex). Only NAME.pub is given to whoever runs the
gate; its fingerprint should be confirmed out of band (in person, by phone),
not over the same channel the file arrived on.

sign shows the request, then requires the reviewer to confirm by typing the
first 12 characters of its digest (or --yes for scripted use). The
statement it writes binds verb, request digest, policy version, a random
nonce and a validity window, and is accepted by the gate at most once.

The passphrase comes from an interactive prompt, or from the environment
variable named by --passphrase-env.

Lifecycle (rotation, revocation, compromise): see assurance/REVIEWER_KEYS.md.
"""

import argparse
import getpass
import hashlib
import json
import os
import secrets
import sys
import time

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from ethics.authorization import VERBS, ActionRequest, ReviewerStatement, sign_statement

CONFIRM_CHARS = 12


class ReviewerToolError(Exception):
    pass


def fingerprint(public_key: Ed25519PublicKey) -> str:
    raw = public_key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    digest = hashlib.sha256(raw).hexdigest()
    return "SHA256:" + ":".join(digest[i:i + 4] for i in range(0, 32, 4))


def load_public_key(path: str) -> Ed25519PublicKey:
    with open(path) as handle:
        text = handle.read().strip()
    try:
        raw = bytes.fromhex(text)
    except ValueError:
        raise ReviewerToolError(f"{path}: not a hex Ed25519 public key") from None
    if len(raw) != 32:
        raise ReviewerToolError(f"{path}: expected 32 bytes, got {len(raw)}")
    return Ed25519PublicKey.from_public_bytes(raw)


def load_reviewer_keys(directory: str) -> dict:
    """Gate side: map reviewer name -> public key from NAME.pub files."""
    keys = {}
    for entry in sorted(os.listdir(directory)):
        if entry.endswith(".pub"):
            keys[entry[:-4]] = load_public_key(os.path.join(directory, entry))
    if not keys:
        raise ReviewerToolError(f"no .pub files in {directory}")
    return keys


def _passphrase(args, confirm: bool) -> bytes:
    if args.passphrase_env:
        value = os.environ.get(args.passphrase_env)
        if not value:
            raise ReviewerToolError(f"environment variable {args.passphrase_env} is empty or unset")
        return value.encode()
    first = getpass.getpass("Key passphrase: ")
    if not first:
        raise ReviewerToolError("empty passphrase (use --unencrypted to store the key unencrypted)")
    if confirm and getpass.getpass("Repeat passphrase: ") != first:
        raise ReviewerToolError("passphrases do not match")
    return first.encode()


def _write_new(path: str, data: bytes, mode: int) -> None:
    """Create path exclusively: never overwrite an existing key."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
    except FileExistsError:
        raise ReviewerToolError(f"{path} already exists; refusing to overwrite a key") from None
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


def load_private_key(path: str, args) -> Ed25519PrivateKey:
    with open(path, "rb") as handle:
        data = handle.read()
    encrypted = b"ENCRYPTED" in data.split(b"\n", 1)[0]
    password = _passphrase(args, confirm=False) if encrypted else None
    try:
        key = serialization.load_pem_private_key(data, password=password)
    except (ValueError, TypeError) as error:
        raise ReviewerToolError(f"cannot load {path}: {error}") from None
    if not isinstance(key, Ed25519PrivateKey):
        raise ReviewerToolError(f"{path} is not an Ed25519 key")
    return key


def cmd_keygen(args) -> int:
    if not args.name.replace("-", "").replace("_", "").isalnum():
        raise ReviewerToolError("name must be letters, digits, '-' or '_'")
    os.makedirs(args.dir, mode=0o700, exist_ok=True)
    key = Ed25519PrivateKey.generate()
    encryption = (serialization.NoEncryption() if args.unencrypted
                  else serialization.BestAvailableEncryption(_passphrase(args, confirm=True)))
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, encryption)
    raw_pub = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    key_path = os.path.join(args.dir, f"{args.name}.key")
    pub_path = os.path.join(args.dir, f"{args.name}.pub")
    for path in (key_path, pub_path):
        if os.path.lexists(path):
            raise ReviewerToolError(f"{path} already exists; refusing to overwrite a key")
    _write_new(key_path, pem, 0o600)
    _write_new(pub_path, raw_pub.hex().encode() + b"\n", 0o644)
    print(f"private key: {key_path} (keep it; never share it)")
    print(f"public key:  {pub_path} (give this to whoever runs the gate)")
    print(f"fingerprint: {fingerprint(key.public_key())} (confirm out of band)")
    return 0


def _load_request(path: str) -> ActionRequest:
    with open(path) as handle:
        try:
            return ActionRequest.from_dict(json.load(handle))
        except (json.JSONDecodeError, ValueError) as error:
            raise ReviewerToolError(f"{path}: {error}") from None


def _describe(request: ActionRequest) -> str:
    lines = [f"  action id:      {request.action_id}",
             f"  requested by:   {request.requester}",
             f"  policy version: {request.policy_version}",
             f"  scope:          {', '.join(request.scope) or '(none)'}",
             f"  action:         {request.action}",
             f"  digest:         {request.digest()}"]
    return "\n".join(lines)


def cmd_show(args) -> int:
    print(_describe(_load_request(args.request)))
    return 0


def cmd_sign(args) -> int:
    request = _load_request(args.request)
    if args.verb not in VERBS:
        raise ReviewerToolError(f"verb must be one of {sorted(VERBS)}")
    if not 0 < args.ttl <= 24 * 3600:
        raise ReviewerToolError("ttl must be between 1 second and 24 hours")
    print(f"You are about to {args.verb.upper()} as {args.reviewer!r}:")
    print(_describe(request))
    digest = request.digest()
    if not args.yes:
        typed = input(f"Type the first {CONFIRM_CHARS} characters of the digest to confirm: ").strip()
        if typed != digest[:CONFIRM_CHARS]:
            raise ReviewerToolError("confirmation did not match; nothing was signed")
    key = load_private_key(args.key, args)
    now = time.time()
    statement = sign_statement(key, args.verb, args.reviewer, request, request.policy_version,
                               secrets.token_hex(16), now, now + args.ttl, args.reason or "")
    _write_new(args.out, json.dumps(statement.to_dict(), indent=1).encode() + b"\n", 0o644)
    print(f"signed statement written to {args.out} (valid {args.ttl:g}s, single use)")
    return 0


def cmd_verify(args) -> int:
    request = _load_request(args.request)
    public_key = load_public_key(args.pub)
    with open(args.statement) as handle:
        try:
            statement = ReviewerStatement.from_dict(json.load(handle))
        except (json.JSONDecodeError, ValueError) as error:
            raise ReviewerToolError(f"{args.statement}: {error}") from None
    problems = []
    try:
        public_key.verify(statement.signature, statement.payload())
    except Exception:
        problems.append("signature does not verify with this public key")
    if statement.request_digest != request.digest():
        problems.append("statement is for a different request")
    if statement.policy_version != request.policy_version:
        problems.append("statement is for a different policy version")
    if statement.expires_at <= time.time():
        problems.append("statement has expired")
    for problem in problems:
        print(f"INVALID: {problem}")
    if not problems:
        print(f"valid {statement.verb} by {statement.reviewer} for {request.action_id}")
    return 1 if problems else 0


def cmd_fingerprint(args) -> int:
    print(fingerprint(load_public_key(args.pub)))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m governed.reviewer",
                                     description="Reviewer keys and signatures for the Pandora gate.")
    parser.add_argument("--passphrase-env", help="read the key passphrase from this environment variable")
    commands = parser.add_subparsers(dest="command", required=True)

    keygen = commands.add_parser("keygen", help="generate a reviewer key pair")
    keygen.add_argument("--name", required=True)
    keygen.add_argument("--dir", required=True)
    keygen.add_argument("--unencrypted", action="store_true", help="store the private key unencrypted")
    keygen.set_defaults(run=cmd_keygen)

    show = commands.add_parser("show", help="show a request in readable form")
    show.add_argument("request")
    show.set_defaults(run=cmd_show)

    sign = commands.add_parser("sign", help="sign a statement about a request")
    sign.add_argument("--key", required=True)
    sign.add_argument("--reviewer", required=True)
    sign.add_argument("--request", required=True)
    sign.add_argument("--out", required=True)
    sign.add_argument("--verb", default="approve")
    sign.add_argument("--ttl", type=float, default=300.0, help="validity in seconds (default 300)")
    sign.add_argument("--reason", default="")
    sign.add_argument("--yes", action="store_true", help="skip the interactive digest confirmation")
    sign.set_defaults(run=cmd_sign)

    verify = commands.add_parser("verify", help="check a statement offline")
    verify.add_argument("--pub", required=True)
    verify.add_argument("--request", required=True)
    verify.add_argument("--statement", required=True)
    verify.set_defaults(run=cmd_verify)

    show_fp = commands.add_parser("fingerprint", help="print a public key's fingerprint")
    show_fp.add_argument("pub")
    show_fp.set_defaults(run=cmd_fingerprint)

    args = parser.parse_args(argv)
    try:
        return args.run(args)
    except (ReviewerToolError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
