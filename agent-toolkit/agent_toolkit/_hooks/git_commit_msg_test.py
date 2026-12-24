import base64
import json
import os
import pathlib
import shlex
import subprocess
import sys
from unittest.mock import Mock

import pytest

from agent_toolkit._common import commit_hook_environment, next_action
from agent_toolkit._git import command as git_command
from agent_toolkit._hooks import git_commit_msg
from agent_toolkit._hooks.pretooluse.shell_checks_git import commit_input_unchanged_by_options
from agent_toolkit._testing.git_repository import init_repository

pytestmark = pytest.mark.windows

_BAD = "試験\n\n20261126-123456-001.md"
_TRAILER = "Co-Authored-By: テスト用モデル <noreply@example.com>"
_GOOD = "試験"


@pytest.fixture(name="repo")
def _repo_fixture(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    checkout = init_repository(tmp_path / "repo", commit_message="基点")
    hooks = tmp_path / "hook entry's"
    hooks.mkdir()
    package = pathlib.Path(git_commit_msg.__file__).resolve().parents[2]
    runner = shlex.quote(sys.executable.replace("\\", "/"))
    module = shlex.quote(str(pathlib.Path(git_commit_msg.__file__).resolve().as_posix()))
    directory = shlex.quote(hooks.as_posix())
    for name in ("pre-commit", "commit-msg"):
        wrapper = hooks / name
        wrapper.write_text(f'#!/bin/sh\nexec {runner} {module} {directory} {name} "$PWD" "$@"\n', encoding="utf-8")
        wrapper.chmod(0o755)
    monkeypatch.setenv(commit_hook_environment.HOOKS_ENV, str(hooks))
    monkeypatch.setenv("PYTHONPATH", str(package))
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'color.ui'='never' " + commit_hook_environment.config_parameter(hooks))
    _register(monkeypatch, checkout, "allow")
    return checkout


def _register(monkeypatch: pytest.MonkeyPatch, repository: pathlib.Path, edit: str) -> None:
    monkeypatch.setenv("AGENT_TOOLKIT_CONFIG_REPOSITORIES", json.dumps({str(repository.resolve()): {"edit": edit}}))


def _assert_no_notice(result: subprocess.CompletedProcess[str]) -> None:
    # Windowsでは、hookを始めるGit付属のbashが、無関係な警告をまれに標準エラーへ書く。  # pyfltr: allow-comment
    assert next_action.WARNING_PREFIX not in result.stderr, result.stderr
    assert next_action.NEXT_ACTION_PREFIX not in result.stderr, result.stderr


def _git(repo: pathlib.Path, *arguments: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *arguments], cwd=repo, input=stdin, capture_output=True, text=True, check=False, timeout=20)


@pytest.mark.parametrize("kind", ["direct", "function", "file", "stdin"])
def test_warns_about_same_git_body_in_every_input(repo: pathlib.Path, kind: str) -> None:

    def attempt(message: str) -> subprocess.CompletedProcess[str]:
        if kind == "direct":
            return _git(repo, "commit", "--allow-empty", "-m", message)
        if kind == "stdin":
            return _git(repo, "commit", "--allow-empty", "-F", "-", stdin=message)
        if kind == "file":
            file = repo / "message.txt"
            file.write_text(message, encoding="utf-8")
            return _git(repo, "commit", "--allow-empty", "-F", str(file))
        return subprocess.run(
            ["sh", "-c", 'assemble() { message=$1; git commit --allow-empty -m "$message"; }; assemble "$TEST_COMMIT_MESSAGE"'],
            cwd=repo,
            env={**os.environ, "TEST_COMMIT_MESSAGE": message},
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )

    result = attempt(_BAD)
    assert result.returncode == 0, result.stderr
    assert "20261126-123456-001.md" in result.stderr
    assert _git(repo, "show", "-s", "--format=%B").stdout.rstrip() == _BAD
    result = attempt(_GOOD)
    assert result.returncode == 0, result.stderr
    _assert_no_notice(result)
    assert _git(repo, "show", "-s", "--format=%B").stdout.rstrip() == _GOOD


