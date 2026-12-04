import json
import os
import pathlib
import sys
from types import SimpleNamespace

import pyfltr_precommit
import pyfltr_precommit_verification
import pytest
from agent_toolkit._atk import run_command
from agent_toolkit._testing.git_repository import commit_all, init_repository, run_git
from verification_targets import browser_scope, consumer_tests, integration_scope

from scripts import verification_browser

_SERVE = "agent-toolkit/agent_toolkit/_atk/serve/"
_BASE = "1" * 40
_TARGETS = ("browser_test.py::test_first", "browser_test.py::test_second")
_REGRESSION = {
    "browser_sessions_markdown_test.py": ("test_session_detail_title_shows_engine_and_session_name[named]",),
    "browser_sessions_updates_test.py": (
        "test_session_list_updates_when_records_are_added",
        "test_session_detail_follows_the_tail_while_reading_the_latest_events",
        "test_focused_session_control_survives_append[back]",
        "test_focused_session_control_survives_append[link]",
        "test_session_detail_follows_appended_events_and_keeps_view_state[list]",
        "test_session_detail_follows_appended_events_and_keeps_view_state[subagent]",
        "test_session_without_user_message_appears_after_first_message",
        "test_focused_session_control_survives_append[subagent-item]",
        "test_focused_session_control_survives_append[body-link]",
    ),
    "browser_wi_mutation_test.py": (
        "test_saved_mutation_commit_failure_with_watcher[create-natural]",
        "test_saved_mutation_commit_failure_with_watcher[create-during]",
    ),
}


@pytest.mark.parametrize("screen", [False, True])
def test_screen_scope_is_shared_by_candidate_and_integration(tmp_path: pathlib.Path, screen: bool) -> None:
    node_test = _SERVE + "cli_ui_detail_test.py"
    assets = [_SERVE + "static/" + name for name in ("wi_detail.js", "sessions.js", "sessions_detail.js", "wi_create.js")]
    files = {path: "// original\n" for path in assets}
    files[node_test] = "def test_detail(): pass\n"
    files["mention_test.py"] = 'FILE = "wi_detail.js"\n'
    files["unrelated.py"] = "VALUE = 1\n"
    repo = init_repository(tmp_path / "repo", files=files, commit_message="基点")
    base = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    changed = assets if screen else ["unrelated.py"]
    for name in changed:
        (repo / name).write_text(files[name] + "\n", encoding="utf-8")

    query = consumer_tests(repo, changed, base=base)
    scope, _ = integration_scope(repo, base)
    ordinary = scope.by_command("ty").get("pytest", set())
    assert set(query.get("browser_tests", [])) == set(scope.browser_tests) == browser_scope(repo, base)
    assert "mention_test.py" not in ordinary
    assert not ordinary.intersection(_SERVE + name for name in _REGRESSION)
    if screen:
        assert node_test in ordinary
        assert {_SERVE + name + "::" + case for name, cases in _REGRESSION.items() for case in cases} <= set(
            scope.browser_tests
        )
    else:
        assert node_test not in ordinary
        assert not scope.browser_tests


def _record(
    directory: pathlib.Path,
    name: str,
    targets: tuple[str, ...],
    passed: tuple[str, ...],
    *,
    base: str = _BASE,
) -> pathlib.Path:
    stdout = directory / (name + ".out")
    payload = {"base": base, "targets": targets, "passed": passed}
    stdout.write_text(verification_browser._MARKER + json.dumps(payload) + "\n", encoding="utf-8")
    saved = directory / (name + ".json")
    saved.write_text(json.dumps({"stdout_path": str(stdout)}), encoding="utf-8")
    return saved


