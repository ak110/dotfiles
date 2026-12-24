from __future__ import annotations

import dataclasses
import functools
import os
import platform
import sys


@dataclasses.dataclass(frozen=True)
class Place:
    host: str
    user: str | None = None
    system: str | None = None

    def same(self, other: Place) -> bool:
        return self.host == other.host and all(
            mine is None or theirs is None or mine == theirs
            for mine, theirs in ((self.user, other.user), (self.system, other.system))
        )

    def __str__(self) -> str:
        return self.host if self.user is None else f"{self.user}@{self.host}"


def host_key(name: str) -> str:
    return name.rsplit("@", 1)[-1].split(".", 1)[0].lower()


def addressed(target: str, place: Place) -> bool:
    user = target.rpartition("@")[0].lower()
    return host_key(target) == host_key(place.host) and (not user or place.user is None or user == place.user.lower())


@functools.cache
def _user() -> str:
    if sys.platform == "win32":
        return os.getlogin()
    import pwd  # noqa: PLC0415

    uid = os.geteuid()
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def current() -> Place:
    return Place(platform.node() or "unknown", _user(), platform.system())
