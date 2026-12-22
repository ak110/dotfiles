import subprocess

import pytest

from pytools._internal import common, setup_git_linux

_COMMAND = "sudo add-apt-repository ppa:git-core/ppa && sudo apt install git"


def _render(monkeypatch: pytest.MonkeyPatch, version: str, distribution: str) -> list[str]:
    completed = subprocess.CompletedProcess(["git", "--version"], 0, f"git version {version}\n", "")
    monkeypatch.setattr(common, "run_subprocess", lambda *_args, **_kwargs: completed)
    monkeypatch.setattr(setup_git_linux.platform, "freedesktop_os_release", lambda: {"ID": distribution})
    outcome = setup_git_linux.run()
    assert outcome.failure is None
    return [notice.render() for notice in outcome.notices]


@pytest.mark.parametrize("version", ["2.34.1", "2.46.9", "1.99.0"])
def test_old_git_on_ubuntu_shows_ppa_command(monkeypatch: pytest.MonkeyPatch, version: str) -> None:
    (notice,) = _render(monkeypatch, version, "ubuntu")
    assert version in notice
    assert notice.splitlines()[-1].strip() == _COMMAND


def test_old_git_on_other_distribution_shows_only_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _render(monkeypatch, "2.39.5", "debian") == ["今のGitは2.39.5で、2.47以上が要る。"]


@pytest.mark.parametrize("version", ["2.47.0", "2.47.3", "2.56.1", "3.0.0"])
def test_new_git_is_silent(monkeypatch: pytest.MonkeyPatch, version: str) -> None:
    assert not _render(monkeypatch, version, "ubuntu")


def test_missing_os_release_shows_only_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    def missing() -> dict[str, str]:
        raise OSError("os-release")

    completed = subprocess.CompletedProcess(["git", "--version"], 0, "git version 2.34.1\n", "")
    monkeypatch.setattr(common, "run_subprocess", lambda *_args, **_kwargs: completed)
    monkeypatch.setattr(setup_git_linux.platform, "freedesktop_os_release", missing)
    (notice,) = setup_git_linux.run().notices
    assert notice.command is None
