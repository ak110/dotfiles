import json
import pathlib
import subprocess
import sys
import time
import types
from collections.abc import Iterator

import check_function_hooks_types
import ci_candidate
import merge_queue_verify as verify
import pytest
import verification_records
from agent_toolkit import wait_ci
from agent_toolkit._common import short_pytest
from agent_toolkit._testing.git_repository import commit_all, git_output, init_repository, run_git
from agent_toolkit._testing.isolation import isolated_development_state
from pyfltr.config.config import load_config

_GIT_RUN = verify.git.run
_UNFINISHED = verify.lane_merge_queue.unfinished_branches
_FAILED_LOCAL_CHECK = verify._failed_local_check


@pytest.fixture(name="calls")
def _calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr(ci_candidate, "_repository", lambda: "example/dotfiles")
    monkeypatch.setattr(verify.lane_merge_queue, "unfinished_branches", lambda *_args: ["handoff/a"])
    outputs = {"rev-parse": "head", "merge-base": "base", "diff": "a.py\0b.md\0"}
    monkeypatch.setattr(verify.git, "output", lambda argv, _root: outputs[argv[0]])
    monkeypatch.setattr(verify.git, "run", lambda *_a, **_kw: None)
    monkeypatch.setattr(ci_candidate, "_missing_released", lambda _candidate: None)
    monkeypatch.setattr(ci_candidate, "queue_release_action", lambda _released: "次の操作: 待つ")
    monkeypatch.setattr(verify.lane_records, "is_ancestor", lambda *_args: True)
    monkeypatch.setattr(ci_candidate, "required_reasons", lambda _paths: ["Python"])
    monkeypatch.setattr(verify, "_ci_usable", lambda _candidate, _prefix="": False)
    monkeypatch.setattr(verify, "_passed_as_lane", lambda _candidate, _base: False)
    monkeypatch.setattr(verify, "_failed_local_check", lambda _root, base, *_args: bool(calls.append(f"local {base}")))
    monkeypatch.setattr(
        ci_candidate, "verify", lambda _base, **kw: calls.append("review-static" if kw.get("local_check", True) else "ci") or 0
    )
    monkeypatch.setattr(verify.pyfltr_precommit, "main", lambda argv: calls.append(" ".join(argv)) or 0)
    return calls


def test_pass_needs_local_checks_ci_and_checks_outside_ci(calls: list[str]) -> None:
    assert verify.main(["head"]) == verify.PASSED
    assert calls == ["local base", "ci", "--integration base"]


@pytest.mark.parametrize(
    ("changed", "argv", "passed", "prefix"),
    [
        ("a.py", ["--lane"], None, "ci-lane/"),
        ("a.py", ["--lane"], "ci-candidate/", "ci-candidate/"),
        ("a.py", [], "ci-lane/", "ci-candidate/"),
        ("a.ps1", ["--lane"], None, "ci-candidate/"),
        ("rust/atk-launcher/src/main.rs", ["--lane"], None, "ci-candidate/"),
        ("install.sh", [], None, "ci-candidate/"),
    ],
)
def test_only_lanes_that_do_not_touch_a_platform_skip_its_jobs(
    calls: list[str], monkeypatch: pytest.MonkeyPatch, changed: str, argv: list[str], passed: str | None, prefix: str
) -> None:
    outputs = {"rev-parse": "head", "merge-base": "base", "diff": f"{changed}\0"}
    monkeypatch.setattr(verify.git, "output", lambda command, _root: outputs[command[0]])
    if not changed.endswith(".py"):
        monkeypatch.setattr(ci_candidate, "required_reasons", lambda _paths: [])
    monkeypatch.setattr(verify, "_ci_usable", lambda _candidate, asked="ci-candidate/": asked == passed)
    monkeypatch.setattr(ci_candidate, "verify", lambda _base, **kw: calls.append(kw["prefix"]) or 0)
    assert verify.main(["head", *argv]) == verify.PASSED
    assert calls == ["local base", prefix, "--integration base"]


