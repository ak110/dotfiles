import datetime
import pathlib
import subprocess

import pytest
import release_dotfiles
from agent_toolkit._testing import git_repository

_JST = datetime.timezone(datetime.timedelta(hours=9))


def _git(repo: pathlib.Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: pathlib.Path, name: str) -> str:
    (repo / name).parent.mkdir(parents=True, exist_ok=True)
    (repo / name).write_text(name + "\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m", name)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture(name="repo")
def _repo(tmp_path: pathlib.Path) -> pathlib.Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "--quiet", "--initial-branch=master")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "test")
    (repo / ".claude-plugin").mkdir()
    (repo / ".claude-plugin/marketplace.json").write_text(
        '{"plugins": [{"name": "demo", "source": "./demo"}]}\n', encoding="utf-8"
    )
    (repo / "demo/.claude-plugin").mkdir(parents=True)
    (repo / "demo/.claude-plugin/plugin.json").write_text('{"name": "demo", "version": "1.0.0"}\n', encoding="utf-8")
    master = _commit(repo, "released")
    _git(repo, "switch", "--quiet", "-c", "develop")
    for name in ("first", "demo/skill.md", "third"):
        _commit(repo, name)
    _git(repo, "update-ref", "refs/remotes/origin/master", master)
    _git(repo, "update-ref", "refs/remotes/origin/develop", "HEAD")
    return repo


def _run(repo: pathlib.Path, revision: str, finished: str) -> dict[str, str]:
    return {"headSha": _git(repo, "rev-parse", revision), "updatedAt": finished, "url": f"https://example.org/{revision}"}


def test_candidate_is_newest_commit_whose_ci_succeeded_by_cutoff(repo):
    runs = [
        _run(repo, "HEAD~2", "2026-12-04T21:40:00Z"),
        _run(repo, "HEAD~1", "2026-12-04T21:55:00Z"),
        _run(repo, "HEAD", "2026-12-04T22:10:00Z"),
    ]
    cutoff = datetime.datetime(2026, 12, 5, 7, 0, tzinfo=_JST)

    result = release_dotfiles.select_candidate(repo, cutoff, runs)

    assert result["candidate"] == _git(repo, "rev-parse", "HEAD~1")
    assert result["ci_run"] == "https://example.org/HEAD~1"
    assert result["unreleased_commits"] == 2
    bumps = result["plugins_to_bump"]
    assert isinstance(bumps, list) and len(bumps) == 1 and "demo" in bumps[0]
    assert result["statusline_changed"] is False


def test_candidate_ignores_runs_outside_develop_and_already_released(repo):
    cutoff = datetime.datetime(2026, 12, 5, 7, 0, tzinfo=_JST)
    _git(repo, "switch", "--quiet", "-c", "feature", "HEAD~3")
    feature = [_run(repo, _commit(repo, "feature"), "2026-12-04T21:00:00Z")]
    assert release_dotfiles.select_candidate(repo, cutoff, feature)["candidate"] is None
    _git(repo, "update-ref", "refs/remotes/origin/master", "refs/remotes/origin/develop")
    released = [_run(repo, "develop", "2026-12-04T21:00:00Z")]
    result = release_dotfiles.select_candidate(repo, cutoff, released)
    assert result["candidate"] is None and "未反映の変更が無い" in str(result["reason"])


def test_candidate_whose_new_content_is_only_a_merge_resolution(repo):
    cutoff = datetime.datetime(2026, 12, 5, 7, 0, tzinfo=_JST)
    released, candidate = git_repository.diverging_resolutions(repo)
    _git(repo, "update-ref", "refs/remotes/origin/master", released)
    _git(repo, "update-ref", "refs/remotes/origin/develop", candidate)

    result = release_dotfiles.select_candidate(repo, cutoff, [_run(repo, candidate, "2026-12-04T21:00:00Z")])

    assert result["candidate"] == candidate


def test_urgent_candidate_must_contain_the_fix(repo):
    cutoff = datetime.datetime(2026, 12, 5, 7, 0, tzinfo=_JST)
    _git(repo, "commit", "--quiet", "--allow-empty", "-m", "fix: 緊急\n\nWI: urgent.md")
    _git(repo, "update-ref", "refs/remotes/origin/develop", "HEAD")
    before_fix = [_run(repo, "HEAD~1", "2026-12-04T21:00:00Z")]

    pending = release_dotfiles.select_candidate(repo, cutoff, before_fix, ("urgent.md",))
    assert pending["candidate"] is None and "urgent.md" in str(pending["reason"])
    fixed = release_dotfiles.select_candidate(
        repo, cutoff, [*before_fix, _run(repo, "HEAD", "2026-12-04T21:30:00Z")], ("urgent.md",)
    )
    assert fixed["candidate"] == _git(repo, "rev-parse", "HEAD")
    with pytest.raises(ValueError, match="missing.md"):
        release_dotfiles.select_candidate(repo, cutoff, before_fix, ("missing.md",))


