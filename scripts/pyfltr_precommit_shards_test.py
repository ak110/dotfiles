import importlib.util
import json
import pathlib

import pyfltr_precommit
import pyfltr_precommit_verification
import pytest
from _pyfltr_precommit_test_support import _install_pyfltr, _iso, _repository, _structured_input
from agent_toolkit._testing.git_repository import commit_all

_SPEC = importlib.util.spec_from_file_location(
    "full_pytest_shards_verify_subject", pyfltr_precommit_verification._SHARDS_SCRIPT
)  # pylint: disable=protected-access
assert _SPEC is not None and _SPEC.loader is not None
shards = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(shards)

_ARGS = ["--maxfail=10"]


def _record(
    repository: pathlib.Path,
    record: pathlib.Path,
    *,
    tests: tuple[str, ...] = ("src/x_test.py::test_a", "src/x_test.py::test_b"),
    failed_shard: int | None = None,
    pytest_args: list[str] | None = None,
) -> None:
    # full_pytest_shards.pyが成功時に残す保存先を、実行せずに同じ形で作る。  pyfltr: allow-comment
    args = _ARGS if pytest_args is None else pytest_args
    conditions = shards.record_conditions(shards._head(repository), 2, args, [])  # pylint: disable=protected-access
    key = shards.fingerprint(repository, conditions)
    record.mkdir(parents=True)
    (record / "conditions.json").write_text(json.dumps(conditions), encoding="utf-8")
    split = {"collection": list(tests), "shard-1-of-2": list(tests[::2]), "shard-2-of-2": list(tests[1::2])}
    for name, selected in split.items():
        directory = record / name
        directory.mkdir()
        failed = name == f"shard-{failed_shard}-of-2"
        result = {"fingerprint": key, "exit_code": int(failed), "run_id": name, "elapsed": 0.0}
        (directory / "result.json").write_text(json.dumps(result), encoding="utf-8")
        (directory / "selected.json").write_text(json.dumps(selected), encoding="utf-8")
        if name != "collection":
            outcomes = dict.fromkeys(selected, "failed" if failed else "passed")
            (directory / "outcomes.json").write_text(json.dumps(outcomes), encoding="utf-8")


def _verify(repository: pathlib.Path, record: pathlib.Path, *options: str) -> int:
    comparison = [] if "--against" in options else ["--against", shards._head(repository)]
    return pyfltr_precommit.main(["--verify-run", "01RUN", "--pytest-shards", str(record), *comparison, *options])


