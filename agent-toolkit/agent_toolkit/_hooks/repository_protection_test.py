"""repository編集制約を両ホストの公開hook入力から検証する。"""

import json
import pathlib
import shlex

import pytest

from agent_toolkit._atk import managed_temp
from agent_toolkit._common import private_notes
from agent_toolkit._hooks import rules_context
from agent_toolkit._testing import git_repository as git
from agent_toolkit._testing.pretooluse_support import _run_hook_in_process, denial_reason


def _payload(repository: pathlib.Path, kind: str, *, target: pathlib.Path | None = None) -> dict:
    path = target or repository / "file.txt"
    data = {"cwd": str(repository), "session_id": "repository-protection"}
    if kind == "patch":
        return {
            **data,
            "turn_id": "turn",
            "tool_name": "apply_patch",
            "tool_input": {"command": f"*** Begin Patch\n*** Add File: {path}\n+text\n*** End Patch"},
        }
    if kind == "commit":
        return {**data, "tool_name": "Bash", "tool_input": {"command": "git commit --amend --no-edit"}}
    if kind == "NotebookEdit":
        return {**data, "tool_name": kind, "tool_input": {"notebook_path": str(path), "new_source": "text"}}
    return {
        **data,
        "tool_name": kind,
        "tool_input": {"file_path": str(path), "content": "text", "old_string": "", "new_string": "text"},
    }


@pytest.mark.parametrize(
    "edit, expected",
    [(None, "承認後"), ("awi", "agent-toolkit:draft-wi/SKILL.md"), ("deny", "ユーザーへ報告"), ("allow", None)],
)
@pytest.mark.parametrize("kind", ["Write", "Edit", "NotebookEdit", "patch", "commit"])
def test_public_edit_and_commit_protection(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    edit: str | None,
    expected: str | None,
    kind: str,
) -> None:
    repository = git.init_repository(tmp_path / "repo", origin="git@example.test:team/repo.git")
    settings = {} if edit is None else {"example.test/team/repo": {"edit": edit}}
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps(settings))
    result = _run_hook_in_process("pretooluse", _payload(repository, kind))
    assert result.returncode == 0 and not result.stderr
    if expected:
        reason = denial_reason(result)
        assert expected in reason
    else:
        assert json.loads(result.stdout or "{}").get("hookSpecificOutput", {}).get("permissionDecision") != "deny"


@pytest.mark.parametrize(
    ("command", "denied"),
    [
        ("(cd repo; cat <<EOF\n$(git commit -m test)\nEOF\n)", True),
        ("(cd repo; cat <<EOF\n`git commit -m test`\nEOF\n)", True),
        ("(cd repo; cat <<'EOF'\n$(git commit -m test)\nEOF\n)", False),
        ("(cd repo; cat <<EOF\n\\$(git commit -m test)\nEOF\n)", False),
        ('x=$(cd repo; cat <<EOF\nliteral ) "\n$(git commit -m test)\nEOF\n)', True),
    ],
)
def test_commit_in_heredoc_expands_in_its_own_scope(tmp_path, monkeypatch, command, denied):
    git.init_repository(tmp_path / "repo", origin="git@example.test:team/repo.git")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", '{"example.test/team/repo": {"edit": "deny"}}')
    payload = {
        "cwd": str(tmp_path),
        "session_id": "repository-protection",
        "tool_name": "Bash",
        "tool_input": {"command": command},
    }
    result = _run_hook_in_process("pretooluse", payload)
    assert result.returncode == 0 and not result.stderr
    specific = json.loads(result.stdout or "{}").get("hookSpecificOutput", {})
    if denied:
        assert "example.test/team/repoはdenyのため直接編集できない" in denial_reason(result)
    else:
        assert specific.get("permissionDecision") != "deny"


