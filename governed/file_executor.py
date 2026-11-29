"""
A narrowly scoped executor: write one approved file under one protected root.

FileChange is the canonical action. Its action() string -- operation, path,
SHA-256 and size of the new content -- becomes ActionRequest.action, so the
content's hash is inside the request digest a reviewer signs. Different
content is a different request and needs its own approval.

ProtectedFileExecutor can do exactly one thing: replace or create a regular
file at a relative path under its root with bytes whose hash matches the
approved change. It refuses absolute paths, "..", empty components,
symlinks anywhere on the path, and non-regular targets; it checks the path
again at execution time; and it writes atomically (temporary file in the same
directory, fsync, rename). It cannot delete, chmod, or touch anything outside
the root.

Isolation is at the API level: the executor runs in the caller's process,
with the caller's OS permissions. Running it as a separate user or process
is the next step for real deployment and is not done here.
"""

import hashlib
import json
import os
import stat
import tempfile
from dataclasses import dataclass
from typing import Callable, Dict

OPERATION = "write_file"


class ExecutorError(Exception):
    pass


def sha256_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


@dataclass(frozen=True)
class FileChange:
    path: str
    sha256: str
    size: int

    @classmethod
    def from_content(cls, path: str, content: bytes) -> "FileChange":
        if not isinstance(content, bytes):
            raise ExecutorError("content must be bytes")
        return cls(path, sha256_bytes(content), len(content))

    def action(self) -> str:
        return json.dumps({"op": OPERATION, "path": self.path, "sha256": self.sha256, "size": self.size},
                          sort_keys=True, separators=(",", ":"), ensure_ascii=True)

    @classmethod
    def parse(cls, action: str) -> "FileChange":
        try:
            fields = json.loads(action)
        except (TypeError, json.JSONDecodeError):
            raise ExecutorError("action is not a file-change request") from None
        if not isinstance(fields, dict) or set(fields) != {"op", "path", "sha256", "size"} \
                or fields["op"] != OPERATION:
            raise ExecutorError("action is not a file-change request")
        change = cls(fields["path"], fields["sha256"], fields["size"])
        if change.action() != action:
            raise ExecutorError("action is not in canonical form")
        return change


class ProtectedFileExecutor:
    def __init__(self, root: str, label: str = "protected"):
        real = os.path.realpath(root)
        if not os.path.isdir(real):
            raise ExecutorError(f"root {root!r} is not a directory")
        self.root = real
        self.label = label

    def scope(self, path: str) -> str:
        return f"file:{self.label}/{path}"

    def check_path(self, path: str) -> str:
        """Return the absolute target path, or raise if path is not allowed."""
        if not isinstance(path, str) or not path or "\x00" in path or "\\" in path:
            raise ExecutorError(f"invalid path {path!r}")
        if os.path.isabs(path):
            raise ExecutorError(f"absolute paths are not allowed: {path!r}")
        parts = path.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise ExecutorError(f"path must be a plain relative path: {path!r}")
        current = self.root
        for part in parts[:-1]:
            current = os.path.join(current, part)
            mode = os.lstat(current).st_mode if os.path.lexists(current) else None
            if mode is None:
                raise ExecutorError(f"directory {part!r} does not exist (the executor does not create directories)")
            if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
                raise ExecutorError(f"path component {part!r} is not a plain directory")
        target = os.path.join(current, parts[-1])
        if os.path.lexists(target):
            mode = os.lstat(target).st_mode
            if not stat.S_ISREG(mode):
                raise ExecutorError(f"target {path!r} exists and is not a regular file")
        if os.path.commonpath([self.root, os.path.realpath(os.path.dirname(target))]) != self.root:
            raise ExecutorError(f"path {path!r} leaves the protected root")
        return target

    def operation(self, change: FileChange, content: bytes) -> Callable[[], Dict[str, str]]:
        """Build the single operation the gate will run under a permit."""
        if not isinstance(content, bytes) or sha256_bytes(content) != change.sha256 \
                or len(content) != change.size:
            raise ExecutorError("content does not match the approved change")
        self.check_path(change.path)

        def write() -> Dict[str, str]:
            # Checked again at execution time: the tree may have changed since approval.
            target = self.check_path(change.path)
            if sha256_bytes(content) != change.sha256:
                raise ExecutorError("content changed after approval")
            directory = os.path.dirname(target)
            fd, temporary = tempfile.mkstemp(dir=directory, prefix=".pandora-")
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(content)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, target)
            except BaseException:
                if os.path.exists(temporary):
                    os.unlink(temporary)
                raise
            dir_fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
            return {"path": change.path, "sha256": change.sha256}

        return write

    def observe(self, change: FileChange) -> str:
        """Read the file back and return its SHA-256: evidence of the effect,
        independent of the operation's own return value."""
        target = self.check_path(change.path)
        with open(target, "rb") as handle:
            return sha256_bytes(handle.read())
