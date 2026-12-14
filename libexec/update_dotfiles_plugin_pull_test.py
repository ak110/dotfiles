import argparse
import pathlib
import subprocess
import typing

import pytest
from agent_toolkit._testing.sys_path import temporary_sys_path

with temporary_sys_path(pathlib.Path(__file__).resolve().parent):
    import update_dotfiles  # noqa: E402  # pylint: disable=wrong-import-position
    import update_dotfiles_process  # noqa: E402  # pylint: disable=wrong-import-position
    import update_dotfiles_runtime  # noqa: E402  # pylint: disable=wrong-import-position
    from update_dotfiles_test_helpers import _create_git_pair, _git  # noqa: E402  # pylint: disable=wrong-import-position


def _output(repository: pathlib.Path, *arguments: str) -> str:
    return subprocess.run(  # noqa: S603
        ["git", "-C", str(repository), *arguments],  # noqa: S607
        check=True,
        capture_output=True,
        encoding="utf-8",
    ).stdout


def _snapshot(repository: pathlib.Path) -> tuple[str, str, str, str, str]:
    return (
        _output(repository, "rev-parse", "HEAD"),
        (repository / "tracked.txt").read_text(encoding="utf-8"),
        _output(repository, "diff", "--cached"),
        _output(repository, "diff"),
        _output(repository, "stash", "list"),
    )


@pytest.fixture(name="plugin")
def _plugin(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    local, seed, _remote = _create_git_pair(tmp_path)
    _git(local, "config", "rebase.autoStash", "true")
    (local / "staged.txt").write_text("base\n", encoding="utf-8")
    _git(local, "add", "staged.txt")
    _git(local, "commit", "-m", "staged base")
    _git(local, "push", "origin", "master")
    _git(seed, "pull", "--quiet", "origin", "master")
    monkeypatch.setattr(update_dotfiles_runtime, "DOTFILES_ROOT", tmp_path)
    return local, seed


def _advance_upstream(seed: pathlib.Path) -> None:
    (seed / "upstream.txt").write_text("upstream\n", encoding="utf-8")
    _git(seed, "add", "upstream.txt")
    _git(seed, "commit", "-m", "upstream")
    _git(seed, "push", "origin", "master")


def _make_dirty(local: pathlib.Path) -> None:
    (local / "staged.txt").write_text("staged edit\n", encoding="utf-8")
    _git(local, "add", "staged.txt")
    (local / "tracked.txt").write_text("unstaged edit\n", encoding="utf-8")


def test_dirty_plugin_with_incoming_commits_fails_without_touching_worktree(
    plugin: tuple[pathlib.Path, pathlib.Path], capsys: pytest.CaptureFixture[str]
) -> None:
    local, seed = plugin
    _advance_upstream(seed)
    _make_dirty(local)
    before = _snapshot(local)

    assert update_dotfiles_process.run_git_pull(1, 3, timeout=60, plugin=local) == 1

    assert _snapshot(local) == before
    assert not (local / "upstream.txt").exists()
    assert "未commitの変更があるため、上流の1件のcommitを取り込みませんでした" in capsys.readouterr().err


@pytest.mark.parametrize("dirty", [False, True])
def test_plugin_without_incoming_commits_succeeds_without_touching_worktree(
    plugin: tuple[pathlib.Path, pathlib.Path], dirty: bool
) -> None:
    local, _seed = plugin
    if dirty:
        _make_dirty(local)
    before = _snapshot(local)

    assert update_dotfiles_process.run_git_pull(1, 3, timeout=60, plugin=local) == 0

    assert _snapshot(local) == before


def test_clean_plugin_with_incoming_commits_is_rebased(plugin: tuple[pathlib.Path, pathlib.Path]) -> None:
    local, seed = plugin
    _advance_upstream(seed)

    assert update_dotfiles_process.run_git_pull(1, 3, timeout=60, plugin=local) == 0

    assert _output(local, "rev-parse", "HEAD") == _output(seed, "rev-parse", "HEAD")
    assert (local / "upstream.txt").read_text(encoding="utf-8") == "upstream\n"


@pytest.mark.parametrize("cause", ["dirty", "fetch"])
def test_failure_guidance_does_not_ask_for_pull_rebase(
    plugin: tuple[pathlib.Path, pathlib.Path], monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, cause: str
) -> None:
    local, seed = plugin
    _advance_upstream(seed)
    if cause == "dirty":
        _make_dirty(local)
    else:
        _git(local, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    (tmp_path / "plugins").mkdir()
    local.rename(tmp_path / "plugins" / "sample")
    failures: list[tuple[str, str]] = []
    monkeypatch.setattr(
        update_dotfiles_runtime, "continue_after_failure", lambda title, action, _detail=None: failures.append((title, action))
    )
    context = update_dotfiles._Context(args=argparse.Namespace(), total=3, git_timeout=60)  # noqa: SLF001  # pylint: disable=protected-access
    runner = update_dotfiles._runners(context)["dotfilesプラグインのgit pull"]  # noqa: SLF001  # pylint: disable=protected-access

    assert runner(typing.cast("update_dotfiles.update_dotfiles_stages.Stage", None)) == 0

    [(title, action)] = failures
    assert "sample" in title
    assert action.startswith("直前のエラー出力で原因を確かめ")
    assert "git status --short" in action
    assert "pull --rebase" not in action
