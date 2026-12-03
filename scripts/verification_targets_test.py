import json
import pathlib
import subprocess
import sys

import pytest
import verification_targets
from agent_toolkit._common import task_documents
from agent_toolkit._testing.git_repository import commit_all, init_repository
from agent_toolkit._testing.lane_integration_support import _integration_args, _integration_selection
from agent_toolkit._testing.lane_support import _create, _invoke
from pyfltr_precommit import main as precommit_main
from verification_targets import consumer_tests, required_tests, uncovered_tests

from scripts.verification_script_uses import SharedBehavior

_PLUGIN = "agent-" + "toolkit"
_MISSING_REFERENCE = f"{_PLUGIN}/agent_toolkit/_atk/wi.py"
_WORKFLOW_FIXTURE_TESTS = {
    "ci_workflow_test.py",
    "ci_workflow_ownership_test.py",
    "ci_workflow_windows_test.py",
}
_WORKFLOW = ".github/workflows/ci.yaml"
_OWNER_COMMAND = "python3 scripts/ci_owner.py"
_OWNER_TESTS = {"ci_workflow_invariant_test.py", "ci_workflow_ownership_test.py", "scripts/ci_result_test.py"}
_SCOPE_TEST = ".claude/skills/develop-dotfiles/scripts/ci_pytest_scope_test.py"
_WORKFLOW_TEST_INPUTS = _WORKFLOW_FIXTURE_TESTS | {
    "_test_helpers.py",
    _WORKFLOW,
    _SCOPE_TEST,
    "ci_workflow_invariant_test.py",
    "scripts/ci_owner.py",
    "scripts/ci_result_test.py",
    "claude_statusline_invariant_test.py",
    "scripts/check_statusline_version_test.py",
    "agent-toolkit/agent_toolkit/_hooks/user_prompt_submit_test.py",
    "pytools/releaser_workflow_test.py",
}

_FIXTURE_SWEEP_TESTS = {
    "pytools/post_apply_logging_test.py",
    f"{_PLUGIN}/agent_toolkit/atk_agent_parser_test.py",
    f"{_PLUGIN}/agent_toolkit/_testing/isolation_test.py",
}
_FIXTURE_SYNC_TESTS = {
    f"{_PLUGIN}/agent_toolkit/{name}"
    for name in (
        "_testing/isolation_test.py",
        "_hooks/process_wi_notifications_test.py",
        "_atk/wi/mutations/content_dry_run_test.py",
        "_atk/wi/submit_test.py",
        "_atk/wi/attachments_test.py",
    )
}
_FIXTURE_TESTS = _FIXTURE_SWEEP_TESTS | _FIXTURE_SYNC_TESTS
_ROOT_ISOLATION_TESTS = {"pytools/isolation_test.py", "scripts/isolation_test.py"}
_TOOLKIT_ISOLATION_TESTS = {
    f"{_PLUGIN}/agent_toolkit/_testing/isolation_probe_test.py",
    f"{_PLUGIN}/agent_toolkit/_testing/isolation_test.py",
    f"{_PLUGIN}/skills/conftest_test.py",
}
_ISOLATION_MODULE = f"{_PLUGIN}/agent_toolkit/_testing/isolation.py"
_SWEEP_MODULE = f"{_PLUGIN}/agent_toolkit/_atk/managed_temp/auto_sweep.py"
_SYNC_MODULE = f"{_PLUGIN}/agent_toolkit/_atk/wi/background_sync.py"


@pytest.mark.parametrize(
    ("source", "binding", "expected"),
    [
        (
            _ISOLATION_MODULE,
            "def isolate_development_state():\n    apply_development_state_isolation()\n",
            _FIXTURE_TESTS | _ROOT_ISOLATION_TESTS | _TOOLKIT_ISOLATION_TESTS,
        ),
        (
            "conftest.py",
            "isolate_development_state = isolation.isolate_development_state\n",
            {"pytools/post_apply_logging_test.py"} | _ROOT_ISOLATION_TESTS,
        ),
        (
            f"{_PLUGIN}/conftest.py",
            "isolate_development_state = isolation.isolate_development_state\n",
            (_FIXTURE_TESTS - {"pytools/post_apply_logging_test.py"}) | _TOOLKIT_ISOLATION_TESTS,
        ),
        (_SWEEP_MODULE, "def schedule(now):\n    if os.environ.get(DISABLED) == '1':\n        return\n", _FIXTURE_SWEEP_TESTS),
        (_SYNC_MODULE, "def schedule(notes):\n    if os.environ.get(DISABLED) == '1':\n        return\n", _FIXTURE_SYNC_TESTS),
        (
            _SYNC_MODULE,
            "def schedule_if_stale(notes):\n    if os.environ.get(DISABLED) == '1':\n        return\n",
            _FIXTURE_SYNC_TESTS,
        ),
        (_SYNC_MODULE, "def run(notes):\n    return True\n", set()),
        ("conftest.py", "quiet_dependency_loggers = dependency_logging.quiet_dependency_loggers\n", set()),
        (_ISOLATION_MODULE, "# 設定は変えない\n", set()),
        ("unrelated.py", "unrelated = True\n", set()),
    ],
)
def test_fixture_changes_select_only_affected_scope(tmp_path, source, binding, expected):
    tests = _FIXTURE_TESTS | _ROOT_ISOLATION_TESTS | _TOOLKIT_ISOLATION_TESTS | {"pytools/unrelated_test.py"}
    registration = source in {"conftest.py", f"{_PLUGIN}/conftest.py"} and "isolate_development_state =" in binding
    root = init_repository(
        tmp_path / "repo",
        files={source: binding if registration else "", **dict.fromkeys(tests, "")},
        commit_message="基点",
    )
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    (root / source).write_text("" if registration else binding, encoding="utf-8")
    for comparison in (None, base):
        snapshot = consumer_tests(root, [source], base=comparison)
        assert {
            row["test"] for row in snapshot.get("cross_contracts", ()) if row["reason"].startswith("pytest-isolation:")
        } == expected
    scope, _ = verification_targets.integration_scope(root, base)
    assert {row["test"] for row in scope.tests if row["reason"].startswith("pytest-isolation:")} == expected