@pytest.mark.parametrize("edit", ["allow", "deny"])
def test_pre_commit_checks_the_repository_that_the_command_text_does_not_name(
    repo: pathlib.Path, monkeypatch: pytest.MonkeyPatch, edit: str
) -> None:
    """文字列から行き先を読めないcommitも実際の作業ツリーで止め、プログラムが作るcommitは止めない。  pyfltr: allow-comment"""
    _register(monkeypatch, repo, edit)
    before = _git(repo, "rev-parse", "HEAD").stdout
    result = subprocess.run(
        ["sh", "-c", 'W=$PWD; cd "$W"; git commit --allow-empty -m 試験; exit $?'],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=20,
    )
    denied = edit == "deny"
    assert (result.returncode != 0) is denied, result.stderr
    assert ("直接編集できない" in result.stderr) is denied
    assert (_git(repo, "rev-parse", "HEAD").stdout == before) is denied
    assert _git(repo, "commit", "--allow-empty", "-m", _GOOD).returncode == 0


def _encoded(script: str) -> str:
    return base64.b64encode(script.encode("utf-16-le")).decode()


@pytest.mark.parametrize(
    ("name", "arguments", "written"),
    [
        ("pwsh.exe", ["-NoProfile", "-Command", "cd $d; git commit -m x"], True),
        ("powershell.exe", ["-ExecutionPolicy", "Bypass", "-c", "cd $d; git commit -m x"], True),
        ("powershell.exe", ["-NoProfile", "cd $d; git commit -m x"], True),
        ("pwsh.exe", ["-NonInteractive", "-EncodedCommand", _encoded("cd $d; git commit -m x")], True),
        ("cmd.exe", ["/d", "/s", "/c", "cd %D% && git commit -m x"], True),
        ("pwsh.exe", ["-NoProfile", "-File", "commit.ps1"], False),
        ("pwsh.exe", ["commit.ps1"], False),
        ("pwsh.exe", ["-EncodedCommand", _encoded("uv run pytest")], False),
        ("cmd.exe", ["/c", "uv run pytest"], False),
        ("pwsh.exe", [], False),
        ("python.exe", ["-c", "commit"], False),
        ("bash.exe", ["-c", "-l", "cd $d; git commit -m x"], True),
        ("sh.exe", ["-c", '. "$1"; shift; exec git "$@"', "sh", "session.env", "commit"], False),
    ],
)
def test_shell_commit_is_told_from_a_program_commit(
    monkeypatch: pytest.MonkeyPatch, name: str, arguments: list[str], written: bool
) -> None:
    chain = [("sh.exe", []), ("git.exe", ["commit"]), (name, arguments), ("node.exe", [])]
    parents = [Mock(**{"name.return_value": item, "cmdline.return_value": [item, *args]}) for item, args in chain]
    monkeypatch.setattr(git_commit_msg.process_scan, "ancestors_of", lambda process: iter(parents))
    assert git_commit_msg._commit_written_in_shell_command() is written


@pytest.mark.parametrize("kind", ["message", "file", "stdin"])
def test_forwards_pre_commit_before_warning_about_final_body(repo: pathlib.Path, kind: str) -> None:
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nprintf 'heavy hook ran\\n' >&2\n", encoding="utf-8")
    hook.chmod(0o755)

    def attempt(body: str) -> subprocess.CompletedProcess[str]:
        if kind == "file":
            message = repo / "message"
            message.write_text(body, encoding="utf-8")
            return _git(repo, "commit", "--allow-empty", "-F", str(message))
        if kind == "stdin":
            return _git(repo, "commit", "--allow-empty", "-F", "-", stdin=body)
        return _git(repo, "commit", "--allow-empty", "-m", body)

    warned = attempt(_BAD)
    assert warned.returncode == 0, warned.stderr
    assert warned.stderr.count("heavy hook ran") == 1
    assert warned.stderr.count("20261126-123456-001.md") == 1
    accepted = attempt(_GOOD)
    assert accepted.returncode == 0, accepted.stderr
    assert accepted.stderr.count("heavy hook ran") == 1


