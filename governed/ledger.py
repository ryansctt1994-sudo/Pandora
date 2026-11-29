"""
Append-only, hash-chained evidence ledger stored as JSON Lines.

Each line is one entry: {"seq", "prev", "kind", "record", "hash"}, where
hash = SHA-256 of the canonical JSON of the other four fields and prev is
the previous entry's hash (64 zeros for the first). verify() re-reads the
file and recomputes the chain, so editing, reordering or deleting an entry
in the middle is detected.

Limits, stated plainly:
  * Truncating the tail (deleting the newest entries) leaves a valid shorter
    chain. Detecting that needs the last head hash kept somewhere else:
    pass it to verify(expected_head=...).
  * Anyone who can write the file can rewrite the whole chain. The hashes
    give tamper evidence against a reader holding an earlier head, not
    protection against the file's owner. Signing or externally anchoring
    heads is out of scope here.
"""

import fcntl
import hashlib
import json
import os
from typing import Any, Dict, List, Optional, Tuple

GENESIS = "0" * 64


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _entry_hash(seq: int, prev: str, kind: str, record: Dict[str, Any]) -> str:
    return hashlib.sha256(_canonical({"seq": seq, "prev": prev, "kind": kind, "record": record})).hexdigest()


class LedgerError(Exception):
    pass


class EvidenceLedger:
    def __init__(self, path: str):
        self.path = path

    def append(self, kind: str, record: Dict[str, Any]) -> str:
        """Append one entry and return its hash. Appends are serialized with
        an exclusive file lock and fsynced before returning."""
        if not isinstance(kind, str) or not kind:
            raise LedgerError("kind must be a non-empty string")
        _canonical(record)  # refuse records that cannot be encoded, before locking
        flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self.path, flags, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            entries = self._read_fd(fd)
            seq = len(entries)
            prev = entries[-1]["hash"] if entries else GENESIS
            entry = {"seq": seq, "prev": prev, "kind": kind, "record": record,
                     "hash": _entry_hash(seq, prev, kind, record)}
            os.write(fd, _canonical(entry) + b"\n")
            os.fsync(fd)
            return entry["hash"]
        finally:
            os.close(fd)  # releases the lock

    def entries(self) -> List[Dict[str, Any]]:
        if not os.path.exists(self.path):
            return []
        fd = os.open(self.path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            fcntl.flock(fd, fcntl.LOCK_SH)
            return self._read_fd(fd)
        finally:
            os.close(fd)

    def verify(self, expected_head: Optional[str] = None) -> Tuple[bool, List[str], str]:
        """Return (ok, problems, head). expected_head, if given, must equal the
        current head or appear in the chain (later entries are fine)."""
        problems: List[str] = []
        try:
            entries = self.entries()
        except (ValueError, LedgerError) as error:
            return False, [f"unreadable ledger: {error}"], GENESIS
        prev = GENESIS
        for index, entry in enumerate(entries):
            if set(entry) != {"seq", "prev", "kind", "record", "hash"}:
                problems.append(f"entry {index}: unexpected fields {sorted(entry)}")
                break
            if entry["seq"] != index:
                problems.append(f"entry {index}: seq is {entry['seq']}")
            if entry["prev"] != prev:
                problems.append(f"entry {index}: prev does not match the previous entry's hash")
            if entry["hash"] != _entry_hash(entry["seq"], entry["prev"], entry["kind"], entry["record"]):
                problems.append(f"entry {index}: hash does not match its contents")
            prev = entry["hash"]
        if expected_head is not None and expected_head not in {e.get("hash") for e in entries}:
            problems.append("expected head is not in the ledger (entries were removed or replaced)")
        return not problems, problems, prev

    @staticmethod
    def _read_fd(fd: int) -> List[Dict[str, Any]]:
        os.lseek(fd, 0, os.SEEK_SET)
        chunks = []
        while True:
            chunk = os.read(fd, 1 << 16)
            if not chunk:
                break
            chunks.append(chunk)
        text = b"".join(chunks).decode("ascii")
        entries = []
        for number, line in enumerate(text.splitlines()):
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError as error:
                raise LedgerError(f"line {number + 1} is not JSON: {error}") from None
        return entries
