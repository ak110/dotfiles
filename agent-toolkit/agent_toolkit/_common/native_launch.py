"""単独起動の更新スクリプトに、プラグイン管理の依存を持ち込まず起動引数を渡す。pyfltr: allow-comment"""

import os
from pathlib import Path

lazy import platformdirs


def launch_uv_cache() -> Path:
    return Path(platformdirs.user_cache_dir("agent-toolkit", appauthor=False)) / "launch-uv-cache"


def native_launcher() -> Path | None:
    name = "atk-launcher.exe" if os.name == "nt" else "atk-launcher"
    path = Path.home() / ".local" / "bin" / name
    return path if path.is_file() and os.access(path, os.X_OK) else None


def launch_uv_arguments(cache: Path | None) -> list[str]:
    """Codexが照合する配布物に書き込まず、通常のuvキャッシュの整理ともロックを分ける。 pyfltr: allow-comment"""
    return [
        "uv",
        "run",
        *(["--no-cache"] if cache is None else ["--cache-dir", str(cache)]),
        "--no-config",
        "--no-project",
        "--python",
        "3.15",
        "python",
    ]


def launch_tool_command(root: Path, *arguments: str) -> list[str]:
    resolved = root.resolve()
    if (launcher := native_launcher()) is not None:
        return [str(launcher), str(resolved), *arguments]
    return [*launch_uv_arguments(launch_uv_cache()), str(resolved / "scripts" / "launch.py"), *arguments]
