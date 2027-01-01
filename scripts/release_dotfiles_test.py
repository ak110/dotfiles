import datetime
import json
import pathlib
import re
import subprocess
import sys
import typing

import pytest
import release_dotfiles
import release_verification
import rust_releases
from agent_toolkit._atk import publication_mark
from agent_toolkit._common import agents_db
from agent_toolkit._testing import git_repository, scheduled_release_support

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
    assert result["release_notices"] == []
    bumps = result["plugins_to_bump"]
    assert isinstance(bumps, list) and len(bumps) == 1 and "demo" in bumps[0]


def test_candidate_shows_what_the_bump_and_regression_checks_read(repo):
    marketplace = {"plugins": [{"name": name, "source": f"./{name}"} for name in ("demo", "other", "same")]}
    (repo / ".claude-plugin/marketplace.json").write_text(json.dumps(marketplace), encoding="utf-8")
    _git(repo, "commit", "--quiet", "-am", "plugins")
    for name in ("other", "same"):
        _commit(repo, f"{name}/old.md")
        (repo / name / ".claude-plugin").mkdir()
        (repo / name / ".claude-plugin/plugin.json").write_text('{"version": "1.0.0"}', encoding="utf-8")
        _commit(repo, f"{name}/README.md")
    for name in ("folded", "inline", "body"):
        (repo / f"other/{name}.md").write_text(
            "---\nname: x\ndescription: >\n  前の説明\n  続き\n---\n\n本文\n", encoding="utf-8"
        )
    _commit(repo, "other/skills")
    _git(repo, "update-ref", "refs/remotes/origin/master", "HEAD")
    for name in ("demo/new.md", "demo/new_test.py", "outside", "same/only_test.py"):
        _commit(repo, name)
    _git(repo, "rm", "--quiet", "other/old.md")
    (repo / "other/README.md").write_text("## 新しい節\n\n本文\n", encoding="utf-8")
    for name, old, new in (
        ("folded", "  続き", "  変えた続き"),
        ("inline", ">\n  前の説明\n  続き", "1行"),
        ("body", "本文", "別"),
    ):
        document = repo / f"other/{name}.md"
        document.write_text(document.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m", "fix(other): 候補に入った修正")
    candidate = _git(repo, "rev-parse", "HEAD")
    for subject in (
        "fix(demo): 後の修正",
        "fix: 範囲のない修正",
        "fix!: 互換のない修正",
        "feat: 機能\n\nfix the rest",
        "fixture",
    ):
        _git(repo, "commit", "--quiet", "--allow-empty", "-m", subject)
    _git(repo, "update-ref", "refs/remotes/origin/develop", "HEAD")
    cutoff = datetime.datetime(2026, 12, 5, 7, 0, tzinfo=_JST)

    result = release_dotfiles.select_candidate(repo, cutoff, [_run(repo, candidate, "2026-12-04T21:00:00Z")])

    changes = typing.cast(list[dict[str, typing.Any]], result["plugin_changes"])
    bumps = typing.cast(list[str], result["plugins_to_bump"])
    assert [change["plugin"] for change in changes] == ["demo", "other"]
    assert len(bumps) == 2 and all(text.startswith(change["plugin"]) for text, change in zip(bumps, changes, strict=True))
    assert [change["added_deleted_renamed"] for change in changes] == [["A\tdemo/new.md"], ["D\tother/old.md"]]
    assert [[line.split(" ", 1)[1] for line in change["commits"]] for change in changes] == [
        ["demo/new.md"],
        ["fix(other): 候補に入った修正"],
    ]
    assert [change["sections"] for change in changes] == [[], ["+## 新しい節"]]
    assert [change["descriptions_changed"] for change in changes] == [[], ["other/folded.md", "other/inline.md"]]
    assert "1 file changed" in changes[0]["size"]
    fixes = typing.cast(list[str], result["fixes_after_candidate"])
    assert [line.split(" ", 1)[1] for line in fixes] == [
        "fix!: 互換のない修正",
        "fix: 範囲のない修正",
        "fix(demo): 後の修正",
    ]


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


@pytest.fixture
def local_checks(monkeypatch, tmp_path):
    checks = _LocalChecks()
    monkeypatch.setattr(release_verification, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(release_verification, "_environment", lambda *args: checks.environments[args[1]])
    monkeypatch.setattr(release_verification, "_run", checks.run)
    return checks


class _LocalChecks:
    def __init__(self):
        self.environments = {"function-hooks-types": "types-env", "claude-plugin-validate": "validate-env"}
        self.version = "2.1.20"
        self.failure = {}
        self.runs = {}
        self.calls = []
        self._original_run = release_verification._run

    def run(self, repo, *args, timeout=None):
        if args == ("claude", "--version"):
            return subprocess.CompletedProcess(args, 0, f"{self.version} (Claude Code)\n", "")
        if args == ("claude", "plugin", "test", "agent-toolkit"):
            return subprocess.CompletedProcess(args, int("plugin-test" in self.failure), "", "フック試験失敗")
        if args[:4] != ("uv", "run", "--frozen", "pyfltr"):
            return self._original_run(repo, *args, timeout=timeout)
        if args[4] == "run":
            command = args[5].split("=")[1]
            assert args[5:] == (f"--commands={command}", "--no-cache", "--output-format", "jsonl")
            run_id = f"{len(self.calls) + 1:026d}"
            tree = _git(repo, "rev-parse", "HEAD^{tree}")
            self.calls.append((command, repo, tree))
            mode = self.failure.get(command, "")
            self.runs[run_id] = {
                "run_id": run_id,
                "meta": {
                    "run_id": run_id,
                    "cwd": str(repo),
                    "exit_code": 0,
                    "status": "completed",
                    "commands": [command],
                    "verification_input": release_verification._verification_input(command),
                },
                "commands": [{"command": command, "status": "skipped" if mode == "skipped" else "succeeded"}],
                "output": "" if mode == "provisional" else release_verification.MATCH_LABEL + self.version,
            }
            if mode == "filtered":
                self.runs[run_id]["meta"]["verification_input"]["targets"] = ["demo"]
            elif mode == "missing":
                del self.runs[run_id]["meta"]["verification_input"]
            elif mode == "wrong-id":
                self.runs[run_id]["run_id"] = "0" * 26
            if mode == "nonzero":
                return subprocess.CompletedProcess(args, 1, "", "検査が失敗")
            return subprocess.CompletedProcess(args, 0, json.dumps({"kind": "header", "run_id": run_id}), "")
        assert args[4] == "show-run"
        if args[5] not in self.runs:
            return subprocess.CompletedProcess(args, 1, "", "runがない")
        archived = self.runs[args[5]]
        payload = (
            {"kind": "output", "command": args[6].split("=")[1], "content": archived["output"]}
            if "--output" in args
            else archived
        )
        return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")


def test_release_checks_accept_real_pyfltr_archives(tmp_path, monkeypatch):
    monkeypatch.setattr(release_verification, "_PYFLTR", (sys.executable, "-m", "pyfltr"))
    commands = ("function-hooks-types", "claude-plugin-validate")
    (tmp_path / "check.py").write_text(f"print({release_verification.MATCH_LABEL!r} + '2.1.20')\n", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        "".join(
            f"[tool.pyfltr.custom-commands.{name}]\n"
            f"path = {json.dumps(sys.executable)}\n"
            'type = "linter"\nargs = ["check.py"]\ntargets = ["check.py"]\n'
            for name in commands
        ),
        encoding="utf-8",
    )
    for name in commands:
        run_id = release_verification._execute(tmp_path, name, "2.1.20")
        assert release_verification._archived(tmp_path, name, run_id, "2.1.20", fresh=False) is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("run_id", "0" * 26),
        ("meta.run_id", "0" * 26),
        ("meta.exit_code", False),
        ("meta.status", "running"),
        ("meta.commands", ["function-hooks-types"]),
        ("meta.verification_input", None),
        ("meta.verification_input.additional_options_known", 1),
        ("meta.verification_input.only_failed", True),
        ("meta.verification_input.targets", ["demo"]),
        ("meta.verification_input.non_pytest_tool_options_supplied", True),
        ("meta.verification_input.pytest_options.workers", 2),
        ("meta.verification_input.unknown", False),
        ("commands", []),
        ("commands", [{"command": "claude-plugin-validate", "status": "failed"}]),
        ("commands", [{"command": "claude-plugin-validate", "status": "succeeded"}] * 2),
    ],
)
def test_changed_archive_rechecks_only_affected_command(repo, local_checks, field, value):
    head = _git(repo, "rev-parse", "HEAD")
    release_verification.verify(repo, head)
    record = local_checks.runs[f"{2:026d}"]
    *parents, key = field.split(".")
    for parent in parents:
        record = record[parent]
    record[key] = value
    release_verification.verify(repo, head)
    assert [call[0] for call in local_checks.calls[2:]] == ["claude-plugin-validate"]