@pytest.mark.parametrize("origin", [None, "https://example.test/team/repo.git"])
def test_allowed_worktree_and_exempt_paths(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, origin: str | None) -> None:
    repository = git.init_repository(tmp_path / "repo", origin=origin, commit_message="初期履歴")
    linked = tmp_path / "linked"
    git.run_git(repository, "worktree", "add", "-b", "linked", str(linked))
    repo_id = "example.test/team/repo" if origin else str(repository)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps({repo_id: {"edit": "allow"}}))
    for kind in ("patch", "commit"):
        result = _run_hook_in_process("pretooluse", _payload(linked, kind))
        assert result.returncode == 0
        assert json.loads(result.stdout or "{}").get("hookSpecificOutput", {}).get("permissionDecision") != "deny"
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", "{}")
    for root in (tmp_path / "outside", private_notes.default_private_notes(), managed_temp.temp_root_path() / "session-test"):
        root.mkdir(parents=True, exist_ok=True)
        if root.name != "outside":
            git.init_repository(root)
        result = _run_hook_in_process("pretooluse", _payload(root, "Write"))
        assert result.returncode == 0
        assert json.loads(result.stdout or "{}").get("hookSpecificOutput", {}).get("permissionDecision") != "deny"


@pytest.mark.parametrize(
    "command",
    [
        "git -C {target} commit --amend --no-edit",
        "cd {target} && git commit --amend --no-edit",
        "git --git-dir={target}/.git --work-tree={target} commit --amend --no-edit",
        "git --git-dir={target}/.git commit --amend --no-edit",
        "git -C {target} commit --fixup HEAD",
        "echo literal && git -C {target} commit -m text",
    ],
)
def test_commit_location_is_checked(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, command: str) -> None:
    """shellのcd・gitの対象指定とメッセージ非変更commitにも同じ拒否を適用する。"""
    allowed = git.init_repository(managed_temp.temp_root_path() / "allowed")
    target = git.init_repository(tmp_path / "denied", origin="https://example.test/team/denied.git")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", "{}")
    payload = {
        "tool_name": "Bash",
        "cwd": str(allowed),
        "tool_input": {"command": command.format(target=shlex.quote(str(target)))},
    }
    assert "example.test/team/denied" in denial_reason(_run_hook_in_process("pretooluse", payload))


@pytest.mark.parametrize(
    "command",
    [
        "GIT_DIR={target}/.git git commit --amend --no-edit",
        "env GIT_WORK_TREE={target} git commit --amend --no-edit",
        "GIT_COMMON_DIR={target}/.git bash -c 'git commit --amend --no-edit'",
        "env GIT_DIR={target}/.git bash -c 'env GIT_WORK_TREE={target} git commit --amend --no-edit'",
        "export GIT_DIR={target}/.git; git commit --amend --no-edit",
        "GIT_DIR={target}/.git; export GIT_DIR; git commit --amend --no-edit",
        "declare -x GIT_WORK_TREE={target}; git commit --amend --no-edit",
        "set -a; GIT_COMMON_DIR={target}/.git; git commit --amend --no-edit",
        "export GIT_DIR={target}/.git; bash -c 'git commit --amend --no-edit'",
        "{{ export GIT_DIR={target}/.git; }}; git commit --amend --no-edit",
    ],
)
def test_commit_with_repository_environment_is_not_assumed_to_use_cwd(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    """前置代入と子シェルの継承を失わず、未解決のcommit先をallowと推定しない。"""
    allowed = git.init_repository(managed_temp.temp_root_path() / "allowed")
    target = git.init_repository(tmp_path / "denied", origin="https://example.test/team/denied.git")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", "{}")
    result = _run_hook_in_process(
        "pretooluse",
        {"tool_name": "Bash", "cwd": str(allowed), "tool_input": {"command": command.format(target=shlex.quote(str(target)))}},
    )
    reason = denial_reason(result)
    assert "環境変数" in reason and "git -C" in reason and "--git-dir" in reason


@pytest.mark.parametrize("edit", [None, "awi", "deny", "allow"])
def test_git_dir_exemption_uses_repository_storage(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, edit: str | None
) -> None:
    allowed = git.init_repository(managed_temp.temp_root_path() / "allowed")
    target = git.init_repository(tmp_path / "target", origin="https://example.test/team/target.git")
    settings = {} if edit is None else {"example.test/team/target": {"edit": edit}}
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps(settings))
    for repository, blocked in ((target, edit != "allow"), (allowed, False)):
        result = _run_hook_in_process(
            "pretooluse",
            {
                "tool_name": "Bash",
                "cwd": str(allowed),
                "tool_input": {"command": f"git --git-dir={shlex.quote(str(repository / '.git'))} commit --amend --no-edit"},
            },
        )
        if blocked:
            assert "example.test/team/target" in denial_reason(result)
        else:
            assert result.returncode == 0 and not result.stderr
            assert json.loads(result.stdout or "{}").get("hookSpecificOutput", {}).get("permissionDecision") != "deny"


