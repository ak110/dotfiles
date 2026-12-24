import pathlib
import subprocess

import check_function_hooks_types
import ci_candidate
import merge_queue_verify as verify
import pytest
from agent_toolkit import wait_ci
from agent_toolkit._common import short_pytest


@pytest.fixture(name="calls")
def _calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    outputs = {"rev-parse": "head", "merge-base": "base", "diff": "a.py\nb.md"}
    monkeypatch.setattr(verify.git, "output", lambda argv, _root: outputs[argv[0]])
    monkeypatch.setattr(verify.git, "run", lambda *_a, **_kw: None)
    monkeypatch.setattr(ci_candidate, "_missing_released", lambda _candidate: None)
    monkeypatch.setattr(ci_candidate, "required_reasons", lambda _paths: ["Python"])
    monkeypatch.setattr(verify, "_failed_local_check", lambda _root, base: bool(calls.append(f"local {base}")))
    monkeypatch.setattr(
        ci_candidate, "verify", lambda _base, **kw: calls.append("review-static" if kw.get("local_check", True) else "ci") or 0
    )
    monkeypatch.setattr(verify.pyfltr_precommit, "main", lambda argv: calls.append(" ".join(argv)) or 0)
    return calls


def test_pass_needs_local_checks_ci_and_checks_outside_ci(calls: list[str]) -> None:
    assert verify.main(["head"]) == verify.PASSED
    assert calls == ["local base", "ci", "--integration base"]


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


def test_release_during_local_checks_is_unknown(calls: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    released = iter([None, "released"])
    monkeypatch.setattr(ci_candidate, "_missing_released", lambda _candidate: next(released))
    monkeypatch.setattr(ci_candidate, "verify", lambda _base, **_kw: wait_ci.EXIT_TIMEOUT)
    assert verify.main(["head"]) == verify.UNKNOWN
    assert calls == ["local base"]


def test_failed_local_check_does_not_use_ci(calls: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(verify, "_failed_local_check", lambda _root, _base: True)
    assert verify.main(["head"]) == verify.FAILED
    assert calls == []


def test_local_checks_do_not_wait_for_the_shared_slot() -> None:
    root = pathlib.Path(verify.__file__).parents[1]
    checks = verify._local_checks(root, "base")
    assert not [argv for argv in checks if any(pathlib.PurePath(part).name.startswith("pyfltr") for part in argv)]
    tests = [arguments for argv in checks if (arguments := short_pytest.pytest_arguments(argv)) is not None]
    assert tests and all(short_pytest.arguments_are_short(arguments, root) for arguments in tests)
    validated = next(argv for argv in checks if "scripts/validate-claude-plugins.sh" in argv)
    assert "agent-toolkit/.claude-plugin/plugin.json" in validated and ".claude-plugin/marketplace.json" in validated


@pytest.mark.parametrize("reason", ["other-head", "release", "error"])
def test_unknown_does_not_blame_the_change(calls: list[str], monkeypatch: pytest.MonkeyPatch, reason: str) -> None:
    if reason == "release":
        monkeypatch.setattr(ci_candidate, "_missing_released", lambda _candidate: "released")
    if reason == "error":

        def broken(_root: pathlib.Path, _base: str) -> bool:
            raise OSError("実行できない")

        monkeypatch.setattr(verify, "_failed_local_check", broken)
    assert verify.main(["other" if reason == "other-head" else "head"]) == verify.UNKNOWN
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
    outputs = {"rev-parse": "head", "merge-base": "base", "diff": changed}
    monkeypatch.setattr(verify.git, "output", lambda argv, _root: outputs[argv[0]])
    monkeypatch.setattr(check_function_hooks_types, "worktree_definitions", lambda _root: [])
    types = [pathlib.Path("claude-code.d.ts")] if has_types else []
    monkeypatch.setattr(check_function_hooks_types, "_bundled_types", lambda: (types, "9.9.9"))
    monkeypatch.setattr(verify.subprocess, "run", lambda *_a, **_kw: subprocess.CompletedProcess([], code))
    assert verify.main(["head"]) == expected
    assert ("ci" in calls) == (expected == verify.PASSED)
