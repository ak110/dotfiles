import json
import os
import pathlib

import lane_pytest_impact
import pytest
import yaml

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
