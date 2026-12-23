"""What keeps visitors of the public demo apart: their own data, and fair limits.

Each visitor gets a cookie with a random name and a small database of their own,
seeded when their first call starts and deleted after half an hour without use.
Nothing here identifies a person: addresses are kept in memory only, to count
calls, and are never logged.
"""

from __future__ import annotations

import ipaddress
import secrets
import time
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import Request
from starlette.types import ASGIApp, Receive, Scope, Send

COOKIE = "__Host-visitor"  # the prefix makes browsers insist on HTTPS and on this site only
DATA_TTL_S = 30 * 60
MAX_VISITORS = 200  # about 100 KB of data each

MAX_CALL_S = 10 * 60
MAX_CALL_TURNS = 60
MAX_CALLS_AT_ONCE = 5
MAX_CALLS_AT_ONCE_EACH = 2  # per address
IDLE_CALL_S = 3 * 60  # a call this quiet doesn't take up a place
CALLS_PER_HOUR = 15  # per address: enough for all twelve guided calls
CALLS_PER_DAY = 30

BUSY = "All demo lines are in use. Please try again in a few minutes."
TOO_MANY = "You have reached the demo's limit on calls. Please try again later."
CAP_REACHED = "The demo has reached its daily spending limit. Please come back tomorrow. The other pages still work."
CALL_TOO_LONG = "This call has reached the demo's length limit. You can start a new one."


@dataclass
class Visitor:
    db_path: Path
    last_used: float = field(default_factory=time.monotonic)


class Visitors:
    def __init__(self, folder: Path, seed: Callable[[Path], None]) -> None:
        self.folder, self._seed = folder, seed
        self._known: dict[str, Visitor] = {}
        folder.mkdir(parents=True, exist_ok=True)
        for left_over in folder.glob("visitor-*.db*"):  # no cookie leads to these after a restart
            left_over.unlink(missing_ok=True)

    def find(self, cookie: str | None) -> Visitor | None:
        return self._known.get(cookie or "")

    def find_or_create(self, cookie: str | None) -> tuple[str, Visitor]:
        """The visitor's data. An unknown cookie gets a new name, never the one it asked for."""
        if (visitor := self.find(cookie)) is None:
            while len(self._known) >= MAX_VISITORS:
                self._delete(min(self._known, key=lambda k: self._known[k].last_used))
            cookie = secrets.token_urlsafe(24)
            visitor = Visitor(self.folder / f"visitor-{secrets.token_hex(8)}.db")
            self._seed(visitor.db_path)
            self._known[cookie] = visitor
        visitor.last_used = time.monotonic()
        return cookie, visitor

    def reset(self, visitor: Visitor) -> None:
        self._seed(visitor.db_path)

    def sweep(self) -> None:
        now = time.monotonic()
        for cookie in [k for k, v in self._known.items() if now - v.last_used > DATA_TTL_S]:
            self._delete(cookie)

    def clear(self) -> None:
        for cookie in list(self._known):
            self._delete(cookie)

    def _delete(self, cookie: str) -> None:
        path = self._known.pop(cookie).db_path
        for file in path.parent.glob(f"{path.name}*"):  # with SQLite's -wal and -shm files
            file.unlink(missing_ok=True)


def with_database(app: ASGIApp, path: Path) -> ASGIApp:
    """The clinic backend, reading and writing this database instead of the shared one."""
    async def backend(scope: Scope, receive: Receive, send: Send) -> None:
        await app({**scope, "clinic_db": path}, receive, send)

    return backend


def address_of(request: Request, header: str | None) -> str:
    """Who is calling, for counting only.

    Behind a proxy every connection comes from the proxy, so the host's own header has
    to be named in the settings. Any other header could be made up by the caller.
    """
    given = request.headers.get(header) if header else None
    raw = given or (request.client.host if request.client else "")
    try:
        ip = ipaddress.ip_address(raw.strip())
    except ValueError:
        return "unknown"
    if ip.version == 6:  # one household has a whole /64
        return str(ipaddress.ip_network((ip, 64), strict=False))
    return str(ip)


class CallCounter:
    """Calls started per address in the last hour and day."""

    def __init__(self) -> None:
        self._starts: defaultdict[str, deque[float]] = defaultdict(deque)

    def allows(self, address: str) -> bool:
        now = time.monotonic()
        for key in list(self._starts):  # forget what is over a day old
            starts = self._starts[key]
            while starts and now - starts[0] > 86_400:
                starts.popleft()
            if not starts:
                del self._starts[key]
        starts = self._starts.get(address, ())
        return len(starts) < CALLS_PER_DAY and sum(now - t < 3600 for t in starts) < CALLS_PER_HOUR

    def count(self, address: str) -> None:
        self._starts[address].append(time.monotonic())