_FAKE_BUMP = """import json, pathlib, sys
path = pathlib.Path("demo/.claude-plugin/plugin.json")
data = json.loads(path.read_text())
assert sys.argv[1:] == ["--plugin", "demo", "patch"], sys.argv
data["version"] = "1.0.1"
path.write_text(json.dumps(data) + "\\n")
"""


def _prepare_origin(repo: pathlib.Path, tmp_path: pathlib.Path) -> tuple[pathlib.Path, str]:
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--quiet", "--bare", str(origin))
    (repo / "scripts").mkdir()
    (repo / "scripts/agent_toolkit_bump.py").write_text(_FAKE_BUMP, encoding="utf-8")
    (repo / "scripts/sync_generated_files.py").write_text("pass\n", encoding="utf-8")
    candidate = _commit(repo, "scripts/.keep")
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "--quiet", "origin", "master", "develop")
    _git(repo, "fetch", "--quiet", "origin")
    _git(repo, "switch", "--quiet", "master")
    _commit(repo, "hotfix")
    _git(repo, "push", "--quiet", "origin", "master")
    _git(repo, "fetch", "--quiet", "origin")
    _git(repo, "switch", "--quiet", "--detach", candidate)
    return origin, candidate


def test_prepare_bumps_with_candidate_scripts_and_pushes_release_branch(repo, tmp_path):
    origin, candidate = _prepare_origin(repo, tmp_path)

    result = release_dotfiles.prepare(repo, candidate, "release/2026-12-05-08", ["demo=patch"])

    head = str(result["head"])
    assert _git(origin, "rev-parse", "refs/heads/release/2026-12-05-08") == head
    assert _git(repo, "merge-base", "--is-ancestor", "origin/master", head) == ""
    assert '"1.0.1"' in _git(repo, "show", f"{head}:demo/.claude-plugin/plugin.json")
    assert not (repo / "scripts/release_dotfiles.py").exists()


def test_prepare_refuses_worktree_other_than_candidate(repo):
    head = _git(repo, "rev-parse", "HEAD~1")
    with pytest.raises(ValueError, match="HEADが候補"):
        release_dotfiles.prepare(repo, head, "release/2026-12-05-08", [])
    with pytest.raises(ValueError, match="release/で始める"):
        release_dotfiles.prepare(repo, _git(repo, "rev-parse", "HEAD"), "develop", [])


def test_prepare_refuses_release_branch_already_on_origin(repo, tmp_path):
    origin, candidate = _prepare_origin(repo, tmp_path)
    _git(repo, "push", "--quiet", "origin", "origin/develop:refs/heads/release/2026-12-05-08")
    existing = _git(origin, "rev-parse", "refs/heads/release/2026-12-05-08")

    with pytest.raises(ValueError, match="既にある"):
        release_dotfiles.prepare(repo, candidate, "release/2026-12-05-08", ["demo=patch"])

    assert _git(origin, "rev-parse", "refs/heads/release/2026-12-05-08") == existing
    assert _git(repo, "rev-parse", "HEAD") == candidate


@pytest.mark.parametrize("same_oid", [True, False])
def test_prepare_fails_when_release_branch_appears_before_push(repo, tmp_path, monkeypatch, same_oid):
    origin, candidate = _prepare_origin(repo, tmp_path)
    ref = "refs/heads/release/2026-12-05-08"
    original = release_dotfiles._git

    def racing_git(cwd: pathlib.Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        if args[0] == "push":
            source = args[-1].split(":", 1)[0] if same_oid else _git(repo, "rev-parse", "origin/develop")
            _git(repo, "push", "--quiet", "origin", f"{source}:{ref}")
        return original(cwd, *args, check=check)

    monkeypatch.setattr(release_dotfiles, "_git", racing_git)
    with pytest.raises(ValueError, match="新しく作れなかった"):
        release_dotfiles.prepare(repo, candidate, "release/2026-12-05-08", ["demo=patch"])

    expected = _git(repo, "rev-parse", "HEAD") if same_oid else _git(repo, "rev-parse", "origin/develop")
    assert _git(origin, "rev-parse", ref) == expected
