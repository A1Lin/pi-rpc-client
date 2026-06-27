"""pi-rpc-client: friendly Python client for the pi coding agent.

Quick start::

    from pi_rpc_client import PiAgent

    with PiAgent() as pi:
        print(pi.ask("hello"))
"""

from __future__ import annotations

import logging as _logging

from .agent import BashOutcome, Event, EventKind, PiAgent
from .errors import (
    PiAgentError,
    PiCommandError,
    PiError,
    PiProcessError,
    PiProtocolError,
    PiTimeout,
)
from .log import add_file_handler, configure, get_logger
from .retry import classify_agent_error

# Library stays silent by default; users enable via configure() or log_level.
_logging.getLogger("pi_rpc_client").addHandler(_logging.NullHandler())

__all__ = [
    "BashOutcome",
    "Event",
    "EventKind",
    "PiAgent",
    "PiAgentError",
    "PiCommandError",
    "PiError",
    "PiProcessError",
    "PiProtocolError",
    "PiTimeout",
    "classify_agent_error",
    "add_file_handler",
    "configure",
    "get_logger",
]
