import pathlib

from agent_toolkit._common import file_times

type Stamp = tuple[int, int, int, int, int]


def stamp(path: pathlib.Path) -> Stamp:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def stable(value: Stamp, now_ns: int) -> bool:
    return file_times.settled(*value[-2:], read_started_ns=now_ns)
