"""`interleaving_checks`の一覧と、CI・Auditでの選択と実行の試験。  pyfltr: allow-comment"""

import json
import os
import pathlib
import subprocess
import sys
import threading
from collections.abc import Callable
from types import SimpleNamespace

import interleaving_checks as checks
import pytest
import run_interleaving_mutants
import yaml
from agent_toolkit._common import short_pytest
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
        ("agent-toolkit/agent_toolkit/_atk/lane_records.py", False, "lane-allocation"),
        ("agent-toolkit/agent_toolkit/_atk/git_sync.py", True, "git-sync"),
        ("agent-toolkit/agent_toolkit/_atk/lane_records_test.py", False, ""),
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


def _fake_pytest(
    monkeypatch: pytest.MonkeyPatch, heavy: list[str], execute: Callable[[list[str]], int]
) -> list[tuple[list[str], dict[str, str]]]:
    """pytestの起動を、重いシナリオの一覧`heavy`と、実行の終了コードを返す`execute`に替える。  pyfltr: allow-comment"""
    calls: list[tuple[list[str], dict[str, str]]] = []

    def run(argv: list[str], *, env: dict[str, str], **_kwargs: object) -> SimpleNamespace:
        if "--collect-only" in argv:
            return SimpleNamespace(returncode=0 if heavy else 5, stdout="\n".join([*heavy, "", "2 tests collected in 0.1s"]))
        arguments = argv[argv.index("no:cacheprovider") + 1 :]
        calls.append((arguments, env))
        return SimpleNamespace(returncode=execute(arguments))

    monkeypatch.setattr(checks.subprocess, "run", run)
    return calls


@pytest.mark.parametrize("full", [False, True])
def test_run_reports_a_failure_after_running_every_selected_check(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], full: bool
) -> None:
    calls = _fake_pytest(monkeypatch, [], lambda arguments: int("operation_permissions" in arguments[-1]))
    assert checks.main(["run", *(["--full"] if full else []), "runner-agent", "operation-approval"]) == 1
    assert "operation-approval-interleavings/SKILL.md" in capsys.readouterr().out
    assert [arguments[-1].rsplit("/", 1)[1] for arguments, _ in calls] == [
        "operation_permissions_interleaving_test.py",
        "runner_interleaving_test.py",
    ]
    assert calls[0][1]["AGENT_TOOLKIT_OPERATION_APPROVAL_INTERLEAVINGS"] == "all"
    assert (calls[1][1].get("AGENT_TOOLKIT_RUNNER_AGENT_INTERLEAVINGS") == "all") is full


_HEAVY = ["a_test.py::test_a[one]", "a_test.py::test_a[two]"]


@pytest.mark.parametrize(
    ("failing", "code", "passed"),
    [
        (None, 0, True),
        ("a_test.py::test_a[one]", 1, False),
        # 集めたシナリオが動かないのは誤りで、残りの試験が1件もないのは正常である。  pyfltr: allow-comment
        ("a_test.py::test_a[two]", 5, False),
        ("supervisor_interleaving_test.py", 5, True),
        ("supervisor_interleaving_test.py", 1, False),
    ],
)
def test_full_run_starts_each_heavy_scenario_alone_and_then_the_rest(
    monkeypatch: pytest.MonkeyPatch, failing: str | None, code: int, passed: bool
) -> None:
    calls = _fake_pytest(monkeypatch, _HEAVY, lambda arguments: code if failing and arguments[-1].endswith(failing) else 0)
    assert (checks.main(["run", "--full", "process-loop-supervisor"]) == 0) is passed
    rest = ["-m", "not heavy_scenario", "agent-toolkit/agent_toolkit/_atk/loop/supervisor_interleaving_test.py"]
    assert [arguments for arguments, _ in calls] == [[_HEAVY[0]], [_HEAVY[1]], rest]


def test_full_run_groups_short_scenarios_into_one_section(monkeypatch: pytest.MonkeyPatch) -> None:
    """並び直す回数を抑えるため、短いシナリオは決めた件数ずつまとめる。  pyfltr: allow-comment"""
    heavy = [f"a_test.py::test_a[{number}]" for number in range(5)]
    calls = _fake_pytest(monkeypatch, heavy, lambda _arguments: 0)
    assert checks.main(["run", "--full", "git-sync"]) == 0
    assert [arguments for arguments, _ in calls][:2] == [heavy[:4], heavy[4:]]


@pytest.mark.parametrize("name", [check.name for check in checks.CHECKS if check.audit])
def test_every_full_run_is_split_into_sections(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """1回のpytestで動く全範囲は、終わるまで枠を放さない。  pyfltr: allow-comment"""
    heavy = [f"a_test.py::test_a[{number}]" for number in range(12)]
    calls = _fake_pytest(monkeypatch, heavy, lambda _arguments: 0)
    assert checks.main(["run", "--full", name]) == 0
    sections = [arguments for arguments, _ in calls]
    assert [scenario for section in sections[:-1] for scenario in section] == heavy
    assert max(map(len, sections[:-1])) <= 4


def test_a_waiting_check_starts_between_the_sections_of_a_full_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """全範囲の終了を待たずに、待っている検査が次の区切りで枠を得る。  pyfltr: allow-comment"""
    # スレッドを別々のプロセスの代わりに使うため、同じプロセスが持つ枠を継ぐ扱いを外す。  pyfltr: allow-comment
    monkeypatch.setattr(short_pytest.execution_slot, "_is_ancestor", lambda _owner: False)
    monkeypatch.setattr(short_pytest.execution_slot, "_local", threading.local())
    order: list[str] = []
    queued = threading.Event()

    def wait_for_the_slot() -> None:
        with short_pytest.hold(directory=tmp_path / "locks", on_wait=lambda _owner: queued.set()):
            order.append("待っていた検査")

    waiter = threading.Thread(target=wait_for_the_slot)

    def execute(arguments: list[str]) -> int:
        with short_pytest.hold(directory=tmp_path / "locks"):
            order.append(arguments[-1])
            if len(order) == 1:
                waiter.start()
                queued.wait()
        return 0

    _fake_pytest(monkeypatch, _HEAVY, execute)
    assert checks.main(["run", "--full", "process-loop-supervisor"]) == 0
    waiter.join()
    assert order[:3] == [_HEAVY[0], "待っていた検査", _HEAVY[1]]


def test_file_option_limits_the_run_and_rejects_an_unknown_name(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_pytest(monkeypatch, [], lambda _arguments: 0)
    assert checks.main(["run", "--full", "git-sync", "--file", "message_box_interleaving_test.py"]) == 0
    assert [arguments[2:] for arguments, _ in calls] == [
        ["agent-toolkit/agent_toolkit/_atk/loop/message_box_interleaving_test.py"]
    ]
    with pytest.raises(SystemExit):
        checks.main(["run", "--full", "git-sync", "--file", "missing_test.py"])
