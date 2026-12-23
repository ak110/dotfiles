"""`interleaving_checks`の一覧と、CI・Auditでの選択と実行の試験。  pyfltr: allow-comment"""

import json
import os
import pathlib
import subprocess
import sys
from types import SimpleNamespace

import interleaving_checks as checks
import pytest
import run_interleaving_mutants
import yaml
from agent_toolkit._testing.git_repository import commit_all, git_output, init_repository, run_git

_NAMES = [check.name for check in checks.CHECKS]


def _workflow(name: str) -> dict:
    return yaml.safe_load((checks.ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))


def _select_in_ci(repo: pathlib.Path, output: pathlib.Path, base: str) -> str:
    """`ci.yaml`の選択のstepを実際に動かし、`interleaving`へ渡る名前を返す。  pyfltr: allow-comment"""
    steps = _workflow("ci.yaml")["jobs"]["common-ci-owner"]["steps"]
    step = next(step for step in steps if step.get("id") == "interleavings")
    script = step["run"].replace("python3 scripts/interleaving_checks.py", '"$PYTHON" "$SCRIPT"')
    assert script != step["run"]
    environment = {"BASE": base, "GITHUB_OUTPUT": str(output), "PYTHON": sys.executable, "SCRIPT": str(checks.__file__)}
    subprocess.run(["bash", "-c", script], cwd=repo, env={**os.environ, **environment}, check=True, timeout=30)
    return output.read_text(encoding="utf-8").strip().removeprefix("names=")


@pytest.mark.skipif(os.name == "nt", reason="LinuxのCI jobのbashで検証する")
@pytest.mark.parametrize(
    ("changed", "deleted", "expected"),
    [
        ("scripts/integration_turn.py", False, "lane-allocation"),
        ("agent-toolkit/agent_toolkit/_atk/git_sync.py", True, "git-sync"),
        ("scripts/integration_turn_test.py", False, ""),
        ("README.md", False, ""),
    ],
)
def test_ci_selects_the_checks_whose_targets_changed(
    tmp_path: pathlib.Path, changed: str, deleted: bool, expected: str
) -> None:
    repo = init_repository(tmp_path / "repo", files={changed: "1\n", "other.py": "1\n"}, commit_message="基点")
    base = git_output(repo, "rev-parse", "HEAD")
    if deleted:
        run_git(repo, "rm", "-q", changed)
    else:
        (repo / changed).write_text("2\n", encoding="utf-8")
    commit_all(repo, "対象の変更")
    (repo / "other.py").write_text("2\n", encoding="utf-8")
    commit_all(repo, "後の変更")
    assert _select_in_ci(repo, tmp_path / "output", base) == expected


@pytest.mark.skipif(os.name == "nt", reason="LinuxのCI jobのbashで検証する")
def test_ci_selects_every_check_when_the_base_is_unavailable(tmp_path: pathlib.Path) -> None:
    repo = init_repository(tmp_path / "repo", files={"README.md": "1\n"}, commit_message="基点")
    assert _select_in_ci(repo, tmp_path / "output", "0" * 40).split() == _NAMES


def test_every_target_exists_and_every_check_is_listed() -> None:
    tracked = set(git_output(checks.ROOT, "ls-files").splitlines())
    skills = {path.parent.name for path in checks.ROOT.glob(".claude/skills/*-interleavings/SKILL.md")}
    assert {f"{name}-interleavings" for name in _NAMES} == skills
    for check in checks.CHECKS:
        assert set(check.targets) <= tracked, check.name
        files = {test.partition("::")[0] for run in (*check.candidate, *check.audit) for test in run.tests}
        assert files and files <= set(check.targets), check.name
    listed = {
        test.partition("::")[0] for check in checks.CHECKS for run in (check.audit or check.candidate) for test in run.tests
    }
    # 変異の一覧は、追跡中の網羅検査のファイルの全部と一致する（run_interleaving_mutants_test.py）。  pyfltr: allow-comment
    assert listed >= {mutant.path for mutant in run_interleaving_mutants.MUTANTS}


def test_range_variables_are_read_by_the_tests() -> None:
    """名前を誤ると、全部のシナリオがskipになって成功してしまう。  pyfltr: allow-comment"""
    for check in checks.CHECKS:
        for run in (*check.candidate, *check.audit):
            files = {test.partition("::")[0] for test in run.tests}
            sources = [(checks.ROOT / file).read_text(encoding="utf-8") for file in files]
            if run.variable is not None:
                name, value = (f'"{text}"' for text in run.variable)
                assert any(name in source and value in source for source in sources), check.name


def test_candidate_ci_and_audit_run_the_selected_ranges() -> None:
    job = _workflow("ci.yaml")["jobs"]["interleaving"]
    assert job["needs"] == "common-ci-owner"
    assert job["if"] == "needs.common-ci-owner.outputs.interleavings != ''"
    step = job["steps"][-1]
    assert step["env"]["NAMES"] == "${{ needs.common-ci-owner.outputs.interleavings }}"
    assert 'interleaving_checks.py run "${names[@]}"' in step["run"]

    jobs = _workflow("audit.yaml")["jobs"]
    full = jobs["interleaving-full"]
    assert full["strategy"]["matrix"]["name"] == "${{ fromJSON(needs.interleaving-names.outputs.names) }}"
    assert 'interleaving_checks.py run --full "$NAME"' in full["steps"][-1]["run"]
    # 定期実行の既定の取得先はmasterのため、developを明示する。  pyfltr: allow-comment
    for name in ("interleaving-names", "interleaving-full"):
        assert jobs[name]["steps"][0]["with"]["ref"] == "${{ github.event_name == 'schedule' && 'develop' || github.ref }}"


def test_audit_names_are_the_checks_that_do_not_fit_in_the_candidate(capsys: pytest.CaptureFixture[str]) -> None:
    assert checks.main(["audit-names"]) == 0
    assert json.loads(capsys.readouterr().out) == [check.name for check in checks.CHECKS if check.audit]


@pytest.mark.parametrize("full", [False, True])
def test_run_reports_a_failure_after_running_every_selected_check(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], full: bool
) -> None:
    calls: list[tuple[list[str], dict[str, str]]] = []

    def run(argv: list[str], *, env: dict[str, str], **_kwargs: object) -> SimpleNamespace:
        calls.append((argv, env))
        return SimpleNamespace(returncode=int(len(calls) == 1))

    monkeypatch.setattr(checks.subprocess, "run", run)
    assert checks.main(["run", *(["--full"] if full else []), "runner-agent", "operation-approval"]) == 1
    assert "operation-approval-interleavings/SKILL.md" in capsys.readouterr().out
    assert [argv[-1].rsplit("/", 1)[1] for argv, _ in calls] == [
        "operation_permissions_interleaving_test.py",
        "runner_interleaving_test.py",
    ]
    assert calls[0][1]["AGENT_TOOLKIT_OPERATION_APPROVAL_INTERLEAVINGS"] == "all"
    assert (calls[1][1].get("AGENT_TOOLKIT_RUNNER_AGENT_INTERLEAVINGS") == "all") is full
