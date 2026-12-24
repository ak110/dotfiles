import pathlib

type Stamp = tuple[int, int, int, int, int]


def stamp(path: pathlib.Path) -> Stamp:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def stable(value: Stamp, now_ns: int) -> bool:
    return all(ns % 1_000_000_000 != 0 or ns < now_ns - 2_000_000_000 for ns in value[-2:])
