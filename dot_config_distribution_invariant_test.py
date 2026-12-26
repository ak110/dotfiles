import json
import pathlib
import subprocess
import tomllib

import pytest

ROOT = pathlib.Path(__file__).resolve().parent
SOURCE = ROOT / ".chezmoi-source"


def test_user_config_copies_match() -> None:
    for name in ("uv/uv.toml", "herdr/modify_config.toml"):
        assert (SOURCE / "AppData/Roaming" / name).read_bytes() == (SOURCE / "dot_config" / name).read_bytes()
    with (SOURCE / "dot_config/uv/uv.toml").open("rb") as config:
        assert tomllib.load(config)["exclude-newer"] == "1 day"


@pytest.mark.parametrize("system", ["linux", "darwin", "windows"])
def test_only_platform_config_is_managed(system: str) -> None:
    data = json.dumps({"chezmoi": {"os": system}})
    result = subprocess.run(
        ["chezmoi", "managed", "--source", str(ROOT), "--override-data", data],
        check=True,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    managed = {pathlib.Path(path).as_posix() for path in result.stdout.splitlines()}
    for name in ("uv/uv.toml", "herdr/config.toml"):
        assert (f"AppData/Roaming/{name}" in managed) == (system == "windows")
        assert (f".config/{name}" in managed) == (system != "windows")