@pytest.mark.parametrize(
    ("source", "old", "new", "expected", "workflow_command"),
    [
        (
            _WORKFLOW,
            "common-ci-owner:",
            "common-ci-owner: # 差分",
            _WORKFLOW_FIXTURE_TESTS
            | {
                "ci_workflow_invariant_test.py",
                "scripts/ci_result_test.py",
                _SCOPE_TEST,
                "claude_statusline_invariant_test.py",
                "scripts/check_statusline_version_test.py",
            },
            "",
        ),
        (
            "scripts/ci_owner.py",
            "",
            "\nVALUE = 3\n",
            _OWNER_TESTS,
            _OWNER_COMMAND,
        ),
        (
            "scripts/ci_owner.py",
            "",
            "\nVALUE = 3\n",
            _OWNER_TESTS,
            _OWNER_COMMAND + " # owner's decision",
        ),
        (
            "scripts/ci_owner.py",
            "",
            "\nVALUE = 3\n",
            {"scripts/ci_result_test.py"},
            _OWNER_COMMAND + "#unrelated",
        ),
        ("_test_helpers.py", "return load_workflow()", "return dict(load_workflow())", _WORKFLOW_FIXTURE_TESTS, ""),
        (
            "_test_helpers.py",
            'WORKFLOW_PATH.open(encoding="utf-8")',
            'WORKFLOW_PATH.open(encoding="utf8")',
            _WORKFLOW_FIXTURE_TESTS | {"ci_workflow_invariant_test.py"},
            "",
        ),
        (
            "_test_helpers.py",
            'WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "ci.yaml"',
            'WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "alternate.yaml"',
            _WORKFLOW_FIXTURE_TESTS | {"ci_workflow_invariant_test.py"},
            "",
        ),
        ("_test_helpers.py", "_OWNS = ", "_OWNS = 0 or ", set(), ""),
        ("unrelated.py", "other = 1", "other = 2", set(), ""),
    ],
)
def test_workflow_inputs_require_actual_consumers_in_both_entrypoints(tmp_path, source, old, new, expected, workflow_command):
    current = pathlib.Path(__file__).resolve().parents[1]
    files = {name: (current / name).read_text(encoding="utf-8") for name in _WORKFLOW_TEST_INPUTS}
    files["unrelated.py"] = "other = 1\n"
    if workflow_command:
        existing_run = f"run: {_OWNER_COMMAND}\n"
        assert files[_WORKFLOW].count(existing_run) == 1
        files[_WORKFLOW] = files[_WORKFLOW].replace(existing_run, f"run: |\n          {workflow_command}\n")
    root = init_repository(tmp_path / "repo", files=files, commit_message="CI利用の基点")
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    original = files[source]
    amended = original.replace(old, new, 1) if old else original + new
    assert amended != original
    (root / source).write_text(amended, encoding="utf-8")
    snapshot = consumer_tests(root, [source], base=base)
    mandatory = {row["test"] for row in snapshot["cross_contracts"] if not row["reason"].startswith("direct-import:")}
    assert mandatory & _WORKFLOW_TEST_INPUTS == expected
    scope, _changed = verification_targets.integration_scope(root, base)
    tests = scope.by_command("ty").get("pytest", set())
    if expected == _OWNER_TESTS:
        assert expected <= tests
    selected = {row["test"] for row in scope.tests if not row["reason"].startswith("direct-import:")}
    assert (selected & _WORKFLOW_TEST_INPUTS) - {"ci_workflow_invariant_test.py", "claude_statusline_invariant_test.py"} == (
        expected - {"ci_workflow_invariant_test.py", "claude_statusline_invariant_test.py"}
    )


@pytest.mark.parametrize(
    ("implementation", "before", "after", "affected"),
    [
        ("provider.py", "return 1", "return 2", True),
        ("registration.py", "read() + 1", "read() + 2", True),
        ("provider.py", "return 3", "return 4", False),
        ("unrelated.py", "return 1", "return 2", False),
    ],
)
def test_shared_behavior_selects_only_tests_that_use_its_entry(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, implementation: str, before: str, after: str, affected: bool
) -> None:
    behavior = SharedBehavior(
        "cache-refresh", "pkg.entry.refresh", (("pkg/provider.py", "Cache.read"), ("pkg/registration.py", "start"))
    )
    monkeypatch.setattr(verification_targets, "_SHARED_BEHAVIORS", (behavior,))
    source = {
        "provider.py": "class Cache:\n    def read(self):\n        return 1\n    def describe(self):\n        return 3\n",
        "registration.py": "from .provider import Cache\ndef start():\n    return Cache().read() + 1\n",
        "unrelated.py": "def read():\n    return 1\n",
    }
    root = init_repository(
        tmp_path / "repo",
        files={
            **{f"pkg/{name}": value for name, value in source.items()},
            "pkg/entry.py": "from .registration import start\ndef refresh():\n    return start()\n",
            "pkg/cache_test.py": "from .entry import refresh as run\ndef test_refresh():\n    assert run() == 2\n",
            "pkg/mention_test.py": 'def test_text():\n    assert "pkg.entry.refresh()"\n',
            "pkg/import_only_test.py": "from .entry import refresh\ndef test_unused():\n    assert refresh\n",
            "pkg/shadow_test.py": "from .entry import refresh\ndef test_other(refresh):\n    refresh()\n",
        },
        commit_message="基点",
    )
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    path = f"pkg/{implementation}"
    (root / path).write_text(source[implementation].replace(before, after), encoding="utf-8")
    expected = [{"test": "pkg/cache_test.py", "reason": "shared-behavior:cache-refresh"}] if affected else []
    snapshot = consumer_tests(root, [path], base=base)
    assert [item for item in snapshot["cross_contracts"] if item["reason"].startswith("shared-behavior:")] == expected
    scope, _ = verification_targets.integration_scope(root, base)
    assert [item for item in scope.tests if item["reason"].startswith("shared-behavior:")] == expected