@pytest.mark.parametrize("status", [0, 42])
def test_existing_commit_msg_uses_original_config_and_can_rewrite(repo: pathlib.Path, status: int) -> None:
    original = repo / "my-hooks"
    original.mkdir()
    assert _git(repo, "config", "--local", "core.hooksPath", "my-hooks").returncode == 0
    hook = original / "commit-msg"
    warning = '<atk-auto source="fixture-commit-msg" kind="warn">追加確認の案内</atk-auto>'
    notice = f"printf '%s\\n' {shlex.quote(warning)} >&2\n" if status == 0 else ""
    hook.write_text(
        "#!/bin/sh\n"
        '[ -n "$1" ] && [ "$(git config --get color.ui)" = never ] || exit 43\n'
        "printf '%s\\n' 試験 > \"$1\"\n"
        f"{notice}"
        f"exit {status}\n",
        encoding="utf-8",
    )
    hook.chmod(0o755)
    before = (repo / ".git" / "config").read_bytes()
    result = _git(repo, "commit", "--allow-empty", "-F", "-", stdin=_BAD)
    assert (repo / ".git" / "config").read_bytes() == before
    if status:
        assert result.returncode != 0
        assert "警告:" not in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert result.stderr.splitlines().count(warning) == 1
        assert _git(repo, "show", "-s", "--format=%B").stdout.rstrip() == _GOOD


def test_existing_commit_msg_rewrite_is_warned(repo: pathlib.Path) -> None:
    hook = repo / ".git" / "hooks" / "commit-msg"
    hook.write_text(f'#!/bin/sh\nprintf "%s\\n" {shlex.quote(_BAD)} > "$1"\n', encoding="utf-8")
    hook.chmod(0o755)
    result = _git(repo, "commit", "--allow-empty", "-m", _GOOD)
    assert result.returncode == 0, result.stderr
    assert "20261126-123456-001.md" in result.stderr
    assert _git(repo, "show", "-s", "--format=%B").stdout.rstrip() == _BAD


