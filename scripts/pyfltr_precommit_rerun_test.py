import contextlib
import json
import pathlib
import subprocess
from collections.abc import Generator
from typing import Any

import _pyfltr_precommit_rerun as rerun
import pyfltr_precommit
import pytest
from _pyfltr_precommit_test_support import _REAL_NETWORK_ISOLATION_PREFIX as _REAL_NETWORK_ISOLATION_PREFIX
from _pyfltr_precommit_test_support import _assume_impact_recorded as _assume_impact_recorded
from _pyfltr_precommit_test_support import _layout_repository as _layout_repository
from _pyfltr_precommit_test_support import _no_network_isolation as _no_network_isolation
from _pyfltr_precommit_test_support import _record_pyfltr as _record_pyfltr
from _pyfltr_precommit_test_support import _record_pyfltr_with_env as _record_pyfltr_with_env
from _pyfltr_precommit_test_support import _repository as _repository
from _pyfltr_precommit_test_support import slot_events as slot_events
from agent_toolkit._common import delegated_session
from agent_toolkit._testing.git_repository import commit_all, run_git

# pyfltrは約30秒ごとに経過の行を出し、失敗した試験の実行には生の出力の抜粋の切り詰めを付ける。  pyfltr: allow-comment
_RUNNING_RECORDS = [{"kind": "command", "command": "pytest", "status": "running", "elapsed": value} for value in (29.84, 59.85)]
_OUTPUT_TRUNCATED = {
    "lines": 2597,
    "chars": 362026,
    "head_chars": 400,
    "tail_chars": 1583,
    "archive": "tools/pytest/output.log",
}


@pytest.mark.parametrize("layout", ["together", "always", "separate"])
def test_integration_does_not_start_pytest_when_lint_fails(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, slot_events: list[str], layout: str
) -> None:
    repo, base = _layout_repository(tmp_path, layout)
    (repo / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "src" / "a_test.py").write_text("from src import a\n\n\ndef test_a():\n    pass\n", encoding="utf-8")
    commit_all(repo, "change")
    monkeypatch.chdir(repo)
    collected: list[list[str]] = []
    monkeypatch.setattr(pyfltr_precommit, "_collected_files", lambda root, tests, extra: collected.append(tests) or {*tests})
    launched = _record_pyfltr(monkeypatch, lint_code=1, events=slot_events)

    assert pyfltr_precommit.main(["--verification-manages-slot", "--integration", base]) == 1

    [lint] = launched
    assert "pytest" in lint[3].split(",")
    assert not collected
    assert slot_events == ["acquire", "launch", "release"]


@pytest.mark.parametrize("marked", [False, True])
def test_integration_requests_priority_only_for_ci_fix_lane(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, slot_events: list[str], marked: bool
) -> None:
    """`atk lane integrate`がCI修正担当の印を渡した統合時検証だけが、共有の実行枠を優先で取る。  pyfltr: allow-comment"""
    repo, base = _layout_repository(tmp_path, "together")
    (repo / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
    commit_all(repo, "change")
    monkeypatch.chdir(repo)
    if marked:
        monkeypatch.setenv(delegated_session.SLOT_PRIORITY_ENV, "1")
    else:
        monkeypatch.delenv(delegated_session.SLOT_PRIORITY_ENV, raising=False)
    priorities: list[bool] = []

    @contextlib.contextmanager
    def hold(**kwargs: Any) -> Generator[None]:
        priorities.append(kwargs["priority"])
        yield

    monkeypatch.setattr(pyfltr_precommit.execution_slot, "hold", hold)
    _record_pyfltr(monkeypatch, lint_code=1, events=slot_events)

    assert pyfltr_precommit.main(["--verification-manages-slot", "--integration", base]) == 1
    assert priorities == [marked]


def test_integration_holds_one_slot_and_collects_only_always_targets(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, slot_events: list[str]
) -> None:
    repo = _repository(tmp_path)
    (repo / "pyproject.toml").write_text('[tool.pyfltr]\npytest-always-targets = ["*_invariant_test.py"]\n', encoding="utf-8")
    (repo / "scan_invariant_test.py").write_text("def test_scan():\n    pass\n", encoding="utf-8")
    commit_all(repo, "init")
    base = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "src" / "a_test.py").write_text("from src import a\n\n\ndef test_a():\n    pass\n", encoding="utf-8")
    commit_all(repo, "change")
    monkeypatch.chdir(repo)
    collected: list[list[str]] = []
    actual = pyfltr_precommit._collected_files
    monkeypatch.setattr(
        pyfltr_precommit, "_collected_files", lambda root, tests, extra: collected.append(tests) or actual(root, tests, extra)
    )
    launched = _record_pyfltr(monkeypatch, events=slot_events, whole=[])

    assert pyfltr_precommit.main(["--verification-manages-slot", "--integration", base]) == 0

    assert collected == [[str(repo / "scan_invariant_test.py")]]
    assert slot_events == ["acquire", "launch", "launch", "launch", "release"]
    lint, tests = launched
    assert "pytest" in lint[3].split(",") and "pytest" not in tests[3].split(",")