def test_integration_compares_changed_wait_reader_with_unchanged_peer(tmp_path: pathlib.Path) -> None:
    status = f"{_PLUGIN}/agent_toolkit/_atk/status_resources.py"
    progress = f"{_PLUGIN}/agent_toolkit/_hooks/progress_self_check.py"
    root = init_repository(
        tmp_path / "repo", files={status: "x = 1\n", progress: "x = 2\n", "unrelated.py": "x = 3\n"}, commit_message="init"
    )
    assert verification_targets.duplicate_scope(root, [status]) == ([status], sorted([status, progress]))


@pytest.mark.parametrize(
    ("leftover", "delete_provider"),
    [
        ("from pkg import provider\n\ndef execute():\n    return provider.read()\n", False),
        ("def execute():\n    import pkg.provider\n", True),
    ],
)
def test_integration_selects_leftover_import_and_its_runtime_test(
    tmp_path: pathlib.Path, leftover: str, delete_provider: bool
) -> None:
    root = init_repository(
        tmp_path / "repo",
        files={
            "pkg/__init__.py": "",
            "pkg/provider.py": "def read():\n    return 1\n",
            "pkg/caller.py": leftover,
            "pkg/caller_test.py": "from pkg.caller import execute\n\ndef test_execute():\n    assert execute() == 1\n",
            "unrelated.py": "from pathlib import Path\n\ndef execute():\n    return Path('other').read()\n",
        },
        commit_message="init",
    )
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    provider = root / "pkg/provider.py"
    if delete_provider:
        provider.unlink()
    else:
        provider.write_text("def other():\n    return 1\n", encoding="utf-8")
    scope, _ = verification_targets.integration_scope(root, base)
    assert {"path": "pkg/caller.py", "reason": "removed-import"} in scope.type_checks
    assert {"test": "pkg/caller_test.py", "reason": "removed-import"} in scope.tests
    assert not any(row["path"] == "unrelated.py" for row in scope.type_checks)
    if delete_provider:
        return
    (root / "pkg/caller.py").write_text(
        "from pkg.provider import other\n\ndef execute():\n    return other()\n", encoding="utf-8"
    )
    scope, _ = verification_targets.integration_scope(root, base)
    assert {"path": "pkg/caller.py", "reason": "removed-import"} in scope.type_checks
    assert {"test": "pkg/caller_test.py", "reason": "removed-import"} in scope.tests