def test_failed_hook_tests_block_release_even_with_cached_checks(repo, local_checks):
    head = _git(repo, "rev-parse", "HEAD")
    release_verification.verify(repo, head)
    local_checks.failure["plugin-test"] = "nonzero"
    with pytest.raises(subprocess.CalledProcessError, match="plugin.*test"):
        release_verification.verify(repo, head)


def test_archive_records_preserve_unicode_separators_within_json_strings():
    content = "first\u2028second\u2029last"
    record = {"kind": "output", "content": content}
    output = json.dumps(record, ensure_ascii=False) + "\r\n"
    assert list(release_verification._records(output)) == [record]


def test_prepare_bumps_with_candidate_scripts_and_pushes_release_branch(repo, tmp_path, local_checks, capsys, monkeypatch):
    monkeypatch.setattr(release_dotfiles, "_require_publisher", lambda repo: None)
    origin, candidate = _prepare_origin(repo, tmp_path)

    argv = [
        "prepare",
        "--worktree",
        str(repo),
        "--candidate",
        candidate,
        "--branch",
        "release/2026-12-05-08",
        "--bump",
        "demo=patch",
    ]
    monkeypatch.setenv(agents_db.AGENT_ENV, "publisher")
    assert release_dotfiles.main(argv) == 0
    assert publication_mark.repository("publisher") == repo.resolve()
    result = json.loads(capsys.readouterr().out)

    head = str(result["head"])
    assert _git(origin, "rev-parse", "refs/heads/release/2026-12-05-08") == head
    assert _git(repo, "merge-base", "--is-ancestor", "origin/master", head) == ""
    assert '"1.0.1"' in _git(repo, "show", f"{head}:demo/.claude-plugin/plugin.json")
    assert not (repo / "scripts/release_dotfiles.py").exists()
    tree = _git(origin, "rev-parse", "refs/heads/release/2026-12-05-08^{tree}")
    assert tree != _git(repo, "rev-parse", f"{candidate}^{{tree}}")
    assert local_checks.calls == [(name, repo.resolve(), tree) for name in local_checks.environments]
    for number, name in enumerate(local_checks.environments, 1):
        record = release_verification._record_path(tree, name)
        assert json.loads(record.read_text(encoding="utf-8")) == {
            "tree": tree,
            "command": name,
            "environment": local_checks.environments[name],
            "run_id": f"{number:026d}",
        }


