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
directory, fsync, rename). It exposes no delete or chmod operation. Descriptor-relative writes mitigate
symlink substitution; trusted root ancestry and OS isolation remain required.

Isolation is at the API level: the executor runs in the caller's process,
with the caller's OS permissions. Running it as a separate user or process
is the next step for real deployment and is not done here.
"""

import hashlib
import json
import os
import stat
import secrets
from contextlib import contextmanager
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

    @contextmanager
    def _parent_fd(self, path: str):
        # The root and its ancestors must be provisioned by a trusted operator.
        # Descendants are opened without following symlinks. No fallback to
        # pathname-based writes is permitted on unsupported platforms.
        if os.name != "posix" or not all(hasattr(os, k) for k in
                ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK")):
            raise ExecutorError("descriptor-relative execution is unavailable")
        self.check_path(path)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        parts = path.split("/")
        fd = None
        try:
            fd = os.open(self.root, flags)
            for part in parts[:-1]:
                child = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = child
            yield fd, parts[-1]
        except OSError as error:
            raise ExecutorError(f"descriptor-relative operation failed: {error}") from error
        finally:
            if fd is not None:
                os.close(fd)

    @staticmethod
    def _check_target(fd, name):
        try:
            mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
        except FileNotFoundError:
            return
        if not stat.S_ISREG(mode):
            raise ExecutorError("target is not a regular file")

    def operation(self, change: FileChange, content: bytes) -> Callable[[], Dict[str, str]]:
        """Build the single operation the gate will run under a permit."""
        if not isinstance(content, bytes) or sha256_bytes(content) != change.sha256 \
                or len(content) != change.size:
            raise ExecutorError("content does not match the approved change")
        self.check_path(change.path)

        def write() -> Dict[str, str]:
            if sha256_bytes(content) != change.sha256:
                raise ExecutorError("content changed after approval")
            with self._parent_fd(change.path) as (directory, target):
                self._check_target(directory, target)
                temporary = ".pandora-" + secrets.token_hex(16)
                fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=directory)
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(content)
                        handle.flush()
                        os.fsync(handle.fileno())
                    self._check_target(directory, target)
                    os.replace(temporary, target, src_dir_fd=directory, dst_dir_fd=directory)
                except BaseException:
                    try:
                        os.unlink(temporary, dir_fd=directory)
                    except FileNotFoundError:
                        pass
                    raise
                os.fsync(directory)
            return {"path": change.path, "sha256": change.sha256}

        return write

    def observe(self, change: FileChange) -> str:
        """Read through a pinned directory without following a final symlink."""
        with self._parent_fd(change.path) as (directory, target):
            fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(fd, "rb") as handle:
                if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                    raise ExecutorError("observed target is not a regular file")
                return sha256_bytes(handle.read())