def test_direct_and_named_consumers(tmp_path: pathlib.Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for name, body in {
        "source.py": "",
        "middle.py": "import source as alias",
        "other_test.py": "import source as alias",
        "indirect_test.py": "from middle import alias",
        "source_interval_test.py": "",
        "mention_test.py": "resource = 'source'",
        "pkg/mod.py": "",
        "pkg_from_test.py": "from root.pkg import (\n    other,\n    mod,\n)",
        "pkg_dotted_test.py": "monkeypatch.setattr('root.pkg.mod.value', 1)",
        "pkg_other_test.py": "from root.other import mod",
    }.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(body, encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    commit_all(tmp_path, "init")
    snapshot = consumer_tests(tmp_path, ["source.py"])
    assert [(item["test"], item["required"]) for item in snapshot["candidates"]] == [
        ("mention_test.py", False),
        ("other_test.py", True),
        ("source_interval_test.py", False),
    ]
    with pytest.raises(ValueError, match="意味判定が不足"):
        required_tests(snapshot)
    review = {
        **snapshot,
        "decisions": [
            {"source": "source.py", "test": "mention_test.py", "include": False, "reason": "単なる文字列参照"},
            {
                "source": "source.py",
                "test": "source_interval_test.py",
                "include": True,
                "reason": "名前で対応する契約を検査する",
            },
        ],
    }
    assert required_tests(snapshot, review) == ["other_test.py", "source_interval_test.py"]
    package = consumer_tests(tmp_path, ["pkg/mod.py"])
    assert {row["test"] for row in package["candidates"]} == {"pkg_dotted_test.py", "pkg_from_test.py", "pkg_other_test.py"}
    assert not any(row["required"] for row in package["candidates"])
    assert consumer_tests(tmp_path, [str(tmp_path / "source.py")]) == consumer_tests(tmp_path, ["source.py"])
    assert uncovered_tests(tmp_path, ["other_test.py"], ["source.py"]) == ["other_test.py"]
    assert uncovered_tests(tmp_path, ["other_test.py"], [str(tmp_path)]) == []
    assert uncovered_tests(tmp_path, ["other_test.py"], []) == []
    with pytest.raises(ValueError):
        consumer_tests(tmp_path, ["../outside.py"])


def test_empty_result_and_failed_listing_are_distinct(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """正常な空集合とGitの取得失敗を区別する。"""
    init_repository(tmp_path, files={"keep.txt": ""}, commit_message="init")
    assert not consumer_tests(tmp_path, [])["candidates"]
    monkeypatch.setattr(
        verification_targets.git_command, "run", lambda *args, **kwargs: subprocess.CompletedProcess([], 1, b"", b"failure")
    )
    with pytest.raises(ValueError, match="追跡ファイルを取得できない"):
        consumer_tests(tmp_path, [])


@pytest.mark.parametrize(
    ("path", "original", "changed", "expected"),
    [
        (
            "agent-toolkit/skills/atk-mode/SKILL.md",
            "# 前\n",
            "# 次\n",
            ["markdown_link_anchor_invariant_test.py", "retired_terms_invariant_test.py"],
        ),
        (
            "agent-toolkit/agent_toolkit/_atk/run_skill.py",
            "",
            'commands.add_parser("sample")\n',
            [
                "agent-toolkit/agent_toolkit/atk_help_test.py",
                "agent-toolkit/agent_toolkit/hook_budget_test.py",
                "markdown_link_anchor_invariant_test.py",
            ],
        ),
        ("pytools/process_example.py", "", "child.terminate()\n", ["subprocess_stop_invariant_test.py"]),
        ("scripts/message.py", "", 'MESSAGE = "変更"\n', ["retired_terms_invariant_test.py"]),
        ("scripts/unrelated.py", "", "VALUE = 2\n", []),
        (
            "ci_workflow_test.py",
            "",
            f'TARGET = "{_MISSING_REFERENCE}"\n',
            ["agent_toolkit_reference_invariant_test.py"],
        ),
    ],
)
def test_integration_argv_covers_cross_contracts_even_if_sources_are_omitted(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    path: str,
    original: str,
    changed: str,
    expected: list[str],
) -> None:
    root = init_repository(tmp_path / "repo", files={path: original, "one_test.py": ""}, commit_message="init")
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True).stdout.strip()
    (root / path).write_text(changed, encoding="utf-8")
    assert required_tests(consumer_tests(root, [], base=base)) == expected
    monkeypatch.chdir(root)
    planned = ["run", "--no-always-targets", "--commands=pytest", "one_test.py"]
    assert precommit_main(["--check-argv", json.dumps(planned), "--against", base]) == bool(expected)
    err = capsys.readouterr().err
    assert all(test in err for test in expected)


@pytest.mark.parametrize(
    ("path", "before", "after", "reason", "tests"),
    [
        (
            "agent-toolkit/agent_toolkit/_hooks/permission_denial_notice.py",
            "import time\n",
            "import time\nimport pathlib\n",
            "hook-import-budget",
            {"hook_budget_test.py"},
        ),
        (
            "agent-toolkit/agent_toolkit/_agents_server/launch_requests.py",
            "LABEL = 'long'\n",
            "LABEL = 'short'\n",
            "shared-codex-launch",
            {"codex_interrupt_test.py", "codex_resume_test.py"},
        ),
        (
            "scripts/sync_generated_files.py",
            "def sync_return_contracts():\n    return 1\n",
            "def sync_return_contracts():\n    return 2\n",
            "role-document-generation",
            {"task_documents_invariant_test.py"},
        ),
        (
            "scripts/sync_generated_files.py",
            "def main():\n    sync_return_contracts()\n",
            "def main():\n    pass\n",
            "role-document-generation",
            {"task_documents_invariant_test.py"},
        ),
        (
            "scripts/sync_generated_files.py",
            "def main():\n    sync_return_contracts()\nif __name__ == '__main__':\n    main()\n",
            "def main():\n    sync_return_contracts()\nif __name__ == '__main__':\n    pass\n",
            "role-document-generation",
            {"task_documents_invariant_test.py"},
        ),
        (
            "scripts/sync_generated_files.py",
            "def main():\n    sync_return_contracts()\n",
            "def main():\n    return 0\n    sync_return_contracts()\n",
            "role-document-generation",
            {"task_documents_invariant_test.py"},
        ),
        (
            "scripts/sync_generated_files.py",
            "def main():\n    try:\n        sync_return_contracts()\n    except ValueError:\n        print('old')\n",
            "def main():\n    try:\n        sync_return_contracts()\n    except ValueError:\n        print('new')\n",
            "role-document-generation",
            set(),
        ),
        (
            "scripts/sync_generated_files.py",
            "def main():\n    'old'\n    sync_return_contracts()\n",
            "def main():\n    'new'\n    sync_return_contracts()\n",
            "role-document-generation",
            set(),
        ),
        (
            "scripts/sync_generated_files.py",
            "def other():\n    return 1\n",
            "def other():\n    return 2\n",
            "role-document-generation",
            set(),
        ),
        (
            "agent-toolkit/agent_toolkit/_common/task_documents.py",
            "NOTICE = 'old'\ndef input_contract_body():\n    return NOTICE\n",
            "NOTICE = 'new'\ndef input_contract_body():\n    return NOTICE\n",
            "role-document-generation",
            {"task_documents_invariant_test.py"},
        ),
        (
            f"{_PLUGIN}/{task_documents.ROLE_DOCUMENT_DIRECTORY}/example.subagent.md",
            "# Example\n\n## 出力\n\n- 前\n",
            "# Example\n\n## 出力\n\n- 後\n",
            "role-document-generation",
            {"task_documents_invariant_test.py"},
        ),
        (
            "agent-basics/skills/quality-principles/references/facts.md",
            "# 事実\n\n## 結果の返却\n\n前\n\n## 他\n\n同じ\n",
            "# 事実\n\n## 結果の返却\n\n後\n\n## 他\n\n同じ\n",
            "role-document-generation",
            {"task_documents_invariant_test.py"},
        ),
        (
            "agent-basics/skills/quality-principles/references/facts.md",
            "# 事実\n\n## 結果の返却\n\n同じ\n\n## 他\n\n前\n",
            "# 事実\n\n## 結果の返却\n\n同じ\n\n## 他\n\n後\n",
            "role-document-generation",
            set(),
        ),
    ],
)
def test_source_changes_select_cross_contracts(
    tmp_path: pathlib.Path, path: str, before: str, after: str, reason: str, tests: set[str]
) -> None:
    root = init_repository(tmp_path / "repo", files={path: before})
    base = commit_all(root, "基点")
    (root / path).write_text(after, encoding="utf-8")
    selected = consumer_tests(root, [path], base=base)
    assert {pathlib.Path(row["test"]).name for row in selected["cross_contracts"] if row["reason"] == reason} == tests
    if reason == "role-document-generation":
        assert {pathlib.Path(row["test"]).name for row in consumer_tests(root, [path]).get("cross_contracts", [])} == tests


@pytest.mark.parametrize("remove_policy", [False, True])
def test_individually_valid_norm_changes_fail_on_combined_tree(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], remove_policy: bool
) -> None:
    root, selection, record = _create(tmp_path, monkeypatch, capsys)
    _integration_selection(selection, monkeypatch, root)
    worktree = pathlib.Path(record["worktree"])
    documents = pathlib.Path("agent-toolkit/skills/atk-mode")
    (worktree / documents).mkdir(parents=True)
    (worktree / documents / "base.md").write_text("A", encoding="ascii")
    verification = [
        sys.executable,
        "-c",
        "import pathlib,sys; sys.exit(len(list(pathlib.Path(sys.argv[1]).glob('*.md'))) > 2)",
        str(documents),
    ]
    policy = worktree / "pyproject.toml"
    policy.write_text(
        "[tool.agent-toolkit.lane-integration]\nverification = " + json.dumps(verification) + "\n", encoding="utf-8"
    )
    base = commit_all(worktree, "共通基点")
    subprocess.run(["git", "merge", "--ff-only", base], cwd=root, check=True, capture_output=True)

    def accepted_change(directory: pathlib.Path, name: str) -> str:
        (directory / documents / name).write_text("A" * 10, encoding="ascii")
        candidate = commit_all(directory, name)
        assert subprocess.run(verification, cwd=directory, check=False, capture_output=True).returncode == 0
        return candidate

    first = accepted_change(root, "first.md")
    if remove_policy:
        policy.write_text("[tool]\n", encoding="utf-8")
    second = accepted_change(worktree, "second.md")
    manifest = tmp_path / "manifest.json"
    handoff = tmp_path / "handoff.md"
    handoff.write_text("受入試験", encoding="utf-8")
    manifest.write_text(
        json.dumps(
            {
                "plans": [],
                "wis": [{"name": "20261023-000000-001.md", "commands": []}],
                "verification": [[sys.executable, "-c", "pass"]],
            }
        ),
        encoding="utf-8",
    )
    code, _, error = _invoke(capsys, *_integration_args(record, root, manifest, second))
    assert code == 2 and "verification-project-0が終了1" in error
    current = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True).stdout.strip()
    assert current == first
    assert not (root / documents / "second.md").exists()


