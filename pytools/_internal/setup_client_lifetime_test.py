import contextlib
import types
from pathlib import Path

import httpx
import pytest

from pytools._internal import setup_cli_common, setup_codex_cli, setup_mise, setup_mise_common, setup_statusline_binary


@pytest.mark.parametrize("installer", ["common", "codex", "mise", "statusline"])
@pytest.mark.parametrize("borrowed", [False, True])
def test_http_client_ownership_survives_interruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, installer: str, borrowed: bool
) -> None:

    def interrupt(_request: httpx.Request) -> httpx.Response:
        raise KeyboardInterrupt

    with contextlib.closing(httpx.Client(transport=httpx.MockTransport(interrupt))) as client:
        monkeypatch.setattr(httpx, "Client", lambda **_kwargs: client)
        monkeypatch.setattr(setup_cli_common, "sys", types.SimpleNamespace(platform="linux"))
        monkeypatch.setattr(setup_codex_cli, "sys", types.SimpleNamespace(platform="linux"))
        monkeypatch.setattr(setup_mise_common, "is_windows", lambda: False)
        monkeypatch.setattr(setup_statusline_binary, "_INSTALL_DIR", tmp_path)
        monkeypatch.setattr(setup_statusline_binary, "_INSTALL_PATH", tmp_path / "statusline")
        monkeypatch.setattr(setup_statusline_binary, "_MARKER_PATH", tmp_path / "marker")
        supplied = client if borrowed else None
        with pytest.raises(KeyboardInterrupt):
            if installer == "common":
                setup_cli_common.run_official_installer(
                    supplied, posix_url="https://example.test/install.sh", windows_url="unused", tag="test", timeout=1
                )
            elif installer == "codex":
                setup_codex_cli._run_installer(supplied)  # noqa: SLF001  # pylint: disable=protected-access
            elif installer == "mise":
                setup_mise.ensure_mise_installed(supplied)  # noqa: SLF001  # pylint: disable=protected-access
            else:
                setup_statusline_binary._download_release(  # noqa: SLF001  # pylint: disable=protected-access
                    setup_statusline_binary._Release("statusline-v0", "https://example.test/statusline", follows_master=True),  # noqa: SLF001  # pylint: disable=protected-access
                    supplied,
                )
        assert client.is_closed is not borrowed
