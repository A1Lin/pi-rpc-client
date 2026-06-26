"""Subprocess transport with strict LF JSONL framing.

Spawns the pi agent in RPC mode, reads stdout in a background thread and
puts decoded JSON objects onto a queue. The caller thread writes commands to
stdin directly (single-threaded contract — see PiAgent).
"""

from __future__ import annotations

import json
import logging
import os
import queue
import subprocess
import threading
from collections import deque
from collections.abc import Iterable
from contextlib import suppress
from typing import Any

from .errors import PiProcessError, PiProtocolError

log = logging.getLogger(__name__)

# Sentinel pushed onto the queue when the reader thread exits.
_EOF: dict[str, Any] = {"__eof__": True}

# Cap on a single JSONL record. pi messages can be large (full session dumps,
# bash output truncation), so we set a generous default.
_MAX_LINE_BYTES = 16 * 1024 * 1024


class JsonlDecoder:
    """Strict LF-only JSONL decoder.

    Splits incoming bytes on ``\\n`` only, strips an optional trailing ``\\r``,
    decodes each record as UTF-8 JSON. Does NOT split on U+2028/U+2029
    (which would corrupt JSON string contents).
    """

    def __init__(self, max_line_bytes: int = _MAX_LINE_BYTES) -> None:
        self._buf = bytearray()
        self._max = max_line_bytes

    def feed(self, chunk: bytes) -> Iterable[Any]:
        if not chunk:
            return
        self._buf.extend(chunk)
        while True:
            nl = self._buf.find(b"\n")
            if nl == -1:
                if len(self._buf) > self._max:
                    raise PiProtocolError(
                        f"JSONL line exceeded {self._max} bytes without a newline"
                    )
                return
            raw = bytes(self._buf[:nl])
            del self._buf[: nl + 1]
            if raw.endswith(b"\r"):
                raw = raw[:-1]
            if not raw:
                continue
            try:
                yield json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as e:
                # pi should never emit non-JSON, but be defensive.
                log.warning("Dropping unparseable RPC line: %s", e)
                continue


class AgentTransport:
    """Owns the pi subprocess and its IO threads."""

    def __init__(
        self,
        argv: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        stderr_buffer_lines: int = 200,
    ) -> None:
        self._argv = argv
        self._cwd = cwd
        self._env = env
        self._proc: subprocess.Popen[bytes] | None = None
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stderr_lines: deque[str] = deque(maxlen=stderr_buffer_lines)
        self._inbox: queue.Queue[dict[str, Any]] = queue.Queue()
        self._closed = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        if self._proc is not None:
            raise PiProcessError("transport already started")

        merged_env = os.environ.copy()
        if self._env:
            merged_env.update(self._env)

        try:
            self._proc = subprocess.Popen(
                self._argv,
                cwd=self._cwd,
                env=merged_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except FileNotFoundError as e:
            raise PiProcessError(f"failed to spawn pi: {e}") from e

        self._reader_thread = threading.Thread(
            target=self._read_stdout, name="pi-rpc-reader", daemon=True
        )
        self._reader_thread.start()

        self._stderr_thread = threading.Thread(
            target=self._read_stderr, name="pi-rpc-stderr", daemon=True
        )
        self._stderr_thread.start()

    def stop(self, *, timeout: float = 1.0) -> int | None:
        """Best-effort graceful shutdown.

        Closes stdin, waits, then terminate, then kill.
        """
        if self._proc is None or self._closed:
            return self._proc.returncode if self._proc else None
        self._closed = True

        proc = self._proc
        if proc.stdin and not proc.stdin.closed:
            with suppress(BrokenPipeError, OSError):
                proc.stdin.close()

        try:
            return proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            pass

        try:
            proc.terminate()
            return proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            pass

        proc.kill()
        try:
            return proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None

    # ------------------------------------------------------------------
    # IO
    # ------------------------------------------------------------------

    def write(self, obj: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None:
            raise PiProcessError("transport not started")
        if proc.poll() is not None:
            raise PiProcessError(
                f"pi process already exited (code={proc.returncode})",
                exit_code=proc.returncode,
                stderr=self.stderr_tail(),
            )
        if proc.stdin is None or proc.stdin.closed:
            raise PiProcessError("pi stdin is not writable", stderr=self.stderr_tail())

        line = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            proc.stdin.write(line)
            proc.stdin.flush()
        except (BrokenPipeError, OSError) as e:
            raise PiProcessError(
                f"failed to write to pi stdin: {e}",
                exit_code=proc.returncode,
                stderr=self.stderr_tail(),
            ) from e

    @property
    def inbox(self) -> queue.Queue[dict[str, Any]]:
        return self._inbox

    def stderr_tail(self, max_chars: int = 4000) -> str:
        text = "".join(self._stderr_lines)
        if len(text) > max_chars:
            return "...\n" + text[-max_chars:]
        return text

    @property
    def returncode(self) -> int | None:
        return self._proc.returncode if self._proc else None

    # ------------------------------------------------------------------
    # Reader threads
    # ------------------------------------------------------------------

    def _read_stdout(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        decoder = JsonlDecoder()
        try:
            while True:
                chunk = proc.stdout.read(65536)
                if not chunk:
                    break
                try:
                    for obj in decoder.feed(chunk):
                        if isinstance(obj, dict):
                            self._inbox.put(obj)
                        else:
                            log.warning("Ignoring non-object RPC payload: %r", obj)
                except PiProtocolError as e:
                    log.error("Protocol error reading stdout: %s", e)
                    break
        finally:
            self._inbox.put(_EOF)

    def _read_stderr(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stderr is not None
        try:
            for raw in iter(proc.stderr.readline, b""):
                line = raw.decode("utf-8", errors="replace")
                self._stderr_lines.append(line)
        except Exception:  # noqa: BLE001
            pass


def is_eof(msg: dict[str, Any]) -> bool:
    return msg.get("__eof__") is True
