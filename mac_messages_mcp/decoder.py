# Copyright (c) 2023 Carter Lasalle
"""Run the attachment decoder in a separate, sandboxed process.

The server holds Full Disk Access, and attachments are files that anyone with
the user's number can send. Decoding them in the server process would let a bug
in a PDF or image library read the whole Messages history, so that stays off
unless ``MAC_MESSAGES_ALLOW_ATTACHMENT_PARSING=1`` is set.

This module is the default path instead. It starts ``_decode_worker.py`` under
``sandbox-exec`` with a profile that denies everything except what a Python
interpreter needs to start: no reads outside the interpreter and its libraries,
no writes, no network, no starting other programs. The attachment is handed
over as an already-open stdin, so the worker never needs a path it could open.
The parent enforces a wall-clock limit and a cap on what it reads back.
"""

from __future__ import annotations

import json
import logging
import os
import select
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
WORKER_PATH = Path(__file__).with_name("_decode_worker.py")

# Largest attachment handed to the worker. Mirrors the worker's own limit.
MAX_INPUT_BYTES = 64 * 1024 * 1024
# The worker's reply is base64 images plus text; this bounds a runaway worker.
MAX_OUTPUT_BYTES = 24 * 1024 * 1024
DEFAULT_TIMEOUT_SECONDS = 30.0
_PING_TIMEOUT_SECONDS = 20.0

# System locations a Python build loads shared libraries from. These hold
# software, not the user's data.
_SYSTEM_READ_ROOTS = (
    "/usr/lib",
    "/usr/share",
    "/System",
    "/Library/Frameworks",
    "/Library/Developer/CommandLineTools",
    "/private/var/db/dyld",
    "/opt/homebrew",
    "/opt/local",
    "/usr/local",
)

# None until the first probe; then whether the sandboxed worker starts here.
_sandbox_ok: bool | None = None


def _real(path: str) -> str | None:
    try:
        return str(Path(path).resolve(strict=True))
    except (OSError, RuntimeError):
        return None


def _interpreter_roots() -> list[str] | None:
    """Directories the worker's interpreter and libraries live in.

    Returns None when one of them would expose the user's files (the root
    directory, the home directory, or a parent of it), in which case the
    sandbox is treated as unavailable rather than widened.
    """
    candidates = {sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix}
    candidates.update(
        entry
        for entry in sys.path
        if Path(entry).name in {"site-packages", "dist-packages"}
    )
    home = _real(str(Path.home()))
    roots: set[str] = set()
    for candidate in candidates:
        real = _real(candidate)
        if real is None:
            continue
        if real == "/" or (home and (home == real or home.startswith(real + "/"))):
            return None
        roots.add(real)
    return sorted(roots) or None


def _quote(path: str) -> str:
    """Quote a path as a sandbox-profile string literal."""
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _sandbox_profile(roots: list[str]) -> str:
    """Build the deny-by-default profile for the worker process."""
    worker = _real(str(WORKER_PATH)) or str(WORKER_PATH)
    own = " ".join(f"(subpath {_quote(root)})" for root in roots)
    system = " ".join(f"(subpath {_quote(root)})" for root in _SYSTEM_READ_ROOTS)
    return "\n".join(
        (
            "(version 1)",
            "(deny default)",
            # Only the interpreter itself may be started, never another tool.
            f"(allow process-exec {own})",
            "(allow sysctl-read)",
            "(allow file-read-metadata)",
            f"(allow file-read* file-map-executable {own} {system}"
            f" (literal {_quote(worker)}))",
            # The loader aborts unless it can read the root directory entry
            # itself; a literal match exposes nothing below it.
            '(allow file-read* (literal "/") (literal "/dev/urandom")'
            ' (literal "/dev/random") (literal "/dev/null"))',
            '(allow file-write-data (literal "/dev/null"))',
        ),
    )


def _worker_argv(request: dict[str, Any], *, sandboxed: bool) -> list[str] | None:
    # -I: ignore the environment, the user site, and the script directory.
    # -B: never try to write bytecode.
    python = [sys.executable, "-I", "-B", str(WORKER_PATH), json.dumps(request)]
    if not sandboxed:
        return python
    roots = _interpreter_roots()
    if roots is None:
        return None
    return [SANDBOX_EXEC, "-p", _sandbox_profile(roots), *python]