@pytest.mark.parametrize(
    "command",
    [
        "(export GIT_DIR=/elsewhere); git commit --amend --no-edit",
        "bash -c 'export GIT_DIR=/elsewhere'; git commit --amend --no-edit",
        "env GIT_DIR=/elsewhere true; git commit --amend --no-edit",
        "git commit --amend --no-edit; export GIT_DIR=/elsewhere",
    ],
)
def test_repository_environment_does_not_taint_independent_commit(monkeypatch: pytest.MonkeyPatch, command: str) -> None:
    """子環境と後続だけの代入を、作用しないcommitへ広げない。"""
    repository = git.init_repository(managed_temp.temp_root_path() / "allowed")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", "{}")
    result = _run_hook_in_process(
        "pretooluse", {"tool_name": "Bash", "cwd": str(repository), "tool_input": {"command": command}}
    )
    assert result.returncode == 0 and not result.stderr
    assert json.loads(result.stdout or "{}").get("hookSpecificOutput", {}).get("permissionDecision") != "deny"


@pytest.mark.parametrize(
    "layout, expected",
    [
        ("isolated", None),
        ("bare-outside", "リポジトリの編集可否を確認できない"),
        ("missing-origin", "リポジトリの編集可否を確認できない"),
        ("worktree-outside", "リポジトリの編集可否を確認できない"),
        ("origin-not-bare", "リポジトリの編集可否を確認できない"),
        ("origin-inside-bare", "リポジトリの編集可否を確認できない"),
        ("windows-slash", "直接編集できない"),
        ("windows-backslash", "リポジトリの編集可否を確認できない"),
    ],
)
def test_isolated_queue_with_local_bare_origin(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, layout: str, expected: str | None
) -> None:
    area = managed_temp.temp_root_path() / f"sandbox-{tmp_path.name}"
    bare_root = tmp_path if layout == "bare-outside" else area
    bare = bare_root / "notes-remote.git"
    if layout == "origin-not-bare":
        bare = git.init_repository(area / "notes-remote", initial_branch="main")
    elif layout == "origin-inside-bare":
        git.init_bare_repository(bare)
        bare = bare / "hooks"
    elif layout != "missing-origin":
        git.init_bare_repository(bare)
    clone_root = tmp_path if layout == "worktree-outside" else area
    origin = {"windows-slash": "C:/verify/notes-remote", "windows-backslash": "C:\\verify\\notes-remote"}.get(layout, str(bare))
    clone = git.init_repository(clone_root / "private-notes", initial_branch="main", origin=origin)
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", "{}")
    payload = {
        "tool_name": "Bash",
        "cwd": str(tmp_path),
        "tool_input": {"command": f"git -C {shlex.quote(str(clone))} commit --quiet --allow-empty -m init"},
    }
    result = _run_hook_in_process("pretooluse", payload)
    if expected:
        assert expected in denial_reason(result)
    else:
        assert result.returncode == 0 and not result.stderr
        assert json.loads(result.stdout or "{}").get("hookSpecificOutput", {}).get("permissionDecision") != "deny"


def test_exempt_worktree_does_not_exempt_external_repository_storage(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = git.init_repository(tmp_path / "target", origin="https://example.test/team/target.git", commit_message="初期履歴")
    linked = managed_temp.temp_root_path() / "linked"
    git.run_git(target, "worktree", "add", "-b", "linked", str(linked))
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", "{}")
    assert "example.test/team/target" in denial_reason(_run_hook_in_process("pretooluse", _payload(linked, "commit")))


@pytest.mark.parametrize("reverse", [False, True])
def test_patch_move_checks_both_paths(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, reverse: bool) -> None:
    allowed = git.init_repository(tmp_path / "allowed", origin="https://example.test/team/allowed.git")
    denied = git.init_repository(tmp_path / "denied", origin="https://example.test/team/denied.git")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps({"example.test/team/allowed": {"edit": "allow"}}))
    source, target = (denied, allowed) if reverse else (allowed, denied)
    patch = f"*** Begin Patch\n*** Update File: {source}/a.txt\n*** Move to: {target}/b.txt\n@@\n-old\n+new\n*** End Patch"
    result = _run_hook_in_process(
        "pretooluse",
        {
            "tool_name": "apply_patch",
            "turn_id": "turn",
            "cwd": str(allowed),
            "tool_input": {"command": patch},
        },
    )
    assert "example.test/team/denied" in denial_reason(result)


