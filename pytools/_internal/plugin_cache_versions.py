from collections.abc import Iterable
from pathlib import Path

_RECENT_VERSIONS = 3


def retired(version_dirs: Iterable[Path], keep: set[Path], manifest: str) -> list[tuple[Path, float]]:
    timed = sorted(((_installed_at(path, manifest), path) for path in version_dirs), key=lambda item: (item[0], item[1].name))
    return [
        (path, successor_at)
        for (_, path), (successor_at, _) in zip(timed[:-_RECENT_VERSIONS], timed[1:], strict=False)
        if path.resolve() not in keep
    ]


def _installed_at(version_dir: Path, manifest: str) -> float:
    try:
        return (version_dir / manifest).stat().st_mtime
    except OSError:
        pass
    try:
        return version_dir.stat().st_mtime
    except OSError:
        return float("inf")
