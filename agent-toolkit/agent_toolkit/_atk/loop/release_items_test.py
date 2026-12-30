import pathlib
import subprocess
from unittest import mock

import pytest

from agent_toolkit._atk import config_settings
from agent_toolkit._atk.loop import release_items
from agent_toolkit._atk.wi import entry_index
from agent_toolkit._atk.wi.constants import WI_STATES
from agent_toolkit._testing import scheduled_release_support
from agent_toolkit._testing.process_loop_snapshot_support import git, write_wi


def test_pending_adoptions(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "develop")
    scheduled_release_support.configure(repo)
    remote = tmp_path / "origin.git"
    git(repo, "init", "--bare", str(remote))
    git(repo, "remote", "add", "origin", str(remote))
    ids = []
    for ref in ("master", "develop"):
        git(repo, "commit", "--allow-empty", "-m", ref)
        git(repo, "push", "origin", f"HEAD:refs/heads/{ref}")
        ids.append(subprocess.check_output(["git", "rev-parse", "--short=10", "HEAD"], cwd=repo, text=True).strip())
    name = "github.com/example/repo"
    target = config_settings.ConfiguredRepository(name, repo, repo / ".git")
    monkeypatch.setattr(config_settings, "repository_settings", lambda **_: {})
    monkeypatch.setattr(config_settings, "resolve_configured_repositories", lambda **_: (target,))
    notes = tmp_path / "notes"
    for i, (state, oid) in enumerate((("adopted", ids[0]), ("adopted", ids[1]), ("processing", ids[1]))):
        write_wi(
            notes / "2026" / "12" / f"20261212-192036-00{i}.md",
            frontmatter=f"target_repo: {name}\ntype: awi\nstate: {state}",
            body=f"# 表題{i}\n\n## 処理結果\n\n- 対応commit: {oid}\n",
        )
    write_wi(
        notes / "2026" / "12" / "20261212-192036-003.md",
        frontmatter=f"target_repo: {name}\ntype: awi\nstate: adopted",
        body=f"# 例示\n\n## 例\n- 対応commit: {ids[1]}\n\n## 処理結果\n- 対応commit: {ids[0]}\n",
    )
    entries, warnings = entry_index.EntryIndex(notes, cache_path=None).scan(WI_STATES)
    assert not warnings
    with mock.patch.object(release_items.sections, "adopted_commits", wraps=release_items.sections.adopted_commits) as parse:
        assert release_items.collect(entries) == {name: [{"filename": "20261212-192036-001.md", "title": "表題1"}]}
    assert all("# 表題0" not in call.args[0] for call in parse.call_args_list)
    git(remote, "update-ref", "refs/heads/master", "refs/heads/develop")
    assert release_items.collect(entries) == {name: []}
    pyproject = repo / "pyproject.toml"
    pyproject.unlink()
    assert release_items.collect(entries) == {}, "リリースの設定がないリポジトリは対象にしない"
    scheduled_release_support.configure(repo)
    remote.rename(tmp_path / "offline")
    assert release_items.collect(entries) is None
    repo.rename(tmp_path / "unavailable")
    assert release_items.collect(entries) is None
