import socket
from pathlib import Path

import pytest

from pytools._internal import common, host_roles

_HOSTNAMES = ["euryale", "EURYALE", "Euryale.example.test", "euryale-container", "stheno", "Stheno", "STHENO", "other-host"]
_PLATFORMS = ["linux", "win32", "darwin"]


def _previous_is_euryale(platform: str, hostname: str) -> bool:
    return platform == "linux" and hostname.lower().split(".")[0] == "euryale"


def _previous_is_media_remote_target(hostname: str) -> bool:
    return hostname.lower() == "stheno"


@pytest.mark.parametrize("platform", _PLATFORMS)
@pytest.mark.parametrize("hostname", _HOSTNAMES)
def test_linux_server_matches_previous_is_euryale(platform: str, hostname: str) -> None:
    assert host_roles.is_linux_server(hostname=hostname, platform=platform) is _previous_is_euryale(platform, hostname)


@pytest.mark.parametrize("hostname", _HOSTNAMES)
def test_media_remote_matches_previous_hostname_comparison(hostname: str) -> None:
    assert host_roles.has_role(host_roles.MEDIA_REMOTE, hostname=hostname) is _previous_is_media_remote_target(hostname)


def test_euryale_container_has_no_development_or_linux_server_role() -> None:
    assert host_roles.has_role("all_projects", hostname="euryale-container") is False
    assert host_roles.is_linux_server(hostname="euryale-container", platform="linux") is False


def test_defaults_to_current_hostname(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "gethostname", lambda: "EURYALE.example.test")
    assert host_roles.is_linux_server(platform="linux") is True


def test_without_dotfiles_root_has_no_role(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common, "find_dotfiles_root", lambda: None)
    assert host_roles.has_role(host_roles.LINUX_SERVER, hostname="euryale") is False


@pytest.mark.parametrize("content", ["[host_roles\n", "host_roles = 1\n", '[host_roles]\nlinux_server = "euryale"\n'])
def test_unreadable_data_has_no_role(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, content: str) -> None:
    data = tmp_path / ".chezmoi-source" / ".chezmoidata.toml"
    data.parent.mkdir()
    data.write_text(content, encoding="utf-8")
    monkeypatch.setattr(common, "find_dotfiles_root", lambda: tmp_path)
    assert host_roles.has_role(host_roles.LINUX_SERVER, hostname="euryale") is False