def _git_notifies_initial_head(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> bool:
    probe = tmp_path / "probe"
    probe.mkdir()
    hooks = tmp_path / "probe-hooks"
    hooks.mkdir()
    hook = hooks / "reference-transaction"
    hook.write_text('#!/bin/sh\ncat >> "$TEST_REF_PROBE"\n', encoding="utf-8")
    hook.chmod(0o755)
    events = probe / "events"
    monkeypatch.setenv("TEST_REF_PROBE", events.as_posix())
    result = _git(probe, "-c", f"core.hooksPath={hooks.as_posix()}", "init", "--template=", "--initial-branch=example")
    assert result.returncode == 0, result.stderr
    return _contains_head_update(events.read_text(encoding="ascii") if events.exists() else "")


def _contains_head_update(updates: str) -> bool:
    return any(len(fields) == 3 and fields[2] == "HEAD" for fields in (line.split() for line in updates.splitlines()))


def _assert_ref_event(log_dir: pathlib.Path, phase: str, project: pathlib.Path, update_fields: list[str]) -> None:
    location, update = (log_dir / phase).read_text(encoding="utf-8").splitlines()
    assert pathlib.Path(location) == project
    assert update.split()[1:] == update_fields


def _check_initialized_ref_updates(
    project: pathlib.Path, log_dir: pathlib.Path, monkeypatch: pytest.MonkeyPatch, *, rejecting: bool
) -> None:
    object_result = _git(project, "hash-object", "-w", "--stdin", stdin="参照更新の試験\n")
    assert object_result.returncode == 0, object_result.stderr
    oid = object_result.stdout.strip()
    if not rejecting:
        updated_ref = "refs/tags/updated"
        committed = _git(project, "update-ref", updated_ref, oid)
        assert committed.returncode == 0, committed.stderr
        for phase in ("prepared", "committed"):
            _assert_ref_event(log_dir, phase, project, [oid, updated_ref])
        current = _git(project, "rev-parse", "--verify", updated_ref)
        assert current.returncode == 0 and current.stdout.strip() == oid
        log_dir = log_dir / "rejected"
        log_dir.mkdir()
        monkeypatch.setenv("TEST_REF_LOG", log_dir.as_posix())
        monkeypatch.setenv("TEST_REJECT_PREPARED", "1")

    rejected_ref = "refs/tags/rejected"
    before = _git(project, "rev-parse", "--verify", rejected_ref)
    assert before.returncode != 0
    rejected = _git(project, "update-ref", rejected_ref, oid)
    assert rejected.returncode != 0
    assert _git(project, "rev-parse", "--verify", rejected_ref).returncode != 0
    _assert_ref_event(log_dir, "prepared", project, [oid, rejected_ref])
    assert not (log_dir / "committed").exists()


@pytest.mark.usefixtures("repo")
@pytest.mark.parametrize("configured", ["absent", "template", "relative", "command", "reject", "unresolved"])
def test_reference_transaction_initialization_keeps_existing_hook(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, configured: str
) -> None:
    wrapper_dir = pathlib.Path(os.environ[commit_hook_environment.HOOKS_ENV])
    original_wrapper = (wrapper_dir / "commit-msg").read_text(encoding="utf-8")
    wrapper = original_wrapper.replace(' commit-msg "$PWD"', ' reference-transaction "$PWD"')
    target = wrapper_dir / "reference-transaction"
    target.write_text(wrapper, encoding="utf-8")
    target.chmod(0o755)
    template = tmp_path / "template"
    template.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    log_dir = project / "recorded"
    log_dir.mkdir()
    monkeypatch.setenv("TEST_REF_LOG", log_dir.as_posix())
    monkeypatch.setenv("TEST_REJECT_PREPARED", "1" if configured == "reject" else "0")

    hook = None
    if configured not in {"absent", "unresolved"}:
        hook_dir = template / "hooks" if configured == "template" else project / "previous hooks"
        hook_dir.mkdir()
        if configured == "command":
            previous = commit_hook_environment.config_parameter(hook_dir)
            monkeypatch.setenv("GIT_CONFIG_PARAMETERS", f"{previous} {os.environ['GIT_CONFIG_PARAMETERS']}")
            (template / "config").write_text("[core]\n\thooksPath = missing\n", encoding="utf-8")
        elif configured != "template":
            (template / "config").write_text('[core]\n\thooksPath = "previous hooks"\n', encoding="utf-8")
        hook = hook_dir / "reference-transaction"
        hook.write_text(
            '#!/bin/sh\n(pwd -W 2>/dev/null || pwd) >> "$TEST_REF_LOG/$1"\ncat >> "$TEST_REF_LOG/$1"\n'
            '[ "$TEST_REJECT_PREPARED" != 1 ] || [ "$1" != prepared ]\n',
            encoding="utf-8",
        )
        hook.chmod(0o755)
    if configured == "unresolved":
        (template / "config").write_text('[includeIf "gitdir:**"]\n\tpath = extra-config\n', encoding="utf-8")
    notifies = _git_notifies_initial_head(tmp_path, monkeypatch)
    process = _git(project, "init", "--initial-branch=example", f"--template={template}")
    head = project / ".git" / "HEAD"
    if notifies and configured == "unresolved":
        assert process.returncode != 0
        assert "既存hookの配置先を確定できない" in process.stderr
        assert "includeIf" in process.stderr
        assert "commitだけを再実行" not in process.stderr
        assert not head.exists()
        return
    if notifies and configured == "reject":
        assert process.returncode != 0
        assert not head.exists()
        _assert_ref_event(log_dir, "prepared", project, ["ref:refs/heads/example", "HEAD"])
        assert not (log_dir / "committed").exists()
        return
    assert process.returncode == 0, process.stderr
    assert head.read_text(encoding="ascii").strip() == "ref: refs/heads/example"
    if hook is not None:
        if notifies:
            for phase in ("prepared", "committed"):
                _assert_ref_event(log_dir, phase, project, ["ref:refs/heads/example", "HEAD"])
        else:
            assert not list(log_dir.iterdir())
        updates = log_dir / "updates"
        updates.mkdir()
        monkeypatch.setenv("TEST_REF_LOG", updates.as_posix())
        _check_initialized_ref_updates(project, updates, monkeypatch, rejecting=configured == "reject")


def test_commit_msg_launch_error_keeps_commit_specific_guidance(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["git_commit_msg", str(tmp_path), "commit-msg", str(tmp_path / "missing")])

    assert git_commit_msg.main() == 1
    assert "commitだけを再実行してください" in capsys.readouterr().err


def test_default_comment_cleanup_and_verbatim_limitation(repo: pathlib.Path) -> None:
    assert _git(repo, "config", "core.commentChar", ";").returncode == 0
    body = f"{_GOOD}\n; 20261126-123456-001.md"
    result = _git(repo, "commit", "--allow-empty", "--cleanup=strip", "-m", body)
    assert result.returncode == 0, result.stderr
    assert "20261126-123456-001.md" not in _git(repo, "show", "-s", "--format=%B").stdout
    result = _git(repo, "commit", "--allow-empty", "--cleanup=verbatim", "-m", body)
    assert result.returncode == 0, result.stderr
    assert "20261126-123456-001.md" in _git(repo, "show", "-s", "--format=%B").stdout


def test_auto_comment_selection_is_not_available_to_commit_msg(repo: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _git(repo, "config", "core.commentChar", "auto").returncode == 0
    monkeypatch.setenv("GIT_EDITOR", ":")
    message = f"試験\n\n# 20261126-123456-001.md\n\n{_TRAILER}"
    result = _git(repo, "commit", "--allow-empty", "--edit", "--cleanup=strip", "-F", "-", stdin=message)
    assert result.returncode == 0, result.stderr
    assert _git(repo, "show", "-s", "--format=%B").stdout.strip() == message


def test_leaves_all_explicit_trailers_unchanged(repo: pathlib.Path) -> None:
    body = f"{_GOOD}\n\n本文\n\n{_TRAILER}\nVerified-By: pytest\nCo-Authored-By: 別の著者 <other@example.com>"
    result = _git(repo, "commit", "--allow-empty", "-m", body)
    assert result.returncode == 0, result.stderr
    _assert_no_notice(result)
    assert _git(repo, "show", "-s", "--format=%B").stdout.strip() == body


def test_empty_commit_message_is_rejected(repo: pathlib.Path) -> None:
    head = _git(repo, "rev-parse", "HEAD").stdout
    result = _git(repo, "commit", "--allow-empty", "-m", "")
    assert result.returncode != 0
    assert _git(repo, "rev-parse", "HEAD").stdout == head


def test_history_operations_and_human_commit_remain_allowed(repo: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _git(repo, "commit", "--allow-empty", "--amend", "--no-edit").returncode == 0
    monkeypatch.delenv(commit_hook_environment.HOOKS_ENV)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    assert _git(repo, "commit", "--allow-empty", "-m", _BAD).returncode == 0


def test_product_generated_commit_uses_original_hook_environment(repo: pathlib.Path) -> None:
    inherited = dict(os.environ)
    clean = commit_hook_environment.atk_environment(["wi", "sync"], inherited)
    assert commit_hook_environment.atk_environment(["run-script", "commit-with-timeout"], inherited) == inherited
    result = git_command.run(["commit", "--allow-empty", "-m", "自動保存"], cwd=repo, env=clean, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert _git(repo, "show", "-s", "--format=%B").stdout.strip() == "自動保存"
    assert _git(repo, "config", "--get", "color.ui").stdout.strip() == "never"


def test_git_can_add_valid_trailer_not_known_to_pretooluse(repo: pathlib.Path) -> None:
    direct = "git commit --allow-empty -m 試験"
    assert commit_input_unchanged_by_options(direct)
    assert not commit_input_unchanged_by_options(f"{direct} --trailer {shlex.quote(_TRAILER)}")
    result = _git(repo, "commit", "--allow-empty", "-m", "試験", "--trailer", _TRAILER)
    assert result.returncode == 0, result.stderr
    assert _git(repo, "show", "-s", "--format=%B").stdout.strip() == f"{_GOOD}\n\n{_TRAILER}"


def test_existing_hook_receives_stdin(repo: pathlib.Path) -> None:
    original = repo / "my-hooks"
    original.mkdir()
    assert _git(repo, "config", "--local", "core.hooksPath", "my-hooks").returncode == 0
    hook = original / "post-rewrite"
    hook.write_text('#!/bin/sh\nprintf "%s\\n" "$1" > event\ncat > original-stdin\n', encoding="utf-8")
    hook.chmod(0o755)
    directory = repo.parent / "hook entry's"
    wrapper = directory / "post-rewrite"
    content = (directory / "commit-msg").read_text(encoding="utf-8")
    wrapper.write_text(content.replace(" commit-msg ", " post-rewrite "), encoding="utf-8")
    wrapper.chmod(0o755)
    before = _git(repo, "rev-parse", "HEAD").stdout.strip()
    assert _git(repo, "commit", "--allow-empty", "--amend", "--no-edit").returncode == 0
    after = _git(repo, "rev-parse", "HEAD").stdout.strip()
    assert (repo / "event").read_text(encoding="utf-8").strip() == "amend"
    assert (repo / "original-stdin").read_text(encoding="utf-8").strip() == f"{before} {after}"


@pytest.mark.parametrize(
    ("body", "missing"),
    [
        ("撤去: 試験用の案内。観測: 15会話", ("由来:",)),
        ("撤去: 試験用の案内。由来: 技術判断（abc1234）", ("観測:",)),
        ("撤去: 試験用の案内", ("由来:", "観測:")),
        ("撤去: 試験用の案内。由来: 技術判断（abc1234）。観測: 印がなく数えられない", ()),
        ("撤去: 試験用の案内。由来: ユーザーの是正（abc1234）。観測: 15会話", ("承認:", "承認不要:")),
        ("撤去: 試験用の案内。由来: ユーザーの是正（abc1234）。観測: 15会話。承認: claude:fixture:2", ()),
        (
            "撤去: 試験用の案内。由来: ユーザーの是正（abc1234）。観測: 15会話。承認不要: 同じ保護を別の入口で確認",
            (),
        ),
        ("別の理由を先に書く。\n\n撤去: 試験用の案内。由来: ユーザーの是正（abc1234）。観測: 15会話。承認不要:", ("承認:",)),
        ("撤去: 試験用の案内。由来: ユーザーの是正（abc1234）。承認: 観測: 15会話", ("承認:",)),
        ("撤去: 試験用の案内。由来: ユーザーの是正（abc1234）。承認不要: 。観測: 15会話", ("承認不要:",)),
        ("撤去: 試験用の案内。由来: ユーザーの是正（abc1234）。承認: claude:fixture:2。観測: 15会話", ()),
        ("撤去: 試験用の案内。由来: 技術判断（abc1234）。観測: 承認: 記録", ("観測:",)),
        ("本文で撤去: の形式を説明する。", ()),
    ],
    ids=[
        "no-origin",
        "no-observation",
        "neither",
        "technical",
        "no-approval-record",
        "approved",
        "same-protection",
        "blank-reason-mid-body",
        "blank-approval-before-field",
        "blank-exemption-before-field",
        "approval-before-field",
        "blank-observation-before-field",
        "not-a-record",
    ],
)
def test_removal_record_warns_without_blocking_commit(repo: pathlib.Path, body: str, missing: tuple[str, ...]) -> None:
    result = _git(repo, "commit", "--allow-empty", "-m", f"{_GOOD}\n\n{body}")
    assert result.returncode == 0, result.stderr
    assert _git(repo, "show", "-s", "--format=%B").stdout.rstrip().endswith(body)
    assert ('source="removal_record" kind="warn"' in result.stderr) is bool(missing)
    for label in missing:
        assert f"`{label}`" in result.stderr


def test_commit_msg_warns_about_wi_line_outside_trailers(repo: pathlib.Path) -> None:
    separated = f"試験\n\n本文\n\nWI: 20261207-014301-001.md\n\n{_TRAILER}"
    warned = _git(repo, "commit", "--allow-empty", "-F", "-", stdin=separated)
    assert warned.returncode == 0, warned.stderr
    assert "`trailer`として読まれない" in warned.stderr and "git commit --amend" in warned.stderr

    joined = f"試験\n\n本文\n\nWI: 20261207-014301-001.md\n{_TRAILER}"
    accepted = _git(repo, "commit", "--allow-empty", "-F", "-", stdin=joined)
    assert accepted.returncode == 0, accepted.stderr
    assert "`trailer`として読まれない" not in accepted.stderr