def test_documents_and_registered_stop_modules_reach_indirect_consumers(tmp_path: pathlib.Path) -> None:
    toolkit = "agent-toolkit/agent_toolkit"
    hook = f"{toolkit}/_hooks/bugfix_gate.py"
    document = "guide/process-wi-selection.md"
    root = init_repository(
        tmp_path / "repo",
        files={
            document: "",
            f"{toolkit}/__init__.py": "",
            f"{toolkit}/_testing/__init__.py": "",
            f"{toolkit}/_testing/support.py": "SOURCE = 'process-wi-selection.md'",
            f"{toolkit}/_hooks/__init__.py": "",
            f"{toolkit}/_hooks/stop.py": 'CHECK_MODULE_NAMES = ("bugfix_gate",)',
            hook: "",
            "reader_test.py": "from agent_toolkit._testing import support",
            "user_response_advisor_test.py": "from agent_toolkit._hooks import stop",
            "delivered_repost_gate_test.py": "import agent_toolkit._hooks.stop",
            "unrelated_test.py": "SOURCE = 'other-process-wi-selection.md'",
        },
        commit_message="init",
    )
    candidates = consumer_tests(root, [document, hook])["candidates"]
    assert [(c["source"], c["test"], c["required"], c["reasons"]) for c in candidates] == [
        (hook, "delivered_repost_gate_test.py", False, ["hook-entry-reference"]),
        (document, "reader_test.py", False, ["test-support-reference"]),
        (hook, "user_response_advisor_test.py", False, ["hook-entry-reference"]),
    ]


