"""ローカル全量のpytestを分割し、分割ごとの結果を保存して打ち切り後は残りだけを実行する。  pyfltr: allow-comment

各分割は`pyfltr run`のpytestを1回ずつ起動するため、pytestの時間の上限は分割ごとに掛かる。
分割の選択は共通pytestプラグインの`--test-shard`が担い、分割なしで収集した全試験と各分割で実行した試験を
照合して、どの分割にも入らない試験・重複・未実行を検出してから合否を合成する。
"""

import argparse
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from agent_toolkit._atk import run_command, verification_pyfltr
from agent_toolkit._common.json_lines import split_lines

_ROOT = Path(__file__).resolve().parents[4]
_PLUGIN = "full_pytest_shards_record"
_RECORD_ENV = "FULL_PYTEST_SHARDS_RECORD"
_COLLECTION = "collection"
_CONDITIONS = "conditions.json"


def record_conditions(head: str, count: int, pytest_args: list[str], targets: list[str]) -> dict[str, object]:
    pytest_options = None
    try:
        options = verification_pyfltr.pytest_options(pytest_args)
        if options.basetemp is None:
            pytest_options = {"known": True, **options._asdict()}
    except ValueError:
        pass
    return {
        "schema": "pytest-shards-v2",
        "head": head,
        "shards": count,
        "pytest_args_digest": run_command.argv_digest(pytest_args),
        "targets_digest": run_command.argv_digest(targets),
        "integration_compatible": pytest_options is not None,
        "pytest_options": pytest_options,
    }


def fingerprint(root: Path, conditions: dict[str, object]) -> str:
    digest = hashlib.sha256()

    def add(value: bytes) -> None:
        digest.update(len(value).to_bytes(8, "big"))
        digest.update(value)

    def git(*args: str) -> bytes:
        return subprocess.run(["git", *args], cwd=root, capture_output=True, check=True, timeout=60).stdout

    add(git("rev-parse", "HEAD"))
    add(git("diff", "--no-ext-diff", "--binary", "HEAD"))
    for path in sorted(item for item in git("ls-files", "-z", "--others", "--exclude-standard").split(b"\0") if item):
        add(path)
        file = root / os.fsdecode(path)
        add(file.read_bytes() if file.is_file() else b"")
    observed = [sys.version, os.environ.get("PYTEST_ADDOPTS"), conditions]
    add(json.dumps(observed, ensure_ascii=False, sort_keys=True).encode())
    return digest.hexdigest()


def _head(root: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, check=True, text=True, timeout=60
    ).stdout.strip()


def unit_names(count: int) -> list[str]:
    return [_COLLECTION, *(f"shard-{index}-of-{count}" for index in range(1, count + 1))]


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None


def load_unit(directory: Path, expected: str) -> dict | None:
    result = _read_json(directory / "result.json")
    if not isinstance(result, dict) or "argv" in result or result.get("fingerprint") != expected:
        return None
    selected = _read_json(directory / "selected.json")
    if not isinstance(selected, list):
        return None
    outcomes = _read_json(directory / "outcomes.json")
    return {**result, "selected": selected, "outcomes": outcomes if isinstance(outcomes, dict) else {}}


def compose(reference: list[str], shards: dict[str, dict]) -> dict:
    owner: dict[str, str] = {}
    duplicated: set[str] = set()
    for name, shard in shards.items():
        for nodeid in shard["selected"]:
            if nodeid in owner:
                duplicated.add(nodeid)
            owner[nodeid] = name
    expected = set(reference)
    report: dict[str, object] = {
        "missing": sorted(expected - owner.keys()),
        "unexpected": sorted(owner.keys() - expected),
        "duplicated": sorted(duplicated),
        "not_executed": sorted(
            nodeid for shard in shards.values() for nodeid in shard["selected"] if nodeid not in shard["outcomes"]
        ),
        "failed_tests": sorted(
            nodeid for shard in shards.values() for nodeid, outcome in shard["outcomes"].items() if outcome == "failed"
        ),
        "failed_shards": sorted(name for name, shard in shards.items() if shard["exit_code"] != 0),
    }
    report["status"] = "failed" if any(report.values()) else "passed"
    return report


def judge(units: dict[str, dict | None]) -> dict:
    collection = units[_COLLECTION]
    if collection is not None and collection["exit_code"] != 0:
        return {"status": "failed", "failed_shards": [_COLLECTION]}
    incomplete = sorted(name for name, unit in units.items() if unit is None)
    if collection is None or incomplete:
        return {"status": "incomplete", "rerun": incomplete}
    shards = {name: unit for name, unit in units.items() if name != _COLLECTION and unit is not None}
    return {**compose(collection["selected"], shards), "tests": len(collection["selected"])}


def recorded_report(root: Path, record: Path) -> dict:
    # 受理の確認は`--no-run`と同じ判定を、保存先へ最後に実行した条件で行う。  pyfltr: allow-comment
    conditions = _read_json(record / _CONDITIONS)
    if not isinstance(conditions, dict):
        return {"status": "incomplete", "reason": f"{record / _CONDITIONS}を読めない"}
    count = conditions.get("shards")
    if (
        type(count) is not int
        or count < 1
        or conditions.get("schema") != "pytest-shards-v2"
        or "pytest_args" in conditions
        or "targets" in conditions
        or not isinstance(conditions.get("pytest_args_digest"), str)
        or not isinstance(conditions.get("targets_digest"), str)
        or not isinstance(conditions.get("integration_compatible"), bool)
    ):
        return {"status": "incomplete", "reason": "記録した実行条件の形式が不正"}
    head = _head(root)
    if conditions.get("head") != head:
        return {"status": "incomplete", "reason": "記録のHEADと現在のHEADが異なる"}
    key = fingerprint(root, conditions)
    units = {name: load_unit(record / name, key) for name in unit_names(count)}
    report = judge(units)
    collection = units[_COLLECTION]
    return {**report, "conditions": conditions, "collected": collection["selected"] if collection is not None else []}