def test_symlink_and_unrelated_missing_worktree(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    allowed = git.init_repository(tmp_path / "allowed", origin="https://example.test/team/allowed.git")
    denied = git.init_repository(tmp_path / "denied", origin="https://example.test/team/denied.git")
    settings = {
        "example.test/team/allowed": {"edit": "allow"},
        "example.test/team/stale": {"edit": "allow", "process_loop": True, "path": str(tmp_path / "missing")},
    }
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps(settings))
    (denied / "file.txt").write_text("text", encoding="utf-8")
    (allowed / "link").symlink_to(denied, target_is_directory=True)
    result = _run_hook_in_process("pretooluse", _payload(allowed, "Write", target=allowed / "link" / "file.txt"))
    assert "example.test/team/denied" in denial_reason(result)
    (denied / "link").symlink_to(allowed / "new.txt")
    result = _run_hook_in_process("pretooluse", _payload(denied, "patch", target=denied / "link"))
    assert "example.test/team/denied" in denial_reason(result)
    result = _run_hook_in_process("pretooluse", _payload(allowed, "Write"))
    assert json.loads(result.stdout or "{}").get("hookSpecificOutput", {}).get("permissionDecision") != "deny"


def test_plain_shell_write_is_not_blocked(tmp_path: pathlib.Path) -> None:
    repository = git.init_repository(tmp_path / "unregistered")
    result = _run_hook_in_process(
        "pretooluse",
        {
            "tool_name": "Bash",
            "cwd": str(repository),
            "tool_input": {"command": "printf text > file.txt"},
        },
    )
    assert result.returncode == 0
    assert json.loads(result.stdout or "{}").get("hookSpecificOutput", {}).get("permissionDecision") != "deny"


@pytest.mark.parametrize("delegated", [False, True])
def test_session_start_notifies_delegates(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    delegated: bool,
) -> None:
    repository = git.init_repository(tmp_path / "repo", origin="https://example.test/team/repo.git")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps({"example.test/team/repo": {"edit": "awi"}}))
    if delegated:
        monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    assert rules_context.main(json.dumps({"hook_event_name": "SessionStart", "source": "startup", "cwd": str(repository)})) == 0
    context = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert "example.test/team/repo" in context and "agent-toolkit:draft-wi/SKILL.md" in context


@pytest.mark.parametrize(
    "options",
    ["-C {target}", "--no-pager -C {target}", "--git-dir={git_dir} --work-tree {target}"],
)
@pytest.mark.parametrize(
    "target_kind, expected",
    [
        ("allowed", None),
        ("denied", "example.test/team/denied"),
        ("relative", "コミット先のリポジトリを解決できない"),
        ("missing", "コミット先のリポジトリを解決できない"),
        ("outside", "コミット先のリポジトリを解決できない"),
    ],
)
def test_codex_commit_after_unknown_cwd(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, options: str, target_kind: str, expected: str | None
) -> None:
    allowed = git.init_repository(tmp_path / "allowed", origin="https://example.test/team/allowed.git")
    denied = git.init_repository(tmp_path / "denied", origin="https://example.test/team/denied.git")
    outside = tmp_path / "outside"
    outside.mkdir()
    targets = {
        "allowed": allowed,
        "denied": denied,
        "relative": pathlib.Path("../allowed"),
        "missing": allowed / "missing",
        "outside": outside,
    }
    monkeypatch.setenv(
        "AGENT_TOOLKIT_CONFIG_REPOSITORIES",
        json.dumps({"example.test/team/allowed": {"edit": "allow"}, "example.test/team/denied": {"edit": "deny"}}),
    )
    target = targets[target_kind]
    git_options = options.format(target=shlex.quote(str(target)), git_dir=shlex.quote(str(target / ".git")))
    payload = {
        "hook_event_name": "PreToolUse",
        "session_id": "repository-protection",
        "turn_id": "turn",
        "tool_name": "Bash",
        "cwd": str(denied),
        "tool_input": {
            "command": f'uvx "$CHECK" && git {git_options} commit --amend --no-edit',
        },
    }
    result = _run_hook_in_process("pretooluse", payload)
    assert result.returncode == 0 and not result.stderr
    if expected:
        reason = denial_reason(result)
        assert expected in reason
        if target_kind in {"relative", "missing", "outside"}:
            assert str(target) in reason
            assert {
                "relative": "相対指定",
                "missing": "対象のパスが実在しません",
                "outside": "Git作業ツリーの外",
            }[target_kind] in reason
    else:
        assert json.loads(result.stdout or "{}").get("hookSpecificOutput", {}).get("permissionDecision") != "deny"