def test_invalid_source_and_unreadable_tracked_source(tmp_path: pathlib.Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "keep.txt").write_text("", encoding="utf-8")
    commit_all(tmp_path, "init")
    with pytest.raises(ValueError):
        consumer_tests(tmp_path, ["missing.py"])
    source = tmp_path / "bad_test.py"
    source.write_text("def (", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    assert not consumer_tests(tmp_path, [])["candidates"]
    module = tmp_path / "source.py"
    module.write_text("", encoding="utf-8")
    with pytest.raises(SyntaxError):
        consumer_tests(tmp_path, ["source.py"])
    with pytest.raises(ValueError):
        uncovered_tests(tmp_path, ["a_test.py"], [str(tmp_path.parent)])


def test_tracked_test_deleted_in_worktree_matches_staged_deletion(tmp_path: pathlib.Path) -> None:
    root = init_repository(
        tmp_path / "repo",
        files={"source.py": "", "kept_test.py": "import source\n", "deleted_test.py": "import source\n"},
        commit_message="init",
    )
    (root / "deleted_test.py").unlink()
    unstaged = consumer_tests(root, ["source.py"])
    assert [row["test"] for row in unstaged["candidates"]] == ["kept_test.py"]
    subprocess.run(["git", "-C", str(root), "rm", "-q", "--cached", "--", "deleted_test.py"], check=True)
    assert consumer_tests(root, ["source.py"]) == unstaged


def test_package_imports_and_ambiguous_references(tmp_path: pathlib.Path) -> None:
    root = init_repository(
        tmp_path / "repo",
        files={
            "pkg/__init__.py": "",
            "pkg/atk.py": "",
            "other/__init__.py": "",
            "other/atk.py": "",
            "alias_test.py": "from pkg import atk as alias\nalias.main()\n",
            "different_test.py": "from other import atk\n",
            "dynamic_test.py": "import importlib\nimportlib.import_module('pkg.atk')\n",
            "cli_test.py": "command = ['python', 'pkg/atk.py']\n",
            "middle.py": "from pkg import atk\n",
            "indirect_test.py": "from middle import atk\n",
        },
        commit_message="init",
    )
    snapshot = consumer_tests(root, ["pkg/atk.py"])
    candidates = {row["test"]: row for row in snapshot["candidates"]}
    assert candidates["alias_test.py"]["required"] is True
    assert candidates["different_test.py"]["required"] is False
    assert candidates["dynamic_test.py"]["required"] is False
    assert "path-reference" in candidates["cli_test.py"]["reasons"]
    review = {
        **snapshot,
        "decisions": [
            {
                "source": "pkg/atk.py",
                "test": name,
                "include": name != "different_test.py",
                "reason": "公開CLI/動的/中間利用を確認" if name != "different_test.py" else "別packageの同名モジュール",
            }
            for name, row in candidates.items()
            if not row["required"]
        ],
    }
    assert required_tests(snapshot, review) == ["alias_test.py", "cli_test.py", "dynamic_test.py", "indirect_test.py"]
    commit_all(root, "new head")
    with pytest.raises(ValueError, match="一致しない"):
        required_tests(consumer_tests(root, ["pkg/atk.py"]), review)


@pytest.mark.parametrize(
    "decisions",
    [
        [],
        [{"source": "x.py", "test": "x_test.py", "include": False, "reason": ""}],
        [{"source": "x.py", "test": "x_test.py", "include": 0, "reason": "wrong type"}],
    ],
)
def test_incomplete_decisions_are_not_confirmation(decisions: list[dict[str, object]]) -> None:
    snapshot = {
        "head": "a",
        "sources": ["x.py"],
        "candidates": [{"source": "x.py", "test": "x_test.py", "required": False, "reasons": ["test-name"]}],
    }
    with pytest.raises(ValueError):
        required_tests(snapshot, {**snapshot, "decisions": decisions})


@pytest.mark.parametrize(
    "target",
    [
        f"{_PLUGIN}/agent_toolkit/_atk/moved.py",
        f"{_PLUGIN}/share/example.md",
    ],
)
def test_removed_reference_target_requires_reference_check(tmp_path: pathlib.Path, target: str) -> None:
    root = init_repository(tmp_path / "repo", files={target: "", "notes.txt": "a"}, commit_message="init")
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True).stdout.strip()
    (root / target).unlink()
    assert {"test": "agent_toolkit_reference_invariant_test.py", "reason": "reference-target-removed"} in (
        verification_targets.cross_scope(root, base).tests
    )
    (root / target).write_text("", encoding="utf-8")
    (root / "notes.txt").write_text("b", encoding="utf-8")
    assert verification_targets.cross_scope(root, base).tests == []


def test_reference_contract_is_required_without_base(tmp_path: pathlib.Path) -> None:
    root = init_repository(
        tmp_path / "repo",
        files={
            "ci_workflow_test.py": f'TARGET = "{_MISSING_REFERENCE}"\n',
            "plain.py": "VALUE = 1\n",
            "agent_toolkit_reference_invariant_test.py": "import plain\n",
        },
        commit_message="init",
    )
    snapshot = consumer_tests(root, ["ci_workflow_test.py"])
    assert snapshot["reference_contracts"] == [
        {
            "test": "agent_toolkit_reference_invariant_test.py",
            "reason": "repository-references",
            "source": "ci_workflow_test.py",
        }
    ]
    assert required_tests(snapshot) == ["agent_toolkit_reference_invariant_test.py"]
    assert uncovered_tests(root, required_tests(snapshot), ["ci_workflow_test.py"]) == [
        "agent_toolkit_reference_invariant_test.py"
    ]
    plain = consumer_tests(root, ["plain.py"])
    assert plain["reference_contracts"] == []
    assert [(row["test"], row["required"]) for row in plain["candidates"]] == [
        ("agent_toolkit_reference_invariant_test.py", True)
    ]


@pytest.mark.parametrize("prefix", ["", "+", "++", "-", "--"])
def test_reference_in_header_like_hunk_line_requires_reference_check(tmp_path: pathlib.Path, prefix: str) -> None:
    root = init_repository(tmp_path / "repo", files={"notes.md": "x\n"}, commit_message="init")
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True).stdout.strip()
    (root / "notes.md").write_text(f"{prefix}{prefix} ref {_PLUGIN}:/share/example.md\n", encoding="utf-8")
    assert {"test": "agent_toolkit_reference_invariant_test.py", "reason": "repository-references"} in (
        verification_targets.cross_scope(root, base).tests
    )


