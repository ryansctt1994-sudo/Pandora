"""
Regression tests for wsl_access_terminal.py, a token-protected remote shell.

Reproduced on the previous source:
  * the server bound 0.0.0.0 by default (reachable from the network,
    unencrypted);
  * the auth token was written to /tmp/wsl_terminal_<id>.log, created with
    the default umask (world-readable), so any local user could read it and
    run commands as the server's user; the path was not protected against a
    pre-planted symlink;
  * a client could declare a message of up to 4 GiB before authenticating;
  * recv(4) was assumed to return all 4 length bytes.

The servers here bind 127.0.0.1 on an OS-chosen port and run only `echo`
and a `touch` inside a temporary directory.
"""

import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import wsl_access_terminal as wsl  # noqa: E402


def _quiet(*_args, **_kwargs):
    pass


def make_terminal(test_case, **kwargs):
    with mock.patch("builtins.print", _quiet):
        terminal = wsl.WSLAccessTerminal(**kwargs)
    test_case.addCleanup(lambda: os.path.exists(terminal.log_path) and os.remove(terminal.log_path))
    return terminal


def send(sock, payload, raw=None):
    data = raw if raw is not None else json.dumps(payload).encode()
    sock.sendall(len(data).to_bytes(4, "big") + data)


def receive(sock):
    header = b""
    while len(header) < 4:
        chunk = sock.recv(4 - len(header))
        if not chunk:
            return None
        header += chunk
    length = int.from_bytes(header, "big")
    body = b""
    while len(body) < length:
        chunk = sock.recv(length - len(body))
        if not chunk:
            return None
        body += chunk
    return json.loads(body)


class TestDefaultsAndSecrets(unittest.TestCase):
    def test_default_bind_is_loopback(self):
        terminal = make_terminal(self)
        self.assertEqual(terminal.host, "127.0.0.1")
        result = subprocess.run([sys.executable, os.path.join(ROOT, "wsl_access_terminal.py"), "--help"],
                                capture_output=True, text=True, timeout=30)
        self.assertIn("default 127.0.0.1", " ".join(result.stdout.split()))

    def test_explicit_network_bind_still_allowed_with_warning(self):
        printed = []
        with mock.patch("builtins.print", lambda *a, **k: printed.append(" ".join(map(str, a)))):
            terminal = wsl.WSLAccessTerminal(host="0.0.0.0")
        self.addCleanup(lambda: os.path.exists(terminal.log_path) and os.remove(terminal.log_path))
        self.assertEqual(terminal.host, "0.0.0.0")
        self.assertTrue(any("reachable from the network" in line for line in printed))

    def test_token_not_written_to_log_file(self):
        terminal = make_terminal(self)
        with open(terminal.log_path) as handle:
            content = handle.read()
        self.assertIn("initialized", content)  # control: the log file is written
        self.assertNotIn(terminal.auth_token, content)

    def test_log_file_is_owner_only(self):
        terminal = make_terminal(self)
        mode = stat.S_IMODE(os.stat(terminal.log_path).st_mode)
        self.assertEqual(mode & 0o077, 0, oct(mode))

    @unittest.skipUnless(hasattr(os, "O_NOFOLLOW"), "POSIX only")
    def test_log_path_symlink_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            victim = os.path.join(tmp, "victim")
            open(victim, "w").close()
            planted = os.path.join(tmp, "planted.log")
            os.symlink(victim, planted)
            with mock.patch.object(wsl.WSLAccessTerminal, "_generate_session_id", return_value="fixed"), \
                    mock.patch("builtins.print", _quiet):
                terminal = wsl.WSLAccessTerminal()
                terminal.log_path = planted
                terminal.log("INFO", "should not reach the victim")
            os.remove(f"/tmp/wsl_terminal_fixed.log")
            self.assertEqual(os.path.getsize(victim), 0)


class TestServerProtocol(unittest.TestCase):
    def setUp(self):
        self.terminal = make_terminal(self, host="127.0.0.1", port=0)
        # Server threads log after a test's print patch ends; keep them quiet.
        self.terminal.log = lambda *args, **kwargs: None
        with mock.patch("builtins.print", _quiet):
            self.assertTrue(self.terminal.start_server())
        self.addCleanup(self._stop)
        self.port = self.terminal.server_socket.getsockname()[1]
        self.tmp = tempfile.mkdtemp()

    def _stop(self):
        self.terminal.running = False
        self.terminal.server_socket.close()

    def connect(self):
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.addCleanup(sock.close)
        self.assertEqual(receive(sock)["type"], "welcome")
        return sock

    def test_unauthenticated_execute_refused(self):
        marker = os.path.join(self.tmp, "unauth")
        sock = self.connect()
        with mock.patch("builtins.print", _quiet):
            send(sock, {"type": "execute", "command": f"touch {marker}"})
            response = receive(sock)
        self.assertFalse(response.get("success", False))
        self.assertFalse(os.path.exists(marker))

    def test_wrong_and_malformed_tokens_refused(self):
        sock = self.connect()
        with mock.patch("builtins.print", _quiet):
            for token in ("wrong", "", ["list"], None, 12345, self.terminal.auth_token + "x"):
                send(sock, {"type": "auth", "token": token})
                self.assertFalse(receive(sock)["success"], token)
            marker = os.path.join(self.tmp, "after-bad-auth")
            send(sock, {"type": "execute", "command": f"touch {marker}"})
            receive(sock)
        self.assertFalse(os.path.exists(marker))

    def test_correct_token_executes(self):
        """Positive control: the terminal still works for its operator."""
        sock = self.connect()
        with mock.patch("builtins.print", _quiet):
            send(sock, {"type": "auth", "token": self.terminal.auth_token})
            self.assertTrue(receive(sock)["success"])
            send(sock, {"type": "execute", "command": "echo hardened-ok"})
            response = receive(sock)
        self.assertEqual(response["stdout"].strip(), "hardened-ok")

    def test_oversized_length_prefix_closes_connection(self):
        sock = self.connect()
        with mock.patch("builtins.print", _quiet):
            sock.sendall((wsl.MAX_MESSAGE_BYTES + 1).to_bytes(4, "big"))
            sock.settimeout(5)
            self.assertEqual(sock.recv(1), b"", "server must drop the connection, not wait for data")

    def test_split_length_prefix_is_reassembled(self):
        """The auth request itself arrives with its length prefix split in
        two; it can only succeed if the server reassembles the frame."""
        sock = self.connect()
        body = json.dumps({"type": "auth", "token": self.terminal.auth_token}).encode()
        header = len(body).to_bytes(4, "big")
        with mock.patch("builtins.print", _quiet):
            sock.sendall(header[:2])
            time.sleep(0.2)
            sock.sendall(header[2:] + body)
            sock.settimeout(5)
            response = receive(sock)
        self.assertIsNotNone(response)
        self.assertTrue(response["success"])


if __name__ == "__main__":
    unittest.main()
