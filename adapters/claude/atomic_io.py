"""Bounded Windows-safe atomic file write utility (adapted from R11-03 storage hardening).

Writes prepared UTF-8 bytes to a sibling temporary file once, then retries `os.replace`
within a strict retry count and time budget when Windows raises PermissionError (e.g.
WinError 5 / WinError 32 due to transient indexer/antivirus handles). Never modifies
the target file in place and never regenerates upstream payload data on retry.
"""
from __future__ import annotations

import os
import time
import uuid


def atomic_write_text(
    path: str,
    text: str,
    *,
    retries: int = 6,
    total_budget_s: float = 2.0,
    encoding: str = "utf-8",
    _sleep=time.sleep,
    _monotonic=time.monotonic,
    _replace=os.replace,
) -> None:
    """Atomically write *text* to *path* using a sibling temp file + bounded replace retry."""
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path) or "."
    os.makedirs(parent, exist_ok=True)
    tmp_path = os.path.join(
        parent,
        f".{os.path.basename(abs_path)}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp",
    )
    payload = text.encode(encoding)
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(payload)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass

        deadline = _monotonic() + max(0.0, total_budget_s)
        delay = 0.05
        attempt = 0
        while True:
            attempt += 1
            try:
                _replace(tmp_path, abs_path)
                return
            except PermissionError:
                remaining = deadline - _monotonic()
                if attempt >= max(1, retries) or remaining <= 0:
                    raise
                _sleep(min(delay, remaining))
                delay = min(delay * 2.0, 0.5)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise
