import json
import os
import pathlib
import shutil
import subprocess
import sys
from collections.abc import Callable
from xml.etree import ElementTree as ET

import lane_pytest_impact
import pytest
import yaml

# 範囲試験の一時環境で失敗した試験の代表。前者は`sys.executable`の隣のruff・prek、  pyfltr: allow-comment
# 後者はpyfltrのimportを使う。  pyfltr: allow-comment
_PROJECT_ENVIRONMENT_NODES = (
    "scripts/pyfltr_precommit_test.py::test_duplicate_with_unchanged_file_fails_static_checks",
    "agent-toolkit/agent_toolkit/_common/plugin_environment_test.py"
    "::test_public_launcher_child_receives_caller_environment_and_internal_restarts_succeed",
)
_WORKFLOW = pathlib.Path(__file__).parent.parent / ".github" / "workflows" / "ci.yaml"


def test_shards_and_targets_follow_the_ci_workflow() -> None:
    """分割と直下の試験の指定は、CIが記録を作る`pytest-root`・`pytest-toolkit`と一致する。  pyfltr: allow-comment"""
    jobs = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    shards = {(job, value) for job in ("pytest-root", "pytest-toolkit") for value in jobs[job]["strategy"]["matrix"]["shard"]}
    assert shards == {(shard.job, shard.spec) for shard in lane_pytest_impact.SHARDS}
    root_step = next(step for step in jobs["pytest-root"]["steps"] if step.get("id") == "pytest")
    assert "git ls-files -z -- " + " ".join(f"'{spec}'" for spec in lane_pytest_impact.ROOT_PATHSPEC) in " ".join(
        root_step["run"].replace("\\\n", " ").split()
    )
    for job in ("pytest-root", "pytest-toolkit"):
        upload = next(step for step in jobs[job]["steps"] if step.get("name") == "pytestの依存の記録を成果物に保存")
        assert upload["with"]["path"] == ".testscope"
        assert upload["with"]["include-hidden-files"] is True


def test_missing_record_requires_a_full_run(tmp_path: pathlib.Path, monkeypatch, capsys) -> None:
    """記録が欠けた分割があれば、範囲を狭めずに全件を求めて終了3になる。  pyfltr: allow-comment"""
    records = tmp_path / "records"
    first = records / lane_pytest_impact.SHARDS[0].artifact
    first.mkdir(parents=True)
    (first / "map.json").write_text("{}", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert lane_pytest_impact.main(["--records", str(records)]) == lane_pytest_impact.FULL_RUN_EXIT

    stderr = capsys.readouterr().err
    missing = ", ".join(shard.artifact for shard in lane_pytest_impact.SHARDS[1:])
    assert f"{missing}の記録が無い" in stderr
    assert "scripts/ci_candidate.py" in stderr
    assert not (tmp_path / ".testscope").exists()


def test_no_develop_run_with_records_requires_a_full_run(tmp_path: pathlib.Path, monkeypatch, capsys) -> None:
    """HEADの祖先のdevelopのCIに全分割の記録が無ければ、取得せずに全件を求める。  pyfltr: allow-comment"""
    bin_directory = tmp_path / "bin"
    bin_directory.mkdir()
    runs = json.dumps([{"databaseId": 1, "headSha": "HEAD", "status": "completed"}])
    artifacts = json.dumps({"artifacts": [{"name": lane_pytest_impact.SHARDS[0].artifact, "expired": False}]})
    fake_gh = bin_directory / "gh"
    fake_gh.write_text(
        '#!/bin/sh\ncase "$1" in\n'
        f"  run) printf '%s' '{runs}' ;;\n  api) printf '%s' '{artifacts}' ;;\n  *) exit 99 ;;\nesac\n",
        encoding="utf-8",
    )
    fake_gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_directory}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(lane_pytest_impact.verification_records, "has_tracked_diff", lambda _root: False)
    monkeypatch.chdir(pathlib.Path(__file__).parent.parent)

    assert lane_pytest_impact.main([]) == lane_pytest_impact.FULL_RUN_EXIT

    stderr = capsys.readouterr().err
    assert "全分割のtestscopeの記録を持つdevelopのCIが直近" in stderr
    assert "全件が必要" in stderr


def _write_record(directory: pathlib.Path, *, deps: list[str], tests: dict[str, list[int]], boundary: list[str]) -> None:
    directory.mkdir(parents=True)
    mapping = {"version": 2, "commit": "c", "python": "3", "snap": {"a.py": {"sha": "1"}}, "deps": deps, "tests": tests}
    (directory / "map.json").write_text(json.dumps({**mapping, "pkgs": {}, "dur": {}}), encoding="utf-8")
    (directory / "boundary.json").write_text(json.dumps({"version": 2, "nodes": boundary}), encoding="utf-8")
    (directory / "modes.json").write_text(json.dumps({"a.py": "100644"}), encoding="utf-8")


_JOB_ARTIFACTS = {
    job: [shard.artifact for shard in lane_pytest_impact.SHARDS if shard.job == job]
    for job in ("pytest-root", "pytest-toolkit")
}
_GOLDEN_SPEC = "agent-toolkit/loop_test.py::test_run"


class _Commands:
    """範囲試験が起動する外部コマンドの代役。重要経路の照合だけは実物を起動する。  pyfltr: allow-comment"""

    def __init__(self, root: pathlib.Path, artifacts: dict[int, list[str]]) -> None:
        self.root = root
        self.artifacts = artifacts
        self.downloads: dict[str, int] = {}
        self.pytest_arguments: list[str] = []
        self.golden_result: str | None = None

    def __call__(self, argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        output = ""
        match argv:
            case ["gh", "run", "list", *_]:
                runs = [{"databaseId": run, "headSha": f"sha{run}", "status": "completed"} for run in self.artifacts]
                output = json.dumps(runs)
            case ["gh", "api", path]:
                run = int(path.split("/runs/")[1].split("/")[0])
                output = json.dumps({"artifacts": [{"name": name, "expired": False} for name in self.artifacts[run]]})
            case ["gh", "run", "download", run, "--dir", destination, *names]:
                for name in names[1::2]:
                    assert name in self.artifacts[int(run)]
                    self.downloads[name] = int(run)
                    _write_record(pathlib.Path(destination) / name, deps=[], tests={}, boundary=[])
            case ["git", "ls-files", *_]:
                output = "one_test.py\0two_test.py\0"
            case [*_, "scripts/ci_pytest_select.py", "agent-toolkit"]:
                output = f"{_GOLDEN_SPEC}\n"
            case [*_, "scripts/ci_pytest_select.py", "one_test.py", "two_test.py"]:
                output = "one_test.py::test_one\n"
            case ["uv", "run", "--frozen", "pytest", *_, junit, nodes]:
                self.pytest_arguments = pathlib.Path(nodes.removeprefix("@")).read_text(encoding="utf-8").splitlines()
                suite = ET.Element("testsuite")
                ET.SubElement(suite, "testcase", classname="one_test", name="test_one")
                if self.golden_result is not None:
                    case = ET.SubElement(suite, "testcase", classname="agent-toolkit.loop_test", name="test_run")
                    if self.golden_result == "skipped":
                        ET.SubElement(case, "skipped")
                ET.ElementTree(suite).write(junit.removeprefix("--junitxml="))
            case [*_, "scripts/golden_paths.py", "check-junit", junit, "--selected", nodes]:
                script = pathlib.Path(__file__).with_name("golden_paths.py")
                return subprocess.run(
                    [sys.executable, str(script), "check-junit", junit, "--selected", nodes],
                    cwd=self.root,
                    check=False,
                    capture_output=True,
                    text=True,
                )
            case ["git", "merge-base", *_] | ["uv", "pip", "install", *_]:
                pass
            case _:
                pytest.fail(f"想定しないコマンド: {argv}")
        return subprocess.CompletedProcess(argv, 0, output, "")


@pytest.fixture(name="commands")
def _commands(tmp_path: pathlib.Path, monkeypatch) -> Callable[[dict[int, list[str]]], _Commands]:
    """新しい順のrunと成果物を渡すと、一時のリポジトリで外部コマンドを代役に替える。  pyfltr: allow-comment"""
    shutil.copyfile(pathlib.Path(__file__).parent.parent / "pyproject.toml", tmp_path / "pyproject.toml")
    (tmp_path / "scripts").mkdir()
    ledger = {"paths": {"loop": {"owners": ["agent-toolkit/loop.py"], "tests": [_GOLDEN_SPEC]}}}
    (tmp_path / "scripts" / "golden_paths.json").write_text(json.dumps(ledger), encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    def install(artifacts: dict[int, list[str]]) -> _Commands:
        fake = _Commands(tmp_path, artifacts)
        monkeypatch.setattr(lane_pytest_impact.process_tree, "run_with_timeout", fake)
        return fake

    return install


@pytest.mark.parametrize("arguments", [[], ["--run-id", "1"]])
@pytest.mark.parametrize(
    ("recorded", "expected"),
    [
        ("pytest-toolkit", ["one_test.py", "two_test.py", _GOLDEN_SPEC]),
        ("pytest-root", ["one_test.py::test_one", "agent-toolkit"]),
    ],
)
def test_only_the_job_without_records_runs_in_full(
    commands: Callable[[dict[int, list[str]]], _Commands], capsys, arguments: list[str], recorded: str, expected: list[str]
) -> None:
    """一方のジョブの分割の記録が欠けても、他方は範囲を選び、欠けたジョブだけを全件にする。  pyfltr: allow-comment"""
    lacking = next(job for job in _JOB_ARTIFACTS if job != recorded)
    fake = commands({1: [*_JOB_ARTIFACTS[recorded], *_JOB_ARTIFACTS[lacking][1:]]})

    assert lane_pytest_impact.main([*arguments, "--select-only"]) == 0

    output = capsys.readouterr()
    assert output.out.splitlines() == expected
    assert set(fake.downloads) == set(_JOB_ARTIFACTS[recorded])
    assert f"{recorded}はdevelop CI run 1" in output.err
    assert f"{lacking}: 使えるrunか記録に全分割がそろわないため" in output.err


def test_each_job_uses_its_newest_run_with_all_records(
    commands: Callable[[dict[int, list[str]]], _Commands],
) -> None:
    """ジョブごとに、そのジョブの分割の記録がそろう最も新しいrunの記録を使う。  pyfltr: allow-comment"""
    everything = [name for names in _JOB_ARTIFACTS.values() for name in names]
    fake = commands({3: _JOB_ARTIFACTS["pytest-toolkit"], 2: everything, 1: everything})

    assert lane_pytest_impact.main(["--select-only"]) == 0

    assert fake.downloads == {
        **dict.fromkeys(_JOB_ARTIFACTS["pytest-root"], 2),
        **dict.fromkeys(_JOB_ARTIFACTS["pytest-toolkit"], 3),
    }


def test_run_without_any_complete_job_requires_a_full_run(
    commands: Callable[[dict[int, list[str]]], _Commands], capsys
) -> None:
    """指定したrunにどのジョブの記録もそろわなければ、取得せずに全件を求める。  pyfltr: allow-comment"""
    fake = commands({1: [names[0] for names in _JOB_ARTIFACTS.values()]})

    assert lane_pytest_impact.main(["--run-id", "1"]) == lane_pytest_impact.FULL_RUN_EXIT

    assert not fake.downloads
    assert "scripts/ci_candidate.py" in capsys.readouterr().err


@pytest.mark.parametrize(("golden_result", "code"), [("passed", 0), ("skipped", 1), (None, 1)])
def test_golden_path_tests_of_a_full_job_must_run(
    commands: Callable[[dict[int, list[str]]], _Commands], golden_result: str | None, code: int
) -> None:
    """全件にしたジョブの重要経路の試験がskipか未実行なら、pytestが成功しても失敗にする。  pyfltr: allow-comment"""
    fake = commands({1: _JOB_ARTIFACTS["pytest-root"]})
    fake.golden_result = golden_result

    assert lane_pytest_impact.main([]) == code

    assert fake.pytest_arguments == ["one_test.py::test_one", "agent-toolkit"]


def test_merged_record_keeps_each_tests_dependencies(tmp_path: pathlib.Path) -> None:
    """分割の記録をまとめても、各試験の依存は同じ依存の文字列を指し、記録の届かない試験も残る。  pyfltr: allow-comment"""
    first, second = tmp_path / "1", tmp_path / "2"
    _write_record(first, deps=["f:a.py::f", "f:b.py::g"], tests={"t_test.py::one": [1]}, boundary=["t_test.py::one"])
    _write_record(second, deps=["f:b.py::g", "f:c.py::h"], tests={"u_test.py::two": [0, 1]}, boundary=["u_test.py::two"])

    lane_pytest_impact.merge_records([first, second], tmp_path / "merged")

    merged = json.loads((tmp_path / "merged" / "map.json").read_text(encoding="utf-8"))
    resolved = {node: sorted(merged["deps"][i] for i in ids) for node, ids in merged["tests"].items()}
    assert resolved == {"t_test.py::one": ["f:b.py::g"], "u_test.py::two": ["f:b.py::g", "f:c.py::h"]}
    boundary = json.loads((tmp_path / "merged" / "boundary.json").read_text(encoding="utf-8"))
    assert boundary == {"version": 2, "nodes": ["t_test.py::one", "u_test.py::two"]}


def test_records_of_different_commits_are_not_merged(tmp_path: pathlib.Path) -> None:
    """別のcommitの記録は1つにまとめず、全件を求める。  pyfltr: allow-comment"""
    first, second = tmp_path / "1", tmp_path / "2"
    _write_record(first, deps=[], tests={}, boundary=[])
    _write_record(second, deps=[], tests={}, boundary=[])
    path = second / "map.json"
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "commit": "d"}), encoding="utf-8")

    with pytest.raises(lane_pytest_impact.FullRunRequired):
        lane_pytest_impact.merge_records([first, second], tmp_path / "merged")


_TESTSCOPE_NODE = "scripts/ci_pytest_select_test.py::test_selects_only_tests_that_ran_the_changed_code"


@pytest.mark.parametrize("preset_timeout", [None, "300"])
def test_selected_tests_run_in_the_project_environment_with_testscope_and_auto_selection_off(
    tmp_path: pathlib.Path, monkeypatch, preset_timeout: str | None
) -> None:
    """選んだ試験はプロジェクトの環境で、testscopeの置き場所を足し、自動の選定を止めて実行する。  pyfltr: allow-comment"""
    root = pathlib.Path(__file__).parent.parent
    calls: list[tuple[list[str], dict[str, str] | None]] = []

    def fake_run(argv, **kwargs):
        calls.append((list(argv), kwargs.get("env")))
        return subprocess.CompletedProcess(argv, 0)

    sites: list[pathlib.Path] = []

    def fake_select(_root, _records, site):
        sites.append(site)
        return [_TESTSCOPE_NODE, "scripts/x_test.py::t"]

    monkeypatch.setattr(lane_pytest_impact, "select", fake_select)
    monkeypatch.setattr(lane_pytest_impact.process_tree, "run_with_timeout", fake_run)
    monkeypatch.setattr(lane_pytest_impact.verification_records, "has_tracked_diff", lambda _root: False)
    monkeypatch.setattr(lane_pytest_impact.verification_records, "record_impact_success", lambda *_args, **_kwargs: None)
    monkeypatch.chdir(root)
    if preset_timeout is None:
        monkeypatch.delenv("PYTEST_TIMEOUT", raising=False)
    else:
        monkeypatch.setenv("PYTEST_TIMEOUT", preset_timeout)

    assert lane_pytest_impact.main(["--records", str(tmp_path)]) == 0

    pytest_argv, env = next(call for call in calls if "pytest" in call[0])
    assert pytest_argv[:4] == ["uv", "run", "--frozen", "pytest"]
    assert "--with" not in pytest_argv
    assert env is not None
    assert env["TESTSCOPE"] == "off"
    assert env["PYTHONPATH"].split(os.pathsep)[0] == str(sites[0])
    assert env["PYTEST_TIMEOUT"] == (preset_timeout or "60")


def test_testscope_alone_is_installed_into_the_given_place(tmp_path: pathlib.Path, monkeypatch) -> None:
    """testscopeは依存を入れずに指定の置き場所へだけ入れ、仮想環境は変えない。  pyfltr: allow-comment"""
    root = pathlib.Path(__file__).parent.parent
    calls: list[list[str]] = []

    def fake_run(argv, **_kwargs):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(lane_pytest_impact.process_tree, "run_with_timeout", fake_run)

    assert lane_pytest_impact.install_testscope(root, tmp_path / "site") == tmp_path / "site"
    requirement = lane_pytest_impact._testscope_requirement(root)  # noqa: SLF001
    assert calls == [["uv", "pip", "install", "--quiet", "--no-deps", "--target", str(tmp_path / "site"), requirement]]


def _run_command(
    site: pathlib.Path, host_environ: Callable[[], dict[str, str]], *pytest_args: str
) -> tuple[list[str], dict[str, str]]:
    return lane_pytest_impact.with_testscope(site, "pytest", "-p", "no:cacheprovider", *pytest_args, base=host_environ())


@pytest.mark.real_host
def test_testscope_importing_test_is_collected_by_the_run_command(
    tmp_path: pathlib.Path, host_environ: Callable[[], dict[str, str]]
) -> None:
    """`importorskip("testscope")`を持つ試験のnodeも、実行の起動形で収集される（0件で失敗しない）。  pyfltr: allow-comment

    miseのshimの`uv`を起動するため、子の環境はホストへ戻す。
    """
    root = pathlib.Path(__file__).parent.parent
    site = lane_pytest_impact.install_testscope(root, tmp_path / "testscope", base=host_environ())
    argv, env = _run_command(site, host_environ, "--collect-only", "-q", _TESTSCOPE_NODE)

    completed = subprocess.run(argv, cwd=root, env=env, capture_output=True, text=True, check=False)

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "1 test collected" in completed.stdout


