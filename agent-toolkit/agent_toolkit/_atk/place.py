"""process-loopと会話が動く場所（ホスト名・OSユーザー・OSの種類の組）。  pyfltr: allow-comment

登録簿と状態ディレクトリはOSユーザーごとにあるため、同じホスト名でも別のOSユーザーか別のOS（WindowsとWSL）なら
互いの記録を読めず、別の場所として扱う。旧版の記録はホスト名だけを持ち、ホスト名だけで比べる。
"""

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
        """同じ場所か。どちらかに無い項目は比べない。  pyfltr: allow-comment"""
        return self.host == other.host and all(
            mine is None or theirs is None or mine == theirs
            for mine, theirs in ((self.user, other.user), (self.system, other.system))
        )

    def __str__(self) -> str:
        return self.host if self.user is None else f"{self.user}@{self.host}"


def host_key(name: str) -> str:
    """`user@host.example`と`host`を同じホストとして比べる。  pyfltr: allow-comment"""
    return name.rsplit("@", 1)[-1].split(".", 1)[0].lower()


def addressed(target: str, place: Place) -> bool:
    """`<ホスト>`か`<ユーザー>@<ホスト>`の指定が、この場所を指すか。  pyfltr: allow-comment

    指定か場所の記録にユーザー名が無ければ、ホスト名だけで比べる。
    """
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