def _read_bounded(
    process: subprocess.Popen[bytes],
    timeout: float,
) -> tuple[str, bytes]:
    """Read the worker's stdout until EOF, the deadline, or the output cap."""
    assert process.stdout is not None
    descriptor = process.stdout.fileno()
    deadline = time.monotonic() + timeout
    chunks: list[bytes] = []
    total = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "timeout", b""
        ready, _, _ = select.select([descriptor], [], [], remaining)
        if not ready:
            return "timeout", b""
        chunk = os.read(descriptor, 1 << 16)
        if not chunk:
            return "ok", b"".join(chunks)
        total += len(chunk)
        if total > MAX_OUTPUT_BYTES:
            return "too_much_output", b""
        chunks.append(chunk)


def _run_worker(
    request: dict[str, Any],
    path: str | None,
    *,
    sandboxed: bool,
    timeout: float,
) -> dict[str, Any]:
    """Run the worker once and return its parsed reply, or a failure reply."""
    argv = _worker_argv(request, sandboxed=sandboxed)
    if argv is None:
        return {"ok": False, "error": "unavailable"}

    # The attachment is opened here, where Full Disk Access applies, and handed
    # to the worker as its stdin; the worker itself cannot open any path.
    source = None
    if path is not None:
        try:
            source = open(path, "rb")  # noqa: SIM115 - closed in finally
        except OSError:
            return {"ok": False, "error": "unreadable", "detail": "cannot open file"}
    try:
        process = subprocess.Popen(
            argv,
            stdin=source if source is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd="/",
            env={"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"},
        )
    except OSError as exc:
        return {"ok": False, "error": "unavailable", "detail": type(exc).__name__}
    finally:
        if source is not None:
            source.close()

    try:
        status, output = _read_bounded(process, timeout)
    finally:
        if process.poll() is None:
            process.kill()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        if process.stdout is not None:
            process.stdout.close()

    if status == "timeout":
        return {"ok": False, "error": "timeout"}
    if status != "ok":
        return {"ok": False, "error": "crashed", "detail": status}
    try:
        reply = json.loads(output)
    except ValueError:
        return {"ok": False, "error": "crashed", "detail": "no reply"}
    if not isinstance(reply, dict):
        return {"ok": False, "error": "crashed", "detail": "bad reply"}
    return reply


def sandbox_available() -> bool:
    """Return True when the sandboxed worker can start on this machine.

    Probed once per process: the profile is deny-by-default, so a macOS or
    Python layout it does not cover shows up as the worker failing to start.
    """
    global _sandbox_ok
    if _sandbox_ok is None:
        if sys.platform != "darwin" or not os.access(SANDBOX_EXEC, os.X_OK):
            _sandbox_ok = False
        else:
            reply = _run_worker(
                {"kind": "ping"},
                None,
                sandboxed=True,
                timeout=_PING_TIMEOUT_SECONDS,
            )
            _sandbox_ok = reply.get("ok") is True
            if not _sandbox_ok:
                logger.warning("Sandboxed attachment decoder unavailable: %s", reply)
    return _sandbox_ok


def reset_sandbox_probe() -> None:
    """Forget the cached probe result (tests, or after the environment changed)."""
    global _sandbox_ok
    _sandbox_ok = None


def decode(
    request: dict[str, Any],
    path: str,
    *,
    allow_unsandboxed: bool = False,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Decode the file at ``path`` out of process and return the worker's reply.

    The reply always has ``ok``. On failure ``error`` is one of:
    ``unavailable`` (no sandbox here, and running without one was not allowed),
    ``too_large``, ``timeout``, ``crashed``, ``encrypted``, ``unreadable``,
    ``unsupported``, or ``missing_dependency``.

    ``allow_unsandboxed`` runs the worker as a plain subprocess when the
    sandbox cannot be used. That process inherits the server's file access, so
    callers pass it only when the user opted in to unsandboxed decoding.
    """
    try:
        size = os.stat(path).st_size
    except OSError:
        return {"ok": False, "error": "unreadable", "detail": "cannot stat file"}
    if size > MAX_INPUT_BYTES:
        return {"ok": False, "error": "too_large", "detail": "file exceeds limit"}

    if sandbox_available():
        return _run_worker(request, path, sandboxed=True, timeout=timeout)
    if allow_unsandboxed:
        return _run_worker(request, path, sandboxed=False, timeout=timeout)
    return {"ok": False, "error": "unavailable"}
