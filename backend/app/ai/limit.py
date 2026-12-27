"""How often one member or token may ask, kept in memory: a guard against a loop gone wrong, not a quota."""

from __future__ import annotations

import time
from collections import deque
from threading import Lock

_seen: dict[str, deque[float]] = {}
_lock = Lock()


def allow(key: str, times: int, seconds: float, now: float | None = None) -> bool:
    now = time.monotonic() if now is None else now
    with _lock:
        if len(_seen) > 1000:
            for k in [k for k, v in _seen.items() if not v or now - v[-1] > 3600]:
                del _seen[k]
        q = _seen.setdefault(key, deque())
        while q and now - q[0] > seconds:
            q.popleft()
        if len(q) >= times:
            return False
        q.append(now)
        return True
