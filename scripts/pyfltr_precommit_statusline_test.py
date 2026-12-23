import contextlib
import pathlib
import subprocess
import sys
from typing import Any

import _pyfltr_precommit_statusline
import check_statusline_version
import pyfltr_precommit
import pytest
import verification_records
from _pyfltr_precommit_test_support import _repository
from agent_toolkit._testing.git_repository import commit_all, init_bare_repository, run_git


@pytest.mark.parametrize("ci_passed", [False, True])
@pytest.mark.parametrize(
    ("change", "expected"),
    [("unrelated", 0), ("unchanged-version", 1), ("removed-source", 1), ("new-version", 0)],
)
def test_integration_checks_only_changed_statusline_version(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    change: str,
    expected: int,
    ci_passed: bool,
) -> None:
    repo = _repository(tmp_path)
    origin = init_bare_repository(tmp_path / "origin.git")
    run_git(repo, "remote", "add", "origin", str(origin))
    crate = repo / "rust/claude-statusline"
    crate.mkdir(parents=True)
    manifest = crate / "Cargo.toml"
    manifest_template = '[package]\nname = "claude-statusline"\nversion = "{}"\n'
    manifest.write_text(manifest_template.format("0.1.0"), encoding="utf-8")
    source = crate / "test-input.txt"
    source.write_text("before\n", encoding="utf-8")
    base = commit_all(repo, "initial statusline")
    if change == "unrelated":
        (repo / "README.md").write_text("unrelated\n", encoding="utf-8")
    elif change == "removed-source":
        source.unlink()
    else:
        source.write_text("after\n", encoding="utf-8")
        if change == "new-version":
            manifest.write_text(manifest_template.format("0.1.1"), encoding="utf-8")
    candidate = commit_all(repo, change)
    if ci_passed:
        verification_records.record_impact_success(repo, candidate)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("BASE_SHA", "not-the-actual-base")
    monkeypatch.setenv("CURRENT_SHA", "not-the-actual-head")
    slot_events: list[str] = []
    calls: list[tuple[str, str]] = []
    actual_run = _pyfltr_precommit_statusline.process_tree.run_with_timeout

    def run(args: list[str], **options: Any) -> subprocess.CompletedProcess[Any]:
        if args != [sys.executable, "scripts/check_statusline_version.py"]:
            return actual_run(args, **options)
        assert options["cwd"] == repo
        env = options["env"]
        calls.append((env["BASE_SHA"], env["CURRENT_SHA"]))
        slot_events.append("statusline-check")
        with monkeypatch.context() as child:
            child.setenv("BASE_SHA", env["BASE_SHA"])
            child.setenv("CURRENT_SHA", env["CURRENT_SHA"])
            failure = check_statusline_version.check(repo, metadata_command=[sys.executable, "-c", "pass"])
        if failure is not None:
            print(failure, file=sys.stderr)
        return subprocess.CompletedProcess(args, int(failure is not None))

    monkeypatch.setattr(_pyfltr_precommit_statusline.process_tree, "run_with_timeout", run)
    launched: list[str] = []
    actual_which = pyfltr_precommit.shutil.which
    monkeypatch.setattr(
        pyfltr_precommit.shutil,
        "which",
        lambda name, **kwargs: "test-pyfltr" if name == "pyfltr" else actual_which(name, **kwargs),
    )

    def lint(*_args: object, **_kwargs: object) -> int:
        launched.append("lint")
        slot_events.append("lint")
        return 0

    monkeypatch.setattr(pyfltr_precommit.execution_slot, "hold", lambda **_kwargs: contextlib.nullcontext())
    monkeypatch.setattr(pyfltr_precommit, "_run_pyfltr", lint)
    monkeypatch.setattr(pyfltr_precommit, "_run_tests", lambda *_args, **_kwargs: 0)
    monkeypatch.setattr(pyfltr_precommit, "_run_marked_tests", lambda *_args, **_kwargs: 0)
    assert pyfltr_precommit.main(["--verification-manages-slot", "--integration", base]) == expected
    assert calls == ([] if change == "unrelated" else [(base, candidate)])
    if expected:
        assert "Cargo.tomlのversionを上げ" in capsys.readouterr().err
        assert not launched
        assert slot_events == ["statusline-check"]
    elif ci_passed:
        assert not launched
    else:
        assert launched
        assert slot_events[0] == ("lint" if change == "unrelated" else "statusline-check")