@pytest.mark.real_host
def test_tests_needing_the_project_environment_pass_under_the_run_command(
    tmp_path: pathlib.Path, host_environ: Callable[[], dict[str, str]]
) -> None:
    """`sys.executable`の隣のツールや開発用の依存を使う試験も、実行の起動形で通る。  pyfltr: allow-comment

    `uv run --with`の一時環境では、ruff・prekが`sys.executable`の隣に無くpyfltrもimportできず失敗した（080003-001）。
    """
    root = pathlib.Path(__file__).parent.parent
    site = lane_pytest_impact.install_testscope(root, tmp_path / "testscope", base=host_environ())
    junit = tmp_path / "junit.xml"
    argv, env = _run_command(site, host_environ, "-q", f"--junitxml={junit}", *_PROJECT_ENVIRONMENT_NODES)

    completed = subprocess.run(argv, cwd=root, env=env, capture_output=True, text=True, check=False)

    assert completed.returncode == 0, completed.stdout + completed.stderr
    suites = list(ET.parse(junit).getroot().iter("testsuite"))
    counts = {key: sum(int(suite.get(key, "0")) for suite in suites) for key in ("tests", "failures", "errors", "skipped")}
    assert counts["tests"] > 0, counts
    assert counts["failures"] == counts["errors"] == counts["skipped"] == 0, counts


def test_remote_record_timeout_requests_full_ci(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def timed_out(argv: list[str], **_kwargs: object) -> None:
        raise subprocess.TimeoutExpired(argv, 600)

    monkeypatch.setattr(lane_pytest_impact.process_tree, "run_with_timeout", timed_out)
    with pytest.raises(lane_pytest_impact.FullRunRequired, match="600"):
        lane_pytest_impact.download(tmp_path, {"pytest-root": (12, "abc")}, tmp_path / "records")
    with pytest.raises(subprocess.TimeoutExpired):
        lane_pytest_impact._run(["git", "ls-files"], cwd=tmp_path)
    with pytest.raises(subprocess.TimeoutExpired) as error:
        lane_pytest_impact.find_runs(tmp_path)
    assert error.value.cmd[:3] == ["gh", "run", "list"]