@pytest.mark.parametrize("parent", [".", "x" * 161], ids=["usual-path", "long-path"])
def test_unconfirmed_commit_does_not_incriminate_valid_worktree(tmp_path, monkeypatch, parent):
    allowed = git.init_repository(tmp_path / "allowed", origin="https://example.test/team/allowed.git")
    missing = tmp_path / parent / "missing-git-dir"
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", '{"example.test/team/allowed": {"edit": "allow"}}')
    payload = {
        "session_id": "repository-protection",
        "turn_id": "turn",
        "tool_name": "Bash",
        "cwd": str(allowed),
        "tool_input": {
            "command": f'uvx "$CHECK" && git --git-dir={shlex.quote(str(missing))} '
            f"--work-tree {shlex.quote(str(allowed))} commit --amend --no-edit",
        },
    }
    result = _run_hook_in_process("pretooluse", payload)
    assert result.returncode == 0 and not result.stderr
    reason = denial_reason(result)
    assert f"--git-dir {str(missing)!r}。対象のパスが実在しません" in reason
    assert "作業ツリーの外" not in reason and "--work-tree" not in reason.split("指定した対象:")[1]


def _orchestrator(monkeypatch: pytest.MonkeyPatch, session_id: str = "orchestrator-session") -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION", "1")
    monkeypatch.setenv("AGENT_TOOLKIT_PROCESS_LOOP_SESSION_ID", session_id)
    monkeypatch.delenv("AGENT_TOOLKIT_DELEGATED_SESSION", raising=False)
    monkeypatch.delenv("AGENT_TOOLKIT_OWNER_SESSION", raising=False)


def _decision(payload: dict) -> str | None:
    result = _run_hook_in_process("pretooluse", payload)
    assert result.returncode == 0 and not result.stderr
    if json.loads(result.stdout or "{}").get("hookSpecificOutput", {}).get("permissionDecision") != "deny":
        return None
    return denial_reason(result)


@pytest.mark.parametrize(
    ("command", "name", "guidance"),
    [
        ('git -C "$R" commit', "$R", "展開しません"),
        ("cd ~/x && git commit", "~/x", "展開しません"),
        ('uvx "$CHECK" && git init {new} && git -C {new} commit', "new", "別の呼び出し"),
    ],
)
def test_commit_denial_explains_the_unresolved_target(tmp_path, command, name, guidance):
    payload = {
        "cwd": str(tmp_path),
        "tool_name": "Bash",
        "tool_input": {"command": command.format(new=shlex.quote(str(tmp_path / "new")))},
    }
    reason = _decision(payload)
    assert reason and "コミット先のリポジトリを解決できない。" in reason
    assert name in reason and guidance in reason
    if name != "new":
        assert "絶対パス" in reason


def test_commit_denial_marks_an_abbreviated_unresolved_word(tmp_path):
    expression = "$ROOT/" + "x" * 161 + "/project"
    reason = _decision(
        {
            "cwd": str(tmp_path),
            "tool_name": "Bash",
            "tool_input": {"command": f"git -C {expression} commit"},
        }
    )
    assert reason is not None
    assert "解決できなかった語: '$ROOT/" in reason
    assert "'…。変数やチルダ" in reason
    assert "/project" not in reason