@pytest.fixture(name="repository")
def _repository_fixture(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    repository = _repository(tmp_path)
    monkeypatch.chdir(repository)
    monkeypatch.setattr(pyfltr_precommit.shutil, "which", lambda name: name)
    return repository


def _install(monkeypatch: pytest.MonkeyPatch, repository: pathlib.Path, argv: list[str], **kwargs) -> None:
    _install_pyfltr(
        monkeypatch,
        repository,
        pytest_started_at=_iso(60),
        pytest_status="skipped",
        argv=argv,
        run_started_at=_iso(50),
        **kwargs,
    )


def test_verify_run_accepts_run_without_pytest_paired_with_passed_shards(
    repository: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _record(repository, tmp_path / "record")
    _install(monkeypatch, repository, ["run", "--no-fix", "--disable=pytest"])
    assert _verify(repository, tmp_path / "record") == 0
    assert "分割実行" in capsys.readouterr().out
    # 分割実行を組にしない従来の受理は、pytestを除いたrunを受け付けない。  pyfltr: allow-comment
    assert pyfltr_precommit.main(["--verify-run", "01RUN", "--against", shards._head(repository)]) == 1


@pytest.mark.parametrize(("maxfail", "expected"), [(10, 0), (3, 1), (None, 1)])
def test_structured_run_matches_shards_by_effective_options(
    repository: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    maxfail: int | None,
    expected: int,
) -> None:
    record = tmp_path / "record"
    _record(repository, record, pytest_args=["--maxfail", "10"])
    _install(monkeypatch, repository, ["run", "--no-fix", "--disable=pytest"])
    shown = {
        "meta": {
            "cwd": str(repository),
            "version": "3.30.1",
            "started_at": _iso(60),
            "status": "completed",
            "exit_code": 0,
            "verification_input": _structured_input(
                disable=["pytest"], pytest_options={"known": True, "basetemp": None, "workers": None, "maxfail": maxfail}
            ),
        }
    }
    monkeypatch.setattr(pyfltr_precommit_verification, "_query_json", lambda *_args: shown)
    assert _verify(repository, record) == expected


@pytest.mark.parametrize(
    ("defect", "reason"),
    [
        ("failed-shard", '"failed_shards": ["shard-1-of-2"]'),
        ("head-moved", "記録のHEAD"),
        ("addopts-changed", '"rerun": ["collection", "shard-1-of-2", "shard-2-of-2"]'),
        ("run-failed", "指定runが成功していない"),
        ("args-differ", "runの--pytest-argsが分割実行の追加引数と一致しない"),
        ("missing", "conditions.jsonを読めない"),
    ],
    ids=["failed-shard", "head-moved", "addopts-changed", "run-failed", "args-differ", "missing"],
)
def test_verify_run_rejects_shards_that_do_not_prove_the_final_input(
    repository: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    defect: str,
    reason: str,
) -> None:
    record = tmp_path / "record"
    argv = ["run", "--no-fix", "--disable=pytest"]
    if defect != "missing":
        _record(repository, record, failed_shard=1 if defect == "failed-shard" else None)
    if defect == "head-moved":
        (repository / "src" / "b.py").write_text("y = 2\n", encoding="utf-8")
        commit_all(repository, "後続の変更")
    if defect == "addopts-changed":
        monkeypatch.setenv("PYTEST_ADDOPTS", "-n 1 -k narrowed")
    if defect == "args-differ":
        argv.append("--pytest-args=--maxfail=3")
    _install(monkeypatch, repository, argv, exit_code=int(defect == "run-failed"))
    assert _verify(repository, record) == 1
    err = capsys.readouterr().err
    assert reason in err
    assert "full_pytest_shards.py" in err


def test_verify_run_rejects_narrowing_or_partial_shards(
    repository: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _record(repository, tmp_path / "narrowed", pytest_args=["-k", "test_a"])
    _install(monkeypatch, repository, ["run", "--no-fix", "--disable=pytest"])
    assert _verify(repository, tmp_path / "narrowed") == 1
    assert "分割実行の追加引数が不適合" in capsys.readouterr().err
    # pytest以外を外したrunは、分割実行と組でも受け付けない。  pyfltr: allow-comment
    _record(repository, tmp_path / "record")
    _install(monkeypatch, repository, ["run", "--no-fix", "--disable=pytest,ty"])
    assert _verify(repository, tmp_path / "record") == 1
    assert "argv不適合: --disable=pytest,ty" in capsys.readouterr().err


@pytest.mark.parametrize("collected", [True, False])
def test_required_consumer_must_be_collected_by_the_shards(
    repository: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    collected: bool,
) -> None:
    consumer = "src/consumer_test.py"
    base = shards._head(repository)
    (repository / consumer).write_text("import a\n", encoding="utf-8")
    commit_all(repository, "consumer")
    (repository / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
    commit_all(repository, "利用側試験を要する変更")
    tests = (
        (f"{consumer}::test_a", "src/x_test.py::test_b") if collected else ("src/x_test.py::test_a", "src/x_test.py::test_b")
    )
    _record(repository, tmp_path / "record", tests=tests)
    _install(monkeypatch, repository, ["run", "--no-fix", "--disable=pytest", "src/a.py"])
    assert _verify(repository, tmp_path / "record", "--against", base) == int(not collected)
    if not collected:
        assert f"分割実行で未収集の必須試験: {consumer}" in capsys.readouterr().err


def test_against_base_uses_the_same_pair(
    repository: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = commit_all(repository, "基点")
    (repository / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
    commit_all(repository, "候補")
    _record(repository, tmp_path / "record")
    _install(monkeypatch, repository, ["run", "--no-fix", "--disable=pytest"])
    assert _verify(repository, tmp_path / "record", "--against", base) == 0


def test_pytest_shards_requires_verify_run() -> None:
    with pytest.raises(SystemExit):
        pyfltr_precommit.main(["--pytest-shards", "/record", "src/a.py"])
