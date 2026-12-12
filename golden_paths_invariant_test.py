"""重要経路の一覧（`scripts/golden_paths.json`）が現在のファイルと試験を指していることを確かめる。  pyfltr: allow-comment

一覧の手順と項目は`agent-basics:lock-golden-paths`に従う。経路の試験の選定と実行の確認は`scripts/golden_paths.py`が持つ。
"""

import ast
import json
import pathlib
import subprocess

import pytest

from scripts import golden_paths

_ROOT = pathlib.Path(__file__).resolve().parent
_REQUIRED = ("summary", "entry", "state", "owners", "tests")


@pytest.fixture(name="ledger", scope="module")
def _ledger() -> dict:
    return json.loads((_ROOT / golden_paths.LEDGER_PATH).read_text(encoding="utf-8"))


@pytest.fixture(name="tracked", scope="module")
def _tracked() -> list[str]:
    listed = subprocess.run(["git", "-C", str(_ROOT), "ls-files", "-z"], check=True, capture_output=True).stdout
    return [path.decode("utf-8") for path in listed.split(b"\0") if path]


def test_ledger_loads_and_every_path_has_the_required_items(ledger: dict) -> None:
    assert golden_paths.load(_ROOT) is not None
    missing = {name: [key for key in _REQUIRED if not entry.get(key)] for name, entry in ledger["paths"].items()}
    assert not {name: keys for name, keys in missing.items() if keys}, "一覧の経路に必須の項目が無い"


def test_owner_and_shared_globs_match_tracked_files(ledger: dict, tracked: list[str]) -> None:
    globs = [("shared", glob) for glob in ledger.get("shared", [])]
    globs += [(name, glob) for name, entry in ledger["paths"].items() for glob in entry["owners"]]
    stale = [f"{name}: {glob}" for name, glob in globs if not any(golden_paths.matches(path, glob) for path in tracked)]
    assert not stale, f"どの追跡ファイルにも当たらないglob。ファイルの移動・削除に合わせて一覧を直す: {stale}"


def test_each_owner_file_belongs_to_one_path_unless_marked_shared(ledger: dict, tracked: list[str]) -> None:
    shared = ledger.get("shared", [])
    owners: dict[str, list[str]] = {}
    for path in tracked:
        if any(golden_paths.matches(path, glob) for glob in shared):
            continue
        for name, entry in ledger["paths"].items():
            if any(golden_paths.matches(path, glob) for glob in entry["owners"]):
                owners.setdefault(path, []).append(name)
    duplicated = {path: names for path, names in owners.items() if len(names) > 1}
    assert not duplicated, (
        f"複数の経路が持ち主のファイル: {duplicated}。持ち主を1つにするか、複数の経路が使う中核なら`shared`に入れる"
    )


def _defined(module: ast.Module, names: list[str]) -> bool:
    body: list[ast.stmt] = module.body
    for name in names:
        found = next(
            (
                node
                for node in body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == name
            ),
            None,
        )
        if found is None:
            return False
        body = found.body if isinstance(found, ast.ClassDef) else []
    return True


def test_test_specs_point_to_existing_tests(ledger: dict, tracked: list[str]) -> None:
    absent = []
    for name, entry in ledger["paths"].items():
        for spec in entry["tests"]:
            file_part, _, rest = spec.partition("::")
            if file_part not in tracked:
                absent.append(f"{name}: {spec}（ファイルが無い）")
            elif rest and not _defined(ast.parse((_ROOT / file_part).read_text(encoding="utf-8")), rest.split("::")):
                absent.append(f"{name}: {spec}（関数かクラスが無い）")
    assert not absent, f"一覧の試験の指定が実在しない。試験の改名・移動に合わせて一覧の`tests`を直す: {absent}"


def test_formal_verification_skills_exist(ledger: dict) -> None:
    skills = [(name, skill) for name, entry in ledger["paths"].items() for skill in entry.get("formal_verification", [])]
    absent = [f"{name}: {skill}" for name, skill in skills if not (_ROOT / ".claude" / "skills" / skill / "SKILL.md").is_file()]
    assert not absent, f"一覧が指す形式検証のスキルが無い: {absent}"