@pytest.mark.parametrize("kind", ["Write", "Edit", "NotebookEdit", "patch", "commit"])
def test_orchestrator_cannot_write_registered_repository(tmp_path, monkeypatch, kind):
    """巡回の統括は、編集を許可した登録リポジトリとそのworktreeでも、編集ツールとcommitを使えない。  pyfltr: allow-comment"""
    repository = git.init_repository(tmp_path / "repo", origin="https://example.test/team/repo.git", commit_message="初期履歴")
    linked = tmp_path / "linked"
    git.run_git(repository, "worktree", "add", "-b", "linked", str(linked))
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", '{"example.test/team/repo": {"edit": "allow"}}')
    _orchestrator(monkeypatch)
    for target in (repository, linked):
        payload = {**_payload(target, kind), "session_id": "orchestrator-session"}
        reason = _decision(payload)
        assert reason is not None and "巡回の統括は登録リポジトリexample.test/team/repo" in reason


@pytest.mark.parametrize(
    ("command", "denied"),
    [
        ("git -C {target} merge other", True),
        ("git -C {target} push origin HEAD", True),
        ("cd {target} && git reset --hard HEAD", True),
        ("git -C {target} checkout -- file.txt", True),
        ("git -C {target} cherry-pick HEAD", True),
        ("git -C {target} status", False),
        ("git -C {target} log --oneline -1", False),
        ("git -C {target} worktree remove {target}-lane", False),
        ("git -C {target} worktree prune", False),
        ('git -C "$UNKNOWN" merge other', False),
    ],
)
def test_orchestrator_git_writes_are_denied_but_reads_and_cleanup_pass(tmp_path, monkeypatch, command, denied):
    """統括のgitの書き込みは登録リポジトリで止め、読み取り・worktreeの回収・未解決の対象は通す。  pyfltr: allow-comment"""
    target = git.init_repository(tmp_path / "repo", origin="https://example.test/team/repo.git", commit_message="初期履歴")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", '{"example.test/team/repo": {"edit": "allow"}}')
    _orchestrator(monkeypatch)
    payload = {
        "cwd": str(tmp_path),
        "session_id": "orchestrator-session",
        "tool_name": "Bash",
        "tool_input": {"command": command.format(target=shlex.quote(str(target)))},
    }
    reason = _decision(payload)
    assert (reason is not None and "巡回の統括" in reason) is denied


def test_orchestrator_may_write_records_and_unregistered_paths(tmp_path, monkeypatch):
    """統括はmanaged-tempの記録と、登録リポジトリの外のファイルへ書き込める。  pyfltr: allow-comment"""
    git.init_repository(tmp_path / "repo", origin="https://example.test/team/repo.git")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", '{"example.test/team/repo": {"edit": "allow"}}')
    _orchestrator(monkeypatch)
    records = managed_temp.temp_root_path() / "session-orchestrator"
    records.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    for root in (records, outside):
        assert _decision({**_payload(root, "Write"), "session_id": "orchestrator-session"}) is None


@pytest.mark.parametrize("case", ["other-session", "delegated"])
def test_writes_by_other_sessions_follow_registration(tmp_path, monkeypatch, case):
    """統括と異なる会話と、統括の環境を継いだ委譲先は、登録の編集可否だけで判定する。  pyfltr: allow-comment"""
    repository = git.init_repository(tmp_path / "repo", origin="https://example.test/team/repo.git", commit_message="初期履歴")
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", '{"example.test/team/repo": {"edit": "allow"}}')
    _orchestrator(monkeypatch)
    session_id = "orchestrator-session"
    if case == "delegated":
        monkeypatch.setenv("AGENT_TOOLKIT_DELEGATED_SESSION", "1")
    else:
        session_id = "lane-session"
    for kind in ("Write", "commit"):
        assert _decision({**_payload(repository, kind), "session_id": session_id}) is None
    merge = {
        "cwd": str(repository),
        "session_id": session_id,
        "tool_name": "Bash",
        "tool_input": {"command": "git merge --ff-only HEAD"},
    }
    assert _decision(merge) is None
