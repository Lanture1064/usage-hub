"""Diagnostic helper: identify the peer behind "Invalid HTTP request received".

Enabled only when USAGE_HUB_TRACE_BAD_HTTP=1. Patches uvicorn's h11 protocol so
the protocol-level warning carries the client address and the first bytes of the
offending payload (enough to tell TLS from a truncated/garbled request).
"""

from __future__ import annotations

import logging
import time

from uvicorn.protocols.http.h11_impl import H11Protocol

_orig_data_received = H11Protocol.data_received
_current: tuple[str, bytes] | None = None


def _data_received(self: H11Protocol, data: bytes) -> None:
    global _current
    previous = _current
    peer = self.transport.get_extra_info("peername") or ("?", 0)
    _current = (f"{peer[0]}:{peer[1]}", data[:24])
    try:
        _orig_data_received(self, data)
    finally:
        _current = previous


class _PeerFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if _current and "Invalid HTTP request" in str(record.msg):
            peer, head = _current
            record.msg = f"{record.msg} peer={peer} ts={time.time():.0f} head={head!r}"
        return True


def install() -> None:
    H11Protocol.data_received = _data_received
    logging.getLogger("uvicorn.error").addFilter(_PeerFilter())
