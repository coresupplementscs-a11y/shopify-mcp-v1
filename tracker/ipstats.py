"""
(Dec 23 2026) How the visitor's address was picked on recent event requests,
for the watchdog's "Visitors' own addresses" check. app.py writes it,
watchdog.py reads it; both run in one process. Kept in memory only, so it starts
empty after a restart. Only the kind of pick is kept, never an address.
"""
import collections

CLOUDFLARE = "cloudflare"      # CF-Connecting-IP on a public event address
RAILWAY = "railway"            # X-Real-IP
FALLBACK = "fallback"          # the visitor was not named (on a public event address: no valid CF-Connecting-IP)

_recent: collections.deque = collections.deque(maxlen=500)


def note(kind: str) -> None:
    _recent.append(kind)


def recent() -> list[str]:
    """The kinds of the latest picks, oldest first."""
    return list(_recent)


def clear() -> None:
    _recent.clear()