@pytest.mark.parametrize(
    ("change", "recheck"),
    [
        ("same-tree", ()),
        ("other-tree", ("function-hooks-types", "claude-plugin-validate")),
        ("version", ("function-hooks-types",)),
        ("type-input", ("function-hooks-types",)),
        ("unknown", ("claude-plugin-validate",)),
        ("partial", ("claude-plugin-validate",)),
        ("archive-missing", ("function-hooks-types",)),
        ("output-missing", ("function-hooks-types",)),
    ],
)
def test_release_verification_only_reuses_confirmed_success_for_tree_and_environment(repo, local_checks, change, recheck):
    old_head = _git(repo, "rev-parse", "HEAD")
    release_verification.verify(repo, old_head)
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    if change == "other-tree":
        _commit(repo, "different")
    else:
        _git(repo, "commit", "--allow-empty", "-m", "same tree")
    if change == "version":
        local_checks.version = "2.1.21"
    elif change == "type-input":
        local_checks.environments["function-hooks-types"] = "new-type-env"
    elif change == "unknown":
        local_checks.environments["claude-plugin-validate"] = None
    elif change == "partial":
        release_verification._record_path(tree, "claude-plugin-validate").unlink()
    elif change == "archive-missing":
        local_checks.runs.pop(f"{1:026d}")
    elif change == "output-missing":
        local_checks.runs[f"{1:026d}"]["output"] = ""
    head = _git(repo, "rev-parse", "HEAD")
    assert head != old_head
    release_verification.verify(repo, head)
    assert [call[0] for call in local_checks.calls[2:]] == list(recheck)


