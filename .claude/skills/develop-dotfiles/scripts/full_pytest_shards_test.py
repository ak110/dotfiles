import importlib.util
import json
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "full_pytest_shards_test_subject", Path(__file__).with_name("full_pytest_shards.py")
)
assert _SPEC is not None and _SPEC.loader is not None
subject = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(subject)


def _shard(selected, outcomes=None, exit_code=0):
    return {
        "selected": selected,
        "outcomes": {nodeid: "passed" for nodeid in selected} if outcomes is None else outcomes,
        "exit_code": exit_code,
    }


def test_compose_passes_only_when_every_collected_test_ran_once() -> None:
    report = subject.compose(["a", "b", "c"], {"shard-1-of-2": _shard(["a", "c"]), "shard-2-of-2": _shard(["b"])})
    assert report["status"] == "passed"


def test_compose_detects_a_test_left_out_of_every_shard() -> None:
    report = subject.compose(["a", "b", "c"], {"shard-1-of-2": _shard(["a"]), "shard-2-of-2": _shard(["b"])})
    assert report["status"] == "failed"
    assert report["missing"] == ["c"]


@pytest.mark.parametrize(
    ("shards", "field", "expected"),
    [
        ({"shard-1-of-2": _shard(["a", "b"]), "shard-2-of-2": _shard(["b"])}, "duplicated", ["b"]),
        ({"shard-1-of-2": _shard(["a"]), "shard-2-of-2": _shard(["b", "x"])}, "unexpected", ["x"]),
        ({"shard-1-of-2": _shard(["a"]), "shard-2-of-2": _shard(["b"], {})}, "not_executed", ["b"]),
        ({"shard-1-of-2": _shard(["a"]), "shard-2-of-2": _shard(["b"], {"b": "failed"}, 1)}, "failed_tests", ["b"]),
        ({"shard-1-of-2": _shard(["a"], exit_code=1), "shard-2-of-2": _shard(["b"])}, "failed_shards", ["shard-1-of-2"]),
    ],
)
def test_compose_fails_on_each_defect(shards, field, expected) -> None:
    report = subject.compose(["a", "b"], shards)
    assert report["status"] == "failed"
    assert report[field] == expected


def _fake_run(calls, interrupt=None):
    def run(_root, directory, name, _count, _pytest_args, _targets, key):
        calls.append(name)
        if name == interrupt:
            raise KeyboardInterrupt
        tests = {"collection": ["a", "b"], "shard-1-of-2": ["a"], "shard-2-of-2": ["b"]}[name]
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "selected.json").write_text(json.dumps(tests), encoding="utf-8")
        if name != "collection":
            (directory / "outcomes.json").write_text(json.dumps(dict.fromkeys(tests, "passed")), encoding="utf-8")
        result = {"fingerprint": key, "exit_code": 0, "run_id": name, "elapsed": 0.0}
        (directory / "result.json").write_text(json.dumps(result), encoding="utf-8")
        return result

    return run


def test_interrupted_run_resumes_only_the_unfinished_shard(monkeypatch, tmp_path, capsys) -> None:
    monkeypatch.setattr(subject, "fingerprint", lambda *_args: "same")
    calls: list[str] = []
    monkeypatch.setattr(subject, "run_unit", _fake_run(calls, interrupt="shard-2-of-2"))
    with pytest.raises(KeyboardInterrupt):
        subject.main(["--record-dir", str(tmp_path), "--shards", "2"])
    assert subject.main(["--record-dir", str(tmp_path), "--shards", "2", "--no-run"]) == 1
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == {"status": "incomplete", "rerun": ["shard-2-of-2"]}

    calls.clear()
    monkeypatch.setattr(subject, "run_unit", _fake_run(calls))
    assert subject.main(["--record-dir", str(tmp_path), "--shards", "2"]) == 0
    assert calls == ["shard-2-of-2"]
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line.get("state") for line in lines[:3]] == ["reused", "reused", "ran"]
    assert lines[-1]["status"] == "passed"


def test_results_from_another_state_are_not_reused(monkeypatch, tmp_path) -> None:
    calls: list[str] = []
    monkeypatch.setattr(subject, "run_unit", _fake_run(calls))
    monkeypatch.setattr(subject, "fingerprint", lambda *_args: "before")
    assert subject.main(["--record-dir", str(tmp_path), "--shards", "2"]) == 0
    calls.clear()
    monkeypatch.setattr(subject, "fingerprint", lambda *_args: "after")
    assert subject.main(["--record-dir", str(tmp_path), "--shards", "2"]) == 0
    assert calls == ["collection", "shard-1-of-2", "shard-2-of-2"]


def test_fingerprint_changes_with_uncommitted_and_untracked_content(tmp_path) -> None:
    from agent_toolkit._testing.git_repository import commit_all, init_repository  # noqa: PLC0415

    init_repository(tmp_path)
    (tmp_path / "case_test.py").write_text("def test_a():\n    pass\n", encoding="utf-8")
    commit_all(tmp_path, "init")
    base = subject.fingerprint(tmp_path, 2, [], [])
    assert subject.fingerprint(tmp_path, 2, [], []) == base
    assert subject.fingerprint(tmp_path, 3, [], []) != base
    (tmp_path / "new_test.py").write_text("def test_b():\n    pass\n", encoding="utf-8")
    untracked = subject.fingerprint(tmp_path, 2, [], [])
    assert untracked != base
    (tmp_path / "case_test.py").write_text("def test_a():\n    assert False\n", encoding="utf-8")
    assert subject.fingerprint(tmp_path, 2, [], []) not in {base, untracked}


def test_record_dir_inside_the_worktree_is_rejected(tmp_path) -> None:
    with pytest.raises(SystemExit):
        subject.main(["--record-dir", str(subject._ROOT / "records")])  # pylint: disable=protected-access


def test_recorded_report_uses_the_conditions_of_the_last_run(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(subject, "fingerprint", lambda *_args: "same")
    monkeypatch.setattr(subject, "_head", lambda _root: "head-1")
    monkeypatch.setattr(subject, "run_unit", _fake_run([]))
    assert subject.main(["--record-dir", str(tmp_path), "--shards", "2"]) == 0
    report = subject.recorded_report(subject._ROOT, tmp_path)  # pylint: disable=protected-access
    assert report["status"] == "passed"
    assert report["conditions"] == {"head": "head-1", "shards": 2, "pytest_args": ["--maxfail=10"], "targets": []}
    assert report["collected"] == ["a", "b"]
    monkeypatch.setattr(subject, "_head", lambda _root: "head-2")
    assert subject.recorded_report(subject._ROOT, tmp_path)["status"] == "incomplete"  # pylint: disable=protected-access
