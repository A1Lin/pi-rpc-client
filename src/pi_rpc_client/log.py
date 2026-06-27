"""Logging for pi-rpc-client.

The library logs under the ``pi_rpc_client`` logger. By default a
``NullHandler`` is attached (the library stays silent) — enable recording by
calling :func:`configure` or by passing ``log_level`` / ``log_file`` to
:class:`~pi_rpc_client.PiAgent`.

What gets recorded (the "necessary info the agent returns"):

- **INFO**  — process start (cli/model/cwd), each run (prompt size), tool
  calls (name + args), tool results (tool + ok/error + size), run end, session
  resume / switch.
- **WARNING** — command rejected (``success: false``), retry attempts,
  dropped/unparseable RPC lines, responses without a matching request.
- **ERROR**   — pi process exited, run failed (``PiAgentError``: reason /
  text), timeout.
- **DEBUG**   — every command sent and its response (with elapsed ms), every
  raw agent event type.
"""

from __future__ import annotations

import logging
import sys

LOGGER_NAME = "pi_rpc_client"

_DEFAULT_FMT = "%(asctime)s %(levelname)-7s [%(name)s] %(message)s"


def get_logger() -> logging.Logger:
    """Return the package logger (``pi_rpc_client``)."""
    return logging.getLogger(LOGGER_NAME)


def add_file_handler(path: str, level: str | int | None = None) -> logging.Handler:
    """Add a FileHandler to the ``pi_rpc_client`` logger without removing
    existing handlers. Used for auto-named log files (e.g. by session id)."""
    logger = get_logger()
    fh = logging.FileHandler(path, encoding="utf-8")
    fh.setFormatter(logging.Formatter(_DEFAULT_FMT))
    if level is not None:
        fh.setLevel(level)
    logger.addHandler(fh)
    return fh


def configure(
    level: str | int = "INFO",
    *,
    stream: bool = True,
    file: str | None = None,
    fmt: str = _DEFAULT_FMT,
) -> logging.Logger:
    """Configure handlers on the ``pi_rpc_client`` logger (idempotent).

    Replaces any existing handlers so it's safe to call repeatedly.

    - ``stream`` — emit to ``sys.stderr`` (default True).
    - ``file``   — also write to this path (UTF-8, append).
    - ``level``  — e.g. ``"INFO"``, ``"DEBUG"``, or an ``int``.
    """
    logger = get_logger()
    logger.setLevel(level)
    for h in list(logger.handlers):
        logger.removeHandler(h)
    formatter = logging.Formatter(fmt)
    if stream:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(formatter)
        logger.addHandler(sh)
    if file:
        fh = logging.FileHandler(file, encoding="utf-8")
        fh.setFormatter(formatter)
        logger.addHandler(fh)
    logger.propagate = False
    return logger