def test_browser_gate_accepts_only_complete_coverage_from_matching_records(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    first, second = _TARGETS
    one = _record(tmp_path, "one", (first,), (first,))
    two = _record(tmp_path, "two", (second,), (second,))
    partial = _record(tmp_path, "partial", _TARGETS, (first,))
    old_head = _record(tmp_path, "old_head", _TARGETS, _TARGETS)
    old_base = _record(tmp_path, "old_base", _TARGETS, _TARGETS, base="f" * 40)
    ordinary = tmp_path / "ordinary.json"
    ordinary.write_text(json.dumps({"stdout_path": str(tmp_path / "ordinary.out")}), encoding="utf-8")
    (tmp_path / "ordinary.out").write_text("1 passed, 2 deselected\n", encoding="utf-8")

    def reusable(path, argv, cwd):
        assert cwd == tmp_path
        assert (
            argv
            == verification_browser.browser_argv(
                _BASE, _TARGETS if path == partial else ((first,) if path == one else (second,))
            )
            or path == old_head
        )
        return None if path == old_head else {"wrapper_exit_code": 0}

    monkeypatch.setattr(run_command, "reusable_success", reusable)
    assert not verification_browser.check_browser_evidence(
        tmp_path, _BASE, set(_TARGETS), [ordinary, old_base, old_head, partial]
    )
    diagnostic = capsys.readouterr().err
    assert f"Chromiumの実行証拠が不足: {second}" in diagnostic
    assert "agent_toolkit._atk.run_command" in diagnostic
    assert verification_browser.check_browser_evidence(tmp_path, _BASE, set(_TARGETS), [one, two])


@pytest.mark.parametrize("complete", [False, True])
def test_browser_preparation_publishes_only_usable_proof(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, complete: bool
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    index = tmp_path / "chromium.json"
    record = _record(tmp_path, "run", _TARGETS, _TARGETS if complete else _TARGETS[:1])

    def execute(argv, cwd, _timeout, *, verification):
        assert (argv, cwd, verification) == (verification_browser.browser_argv(_BASE, _TARGETS), root, True)
        return {"record_path": str(record)}, 0, None

    monkeypatch.setattr(run_command, "execute", execute)
    monkeypatch.setattr(run_command, "reusable_success", lambda *_: {"wrapper_exit_code": 0})
    assert verification_browser.prepare_browser_evidence(root, _BASE, set(_TARGETS), [index]) == (0 if complete else 1)
    assert index.exists() == complete
    assert verification_browser.check_browser_evidence(root, _BASE, set(_TARGETS), [index]) == complete


def test_browser_preparation_without_required_nodes_does_not_write_an_index(tmp_path: pathlib.Path) -> None:
    index = tmp_path / "chromium.json"
    assert verification_browser.prepare_browser_evidence(tmp_path, _BASE, set(), [index]) == 0
    assert not index.exists()


def test_only_fully_passed_browser_reports_are_recorded() -> None:
    observed = verification_browser._BrowserResults()
    for node in ("passed", "skipped", "xfail", "setup_failed", "teardown_failed", "incomplete"):
        for phase in ("setup", "call", "teardown"):
            if node == "incomplete" and phase == "teardown":
                continue
            fail = (node, phase) in {("skipped", "call"), ("setup_failed", "setup"), ("teardown_failed", "teardown")}
            extra = {"wasxfail": "expected failure"} if node == "xfail" and phase == "call" else {}
            observed.pytest_runtest_logreport(SimpleNamespace(nodeid=node, when=phase, passed=not fail, **extra))
    assert observed.passed() == ["passed"]


def test_browser_worker_inherits_the_ci_development_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTHONDEVMODE", "0")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-m 'not browser'")
    monkeypatch.setenv("UV_PYTHON", "some-other-python")
    monkeypatch.setenv("UV_NO_SYNC", "false")
    monkeypatch.setattr(sys, "argv", ["verification_browser.py", _BASE, "--", _TARGETS[0]])

    def start_worker(argv, *, plugins):
        assert os.environ["PYTHONDEVMODE"] == "1"
        assert "PYTEST_ADDOPTS" not in os.environ
        assert "UV_PYTHON" not in os.environ
        assert os.environ["UV_NO_SYNC"] == "true"
        assert argv[argv.index("-m") + 1] == "browser"
        assert plugins
        return pytest.ExitCode.OK

    monkeypatch.setattr(pytest, "main", start_worker)
    assert verification_browser.main() == 0


@pytest.mark.parametrize("mode", ["--verify-run", "--integration-cross-contracts"])
def test_both_verification_entries_gate_successful_ordinary_results(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    asset = _SERVE + "static/wi_create.js"
    root = init_repository(tmp_path / "repo", files={asset: "// base\n"}, commit_message="基点")
    base = run_git(root, "rev-parse", "HEAD").stdout.strip()
    (root / asset).write_text("// candidate\n", encoding="utf-8")
    commit_all(root, "candidate")
    (root / "ordinary.py").write_text("VALUE = 1\n", encoding="utf-8")
    commit_all(root, "通常ファイルだけを追加")
    monkeypatch.chdir(root)
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda _name: "pyfltr")
    monkeypatch.setattr(pyfltr_precommit, "find_reusable_run", lambda *a, **kw: pyfltr_precommit_verification.Reuse("run", ""))
    monkeypatch.setattr(pyfltr_precommit_verification, "_complete_integration_evidence", lambda *a: tmp_path / "success.json")
    args = [mode, "run", "--against", base] if mode == "--verify-run" else [mode, base]
    if mode == "--verify-run":
        with pytest.raises(SystemExit) as error:
            pyfltr_precommit.main([mode, "run"])
        assert error.value.code == 2
        assert "--against" in capsys.readouterr().err
    assert pyfltr_precommit.main(args) == 1
    diagnostic = capsys.readouterr().err
    assert "Chromiumの実行証拠が不足" in diagnostic
    assert "作業ツリー外の未作成の索引の絶対パスを DOTFILES_INTEGRATION_EVIDENCE に設定" in diagnostic
    assert "作成から --mode check と実統合までは同じ起動条件と索引パスを使う" in diagnostic
    required = tuple(sorted(browser_scope(root, base)))
    record = _record(tmp_path, "browser", required, required, base=base)
    monkeypatch.setattr(run_command, "reusable_success", lambda path, argv, cwd: {"wrapper_exit_code": 0})
    assert pyfltr_precommit.main([*args, "--integration-evidence", str(record)]) == 0


def test_agent_screen_requires_its_own_data_and_recovery_test() -> None:
    ordinary, browser = verification_browser.ui_tests([_SERVE + "static/agents.js"])
    assert not ordinary
    assert browser == {_SERVE + "browser_agents_test.py::test_agent_progress_and_last_success_survive_a_read_failure"}
    for asset in ("app_sessions.css", "app_monitoring.css"):
        _, shared = verification_browser.ui_tests([_SERVE + "static/" + asset])
        assert browser < shared


def test_session_summary_requires_touch_links_and_tool_name_suffixes() -> None:
    for asset in ("app_sessions.css", "sessions_detail.js"):
        _, browser = verification_browser.ui_tests([_SERVE + "static/" + asset])
        assert {
            _SERVE + "browser_sessions_wi_reference_test.py::test_session_reference_links_are_independent_on_touch",
            _SERVE + "browser_sessions_test.py::test_closed_tool_summaries_show_distinct_name_suffixes[320]",
            _SERVE + "browser_sessions_test.py::test_closed_tool_summaries_show_distinct_name_suffixes[1280]",
        } <= browser


def test_payg_uses_local_budget_and_remote_observation_cases() -> None:
    _, payg = verification_browser.ui_tests([_SERVE + "static/usage_payg.js"])
    stem = _SERVE + "browser_usage_test.py::test_weekly_payg_budget_display_and_local_save"
    remote = _SERVE + "browser_usage_remote_payg_test.py::test_weekly_payg_remote_observation_states"
    remote_file = _SERVE + "browser_usage_remote_payg_test.py::"
    assert payg == {
        stem + "[True]",
        stem + "[False]",
        remote + "[1440]",
        remote + "[320]",
        remote_file + "test_weekly_payg_rereads_host_list_after_failure",
        remote_file + "test_weekly_payg_remote_save_readback_failure_keeps_previous_value",
    }
    _, usage = verification_browser.ui_tests([_SERVE + "static/usage.js"])
    assert payg < usage
    _, shared = verification_browser.ui_tests([_SERVE + "static/app_monitoring.css"])
    assert payg < shared


def test_success_with_unidentified_inputs_gets_smaller_retry_commands(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    targets = tuple(f"page_test.py::test_{n}" for n in range(8))
    path = _record(tmp_path, "unidentified", targets, targets)
    record = json.loads(path.read_text(encoding="utf-8"))
    record.update(
        argv_digest=run_command.argv_digest(verification_browser.browser_argv(_BASE, targets)),
        child_exit_code=0,
        wrapper_exit_code=0,
        verification_inputs=None,
    )
    path.write_text(json.dumps(record), encoding="utf-8")
    monkeypatch.setattr(run_command, "reusable_success", lambda *args: None)
    assert not verification_browser.check_browser_evidence(tmp_path, _BASE, set(targets), [path])
    diagnostic = capsys.readouterr().err
    assert "Chromiumは合格したが、記録の検証入力を同定できない" in diagnostic
    assert diagnostic.count(" -m agent_toolkit._atk.run_command -- ") == 2
