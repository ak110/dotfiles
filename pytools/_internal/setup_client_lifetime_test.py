import contextlib
import types

import httpx
import pytest

from pytools._internal import (
    release_binary,
    setup_cli_common,
    setup_codex_cli,
    setup_mise,
    setup_mise_common,
    setup_statusline_binary,
)


@pytest.mark.parametrize("installer", ["common", "codex", "mise", "statusline"])
@pytest.mark.parametrize("borrowed", [False, True])
def test_http_client_ownership_survives_interruption(monkeypatch: pytest.MonkeyPatch, installer: str, borrowed: bool) -> None:

    def interrupt(_request: httpx.Request) -> httpx.Response:
        raise KeyboardInterrupt

    with contextlib.closing(httpx.Client(transport=httpx.MockTransport(interrupt))) as client:
        monkeypatch.setattr(httpx, "Client", lambda **_kwargs: client)
        monkeypatch.setattr(setup_cli_common, "sys", types.SimpleNamespace(platform="linux"))
        monkeypatch.setattr(setup_codex_cli, "sys", types.SimpleNamespace(platform="linux"))
        monkeypatch.setattr(setup_mise_common, "is_windows", lambda: False)
        monkeypatch.setattr(release_binary.platform, "machine", lambda: "AMD64")
        monkeypatch.setenv("DOTFILES_STATUSLINE_DOWNLOAD_URL", "https://example.test/statusline")
        supplied = client if borrowed else None
        with pytest.raises(KeyboardInterrupt):
            if installer == "common":
                setup_cli_common.run_official_installer(
                    supplied, posix_url="https://example.test/install.sh", windows_url="unused", tag="test", timeout=1
                )
            elif installer == "codex":
                setup_codex_cli._run_installer(supplied)  # noqa: SLF001
            elif installer == "mise":
                setup_mise.ensure_mise_installed(supplied)  # noqa: SLF001
            else:
                setup_statusline_binary.run(supplied)
        assert client.is_closed is not borrowed