def _environment(directory: Path) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in {"PYFLTR_GLOBAL_CONFIG", "TESTSCOPE"}}
    plugin_directory = str(Path(__file__).resolve().parent)
    python_path = env.get("PYTHONPATH")
    env |= {
        "PYTHONPATH": os.pathsep.join((plugin_directory, python_path)) if python_path else plugin_directory,
        "PYTEST_ADDOPTS": " ".join(filter(None, (env.get("PYTEST_ADDOPTS"), f"-p {_PLUGIN}"))),
        _RECORD_ENV: str(directory),
        # 検証の途中で仮想環境を同期し直さない。全量の検証の前に`make sync`で合わせておく。  pyfltr: allow-comment
        "UV_NO_SYNC": "true",
    }
    return env


def _run_id(output: Path) -> str | None:
    try:
        for line in split_lines(output.read_text(encoding="utf-8", errors="replace")):
            record = json.loads(line)
            if isinstance(record, dict) and record.get("kind") == "header":
                return record.get("run_id")
    except OSError, ValueError:
        return None
    return None


def run_unit(root: Path, directory: Path, name: str, count: int, pytest_args: list[str], targets: list[str], key: str) -> dict:
    if directory.exists():
        shutil.rmtree(directory)
    directory.mkdir(parents=True)
    if name == _COLLECTION:
        args = [*pytest_args, "--collect-only", "-q"]
    else:
        args = [*pytest_args, f"--test-shard={name.split('-')[1]}/{count}"]
    command = [
        sys.executable,
        "-m",
        "pyfltr",
        "run",
        "--no-fix",
        "--no-cache",
        "--commands=pytest",
        "--output-format=jsonl",
        f"--pytest-args={shlex.join(args)}",
    ]
    if targets:
        command += ["--no-always-targets", *targets]
    started = time.monotonic()
    with (directory / "pyfltr.out").open("wb") as out, (directory / "pyfltr.err").open("wb") as err:
        code = subprocess.call(command, cwd=root, env=_environment(directory), stdout=out, stderr=err)
    result = {
        "fingerprint": key,
        "exit_code": code,
        "run_id": _run_id(directory / "pyfltr.out"),
        "elapsed": round(time.monotonic() - started, 1),
    }
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=directory, delete=False, suffix=".tmp") as file:
        json.dump(result, file, ensure_ascii=False)
    os.replace(file.name, directory / "result.json")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ローカル全量のpytestを分割して実行し、完了した分割の結果を再利用する")
    parser.add_argument("--record-dir", type=Path, required=True, help="分割ごとの結果の保存先（作業ツリーの外）")
    parser.add_argument("--shards", type=int, default=4, help="分割数（既定4）")
    parser.add_argument("--pytest-args", default="--maxfail=10", help="各分割のpytestへ渡す追加引数（既定--maxfail=10）")
    parser.add_argument("--no-run", action="store_true", help="実行せず、保存済みの結果だけで合否を合成する")
    parser.add_argument("targets", nargs="*", help="対象を限定する場合のパス（省略時は全量）")
    args = parser.parse_args(argv)
    root = _ROOT
    record = args.record_dir.resolve()
    if args.shards < 1:
        parser.error("--shards は1以上")
    if record.is_relative_to(root):
        parser.error("--record-dir は作業ツリーの外に置く（保存した結果が再利用の条件を変えるため）")
    pytest_args = shlex.split(args.pytest_args)
    try:
        head = _head(root)
        conditions = record_conditions(head, args.shards, pytest_args, args.targets)
        key = fingerprint(root, conditions)
    except (OSError, subprocess.SubprocessError) as error:
        print(f"再利用の条件を確定できない: {error}", file=sys.stderr)
        return 2
    if not args.no_run:
        record.mkdir(parents=True, exist_ok=True)
        (record / _CONDITIONS).write_text(json.dumps(conditions, ensure_ascii=False), encoding="utf-8")
    units: dict[str, dict | None] = {}
    for name in unit_names(args.shards):
        directory = record / name
        unit = load_unit(directory, key)
        summary: dict[str, object] = {"unit": name}
        if unit is not None and unit["exit_code"] == 0:
            summary["state"] = "reused"
        elif args.no_run:
            summary["state"] = "recorded" if unit is not None else "pending"
        else:
            print(f"{name}: 実行", file=sys.stderr, flush=True)
            result = run_unit(root, directory, name, args.shards, pytest_args, args.targets, key)
            summary |= {"state": "ran", "exit_code": result["exit_code"], "run_id": result["run_id"]}
            unit = load_unit(directory, key)
        units[name] = unit
        if unit is not None:
            summary |= {field: unit[field] for field in ("exit_code", "run_id", "elapsed")} | {"tests": len(unit["selected"])}
        print(json.dumps(summary, ensure_ascii=False), flush=True)
    report = judge(units)
    print(json.dumps(report, ensure_ascii=False))
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    sys.exit(main())
