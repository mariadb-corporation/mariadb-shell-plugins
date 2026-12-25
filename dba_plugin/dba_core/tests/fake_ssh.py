# Copyright (c) 2026, MariaDB plc.
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 2.0,
# as published by the Free Software Foundation.
#
# This program is distributed in the hope that it will be useful, but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See
# the GNU General Public License, version 2.0, for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software Foundation, Inc.,
# 51 Franklin St, Fifth Floor, Boston, MA 02110-1301 USA

"""A fake of the shell's SSH session (``mysqlsh.open_ssh_session``) for the
tests of SshAccess: its SFTP calls work on a folder of the test standing in
for the node's root, with the shell's semantics and error codes; its
commands answer what the test's ``commands`` function says."""

# cSpell:ignore MariaDB mysqlsh

import os
import secrets


class ShellError(Exception):
    """A ``mysqlsh.Error``: its message and code."""

    def __init__(self, code: int, message: str = ""):
        super().__init__(f"({code}) {message}")
        self.code = code


class FakeShellCommand:
    def __init__(self, argv, options, answer):
        self.argv, self.options = argv, options
        self.exit_code, self.stdout, self.stderr = answer
        self.written = b""
        self.stdin_closed = False
        self.cancelled = False

    def write(self, data):
        self.written += data

    def close_stdin(self):
        self.stdin_closed = True

    def read_new(self, timeout=0):
        return {"stdout": self.stdout, "stderr": self.stderr, "eof": True}

    def poll(self):
        return {"running": False, "exitCode": self.exit_code, "exitSignal": None, "cancelled": self.cancelled,
                "stdoutBytes": len(self.stdout), "stderrBytes": len(self.stderr), "stdoutLines": 0,
                "stderrLines": 0, "elapsed": 0.1, "lastOutputAt": 0.05, "pid": 7}

    def wait(self, timeout=None):
        on_output = self.options.get("onOutput")
        if on_output and self.stdout:
            on_output("stdout", self.stdout)
            self.stdout = b""
        return self.poll()

    def cancel(self):
        self.cancelled = True


class FakeShellTransfer:
    def __init__(self, session, local, remote, options):
        self.session, self.local, self.remote, self.options = session, local, remote, options
        self.state = "running"
        self.size = os.path.getsize(local)

    def poll(self):
        return {"state": self.state, "bytesDone": self.size if self.state == "done" else 0,
                "bytesTotal": self.size, "elapsed": 0.1, "error": None, "errorCode": None}

    def wait(self, timeout=None):
        if self.state == "running":
            with open(self.local, "rb") as f:
                self.session.write_file(self.remote, f.read(), {"mode": self.options.get("mode", 0o600),
                                                                "exclusive": self.options.get("exclusive")})
            self.state = "done"
            if self.options.get("onProgress"):
                self.options["onProgress"](self.size, self.size)
        return self.poll()

    def cancel(self):
        self.state = "cancelled"


class FakeShellSession:
    """One session. ``commands(argv, options)`` answers a command:
    ``(exit code, stdout, stderr)``, or raises a :class:`ShellError`.
    Paths under ``denied`` raise permission denied for SFTP."""

    def __init__(self, root: str, options: dict, commands=None, denied=("/etc", "/root")):
        self.root = root
        self.options = options
        self.commands = commands or (lambda argv, options: (0, b"", b""))
        self.denied = denied
        self.host_key = options.get("hostKey") or "SHA256:node"
        self.jump_host_key = "SHA256:jump" if options.get("jump") else None
        self.closed = False
        self.ran = []
        self.started = []

    def _local(self, path: str) -> str:
        if self.closed:
            raise ShellError(54606, "closed")
        if any(path == d or path.startswith(d + "/") for d in self.denied):
            raise ShellError(54609, f"{path}: permission denied")
        return os.path.join(self.root, path.lstrip("/"))

    def run(self, argv, options=None):
        if self.closed:
            raise ShellError(54606, "closed")
        options = dict(options or {})
        self.ran.append((list(argv), options))
        code, out, err = self.commands(list(argv), options)
        return {"exitCode": code, "exitSignal": None, "stdout": out, "stderr": err}

    def start(self, argv, options=None):
        command = FakeShellCommand(list(argv), dict(options or {}), self.commands(list(argv), dict(options or {})))
        self.started.append(command)
        return command

    def write_file(self, path, data, options=None):
        options = options or {}
        local = self._local(path)
        if not os.path.isdir(os.path.dirname(local)):
            raise ShellError(54608, f"{path}: no such directory")
        if options.get("mustExist"):
            try:
                fd = os.open(local, os.O_WRONLY | (os.O_TRUNC if options.get("truncate", True) else 0))
            except FileNotFoundError:
                raise ShellError(54608, f"{path}: not found") from None
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            return
        if options.get("atomic"):
            temporary = f"{local}.{secrets.token_hex(4)}.part"
            with open(temporary, "wb") as f:
                f.write(data)
            os.chmod(temporary, options.get("mode", 0o600))
            try:
                if options.get("exclusive"):
                    os.link(temporary, local)
                else:
                    os.replace(temporary, local)
            except FileExistsError:
                raise ShellError(54607, f"{path}: exists") from None
            finally:
                if os.path.exists(temporary):
                    os.remove(temporary)
            return
        flags = os.O_WRONLY | os.O_CREAT | (os.O_EXCL if options.get("exclusive") else os.O_TRUNC)
        try:
            fd = os.open(local, flags, options.get("mode", 0o600))
        except FileExistsError:
            raise ShellError(54607, f"{path}: exists") from None
        with os.fdopen(fd, "wb") as f:
            f.write(data)

    def read_file(self, path):
        try:
            with open(self._local(path), "rb") as f:
                return f.read()
        except FileNotFoundError:
            raise ShellError(54608, f"{path}: not found") from None

    def link(self, path, new_path):
        try:
            os.link(self._local(path), self._local(new_path))
        except FileExistsError:
            raise ShellError(54607, f"{new_path}: exists") from None
        except FileNotFoundError:
            raise ShellError(54608, f"{path}: not found") from None

    def rename(self, path, new_path, options=None):
        source, target = self._local(path), self._local(new_path)
        if not (options or {}).get("overwrite", True) and os.path.lexists(target):
            raise ShellError(54607, f"{new_path}: exists")
        try:
            os.rename(source, target)
        except FileNotFoundError:
            raise ShellError(54608, f"{path}: not found") from None

    def remove(self, path):
        try:
            os.remove(self._local(path))
        except FileNotFoundError:
            raise ShellError(54608, f"{path}: not found") from None

    def start_upload(self, local, remote, options=None):
        self._local(remote)
        return FakeShellTransfer(self, local, remote, dict(options or {}))

    def close(self):
        self.closed = True


class FakeShell:
    """Opens :class:`FakeShellSession` objects, as ``open_session`` of
    SshAccess; :meth:`refuse` makes logins as a user fail as the shell's do."""

    def __init__(self, root: str, commands=None, **session_options):
        self.root = root
        self.commands = commands
        self.session_options = session_options
        self.sessions = []
        self.errors = {}

    def refuse(self, user: str, code: int, times: int = 1) -> "FakeShell":
        self.errors[user] = [code] * times
        return self

    def __call__(self, options: dict):
        pending = self.errors.get(options["user"])
        if pending:
            raise ShellError(pending.pop(0), f"connecting as {options['user']}")
        session = FakeShellSession(self.root, options, self.commands, **self.session_options)
        self.sessions.append(session)
        return session