@pytest.mark.parametrize(
    ("queued", "develop", "started", "prefix"),
    [
        ([], "base", None, "ci-candidate/"),
        (["handoff/a"], "base", None, "ci-lane/"),
        (["handoff/a"], "advanced", None, "ci-lane/"),
        (None, "advanced", None, "ci-lane/"),
        ([], "advanced", "ci-lane/", "ci-lane/"),
        ([], "advanced", "ci-candidate/", "ci-candidate/"),
        ([], "base", "ci-lane/", "ci-lane/"),
        (["handoff/a"], "base", "ci-candidate/", "ci-candidate/"),
        (None, "base", None, "ci-lane/"),
    ],
)
def test_lane_runs_every_job_only_when_the_queue_can_reuse_them(
    calls: list[str],
    monkeypatch: pytest.MonkeyPatch,
    queued: list[str] | None,
    develop: str,
    started: str | None,
    prefix: str,
) -> None:
    outputs = {"HEAD": "head", "origin/develop": develop, "merge-base": "base", "diff": "a.py\0"}
    monkeypatch.setattr(verify.git, "output", lambda argv, _root: outputs[argv[1] if argv[0] == "rev-parse" else argv[0]])
    monkeypatch.setattr(verify, "_ci_usable", lambda _candidate, asked="ci-candidate/": asked == started)
    monkeypatch.setattr(ci_candidate, "_repository", lambda: "example/dotfiles")

    def branches(repository: str, base_branch: str) -> list[str]:
        assert (repository, base_branch) == ("github.com/example/dotfiles", "develop")
        if queued is None:
            raise ValueError("読めないWI")
        return queued

    monkeypatch.setattr(verify.lane_merge_queue, "unfinished_branches", branches)
    monkeypatch.setattr(ci_candidate, "verify", lambda _base, **kw: calls.append(kw["prefix"]) or 0)
    assert verify.main(["head", "--lane"]) == verify.PASSED
    assert calls == ["local base", prefix, "--integration base"]


@pytest.mark.parametrize("changed", ["a.py", "a.ps1", "notes.md"])
def test_only_a_new_lane_ci_waits_for_develop_when_the_queue_is_empty(
    calls: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], changed: str
) -> None:
    outputs = {"HEAD": "head", "origin/develop": "advanced", "merge-base": "base", "diff": f"{changed}\0"}
    monkeypatch.setattr(verify.git, "output", lambda argv, _root: outputs[argv[1] if argv[0] == "rev-parse" else argv[0]])
    monkeypatch.setattr(verify.lane_merge_queue, "unfinished_branches", lambda *_args: [])
    monkeypatch.setattr(ci_candidate, "required_reasons", lambda _paths: ["Python"] if changed == "a.py" else [])
    assert verify.main(["head", "--precheck"]) == verify.PASSED
    assert not calls
    if changed == "notes.md":
        assert verify.main(["head", "--lane"]) == verify.PASSED
        assert calls == ["local base", "--integration base"]
        return
    assert verify.main(["head", "--lane"]) == verify.REBUILD
    assert not calls and capsys.readouterr().out.count("git merge origin/develop") == 1

    outputs["merge-base"] = "advanced"
    monkeypatch.setattr(ci_candidate, "verify", lambda _base, **kw: calls.append(kw["prefix"]) or 0)
    assert verify.main(["head", "--lane"]) == verify.PASSED
    assert calls == ["local advanced", "ci-candidate/", "--integration advanced"]

    calls.clear()
    monkeypatch.setattr(verify, "_passed_as_lane", lambda candidate, base: (candidate, base) == ("head", "advanced"))
    monkeypatch.setattr(ci_candidate, "_record_success", lambda *args: calls.append(" ".join(args)))
    assert verify.main(["head"]) == verify.PASSED
    assert calls == ["local advanced", "head ci-candidate/", "--integration advanced"]