def test_release_verification_reuses_success_across_sessions_but_not_changed_inputs(repo, tmp_path, monkeypatch):
    _write(repo, ".gitignore", "__pycache__/\n*.tsx\n")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-m", "ignore test files")
    tools = tmp_path / "tool"
    tools.write_text("tool fixture", encoding="utf-8")
    node = tmp_path / "node"
    node.write_text("node fixture", encoding="utf-8")
    declaration = tmp_path / "types.d.ts"
    declaration.write_text("type Example = string;\n", encoding="utf-8")
    checks = _LocalChecks()
    original_output = release_verification._output

    def output(repo, *args):
        if args[3:] in {
            ("python", "--version"),
            ("pyfltr", "--version"),
            ("pyfltr", "config", "list", "--all", "--output-format", "json"),
        }:
            return "version and configuration"
        return original_output(repo, *args)

    for variable in ("PYTHONPATH", "UV_PROJECT", "UV_WORKING_DIR", "BASH_ENV", "NODE_OPTIONS", "NPM_CONFIG_REGISTRY"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("FUNCTION_HOOKS_TYPES", str(declaration))
    monkeypatch.setattr(release_verification, "state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(release_verification, "_run", checks.run)
    monkeypatch.setattr(release_verification, "_output", output)
    monkeypatch.setattr(release_verification.shutil, "which", lambda name: str(node if name == "node" else tools))
    head = _git(repo, "rev-parse", "HEAD")
    release_verification.verify(repo, head)
    assert [check[0] for check in checks.calls] == ["function-hooks-types", "claude-plugin-validate"]
    monkeypatch.setenv("CODEX_THREAD_ID", "different-review-session")
    release_verification.verify(repo, head)
    assert len(checks.calls) == 2
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "different-claude-session")
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    monkeypatch.setenv("AI_AGENT", "claude-code_2-1-20")
    monkeypatch.setenv("PYFLTR_EXECUTION_SLOTS", "2")
    release_verification.verify(repo, head)
    assert len(checks.calls) == 2
    _write(repo, "agent-toolkit/hooks/__pycache__/example.pyc", "fixture")
    release_verification.verify(repo, head)
    assert len(checks.calls) == 2
    declaration.write_text("type Example = number;\n", encoding="utf-8")
    release_verification.verify(repo, head)
    assert [check[0] for check in checks.calls[2:]] == ["function-hooks-types"]
    node.write_text("new node fixture", encoding="utf-8")
    release_verification.verify(repo, head)
    assert [check[0] for check in checks.calls[2:]] == ["function-hooks-types"] * 2
    _write(repo, "agent-toolkit/hooks/hidden/ignored.tsx", "fixture")
    release_verification.verify(repo, head)
    assert [check[0] for check in checks.calls[2:]] == ["function-hooks-types"] * 3


@pytest.mark.parametrize(
    ("command", "failure", "diagnostic"),
    [
        ("function-hooks-types", "filtered", "検査が実行され成功した記録がない"),
        ("claude-plugin-validate", "wrong-id", "検査が実行され成功した記録がない"),
        ("claude-plugin-validate", "missing", "照合できない"),
        ("function-hooks-types", "nonzero", "検査が失敗"),
        ("function-hooks-types", "provisional", "暫定成功"),
        ("function-hooks-types", "skipped", "検査が実行され成功した記録がない"),
        ("claude-plugin-validate", "nonzero", "検査が失敗"),
        ("claude-plugin-validate", "skipped", "検査が実行され成功した記録がない"),
    ],
)
def test_prepare_does_not_create_remote_release_ref_if_required_check_fails(
    repo, tmp_path, local_checks, command, failure, diagnostic
):
    origin, candidate = _prepare_origin(repo, tmp_path)
    branch = "release/2026-12-05-urgent-0800"
    local_checks.failure[command] = failure
    with pytest.raises(ValueError, match=rf"(?s){command}:.*{diagnostic}"):
        release_dotfiles.prepare(repo, candidate, branch, ["demo=patch"])
    assert _git(origin, "for-each-ref", f"refs/heads/{branch}") == ""

    _git(repo, "switch", "--quiet", "--detach", candidate)
    local_checks.failure.clear()
    local_checks.calls.clear()
    release_dotfiles.prepare(repo, candidate, branch, ["demo=patch"])
    expected = list(local_checks.environments) if command == "function-hooks-types" else [command]
    assert [call[0] for call in local_checks.calls] == expected
    assert _git(origin, "rev-parse", f"refs/heads/{branch}") == _git(repo, "rev-parse", "HEAD")


def test_refused_master_merge_shows_the_reason_from_git(repo, tmp_path, monkeypatch):
    _origin, candidate = _prepare_origin(repo, tmp_path)
    original = release_dotfiles._git

    def refuse_merge(repo, *args, check=True):
        if args[:2] == ("merge", "--no-ff"):
            return subprocess.CompletedProcess(args, 1, "", "error: フックが拒否した")
        return original(repo, *args, check=check)

    monkeypatch.setattr(release_dotfiles, "_git", refuse_merge)
    with pytest.raises(ValueError, match="フックが拒否した"):
        release_dotfiles.prepare(repo, candidate, "release/new", ["demo=patch"])


def test_failure_shows_the_output_and_the_cause(repo, tmp_path, local_checks, monkeypatch, capsys):
    _origin, candidate = _prepare_origin(repo, tmp_path)
    monkeypatch.setattr(release_dotfiles, "_require_publisher", lambda repo: None)
    monkeypatch.setenv(agents_db.AGENT_ENV, "publisher")
    original = local_checks.run

    def run(repo, *args, timeout=None):
        if "show-run" in args:
            return subprocess.CompletedProcess(args, 1, "記録の出力", "fatal: database locked")
        return original(repo, *args, timeout=timeout)

    monkeypatch.setattr(release_verification, "_run", run)
    args = ["prepare", "--worktree", str(repo), "--candidate", candidate, "--branch", "release/new", "--bump", "demo=patch"]
    assert release_dotfiles.main(args) == 2
    assert publication_mark.repository("publisher") is None
    err = capsys.readouterr().err
    assert "記録の出力" in err and "fatal: database locked" in err

    def refuse(*_args):
        cause = subprocess.CalledProcessError(1, ["tool"], "標準出力の診断", "標準エラーの診断")
        raise ValueError("検証の失敗") from cause

    monkeypatch.setattr(release_dotfiles, "prepare", refuse)
    assert release_dotfiles.main(args) == 2
    assert publication_mark.repository("publisher") is None
    err = capsys.readouterr().err
    assert all(text in err for text in ("検証の失敗", "標準出力の診断", "標準エラーの診断"))


@pytest.mark.parametrize("command", ["candidate", "prepare"])
def test_other_release_blocks_new_train(repo, tmp_path, monkeypatch, command, capsys):
    origin, candidate = _prepare_origin(repo, tmp_path)
    _git(repo, "push", "origin", "HEAD:refs/heads/release/other")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(release_dotfiles, "_open_pr", lambda repo, branch: "PR-123")
    monkeypatch.setattr(release_dotfiles, "_require_publisher", lambda repo: None)
    args = (
        ["candidate", "--cutoff", "2026-12-05T08:00:00+09:00"]
        if command == "candidate"
        else ["prepare", "--worktree", str(repo), "--candidate", candidate, "--branch", "release/new"]
    )
    assert release_dotfiles.main(args) == 2
    assert "release/other（open PR: PR-123）" in capsys.readouterr().err
    assert _git(origin, "branch", "--list", "release/new") == ""


def test_prepare_refuses_worktree_other_than_candidate(repo):
    head = _git(repo, "rev-parse", "HEAD~1")
    with pytest.raises(ValueError, match="HEADが候補"):
        release_dotfiles.prepare(repo, head, "release/2026-12-05-08", [])
    with pytest.raises(ValueError, match="release/で始める"):
        release_dotfiles.prepare(repo, _git(repo, "rev-parse", "HEAD"), "develop", [])


def test_prepare_refuses_release_branch_already_on_origin(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(release_dotfiles, "_open_pr", lambda repo, branch: "なし")
    origin, candidate = _prepare_origin(repo, tmp_path)
    _git(repo, "push", "--quiet", "origin", "origin/develop:refs/heads/release/2026-12-05-08")
    existing = _git(origin, "rev-parse", "refs/heads/release/2026-12-05-08")

    with pytest.raises(ValueError, match="既にある"):
        release_dotfiles.prepare(repo, candidate, "release/2026-12-05-08", ["demo=patch"])

    assert _git(origin, "rev-parse", "refs/heads/release/2026-12-05-08") == existing
    assert _git(repo, "rev-parse", "HEAD") == candidate


@pytest.mark.parametrize("same_oid", [True, False])
def test_prepare_fails_when_release_branch_appears_before_push(repo, tmp_path, monkeypatch, same_oid, local_checks):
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


def _write(repo: pathlib.Path, relative: str, text: str) -> None:
    (repo / relative).parent.mkdir(parents=True, exist_ok=True)
    (repo / relative).write_text(text, encoding="utf-8")


@pytest.fixture(name="release_repo")
def _release_repo(tmp_path: pathlib.Path) -> pathlib.Path:
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--quiet", "--bare", "--initial-branch=master", str(origin))
    repo = tmp_path / "work"
    _git(tmp_path, "clone", "--quiet", str(origin), str(repo))
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "test")
    _write(repo, "rust/atk-launcher/src/main.rs", "fn main() {}\n")
    _write(repo, "rust/claude-statusline/src/main.rs", "fn main() {}\n")
    _commit(repo, "README.md")
    _git(repo, "push", "--quiet", "origin", "HEAD:master", "HEAD:develop")
    _git(repo, "switch", "--quiet", "-c", "release/2026-12-09-08")
    _write(repo, "rust/atk-launcher/src/main.rs", "fn main() { println!(); }\n")
    _commit(repo, "release.md")
    _git(repo, "push", "--quiet", "origin", "HEAD")
    _git(repo, "fetch", "--quiet", "origin")
    return repo


def _fake_gh(monkeypatch: pytest.MonkeyPatch, releases: dict[str, dict[str, object]]) -> list[list[str]]:
    calls: list[list[str]] = []
    original = subprocess.run

    def run(argv: list[str], **kwargs: typing.Any) -> subprocess.CompletedProcess[str]:
        if argv[0] != "gh":
            return original(argv, **kwargs)
        argv = list(argv)
        calls.append(argv)
        assert argv[1:3] == ["release", "view"] and argv[-2:] == ["--json", "isDraft,isPrerelease,assets"]
        if (release := releases.get(argv[3])) is None:
            return subprocess.CompletedProcess(argv, 1, "", "release not found")
        return subprocess.CompletedProcess(argv, 0, json.dumps(release), "")

    monkeypatch.setattr(rust_releases.subprocess, "run", run)
    return calls


def _published(assets: tuple[str, ...], *, draft: bool = False, prerelease: bool = False) -> dict[str, object]:
    return {
        "isDraft": draft,
        "isPrerelease": prerelease,
        "assets": [{"name": name, "state": "uploaded"} for name in assets],
    }


def _tag(repo: pathlib.Path, binary: rust_releases.Binary) -> str:
    return f"{binary.crate}-" + _git(repo, "rev-parse", f"HEAD:{binary.source}")


def test_release_assets_accepts_published_releases_for_release_head(release_repo, monkeypatch, capsys):
    head = _git(release_repo, "rev-parse", "HEAD")
    monkeypatch.chdir(release_repo)
    tags = [_tag(release_repo, binary) for binary in rust_releases.BINARIES]
    releases = {tag: _published(binary.assets) for tag, binary in zip(tags, rust_releases.BINARIES, strict=True)}
    calls = _fake_gh(monkeypatch, releases)

    assert release_dotfiles.main(["release-assets", "--head", head]) == 0

    assert json.loads(capsys.readouterr().out) == {"head": head, "tags": tags, "published": True}
    assert [call[3] for call in calls] == tags


@pytest.mark.parametrize("binary", rust_releases.BINARIES, ids=lambda binary: binary.crate)
@pytest.mark.parametrize(
    ("options", "expected"),
    [
        pytest.param({"draft": True}, "下書き", id="draft"),
        pytest.param({"prerelease": True}, "プレリリース", id="prerelease"),
        pytest.param({"missing": True}, "配布物が無い", id="asset-missing"),
        pytest.param(None, "照会できない", id="unpublished"),
    ],
)
def test_release_assets_reports_unpublished_release(release_repo, monkeypatch, capsys, binary, options, expected):
    monkeypatch.chdir(release_repo)
    releases = {_tag(release_repo, each): _published(each.assets) for each in rust_releases.BINARIES}
    tag = _tag(release_repo, binary)
    if options is None:
        del releases[tag]
    else:
        flags = dict(options)
        releases[tag] = _published(binary.assets[:1] if flags.pop("missing", False) else binary.assets, **flags)
    _fake_gh(monkeypatch, releases)

    assert release_dotfiles.main(["release-assets", "--head", "HEAD"]) == 1

    result = json.loads(capsys.readouterr().out)
    assert result["published"] is False
    [problem] = result["problems"]
    assert tag in problem and expected in problem
    assert "マージせずに止める" in result["next"]


def _message(repo: pathlib.Path, body: str, *, name: str = "changed.md") -> str:
    _write(repo, name, body)
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m", f"変更\n\n{body}\n\nWI: a.md\nCo-Authored-By: x <x@example.com>")
    return _git(repo, "rev-parse", "HEAD")


def test_notices_requested_by_unreleased_commits_must_open_the_pr_body(release_repo, monkeypatch, capsys):
    repo = release_repo
    monkeypatch.chdir(repo)
    body = "## 変更\n\n- 直した\n"

    def view(argv: list[str], **kwargs: typing.Any) -> subprocess.CompletedProcess[str]:
        if argv[0] != "gh":
            return original(argv, **kwargs)
        assert argv[1:4] == ["pr", "view", "7"]
        return subprocess.CompletedProcess(argv, 0, json.dumps({"headRefOid": _git(repo, "rev-parse", "HEAD"), "body": body}))

    original = subprocess.run
    monkeypatch.setattr(release_dotfiles.subprocess, "run", view)

    def check() -> tuple[int, list[str], list[str]]:
        code = release_dotfiles.main(["notices", "--pr", "7"])
        result = json.loads(capsys.readouterr().out)
        return code, result["release_notices"], result["missing"]

    _message(repo, "リリース案内: 公開済みの便の案内")
    _git(repo, "push", "--quiet", "origin", "HEAD:master")
    assert check() == (0, [], [])

    _message(repo, "リリース案内: 仕事のWindowsでは、\nhttps://example.org/a を一度だけ行う。")
    _message(repo, "リリース案内: 2つ目\nリリース案内: 3つ目")
    dropped = _message(repo, "リリース案内: 取り消した変更の案内")
    restored = _message(repo, "リリース案内: 戻した変更の案内")
    _git(repo, "revert", "--no-edit", restored)
    _git(repo, "revert", "--no-edit", "HEAD")
    _message(repo, f"This reverts commit {dropped}.")
    wanted = ["仕事のWindowsでは、 https://example.org/a を一度だけ行う。", "2つ目", "3つ目", "戻した変更の案内"]
    assert check() == (1, wanted, wanted)

    listed = "".join(f"- {text}\n" for text in wanted)
    body = f"## 変更\n\n- 直した\n{listed}\n## ほか\n\n- 直した\n"
    assert check() == (1, wanted, wanted)
    body = f"{listed}\n## 変更\n\n- 直した\n"
    assert check() == (0, wanted, [])
    body = body.replace("https://example.org/a", "手順書").replace("\n", "\r\n")
    assert check() == (1, wanted, wanted[:1])


def test_reverted_merge_drops_the_notices_it_brought(release_repo):
    repo = release_repo
    base = _git(repo, "rev-parse", "HEAD")
    _message(repo, "リリース案内: 残る案内")
    _git(repo, "switch", "--quiet", "-c", "lane", base)
    _message(repo, "リリース案内: ブランチの案内", name="lane.md")
    _git(repo, "switch", "--quiet", "-")
    _git(repo, "merge", "--quiet", "--no-ff", "--no-edit", "lane")
    assert sorted(release_dotfiles.release_notices(repo, base, "HEAD")) == ["ブランチの案内", "残る案内"]
    _git(repo, "revert", "--no-edit", "-m", "1", "HEAD")
    assert release_dotfiles.release_notices(repo, base, "HEAD") == ["残る案内"]


@pytest.mark.parametrize("available", [False, True])
def test_scheduled_candidate_records_exit_and_ci(repo, tmp_path, monkeypatch, available):
    _prepare_origin(repo, tmp_path)
    monkeypatch.chdir(repo)
    runs = [_run(repo, "HEAD", "2026-12-04T21:40:00Z")] if available else []
    monkeypatch.setattr(release_dotfiles, "_require_publisher", lambda repo: None)
    monkeypatch.setattr(release_dotfiles, "successful_develop_runs", lambda: runs)
    cutoff = "2026-12-05T07:00:00+09:00"
    stamp = str(int(datetime.datetime.fromisoformat(cutoff).timestamp()))
    (tmp_path / "scheduled-releases.json").write_text(json.dumps({stamp: {"attempt": 1, "session": "owner"}}), encoding="utf-8")
    receipt = tmp_path / f"release-{stamp}-1" / "candidate.json"
    receipt.parent.mkdir()
    stale = tmp_path / f"release-{stamp}-0" / "candidate.json"
    stale.parent.mkdir()
    assert release_dotfiles.main(["candidate", "--cutoff", cutoff, "--receipt", str(stale)]) == 2
    assert not stale.exists()
    monkeypatch.setenv(agents_db.AGENT_ENV, "publisher")
    code = release_dotfiles.main(["candidate", "--cutoff", cutoff, "--receipt", str(receipt)])
    assert publication_mark.repository("publisher") == (repo.resolve() if available else None)
    evidence = json.loads(receipt.read_text(encoding="utf-8"))
    assert evidence["cutoff"] == cutoff
    assert code == evidence["exit"] == (0 if available else 1)
    if available:
        assert evidence["candidate"] == _git(repo, "rev-parse", "HEAD")
        assert evidence["ci_run"] == runs[0]["url"]
    else:
        assert evidence["candidate"] is None and evidence["reason"]
    from unittest.mock import Mock

    from agent_toolkit._atk.loop import scheduled_release, supervisor_audit, supervisor_records

    row = {"cutoff": cutoff, "slot": "08:00", "attempt": 1, "session": "owner"}
    if available:
        candidate = evidence["candidate"]
        _git(repo, "update-ref", "refs/remotes/origin/master", candidate)
        published = {"outcome": "released", "candidate": candidate, "head": candidate}
        assert "公開済み" in (scheduled_release.verdict(repo, "master", cutoff, evidence, published) or "")
        safe = _git(repo, "rev-parse", "HEAD~1")
        result = {"outcome": "regression", "candidate": candidate, "cause": candidate, "wi": "issue", "unfixed": "未解消"}
        assert "既知の退行" in (scheduled_release.verdict(repo, "master", cutoff, evidence, result) or "")
        result.update(safe_candidate=safe, head=safe, safe_ci_run="https://example.org/safe")
        receipt.with_name("result.json").write_text(json.dumps(result), encoding="utf-8")
    ops = Mock()
    ops.info.return_value = supervisor_records.SessionInfo("completed")
    release = scheduled_release.process_loop_release.settings(scheduled_release_support.configure(tmp_path / "settings"))
    assert release is not None
    scheduled_release._advance_one(tmp_path, repo, release, ops, "sup", stamp, row, 0)  # noqa: SLF001
    assert row["done"]
    (tmp_path / "scheduled-releases.json").write_text(json.dumps({stamp: row}), encoding="utf-8")
    audit = Mock(directory=tmp_path, state=supervisor_records.State("sup"))
    supervisor_audit.Audits._audit_arguments(audit)  # noqa: SLF001
    line = (tmp_path / supervisor_audit.AUDIT_DIRECTORY / "releases.txt").read_text(encoding="utf-8")
    if available:
        assert _git(repo, "rev-parse", "HEAD~1") in line
        assert "https://example.org/safe" in line and evidence["candidate"] in line
    else:
        assert "候補なし" in line


def test_this_repository_configures_its_scheduled_release():
    from agent_toolkit._atk.wi import process_loop_release

    root = pathlib.Path(__file__).resolve().parent.parent
    release = process_loop_release.settings(root)
    assert release is not None
    assert (root / release.guide).is_file()
    assert release.branch.startswith("release/"), "prepareが受け付ける名前にする"


def test_timeout_and_progress(tmp_path, monkeypatch):
    from subprocess import CompletedProcess
    from unittest.mock import Mock

    from agent_toolkit._agents_server import launch_requests
    from agent_toolkit._atk.loop import scheduled_release as schedule
    from agent_toolkit._atk.loop import supervisor_records

    scheduled_release_support.configure(tmp_path)
    monkeypatch.setattr(schedule.publication_scope, "repositories", lambda: {"repo": {"path": str(tmp_path)}})
    monkeypatch.setattr(schedule.publisher, "get_publisher", lambda name: schedule.publisher.here())
    monkeypatch.setattr(schedule, "_published", lambda *a: None)

    def listing(rows):
        return CompletedProcess([], 0, json.dumps({"sessions": rows}), "")

    replies = [CompletedProcess([], 1, "", ""), listing([{"session_id": "busy", "label": "公開", "status": "running"}])]
    monkeypatch.setattr(schedule.children, "atk", lambda *a, **kw: replies.pop(0) if replies else listing([]))
    monkeypatch.setattr(schedule.publication_workers.session_registry, "resolve", lambda session: Mock(resume_info=None))
    monkeypatch.setattr(schedule.publication_workers.publication_mark, "repository", lambda session: tmp_path)
    ops = Mock()
    ops.start.side_effect = [
        supervisor_records.Launch("pending"),
        supervisor_records.Launch("failed"),
        supervisor_records.Launch("started", "owner"),
        supervisor_records.Launch("started", "next"),
    ]
    ops.info.return_value = supervisor_records.SessionInfo("completed")

    def tick(offset):
        schedule.advance(tmp_path, ops, "sup", 1797779137 + offset)

    tick(0)
    tick(61)
    ops.start.assert_not_called()
    for offset in (122, 723, 844):
        tick(offset)
    first, second, third = ops.start.call_args_list
    assert first.args[0] == second.args[0] != third.args[0]
    args = third.args[1]
    label = launch_requests.normalize_start_label(args["label"])
    launch_requests.validate_start_label(label)
    assert label is not None and re.fullmatch(r"定時公開-\d{4}-\d{2}-\d{2}-\d{2}", label)
    assert "定時便" in launch_requests.builtin_task_prompt(args["role"], args["params"], cwd=args["cwd"])
    base = tmp_path / third.args[0]
    (base / "progress.json").write_text(
        json.dumps({"reason": "CI修正待ち", "step": "工程8", "wait_for": "a" * 40}), encoding="utf-8"
    )
    tick(905)
    monkeypatch.setattr(schedule, "_ancestor", lambda *a: False)
    tick(966)
    assert ops.start.call_count == 3 and "CI修正待ち" in schedule.history(tmp_path)[0]
    monkeypatch.setattr(schedule, "_ancestor", lambda *a: True)
    tick(1027)
    follow = ops.start.call_args.args[1]["params"]["プロジェクト固有の公開後の操作"]
    assert "工程8" in follow and str(base) in follow


@pytest.mark.parametrize("outcome", ["released", "regression"])
@pytest.mark.parametrize("broken", ["{", "{}", '{"outcome":"released","candidate":"abababababababababababababababababababab"}'])
def test_resume_keeps_candidate_across_attempts(tmp_path, monkeypatch, outcome, broken, repo, capsys):
    from unittest.mock import Mock

    from agent_toolkit._atk.loop import scheduled_release as schedule
    from agent_toolkit._atk.loop import supervisor_audit, supervisor_records

    scheduled_release_support.configure(tmp_path)
    monkeypatch.setattr(schedule.publication_scope, "repositories", lambda: {"repo": {"path": str(tmp_path)}})
    monkeypatch.setattr(schedule.publisher, "get_publisher", lambda name: schedule.publisher.here())
    monkeypatch.setattr(schedule, "_published", lambda *a: None)
    monkeypatch.setattr(schedule.children, "atk", lambda *a, **kw: subprocess.CompletedProcess([], 0, '{"sessions":[]}', ""))
    monkeypatch.setattr(schedule, "_ancestor", lambda *a: True)
    ops = Mock()
    ops.start.side_effect = [
        supervisor_records.Launch("started", "first"),
        supervisor_records.Launch("pending"),
        supervisor_records.Launch("failed"),
        supervisor_records.Launch("started", "second"),
    ]
    ops.info.return_value = supervisor_records.SessionInfo("completed")
    now = 1797779137

    def tick(offset):
        schedule.advance(tmp_path, ops, "supervisor", now + offset)

    tick(0)
    base = tmp_path / ops.start.call_args.args[0]
    release = schedule.process_loop_release.settings(tmp_path)
    assert release is not None
    cutoff = schedule._iso(release.last_cutoff(now)[0])  # noqa: SLF001
    receipt = base / "candidate.json"
    receipt.write_text(
        json.dumps({"cutoff": cutoff, "candidate": "abababababababababababababababababababab", "ci_run": "ci-link", "exit": 0}),
        encoding="utf-8",
    )
    (base / "progress.json").write_text(json.dumps({"step": "工程8", "reason": "CI修正待ち"}), encoding="utf-8")
    (base / "result.json").write_text(broken, encoding="utf-8")
    tick(61)
    assert "未処理" in schedule.history(tmp_path)[0] and "工程8" in schedule.history(tmp_path)[0]
    tick(182)
    stale = tmp_path / ops.start.call_args.args[0]
    tick(783)
    tick(1024)
    task = ops.start.call_args.args[1]["params"]["プロジェクト固有の公開後の操作"]
    assert str(receipt) in task and "工程8" in task
    second = tmp_path / ops.start.call_args.args[0]
    monkeypatch.chdir(repo)
    monkeypatch.setattr(release_dotfiles, "_require_publisher", lambda repo: None)
    cmd = ["candidate", "--cutoff", cutoff, "--receipt"]
    assert release_dotfiles.main([*cmd, str(stale / "candidate.json")]) == 2
    capsys.readouterr()
    assert release_dotfiles.main([*cmd, str(second / "candidate.json")]) == 0
    assert json.loads(capsys.readouterr().out) == json.loads(receipt.read_text(encoding="utf-8"))
    result = {"outcome": outcome, "candidate": "abababababababababababababababababababab"}
    if outcome == "released":
        result["head"] = "published"
    else:
        result.update(wi="issue", cause="cause", unfixed="未修正")
    (second / "result.json").write_text(json.dumps(result), encoding="utf-8")
    tick(1025)
    tick(1086)
    assert ops.start.call_count == 4 and not (second / "candidate.json").exists()
    supervisor_audit.Audits._audit_arguments(Mock(directory=tmp_path, state=supervisor_records.State("sup")))  # noqa: SLF001
    text = (tmp_path / supervisor_audit.AUDIT_DIRECTORY / "releases.txt").read_text(encoding="utf-8")
    assert "abababababababababababababababababababab" in text and "ci-link" in text and "未処理" not in text


def test_successful_develop_runs_uses_only_concluded_runs_of_each_commit(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        ("a", "in_progress", None),
        ("a", "completed", "success"),
        ("b", "completed", "success"),
        ("b", "completed", "failure"),
        ("c", "completed", "cancelled"),
    ]
    runs = [
        {"headSha": sha, "status": status, "conclusion": conclusion, "updatedAt": "", "url": f"{sha}-{conclusion}"}
        for sha, status, conclusion in rows
    ]
    monkeypatch.setattr(
        release_dotfiles.subprocess, "run", lambda argv, **_: subprocess.CompletedProcess(argv, 0, json.dumps(runs), "")
    )
    assert [run["url"] for run in release_dotfiles.successful_develop_runs()] == ["a-success"]


def test_candidate_lookup_failure_releases_publication(repo, tmp_path, monkeypatch):
    _prepare_origin(repo, tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.setenv(agents_db.AGENT_ENV, "publisher")
    monkeypatch.setattr(release_dotfiles, "_require_publisher", lambda repo: None)

    def fail():
        assert publication_mark.repository("publisher") == repo.resolve()
        raise subprocess.CalledProcessError(1, ["gh", "run", "list"])

    monkeypatch.setattr(release_dotfiles, "successful_develop_runs", fail)
    assert release_dotfiles.main(["candidate", "--cutoff", "2026-12-05T08:00:00+09:00"]) == 2
    assert publication_mark.repository("publisher") is None
