import functools
import json
import pathlib
import time

from agent_toolkit._agents_server import wait_file

_MAX_CACHEABLE_BYTES = 256 * 1024


def _read(path: pathlib.Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


class _ChangedDuringRead(OSError):
    pass


@functools.lru_cache(maxsize=128)
def _read_stable(path: pathlib.Path, stamp: wait_file.Stamp) -> object:
    payload = _read(path)
    if wait_file.stamp(path) != stamp:
        raise _ChangedDuringRead
    return payload


def load_payload(path: pathlib.Path) -> object:
    stamp = wait_file.stamp(path)
    if stamp[2] <= _MAX_CACHEABLE_BYTES and wait_file.stable(stamp, time.time_ns()):
        try:
            payload = _read_stable(path, stamp)
            if wait_file.stamp(path) == stamp:
                return payload
        except _ChangedDuringRead:
            pass
    return _read(path)