@pytest.mark.parametrize("form", ["relative", "dot", "absolute"])
def test_reference_contract_is_independent_of_path_form(tmp_path: pathlib.Path, form: str) -> None:
    root = init_repository(
        tmp_path / "repo",
        files={
            "notes.md": f"{_MISSING_REFERENCE}\n",
            "agent_toolkit_reference_invariant_test.py": "TARGET = 'notes.md'\n",
            "unrelated.md": "x\n",
        },
        commit_message="init",
    )
    given = {"relative": "notes.md", "dot": "./notes.md", "absolute": str(root.resolve() / "notes.md")}[form]
    snapshot = consumer_tests(root, [given])
    assert [row["source"] for row in snapshot["reference_contracts"]] == ["notes.md"]
    assert required_tests(snapshot) == ["agent_toolkit_reference_invariant_test.py"]
    unrelated = consumer_tests(root, ["unrelated.md"])
    assert unrelated["reference_contracts"] == []


def test_removed_non_reference_target_does_not_require_reference_check(tmp_path: pathlib.Path) -> None:
    root = init_repository(tmp_path / "repo", files={"generated/output.py": ""}, commit_message="init")
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True).stdout.strip()
    (root / "generated/output.py").unlink()
    assert verification_targets.cross_scope(root, base).tests == []


@pytest.mark.parametrize("include", [False, True])
@pytest.mark.parametrize("compared", [False, True])
def test_adding_reference_check_to_targets_keeps_saved_decisions(tmp_path: pathlib.Path, include: bool, compared: bool) -> None:
    root = init_repository(
        tmp_path / "repo",
        files={
            "helper.py": "VALUE = 1\n",
            "agent_toolkit_reference_invariant_test.py": "NAME = 'helper'\n",
        },
        commit_message="init",
    )
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip() if compared else None
    (root / "helper.py").write_text("VALUE = 2\n", encoding="utf-8")
    snapshot = consumer_tests(root, ["helper.py"], base=base)
    assert [(row["test"], row["required"]) for row in snapshot["candidates"]] == [
        ("agent_toolkit_reference_invariant_test.py", False)
    ]
    decisions = [
        {
            "source": "helper.py",
            "test": "agent_toolkit_reference_invariant_test.py",
            "include": include,
            "reason": "参照検査の採否を確かめる",
        }
    ]
    review = {**snapshot, "decisions": decisions}
    with_check = consumer_tests(root, ["helper.py", "agent_toolkit_reference_invariant_test.py"], base=base)
    assert with_check["candidates"] == snapshot["candidates"]
    assert required_tests(snapshot, review) == (["agent_toolkit_reference_invariant_test.py"] if include else [])
    assert required_tests(with_check, review) == ["agent_toolkit_reference_invariant_test.py"]