def test_marked_tests_collection_failure_is_not_treated_as_none(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    test_file = tmp_path / "perf_test.py"
    test_file.write_text("import pytest\n\n\n@pytest.mark.perf_controls\ndef test_marked():\n    pass\n", encoding="utf-8")
    monkeypatch.setattr(pyfltr_precommit, "_collected_files", lambda *_args: None)
    launched: list[list[str]] = []
    monkeypatch.setattr(
        pyfltr_precommit, "_run_pyfltr", lambda _root, _exe, _excluded, targets, **_kw: launched.append(targets) or 0
    )

    code = pyfltr_precommit._run_marked_tests(tmp_path, "pyfltr", [], [str(test_file)], label="統合時検証")

    assert code == 1
    assert not launched
    assert "収集できなかった" in capsys.readouterr().err


def test_marked_tests_run_inside_the_network_isolation_prefix(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    test_file = tmp_path / "browser_test.py"
    test_file.write_text("import pytest\n\n\n@pytest.mark.browser\ndef test_marked():\n    pass\n", encoding="utf-8")
    monkeypatch.setattr(pyfltr_precommit, "_collected_files", lambda *_args: {str(test_file)})
    monkeypatch.setattr(pyfltr_precommit, "_network_isolation_prefix", lambda: ["isolate", "--"])
    launched: list[list[str]] = []
    monkeypatch.setattr(
        pyfltr_precommit.subprocess,
        "run",
        lambda argv, **_kw: launched.append(argv) or subprocess.CompletedProcess(argv, 0),
    )

    code = pyfltr_precommit._run_marked_tests(tmp_path, "pyfltr", [], [str(test_file)], label="統合時検証")

    assert code == 0
    assert launched[0][:3] == ["isolate", "--", "pyfltr"]


def test_network_isolation_prefix_is_empty_outside_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pyfltr_precommit.sys, "platform", "win32")

    assert _REAL_NETWORK_ISOLATION_PREFIX() == []


def test_network_isolation_prefix_hides_host_interfaces() -> None:
    prefix = _REAL_NETWORK_ISOLATION_PREFIX()
    if not prefix:
        pytest.skip("この環境では非特権のネットワーク名前空間を作れない")

    result = subprocess.run([*prefix, "cat", "/proc/net/dev"], capture_output=True, text=True, check=True, timeout=60)

    interfaces = {line.split(":")[0].strip() for line in result.stdout.splitlines()[2:]}
    assert interfaces == {"lo"}


@pytest.mark.parametrize(
    "case",
    [
        "narrowed",
        "still-failing",
        "other-inputs",
        "premise",
        "same-head",
        "same-head-again",
        "lint-failed",
        "not-completed",
        "no-failed-file",
        "unreadable",
        "maxfail",
        "diagnostics-truncated",
        "screen",
    ],
)
def test_integration_narrows_rerun_to_previous_failures_and_later_changed_tests(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """前回の失敗した統合時検証を受けた再実行は、条件を満たす時だけpytestを絞る。  pyfltr: allow-comment"""
    repo = _repository(tmp_path)
    test = "def test():\n    pass\n"
    for name in ("a_test.py", "b_test.py", "c_test.py"):
        (repo / "src" / name).write_text(test, encoding="utf-8")
    static = repo / "agent-toolkit/agent_toolkit/_atk/serve/static"
    static.mkdir(parents=True)
    (static / "app.js").write_text("const x = 1;\n", encoding="utf-8")
    (static.parent / "screen_ui_test.py").write_text("def test():\n    _run_node_ui('x')\n", encoding="utf-8")
    if case == "maxfail":
        # 前回の失敗数が上限に達していれば、打ち切りで実行されなかった試験があるとみなす。  pyfltr: allow-comment
        (repo / "pyproject.toml").write_text('[tool.pytest.ini_options]\naddopts = ["--maxfail=1"]\n', encoding="utf-8")
    commit_all(repo, "init")
    base = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    for name in ("a.py", "a_test.py", "b_test.py"):
        (repo / "src" / name).write_text(test + "# H1\n", encoding="utf-8")
    first = commit_all(repo, "H1")
    same_head = case.startswith("same-head")
    if not same_head:
        (repo / "src" / "c_test.py").write_text(test + "# H2\n", encoding="utf-8")
        if case == "premise":
            (repo / "src" / "conftest.py").write_text("", encoding="utf-8")
        if case == "screen":
            # H1から画面のスクリプトが変われば、Nodeの画面試験も再実行の対象へ加える。  pyfltr: allow-comment
            (static / "app.js").write_text("const x = 2;\n", encoding="utf-8")
        commit_all(repo, "H2")
    lint_summary = {"kind": "summary", "exit": 1 if case == "lint-failed" else 0, "completion": "completed"}
    diagnostics = (
        []
        if case == "no-failed-file"
        else [
            {
                "kind": "diagnostic",
                "command": "pytest",
                "file": "src/b_test.py",
                "messages": [{"line": 1, "msg": "test: assert"}],
            }
        ]
    )
    # 失敗の一覧が切り詰められた実行では、失敗した試験ファイルが欠けている可能性がある。  pyfltr: allow-comment
    truncated = _OUTPUT_TRUNCATED | ({"diagnostics_total": 60} if case == "diagnostics-truncated" else {})
    lines = [
        "統合の検証: 入力の同定値 " + ("sha256:other" if case == "other-inputs" else rerun.inputs_identity()),
        *(
            [rerun.LINT_REUSED_LINE]
            if case == "same-head-again"
            else [
                {"kind": "header", "commands": ["ruff-format"], "run_id": "LINT"},
                lint_summary,
                {"kind": "header", "commands": list(pyfltr_precommit._WHOLE_TREE_LINTERS), "run_id": "WHOLE"},
                {"kind": "summary", "exit": 0, "completion": "completed"},
            ]
        ),
        {"kind": "header", "commands": ["pytest"], "run_id": "RUN1"},
        *_RUNNING_RECORDS,
        *diagnostics,
        {"kind": "command", "command": "pytest", "status": "failed", "rc": 1, "truncated": truncated},
        {"kind": "summary", "exit": 1, "completion": "not_reached" if case == "not-completed" else "completed"},
    ]
    stdout = tmp_path / "stdout.bin"
    stdout.write_text("\n".join(line if isinstance(line, str) else json.dumps(line) for line in lines) + "\n", encoding="utf-8")
    record = tmp_path / "record.json"
    record.write_text(
        "{" if case == "unreadable" else json.dumps({"git_head": first, "stdout_path": str(stdout)}), encoding="utf-8"
    )
    monkeypatch.setenv(rerun.PREVIOUS_RECORD_ENV, str(record))
    monkeypatch.chdir(repo)
    launched = _record_pyfltr(monkeypatch, pytest_code=1 if case == "still-failing" else 0, whole=[])

    code = pyfltr_precommit.main(["--verification-manages-slot", "--integration", base])

    def targets(argv: list[str]) -> set[str]:
        return {pathlib.Path(path).relative_to(repo).as_posix() for path in argv if path.startswith(str(repo))}

    if same_head:
        # 前回に成功したlintと試験は実行せず、失敗した試験だけをやり直す。  pyfltr: allow-comment
        assert code == 0
        assert [targets(argv) for argv in launched] == [{"src/b_test.py"}]
        return
    lint, tests = launched
    changed_tests = {"src/a_test.py", "src/b_test.py", "src/c_test.py"}
    assert targets(lint) >= changed_tests
    screen_test = "agent-toolkit/agent_toolkit/_atk/serve/screen_ui_test.py"
    if case == "screen":
        assert targets(tests) == {"src/b_test.py", "src/c_test.py", screen_test}
        return
    if case in {"narrowed", "still-failing"}:
        # 前回の失敗（b）とH1から変わった試験（c）だけを実行し、統合先から変わった試験（a）は除く。  pyfltr: allow-comment
        assert targets(tests) == {"src/b_test.py", "src/c_test.py"}
        # 絞った実行で前回の失敗が直っていなければ、統合時検証は失敗する。  pyfltr: allow-comment
        assert code == (1 if case == "still-failing" else 0)
        return
    assert code == 0
    assert targets(tests) == changed_tests


@pytest.mark.parametrize("case", ["marked", "marked-again", "main-failed-first", "advanced"])
def test_rerun_after_marked_stage_failure_starts_only_the_failed_marked_tests(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    repo = _repository(tmp_path)
    (repo / "src/a_test.py").write_text("def test():\n    pass\n", encoding="utf-8")
    commit_all(repo, "init")
    base = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    marked = "import pytest\n@pytest.mark.browser\ndef test_screen():\n    pass\n"
    for name in ("one_test.py", "two_test.py"):
        (repo / "src" / name).write_text(marked, encoding="utf-8")
    first = commit_all(repo, "H1")
    if case == "advanced":
        (repo / "src/a_test.py").write_text("def test():\n    assert True\n", encoding="utf-8")
        commit_all(repo, "H2")
    lint = [{"kind": "header", "commands": ["ruff-format"], "run_id": "LINT"}, {"kind": "summary", "exit": 0}]
    main_code = 1 if case == "main-failed-first" else 0
    main = [
        {"kind": "header", "commands": ["pytest"], "run_id": "MAIN"},
        {"kind": "summary", "exit": main_code, "completion": "completed"},
    ]
    lines = [
        rerun.INPUTS_LINE + rerun.inputs_identity(),
        *([rerun.LINT_REUSED_LINE] if case == "marked-again" else [*lint, *main]),
        rerun.MARKED_STAGE_LINE,
        {"kind": "header", "commands": ["pytest"], "run_id": "MARKED"},
        *_RUNNING_RECORDS,
        {"kind": "diagnostic", "command": "pytest", "file": "src/two_test.py", "messages": [{"line": 1, "msg": "x"}]},
        {"kind": "command", "command": "pytest", "status": "failed", "rc": 1, "truncated": _OUTPUT_TRUNCATED},
        {"kind": "summary", "exit": 1, "completion": "completed"},
    ]
    stdout = tmp_path / "stdout.bin"
    stdout.write_text("\n".join(line if isinstance(line, str) else json.dumps(line) for line in lines) + "\n", encoding="utf-8")
    record = tmp_path / "record.json"
    record.write_text(json.dumps({"git_head": first, "stdout_path": str(stdout)}), encoding="utf-8")
    monkeypatch.setenv(rerun.PREVIOUS_RECORD_ENV, str(record))
    monkeypatch.chdir(repo)
    monkeypatch.setattr(pyfltr_precommit, "_network_isolation_prefix", list)
    monkeypatch.setattr(
        pyfltr_precommit, "_collected_files", lambda _root, paths, options: set(paths) if options else {repo / "src/a_test.py"}
    )
    launched = _record_pyfltr(monkeypatch, pytest_code=0, whole=[])

    assert pyfltr_precommit.main(["--verification-manages-slot", "--integration", base]) == 0

    targets = [{pathlib.Path(path).name for path in argv if path.startswith(str(repo))} for argv in launched]
    if case.startswith("marked"):
        assert targets == [{"two_test.py"}]
    else:
        # 前回の本体が失敗していた出力は絞る根拠にせず、HEADが進めばlintと印付きの試験の全件を実行する。  pyfltr: allow-comment
        assert len(targets) >= 2 and targets[-1] == {"one_test.py", "two_test.py"}


@pytest.mark.parametrize("changed", ["static", "other"])
def test_integration_runs_node_screen_tests_when_screen_scripts_change(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, changed: str
) -> None:
    """serveの画面のスクリプトが変わった統合だけ、Nodeの画面試験を変わった試験と同じく実行する。  pyfltr: allow-comment"""
    repo = _repository(tmp_path)
    static = repo / "agent-toolkit/agent_toolkit/_atk/serve/static"
    static.mkdir(parents=True)
    (static / "app.js").write_text("const x = 1;\n", encoding="utf-8")
    (static.parent / "screen_ui_test.py").write_text(
        "from support import _run_node_ui\n\n\ndef test():\n    _run_node_ui('x')\n", encoding="utf-8"
    )
    (static.parent / "plain_test.py").write_text("def test():\n    pass\n", encoding="utf-8")
    commit_all(repo, "init")
    base = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    target = static / "app.js" if changed == "static" else repo / "src" / "a.py"
    target.write_text("const x = 2;\n" if changed == "static" else "x = 2\n", encoding="utf-8")
    commit_all(repo, "change")
    monkeypatch.chdir(repo)
    launched = _record_pyfltr(monkeypatch)

    assert pyfltr_precommit.main(["--verification-manages-slot", "--integration", base]) == 0

    tests = [path for argv in launched[1:] for path in argv if path.endswith("_test.py")]
    expected = [str(static.parent / "screen_ui_test.py")] if changed == "static" else []
    assert tests == expected


@pytest.mark.parametrize(
    ("changed_rel", "expected_names"),
    [
        (
            "agent-toolkit/agent_toolkit/_atk/serve/static/shell.js",
            {"browser_shell_test.py", "browser_preload_test.py", "browser_layout_stability_test.py"},
        ),
        (
            "agent-toolkit/agent_toolkit/_atk/serve/static/sessions.js",
            {"browser_sessions_test.py", "browser_session_cost_test.py"},
        ),
        (
            "agent-toolkit/agent_toolkit/_atk/serve/static/app_wi_list.css",
            {"browser_wi_test.py"},
        ),
        (
            "agent-toolkit/agent_toolkit/_atk/serve/static/wi_push.js",
            {"browser_wi_test.py", "browser_web_push_test.py"},
        ),
        (
            "agent-toolkit/agent_toolkit/_atk/serve/static/common.js",
            {
                "browser_shell_test.py",
                "browser_preload_test.py",
                "browser_layout_stability_test.py",
                "browser_sessions_test.py",
                "browser_session_cost_test.py",
                "browser_wi_test.py",
                "browser_web_push_test.py",
            },
        ),
        ("src/a.py", set()),
    ],
)
def test_integration_selects_browser_tests_when_serve_static_changes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, changed_rel: str, expected_names: set[str]
) -> None:
    """serve/static/変更時は対応するbrowser試験が渡され、無関係な変更時は渡されない。  pyfltr: allow-comment"""
    repo = _repository(tmp_path)
    static = repo / "agent-toolkit/agent_toolkit/_atk/serve/static"
    static.mkdir(parents=True)
    for name in ("shell.js", "sessions.js", "app_wi_list.css", "wi_push.js", "common.js"):
        (static / name).write_text("/* v1 */\n", encoding="utf-8")
    all_browser = (
        "browser_shell_test.py",
        "browser_preload_test.py",
        "browser_layout_stability_test.py",
        "browser_sessions_test.py",
        "browser_session_cost_test.py",
        "browser_wi_test.py",
        "browser_web_push_test.py",
    )
    for name in all_browser:
        (static.parent / name).write_text("import pytest\n\n@pytest.mark.browser\ndef test_ok():\n    pass\n", encoding="utf-8")
    commit_all(repo, "init")
    base = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / changed_rel).write_text("/* v2 */\n", encoding="utf-8")
    commit_all(repo, "change")
    monkeypatch.chdir(repo)
    marked_calls: list[list[str]] = []
    monkeypatch.setattr(
        pyfltr_precommit,
        "_run_marked_tests",
        lambda root, executable, excluded, paths, *, label: marked_calls.append(list(paths)) or 0,
    )
    _record_pyfltr(monkeypatch)

    assert pyfltr_precommit.main(["--verification-manages-slot", "--integration", base]) == 0
    assert len(marked_calls) == 1
    actual_names = {pathlib.Path(path).name for path in marked_calls[0] if pathlib.Path(path).name.startswith("browser_")}
    assert actual_names == expected_names