@pytest.mark.parametrize("name", ["設定.ps1", ".github/設定.yaml"])
def test_non_ascii_name_needs_ci(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    origin = tmp_path / "origin.git"
    run_git(tmp_path, "init", "--bare", str(origin))
    repository = init_repository(tmp_path / "repo", commit_message="統合先")
    run_git(repository, "config", "core.quotePath", "true")
    run_git(repository, "remote", "add", "origin", str(origin))
    run_git(repository, "push", "--quiet", "origin", "HEAD:refs/heads/develop")
    (repository / name).parent.mkdir(exist_ok=True)
    (repository / name).write_text("変更\n", encoding="utf-8")
    candidate = commit_all(repository, "候補")
    waited: list[str] = []
    monkeypatch.chdir(repository)
    monkeypatch.setattr(ci_candidate, "verify", lambda _base, **_kw: waited.append("ci") or 0)
    monkeypatch.setattr(verify, "_ci_usable", lambda _candidate, _prefix="": True)
    monkeypatch.setattr(verify, "_passed_as_lane", lambda _candidate, _base: False)
    monkeypatch.setattr(verify, "_failed_local_check", lambda *_args: False)
    monkeypatch.setattr(verify.pyfltr_precommit, "main", lambda _argv: 0)
    assert verify.main([candidate]) == verify.PASSED
    assert waited == ["ci"]


@pytest.mark.parametrize(
    "code, expected",
    [
        (wait_ci.EXIT_CI_FAILED, verify.FAILED),
        (wait_ci.EXIT_TIMEOUT, verify.PENDING),
        (wait_ci.EXIT_GH_ERROR, verify.UNKNOWN),
        (wait_ci.EXIT_NO_RUNS, verify.UNKNOWN),
    ],
)
def test_ci_outage_is_not_a_failure(calls: list[str], monkeypatch: pytest.MonkeyPatch, code: int, expected: int) -> None:
    monkeypatch.setattr(ci_candidate, "verify", lambda _base, **_kw: code)
    assert verify.main(["head"]) == expected
    assert "--integration base" not in calls


@pytest.mark.parametrize(
    "code, usable, expected",
    [
        (wait_ci.EXIT_TIMEOUT, False, verify.REBUILD),
        (wait_ci.EXIT_TIMEOUT, True, verify.PENDING),
        (wait_ci.EXIT_CI_FAILED, True, verify.REBUILD),
        (wait_ci.EXIT_GH_ERROR, False, verify.UNKNOWN),
        (wait_ci.EXIT_SUCCESS, True, verify.PASSED),
    ],
)
def test_release_during_the_checks_keeps_a_usable_ci(
    calls: list[str], monkeypatch: pytest.MonkeyPatch, code: int, *, usable: bool, expected: int
) -> None:
    monkeypatch.setattr(verify, "_ci_usable", lambda _candidate, _prefix: usable or not calls)
    monkeypatch.setattr(ci_candidate, "_missing_released", lambda _candidate: "released")
    monkeypatch.setattr(ci_candidate, "verify", lambda _base, **_kw: code)
    assert verify.main(["head"]) == expected
    assert calls == ["local base", *(["--integration base"] if expected == verify.PASSED else [])]


@pytest.mark.parametrize("state", ["running", "succeeded", "failed-with-jobs-left"])
def test_ci_is_usable_until_it_fails(monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    monkeypatch.setattr(
        ci_candidate, "_remote_heads", lambda _pattern: {"ci-candidate/a": "head" if state == "running" else "x"}
    )
    monkeypatch.setattr(ci_candidate, "_repository", lambda: "example/dotfiles")
    monkeypatch.setattr(ci_candidate, "_succeeded", lambda *_args: "url" if state == "succeeded" else None)
    assert verify._ci_usable("head") is (state != "failed-with-jobs-left")


@pytest.mark.parametrize("case", ["unmoved", "version", "late", "never", "code", "candidate-has-release"])
def test_candidate_waits_for_the_release_and_carries_only_versions(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    origin = tmp_path / "origin.git"
    run_git(tmp_path, "init", "--bare", str(origin))
    repository = init_repository(tmp_path / "repo", origin=str(origin))
    manifest = repository / "agent-toolkit/plugin.json"
    manifest.parent.mkdir()

    def commit(version: str, code: str) -> str:
        manifest.write_text(f'{{\n  "version": "{version}",\n  "name": "a"\n}}\n', encoding="utf-8")
        (repository / "code.py").write_text(code, encoding="utf-8")
        return commit_all(repository, version)

    def push(oid: str, *names: str) -> None:
        run_git(repository, "push", "--quiet", "origin", *(f"{oid}:refs/heads/{name}" for name in names))

    base = commit("1.0.0", "1\n")
    push(base, "master", "develop")
    released = commit("1.1.0", "2\n" if case == "code" else "1\n")
    waits: list[float] = []

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        if case == "late":
            push(released, "develop")

    monkeypatch.setattr(verify, "time", types.SimpleNamespace(monotonic=time.monotonic, sleep=sleep))
    if case == "never":
        monkeypatch.setattr(verify, "_RELEASE_SECONDS", 0.0)
    if case != "unmoved":
        push(released, "master")
    if case in {"version", "code"}:
        push(released, "develop")
    if case != "candidate-has-release":
        run_git(repository, "checkout", "--quiet", base)
    (repository / "other").write_text("候補\n", encoding="utf-8")
    candidate = commit_all(repository, "候補")
    monkeypatch.chdir(repository)

    code = verify.main(["--carry", base, candidate])
    last = capsys.readouterr().out.splitlines()[-1]
    tip = {"version": released, "late": released}.get(case, base)
    expected = {"never": verify.PENDING, "code": verify.REBUILD}.get(case, verify.PASSED)
    assert code == expected
    assert (last == f"統合先: {tip}") is (expected == verify.PASSED)
    assert bool(waits) is (case == "late")


@pytest.mark.parametrize(
    ("argv", "returned", "expected"),
    [([], True, verify.REBUILD), ([], False, verify.PENDING), (["--lane"], False, verify.REBUILD)],
    ids=["returned", "never", "lane"],
)
@pytest.mark.parametrize("timing", ["before", "during"])
def test_only_queue_candidates_wait_for_the_release_to_return(
    calls: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    timing: str,
    argv: list[str],
    *,
    returned: bool,
    expected: int,
) -> None:
    clock = [0.0]
    waits: list[float] = []

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        clock[0] += seconds

    def failed_ci(_base: object, **_kwargs: object) -> int:
        calls.append("ci")
        return wait_ci.EXIT_CI_FAILED

    monkeypatch.setattr(verify, "time", types.SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
    monkeypatch.setattr(
        ci_candidate, "_missing_released", lambda _candidate: "released" if timing == "before" or "ci" in calls else None
    )
    monkeypatch.setattr(verify.lane_records, "is_ancestor", lambda *_args: returned and len(waits) >= 2)
    monkeypatch.setattr(ci_candidate, "verify", failed_ci)

    assert verify.main(["head", *argv]) == expected

    assert calls == ([] if timing == "before" else ["local base", "ci"])
    assert sum(waits) == (0 if argv else 40 if returned else 600)
    out = capsys.readouterr().out
    assert ("リリースの戻し" in out) is (expected == verify.PENDING)


@pytest.mark.parametrize("developed", [True, False], ids=["develop-has-release", "develop-lacks-release"])
def test_both_checks_show_the_same_action_for_a_missing_release(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], developed: bool
) -> None:
    origin = tmp_path / "origin.git"
    run_git(tmp_path, "init", "--bare", str(origin))
    repository = init_repository(tmp_path / "repo", commit_message="統合先")
    base = git_output(repository, "rev-parse", "HEAD")
    run_git(repository, "remote", "add", "origin", str(origin))
    (repository / "file").write_text("公開した修正\n", encoding="utf-8")
    released = commit_all(repository, "公開した修正")
    develop = released if developed else base
    run_git(repository, "push", "origin", f"{released}:refs/heads/master", f"{develop}:refs/heads/develop")
    run_git(repository, "checkout", "--quiet", base)
    (repository / "other").write_text("候補\n", encoding="utf-8")
    candidate = commit_all(repository, "候補")
    monkeypatch.chdir(repository)
    monkeypatch.setattr(ci_candidate, "_repository", lambda: "example/dotfiles")
    monkeypatch.setattr(ci_candidate, "_succeeded", lambda *_args: None)
    monkeypatch.setattr(ci_candidate, "_waiting_priority", lambda _repository, _deadline: None)
    monkeypatch.setattr(ci_candidate, "required_reasons", lambda _paths: ["Python"])

    assert verify.main(["--lane", candidate]) == verify.REBUILD
    queue = capsys.readouterr().out
    assert ci_candidate.verify(None, prefix="ci-candidate/", timeout=1.0, local_check=False) == wait_ci.EXIT_TIMEOUT
    ci = capsys.readouterr().out
    assert queue.partition("次の操作:")[2].strip() == ci.partition("次の操作:")[2].strip()
    assert ("git merge origin/develop" in queue) is developed
    assert ("入るのを待つ" in queue) is not developed
    assert verify.main(["--precheck", candidate]) == verify.UNKNOWN
    assert capsys.readouterr().out == queue
    assert "origin/master`" not in ci and f"候補{candidate}がorigin/master" in queue


def test_precheck_runs_neither_local_checks_nor_ci(calls: list[str]) -> None:
    assert verify.main(["--precheck", "head"]) == verify.PASSED
    assert not calls


@pytest.fixture(name="late_jobs")
def _late_jobs(calls: list[str], tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    monkeypatch.chdir(init_repository(tmp_path / "repo", commit_message="候補"))
    jobs: list[dict[str, object]] = [{"databaseId": 101, "name": "late-job", "conclusion": "failure"}]
    monkeypatch.setattr(ci_candidate, "_repository", lambda: "example/dotfiles")
    monkeypatch.setattr(ci_candidate, "_runs", lambda *_args: [{"databaseId": 7, "url": "https://example.org/runs/7"}])
    monkeypatch.setattr(ci_candidate, "_fetch_run_jobs", lambda *_args: {"jobs": jobs})
    log = b"FAILED tests/late_test.py::test_late - assert False\n"
    monkeypatch.setattr(ci_candidate.ci_failure_details.wait_ci_failed_tests, "fetch_with_gh", lambda *_args: log)

    def ci(_base: object, **kwargs: object) -> int:
        if kwargs["check_previous_failures"] and (code := ci_candidate._check_previous_failures("example/dotfiles", "head")):
            return code
        calls.append("ci")
        return 0

    monkeypatch.setattr(ci_candidate, "verify", ci)
    ci_candidate._record_pending_run(ci_candidate.LANE_PREFIX, "a" * 40)
    return jobs


def test_precheck_shows_late_failures_once_and_the_submission_still_checks_newer_ones(
    calls: list[str], late_jobs: list[dict[str, object]], capsys: pytest.CaptureFixture[str]
) -> None:
    assert verify.main(["--precheck", "head"]) == verify.FAILED
    shown = capsys.readouterr().out
    log = ci_candidate._baseline(ci_candidate.LANE_PREFIX, "a" * 40).with_suffix(".json.logs") / "job-101.log"
    assert "tests/late_test.py::test_late" in shown and str(log) in shown
    assert verify.main(["--precheck", "head"]) == verify.PASSED
    assert not calls

    late_jobs.append({"databaseId": 102, "name": "later-job", "conclusion": "failure"})
    assert verify.main(["--lane", "head"]) == verify.FAILED
    shown = capsys.readouterr().out
    assert "later-job" in shown and "late-job" not in shown
    assert "ci" not in calls
    assert verify.main(["--lane", "head"]) == verify.PASSED
    assert "ci" in calls


@pytest.mark.parametrize("case", ["release", "resumed", "no-ci", "unreachable"])
@pytest.mark.usefixtures("late_jobs")
def test_precheck_stops_only_for_failures_that_would_stop_a_new_ci(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    if case == "release":
        monkeypatch.setattr(ci_candidate, "_missing_released", lambda _candidate: "released")
    if case == "resumed":
        monkeypatch.setattr(verify, "_ci_usable", lambda _candidate, prefix="": prefix == ci_candidate.LANE_PREFIX)
    if case == "no-ci":
        monkeypatch.setattr(ci_candidate, "required_reasons", lambda _paths: [])
    if case == "unreachable":

        def unreachable() -> str:
            raise subprocess.CalledProcessError(1, "gh", stderr="接続できない")

        monkeypatch.setattr(ci_candidate, "_repository", unreachable)
    assert verify.main(["--precheck", "head"]) == (verify.FAILED if case == "release" else verify.PASSED)
    shown = capsys.readouterr().out
    assert ("late-job" in shown) is (case == "release")
    assert ("origin/master" in shown) is (case == "release")


def test_failed_local_check_does_not_use_ci(calls: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(verify, "_failed_local_check", lambda *_args: True)
    assert verify.main(["head"]) == verify.FAILED
    assert calls == []


def test_local_checks_do_not_wait_for_the_shared_slot() -> None:
    root = pathlib.Path(verify.__file__).parents[1]
    checks = verify._local_checks(root, "base", verify._CROSS_FILE_TESTS, ["scripts/merge_queue_verify.py"])
    assert [sys.executable, "-E", "scripts/run_hook_tests.py"] in checks
    assert not [argv for argv in checks if any(pathlib.PurePath(part).name.startswith("pyfltr") for part in argv)]
    tests = [arguments for argv in checks if (arguments := short_pytest.pytest_arguments(argv)) is not None]
    assert {
        "retired_terms_invariant_test.py",
        "agent-toolkit/browser_measurement_invariant_test.py",
        "guide_size_invariant_test.py",
        "agent-toolkit/agent_toolkit/_atk/serve/assets_style_tokens_test.py",
        "agent-toolkit/agent_toolkit/_atk/serve/assets_layout_guard_test.py",
        "decision_dates_invariant_test.py",
    } <= {part for arguments in tests for part in arguments}
    assert all(short_pytest.arguments_are_short(arguments, root) for arguments in tests)
    validated = next(argv for argv in checks if "scripts/validate-claude-plugins.sh" in argv)
    assert "agent-toolkit/.claude-plugin/plugin.json" in validated and ".claude-plugin/marketplace.json" in validated


@pytest.mark.parametrize("case", ["ci", "no-ci", "no-ci-deletion"])
def test_cross_file_tests_run_once_without_ci(calls: list[str], monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    root = pathlib.Path(verify.__file__).parents[1]
    monkeypatch.chdir(root)
    outputs = {"rev-parse": "head", "merge-base": "base", "diff": "消した.md\0" if case == "no-ci-deletion" else "AGENTS.md\0"}
    monkeypatch.setattr(verify.git, "output", lambda argv, _root: outputs[argv[0]])
    monkeypatch.setattr(ci_candidate, "required_reasons", lambda _paths: ["Python"] if case == "ci" else [])
    monkeypatch.setattr(verify.git, "run", lambda argv, *a, **kw: _GIT_RUN(argv, *a, **kw) if argv[0] == "ls-files" else None)
    first: list[str] = []
    monkeypatch.setattr(verify, "_failed_local_check", lambda _root, _base, tests, _files: bool(first.extend(tests)))

    assert verify.main(["head"]) == verify.PASSED

    patterns = load_config(config_dir=root).values["pytest-always-targets"]
    always = {pathlib.Path(path) for path in verify.pyfltr_precommit._always_tests(root, patterns)}
    assert {root / test for test in verify._CROSS_FILE_TESTS} <= always
    assert first == ([] if case == "no-ci" else list(verify._CROSS_FILE_TESTS))
    assert calls == [*(["ci"] if case == "ci" else []), "--integration base"]


@pytest.fixture(name="lane")
def _lane(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, calls: list[str]) -> tuple[pathlib.Path, str]:
    """`excluded.py`と`bad.py`にruffの違反があり、前者だけをpyfltrが除外するレーン。 pyfltr: allow-comment(判断の理由)"""
    repository = init_repository(tmp_path / "repo", commit_message="統合先")
    (repository / "pyproject.toml").write_text('[tool.pyfltr]\nextend-exclude = ["excluded.py"]\n', encoding="utf-8")
    (repository / "deleted.py").write_text("x = 1\n", encoding="utf-8")
    base = commit_all(repository, "設定")
    run_git(repository, "branch", "-M", "develop")
    run_git(repository, "checkout", "--quiet", "-b", "lane")
    (repository / "deleted.py").unlink()
    for name in ("bad.py", "excluded.py"):
        (repository / name).write_text("import os\n", encoding="utf-8")
    commit_all(repository, "レーンの変更")
    monkeypatch.chdir(repository)
    outputs = {"merge-base": base, "diff": "bad.py\0deleted.py\0excluded.py\0"}
    head = git_output(repository, "rev-parse", "HEAD")
    monkeypatch.setattr(verify.git, "output", lambda argv, _root: outputs.get(argv[0], head))
    calls.clear()
    return repository, base


@pytest.mark.parametrize(
    ("record", "argv", "repeats"),
    [
        ("all", ["--lane"], False),
        ("all", [], True),
        ("narrowed", ["--lane"], True),
        ("unmarked", ["--lane"], True),
        ("other-head", ["--lane"], True),
        ("none", ["--lane"], True),
    ],
)
def test_only_a_lane_that_passed_every_cross_file_test_skips_them(
    lane: tuple[pathlib.Path, str],
    calls: list[str],
    monkeypatch: pytest.MonkeyPatch,
    record: str,
    argv: list[str],
    repeats: bool,
) -> None:
    repository, base = lane
    head = git_output(repository, "rev-parse", "HEAD")
    if record != "none":
        recorded = git_output(repository, "rev-parse", "HEAD^") if record == "other-head" else head
        path = verification_records.record_review_static_success(
            repository, recorded, base, all_cross_file_tests=record != "narrowed"
        )
        assert path is not None
        if record == "unmarked":
            records = json.loads(path.read_text(encoding="utf-8"))
            del records["records"][0]["all_cross_file_tests"]
            path.write_text(json.dumps(records), encoding="utf-8")
    checked: list[object] = []
    monkeypatch.setattr(verify, "_failed_local_check", lambda _root, _base, tests, files: bool(checked.extend([tests, files])))

    assert verify.main([head, *argv]) == verify.PASSED

    assert checked == ([verify._CROSS_FILE_TESTS, ["bad.py"]] if repeats else [(), []])
    assert calls == ["ci", f"--integration {base}"]


def test_ruff_violation_stops_before_ci(
    lane: tuple[pathlib.Path, str], calls: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repository, _base = lane
    local_checks = verify._local_checks
    monkeypatch.setattr(verify, "_failed_local_check", _FAILED_LOCAL_CHECK)
    monkeypatch.setattr(verify, "_local_checks", lambda *args: [argv for argv in local_checks(*args) if "ruff" in argv])

    assert verify.main([git_output(repository, "rev-parse", "HEAD"), "--lane"]) == verify.FAILED

    shown = capsys.readouterr().out
    assert "F401" in shown and "bad.py:1" in shown and "excluded.py" not in shown
    assert not calls


@pytest.mark.parametrize("reason", ["other-head", "release", "error"])
def test_unknown_does_not_blame_the_change(calls: list[str], monkeypatch: pytest.MonkeyPatch, reason: str) -> None:
    if reason == "release":
        monkeypatch.setattr(ci_candidate, "_missing_released", lambda _candidate: "released")
    if reason == "error":

        def broken(*_args: object) -> bool:
            raise OSError("実行できない")

        monkeypatch.setattr(verify, "_failed_local_check", broken)
    expected = verify.REBUILD if reason == "release" else verify.UNKNOWN
    assert verify.main(["other" if reason == "other-head" else "head"]) == expected
    assert calls == []


@pytest.mark.parametrize(
    "changed, has_types, code, expected",
    [
        ("agent-toolkit/hooks/a.json", False, 1, verify.PASSED),
        ("agent-toolkit/hooks/a.ts", False, 1, verify.UNKNOWN),
        ("agent-toolkit/hooks/a.tsx", True, 1, verify.FAILED),
        ("agent-toolkit/hooks/a.ts", True, 0, verify.PASSED),
        ("agent-toolkit/agent_toolkit/_common/output-policy.ts", False, 1, verify.UNKNOWN),
        ("agent-toolkit/agent_toolkit/_common/output-policy.ts", True, 1, verify.FAILED),
        ("scripts/check_function_hooks_types.py", True, 1, verify.FAILED),
    ],
)
def test_missing_hook_types_do_not_blame_the_change(
    calls: list[str], monkeypatch: pytest.MonkeyPatch, changed: str, has_types: bool, code: int, expected: int
) -> None:
    outputs = {"rev-parse": "head", "merge-base": "base", "diff": f"{changed}\0"}
    monkeypatch.setattr(verify.git, "output", lambda argv, _root: outputs[argv[0]])
    monkeypatch.setattr(check_function_hooks_types, "worktree_definitions", lambda _root: [])
    types = [pathlib.Path("claude-code.d.ts")] if has_types else []
    monkeypatch.setattr(check_function_hooks_types, "_bundled_types", lambda: (types, "9.9.9"))
    monkeypatch.setattr(verify.subprocess, "run", lambda *_a, **_kw: subprocess.CompletedProcess([], code, b""))
    assert verify.main(["head"]) == expected
    assert ("ci" in calls) == (expected == verify.PASSED)


@pytest.mark.parametrize("fails", [False, True])
def test_only_failed_local_check_shows_its_output(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], *, fails: bool
) -> None:
    def check(name: str, code: int) -> list[str]:
        script = f"import os, sys; os.write(1, b'{name}-out '); os.write(2, b'{name}-err '); sys.exit({code})"
        return [sys.executable, "-c", script]

    checks = [check("passed", 0), check("last", int(fails))]
    monkeypatch.setattr(verify, "_local_checks", lambda *_args: checks)

    assert verify._failed_local_check(tmp_path, "base", (), []) is fails

    shown = capfd.readouterr()
    assert "passed-" not in (shown.out + shown.err).partition("merge-queue:")[0]
    assert ("last-out last-err " in shown.out) is fails


@pytest.mark.parametrize("readable", [True, False])
def test_failed_plugin_check_ends_with_its_reasons(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], *, readable: bool
) -> None:
    skill = {"file": "SKILL.md", "errors": [{"path": "frontmatter", "message": "壊れている"}], "warnings": []}
    manifest = {"file": "plugin.json", "errors": [], "warnings": [{"path": "icon", "message": "足りない"}]}
    report = json.dumps({"manifest": manifest, "contents": [skill]}).encode()

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        output = (report if readable else b"unknown option") if "--json" in argv else "長い警告\n".encode() * 1000
        return subprocess.CompletedProcess(argv, 1, output)

    monkeypatch.setattr(verify.subprocess, "run", run)
    monkeypatch.setattr(verify, "_local_checks", lambda *_args: [["bash", verify._PLUGIN_CHECK, "a/plugin.json"]])

    assert verify._failed_local_check(tmp_path, "base", (), [])

    shown = capfd.readouterr().out[-3000:]
    reasons = (
        ["SKILL.md: frontmatter: 壊れている", "plugin.json: icon: 足りない"] if readable else ["--strict --json a/plugin.json"]
    )
    assert all(reason in shown for reason in reasons)
    assert "merge-queue: 手元の検査に落ちた（終了1）" in shown


def test_new_generated_file_rejects_candidate_without_changing_worktree(tmp_path, monkeypatch, capsys):
    origin = tmp_path / "origin.git"
    run_git(tmp_path, "init", "--bare", str(origin))
    repository = init_repository(tmp_path / "repo", origin=str(origin))
    scripts = repository / "scripts"
    scripts.mkdir()
    (scripts / "check_file_lines.py").touch()
    (scripts / "sync_generated_files.py").write_text(
        "import sys, pathlib\n"
        "pathlib.Path('new.txt').write_text('new', encoding='utf-8')\n"
        "if '--fail-on-change' in sys.argv: sys.exit('new.txt')\n",
        encoding="utf-8",
    )
    candidate = commit_all(repository, "候補")
    run_git(repository, "push", "origin", "HEAD:refs/heads/develop")
    (repository / "other.txt").write_text("作業中", encoding="utf-8")
    monkeypatch.setattr(verify, "_ci_usable", lambda *_args: True)
    assert verify.verify(repository, candidate) == verify.FAILED
    assert "new.txt" in capsys.readouterr().out
    assert git_output(repository, "status", "--porcelain") == "?? other.txt"


@pytest.mark.parametrize("queue", ["empty", "unreadable", "queued"])
def test_only_a_completely_read_empty_queue_stops_a_stale_lane(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, calls: list[str], queue: str
) -> None:
    monkeypatch.setattr(verify.lane_merge_queue, "unfinished_branches", _UNFINISHED)
    with isolated_development_state(tmp_path):
        month = verify.lane_merge_queue.locations.private_notes_root() / "2027" / "01"
        month.mkdir(parents=True, exist_ok=True)
        if queue != "empty":
            (month / "20270101-000000-001.md").write_text(
                "---\ntype: awi\nstate: inbox\ntarget_repo: github.com/example/dotfiles\nmerge_branch: handoff/a\n---\n# A\n",
                encoding="utf-8",
            )
        if queue == "unreadable":
            iterdir = pathlib.Path.iterdir

            def read(path: pathlib.Path) -> Iterator[pathlib.Path]:
                if path == month:
                    raise OSError("読めない")
                return iterdir(path)

            monkeypatch.setattr(pathlib.Path, "iterdir", read)
        result = verify.main(["head", "--lane"])
        if queue == "empty":
            assert result == verify.REBUILD and not calls
        else:
            assert result == verify.PASSED and calls == ["local base", "ci", "--integration base"]