def test_static_read_is_required_from_git_diff_not_argv(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = "docs/spec.txt"
    reader = "checks/reader_test.py"
    mention = "checks/mention_test.py"
    other = "checks/other_test.py"
    head_source = "from pathlib import Path\nROOT = Path(__file__).resolve().parents[1]\n"
    root = init_repository(
        tmp_path / "repo",
        files={
            path: "original",
            "else/spec.txt": "other",
            reader: head_source + "def test_input():\n    assert (ROOT / 'docs/spec.txt').read_text() == 'original'\n",
            mention: "# docs/spec.txt\n",
            other: head_source + "def test_other():\n    assert (ROOT / 'else/spec.txt').read_bytes()\n",
        },
    )
    base = commit_all(root, "init")
    (root / path).write_text("changed", encoding="utf-8")
    expected = [{"test": reader, "reason": "direct-file-read:docs/spec.txt"}]
    with_source = consumer_tests(root, [path], base=base)
    without_sources = consumer_tests(root, [], base=base)
    assert with_source == without_sources and with_source["cross_contracts"] == expected
    assert {(candidate["test"], candidate["required"]) for candidate in with_source["candidates"]} == {
        (reader, False),
        (mention, False),
        (other, False),
    }
    review = {
        **with_source,
        "decisions": [
            {"source": path, "test": p, "include": False, "reason": "説明か同名の別ファイル"} for p in (reader, mention, other)
        ],
    }
    assert required_tests(with_source, review) == [reader]
    evidence = tmp_path / "consumer-review.json"
    evidence.write_text(json.dumps(review), encoding="utf-8")
    monkeypatch.chdir(root)
    options = ["--consumer-review", str(evidence)]
    with pytest.raises(SystemExit, match="2"):
        precommit_main(["--check-argv", "[]", "--against", base, "--consumer-review", "missing.json"])
    assert "--consumer-tests --against <同じ比較元の完全OID>" in capsys.readouterr().err
    for target in (path, mention):
        argv = ["run", "--commands=pytest", target]
        assert precommit_main(["--check-argv", json.dumps(argv), "--against", base, *options]) == 1
        assert reader in capsys.readouterr().err
    assert precommit_main(["--check-argv", json.dumps(["run", "--commands=pytest", reader]), "--against", base, *options]) == 0
    commit_all(root, "候補を変更")
    assert precommit_main(["--check-argv", json.dumps(["run", "--commands=pytest", reader]), "--against", base, *options]) == 1
    diagnostic = capsys.readouterr().err
    assert "一致しない" in diagnostic
    assert "--consumer-tests --against <同じ比較元の完全OID>" in diagnostic


def test_comparison_keeps_only_the_referenced_same_name_document(tmp_path: pathlib.Path) -> None:
    source = "first/SKILL.md"
    actual = "first_reader_test.py"
    root = init_repository(
        tmp_path / "repo",
        files={
            source: "前",
            "other/SKILL.md": "不変",
            actual: "from pathlib import Path\ndef test_read():\n    assert (Path('first') / 'SKILL.md').read_text()\n",
            "other_reader_test.py": (
                "from pathlib import Path\ndef test_read():\n    assert Path('other/SKILL.md').read_text()\n"
            ),
            "name_only_test.py": "REFERENCE = 'SKILL.md'\n",
        },
    )
    base = commit_all(root, "基点")
    (root / source).write_text("後", encoding="utf-8")
    without_targets = consumer_tests(root, [], base=base)
    with_targets = consumer_tests(root, [source, actual, "other/SKILL.md"], base=base)
    assert with_targets == without_targets
    assert without_targets["sources"] == [source]
    assert {(row["source"], row["test"]) for row in without_targets["candidates"]} == {(source, actual)}
    assert actual in required_tests(without_targets)


def test_entry_length_check_is_required_when_only_entry_changes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    entry = "agent-toolkit/skills/atk-mode/SKILL.md"
    reader = "agent-toolkit/skills/atk_mode_entry_invariant_test.py"
    root = init_repository(tmp_path / "repo", files={entry: "# 旧版\n", reader: "", "other_test.py": ""})
    base = commit_all(root, "init")
    (root / entry).write_text("# 新版\n", encoding="utf-8")
    assert reader in required_tests(consumer_tests(root, [], base=base))
    assert reader in {item["test"] for item in verification_targets.cross_scope(root, base).tests}
    monkeypatch.chdir(root)
    for path in (entry, "other_test.py"):
        argv = ["run", "--no-always-targets", "--commands=pytest", path]
        assert precommit_main(["--check-argv", json.dumps(argv), "--against", base]) == 1
        assert reader in capsys.readouterr().err


def test_fixed_sibling_and_literal_reads_are_required(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    old = "前"
    header = "from pathlib import Path\n"
    root = init_repository(
        tmp_path / "repo",
        files={
            "spec.txt": old,
            "other/spec.txt": "別",
            "sibling_test.py": header + "def test_spec():\n    assert Path(__file__).with_name('spec.txt').read_text()\n",
            "literal_test.py": header + "def test_spec():\n    assert Path('spec.txt').read_text()\n",
            "open_test.py": "def test_spec():\n    with open('spec.txt') as source:\n        assert source.read()\n",
            "other_test.py": header + "def test_spec():\n    assert Path('other/spec.txt').read_text()\n",
            "moved_test.py": (
                header
                + "INPUT = Path('spec.txt')\n"
                + "def test_spec(monkeypatch):\n    monkeypatch.chdir('other')\n    assert INPUT.read_text()\n"
            ),
            "mention_test.py": 'NOTE = "spec.txt"\n',
        },
    )
    base = commit_all(root, "init")
    (root / "spec.txt").write_text("後", encoding="utf-8")
    readers = ["literal_test.py", "open_test.py", "sibling_test.py"]
    snapshot = consumer_tests(root, [], base=base)
    review = {
        **snapshot,
        "decisions": [
            {"source": "spec.txt", "test": name, "include": False, "reason": reason}
            for name, reason in (
                ("other_test.py", "違うパスを明示して読む"),
                ("moved_test.py", "移動後の異なる作業ディレクトリから読む"),
                ("mention_test.py", "ファイル名への言及だけで読み取りはない"),
            )
        ],
    }
    assert required_tests(snapshot, review) == readers
    assert sorted(row["test"] for row in verification_targets.cross_scope(root, base).tests) == readers
    evidence = tmp_path / "review.json"
    evidence.write_text(json.dumps(review), encoding="utf-8")
    options = ["--against", base, "--consumer-review", str(evidence)]
    monkeypatch.chdir(root)
    argv = ["run", "--commands=pytest", readers[0]]
    assert precommit_main(["--check-argv", json.dumps(argv), *options]) == 1
    diagnostic = capsys.readouterr().err
    assert all(reader in diagnostic for reader in readers[1:])
    assert precommit_main(["--check-argv", json.dumps(argv + readers[1:]), *options]) == 0


def test_inherited_override_is_required_through_export_alias(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    base_file = "pkg/base.py"
    original = "class Client:\n    async def request(self, meth: str) -> str:\n        return meth\n"
    updated = original.replace("meth: str)", "meth: str, *, quota: bool = False)")
    proxy = "pkg/proxy_helper.py"
    last = "pkg/extension.py"
    root = init_repository(
        tmp_path / "repo",
        files={
            base_file: original,
            "pkg/__init__.py": "",
            "pkg/api.py": "from .base import Client as Endpoint\n__all__ = ('Endpoint',)\n",
            "pkg/branch.py": "from . import api\nclass Middle(api.Endpoint):\n    pass\n",
            proxy: "from .branch import Middle as Parent\n"
            "class Proxy(Parent):\n    async def request(self, meth: str) -> str:\n        return meth\n",
            last: "from . import proxy_helper as ext\n"
            "class Last(ext.Proxy):\n    async def request(self, meth: str) -> str:\n        return meth\n",
            "pkg/unrelated.py": "class Client:\n    pass\nclass Other(Client):\n    def request(self):\n        pass\n",
            "other_test.py": "",
        },
    )
    base = commit_all(root, "init")
    (root / base_file).write_text(original.replace("return meth", "return meth.upper()"), encoding="utf-8")
    assert not consumer_tests(root, [], base=base).get("type_checks")
    (root / base_file).write_text(updated, encoding="utf-8")
    expected = [{"path": path, "reason": "override:pkg/base.py:Client.request"} for path in sorted([proxy, last])]
    assert consumer_tests(root, [], base=base)["type_checks"] == expected
    monkeypatch.chdir(root)
    for commands, files, error in (
        ("pytest,ty", ["other_test.py"], proxy),
        ("pytest", ["other_test.py", proxy, last], "ty"),
        ("pytest,ty", ["other_test.py", proxy, last], ""),
    ):
        argv = ["run", f"--commands={commands}", *files]
        assert precommit_main(["--check-argv", json.dumps(argv), "--against", base]) == bool(error)
        stderr = capsys.readouterr().err
        if error:
            assert error in stderr
        else:
            assert not stderr
