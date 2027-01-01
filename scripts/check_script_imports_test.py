from __future__ import annotations

import ast
import dataclasses
import pathlib
import subprocess
import sys

import _script_import_syntax
import check_script_imports
import pytest

_TOOLKIT_PREFIX = "agent-" + "toolkit"
_REAL_REPO_ROOT = check_script_imports._REPO_ROOT  # noqa: SLF001
_REAL_IMPORT_BOUNDARIES = check_script_imports._IMPORT_BOUNDARIES  # noqa: SLF001


def _write_pep723_script(path: pathlib.Path, *, dependencies: list[str] | None = None, body: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    deps = ", ".join(f'"{dep}"' for dep in (dependencies or []))
    header = (
        f'#!/usr/bin/env -S uv run --script\n# /// script\n# requires-python = ">=3.15"\n# dependencies = [{deps}]\n# ///\n'
    )
    path.write_text(f"{header}{body}\n", encoding="utf-8")


@pytest.fixture(autouse=True)
def _isolate_repo_root(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "agent-toolkit/scripts").mkdir(parents=True)
    (tmp_path / "agent-toolkit/agent_toolkit").mkdir(parents=True)
    (tmp_path / f"{_TOOLKIT_PREFIX}/skills/example/scripts").mkdir(parents=True)
    (tmp_path / "pyproject.toml").write_text("[project.scripts]\n", encoding="utf-8")
    monkeypatch.setattr(check_script_imports, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(check_script_imports, "_PYPROJECT_PATH", tmp_path / "pyproject.toml")
    monkeypatch.setattr(check_script_imports, "_IMPORT_BOUNDARIES", ())
    monkeypatch.setattr(check_script_imports, "_DYNAMIC_LAYER_EDGES", {})
    return tmp_path


def test_resolvable_imports_only_returns_zero(_isolate_repo_root: pathlib.Path) -> None:
    scripts_dir = _isolate_repo_root / "scripts"
    (scripts_dir / "_helper.py").write_text("VALUE = 1\n", encoding="utf-8")
    _write_pep723_script(
        scripts_dir / "main.py",
        dependencies=["requests"],
        body="import pathlib\nimport requests\nimport _helper\n",
    )
    assert check_script_imports.main() == 0


def test_all_script_directories_are_scanned(_isolate_repo_root: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_pep723_script(
        _isolate_repo_root / _TOOLKIT_PREFIX / "scripts/broken.py",
        body="import missing_toolkit_dependency",
    )
    _write_pep723_script(
        _isolate_repo_root / f"{_TOOLKIT_PREFIX}/skills/example/scripts/broken.py",
        body="import missing_skill_dependency",
    )

    assert check_script_imports.main() == 1
    captured = capsys.readouterr()
    assert f"{_TOOLKIT_PREFIX}/scripts/broken.py" in captured.err
    assert f"{_TOOLKIT_PREFIX}/skills/example/scripts/broken.py" in captured.err
    assert "uvプロジェクト配下にPEP 723宣言が残っている" in captured.err


def test_subdirectory_pep723_script_is_scanned(_isolate_repo_root: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    _write_pep723_script(
        _isolate_repo_root / _TOOLKIT_PREFIX / "scripts/_pkg/broken.py",
        body="import missing_nested_dependency",
    )
    assert check_script_imports.main() == 1
    assert f"{_TOOLKIT_PREFIX}/scripts/_pkg/broken.py" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("relative_path", "import_line", "expected"),
    [
        ("_atk/wi/x.py", "import agent_toolkit._hooks.b", 1),
        ("_review/x.py", "import agent_toolkit._atk.wi", 1),
        ("_review/x.py", "import agent_toolkit._testing.helpers", 1),
        ("_review/x.py", "from . import y", 1),
        ("_review/x.py", "import agent_toolkit._plan.a", 0),
        ("_plan/x.py", "import agent_toolkit._review.a", 1),
        ("_new_layer/x.py", "", 1),
        ("_hooks/pretooluse/y.py", "import agent_toolkit._testing.helpers", 1),
        ("_hooks/pretooluse/z.py", "import agent_toolkit._common.a", 0),
        ("_atk/serve/plans/w_test.py", "import agent_toolkit._testing.helpers", 0),
    ],
)
def test_nested_layer_import_rules(
    _isolate_repo_root: pathlib.Path, relative_path: str, import_line: str, expected: int
) -> None:
    scripts_root = _isolate_repo_root / "agent-toolkit/agent_toolkit"
    for package in ("_common", "_hooks", "_testing"):
        package_dir = scripts_root / package
        package_dir.mkdir(exist_ok=True)
        (package_dir / "__init__.py").write_text("", encoding="utf-8")
    (scripts_root / "_common/a.py").write_text("", encoding="utf-8")
    (scripts_root / "_hooks/b.py").write_text("", encoding="utf-8")
    (scripts_root / "_testing/helpers.py").write_text("", encoding="utf-8")
    target = scripts_root / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f"{import_line}\n", encoding="utf-8")
    assert check_script_imports.main() == expected


@pytest.mark.parametrize(
    ("relative_path", "call", "expected"),
    [
        ("_atk/x.py", 'importlib.import_module("agent_toolkit._agents_server.runner")', 1),
        ("_common/x.py", 'import_module("agent_toolkit._atk")', 1),
        ("_atk/x.py", 'importlib.import_module(name="agent_toolkit._hooks.stop")', 1),
        ("_atk/x.py", 'importlib.import_module(f"agent_toolkit._hooks.{name}")', 1),
        ("_hooks/x.py", 'importlib.import_module("agent_toolkit._atk.wi")', 0),
        ("_atk/x.py", 'importlib.import_module("winreg")', 0),
    ],
)
def test_dynamic_import_follows_the_layer_order(
    _isolate_repo_root: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    relative_path: str,
    call: str,
    expected: int,
) -> None:
    path = _write_toolkit_module(_isolate_repo_root, relative_path, f"def load(name):\n    return {call}.run(name)\n")
    assert check_script_imports.main() == expected
    if not expected:
        return
    assert "_DYNAMIC_LAYER_EDGES" in capsys.readouterr().err
    source = path.relative_to(_isolate_repo_root).as_posix()
    (name,) = _script_import_syntax.dynamic_import_names(ast.parse(path.read_text("utf-8")), "import_module")  # noqa: SLF001
    monkeypatch.setattr(check_script_imports, "_DYNAMIC_LAYER_EDGES", {(source, name): "理由"})
    assert check_script_imports.main() == 0
    path.write_text("", encoding="utf-8")
    assert check_script_imports.main() == 1
    assert "現物に無い" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("relative_path", "body", "expected"),
    [
        ("_atk/wi/x.py", "try:\n    import agent_toolkit._hooks.b\nexcept ImportError:\n    pass\n", 1),
        ("_common/x.py", "try:\n    from agent_toolkit._atk import y\nexcept ModuleNotFoundError:\n    pass\n", 1),
        ("_hooks/pretooluse/y.py", "try:\n    import agent_toolkit._testing.helpers\nexcept ImportError:\n    pass\n", 1),
        ("atk.py", "try:\n    import agent_toolkit._hooks.b\nexcept ImportError:\n    pass\n", 1),
        ("_hooks/pretooluse/z.py", "try:\n    import agent_toolkit._common.a\nexcept ImportError:\n    pass\n", 0),
    ],
)
def test_optional_import_try_does_not_bypass_internal_layer_rules(
    _isolate_repo_root: pathlib.Path, relative_path: str, body: str, expected: int
) -> None:
    scripts_root = _isolate_repo_root / "agent-toolkit/agent_toolkit"
    for package in ("_common", "_atk", "_hooks", "_testing"):
        package_dir = scripts_root / package
        package_dir.mkdir(exist_ok=True)
        (package_dir / "__init__.py").write_text("", encoding="utf-8")
    (scripts_root / "_common/a.py").write_text("", encoding="utf-8")
    (scripts_root / "_atk/y.py").write_text("", encoding="utf-8")
    (scripts_root / "_hooks/b.py").write_text("", encoding="utf-8")
    (scripts_root / "_testing/helpers.py").write_text("", encoding="utf-8")
    target = scripts_root / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")
    assert check_script_imports.main() == expected


@pytest.mark.parametrize(
    "source",
    [
        "from agent_toolkit._atk import lane\n",
        "from agent_toolkit._atk import help_text, lane_records\n",
        "from agent_toolkit._atk.loop.runner import root\n",
        "import agent_toolkit._atk.serve.app\n",
        "lazy from agent_toolkit._atk.loop import runner\n",
        "def call():\n    from agent_toolkit._atk.serve import app\n    return app\n",
        "import typing\nif typing.TYPE_CHECKING:\n    from agent_toolkit._atk.loop import runner\n",
        'import importlib\nimportlib.import_module("agent_toolkit._atk.loop.runner")\n',
    ],
)
@pytest.mark.parametrize("name", ["wi/entries.py", "config.py", "managed_temp/sweep.py"])
def test_atk_foundation_cannot_call_upper_parts(
    _isolate_repo_root: pathlib.Path, capsys: pytest.CaptureFixture[str], name: str, source: str
) -> None:
    path = f"agent-toolkit/agent_toolkit/_atk/{name}"
    target = _isolate_repo_root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source, encoding="utf-8")

    assert check_script_imports.main() == 1
    assert f"{path}:" in (error := capsys.readouterr().err) and "`_atk`の下層から" in error


@pytest.mark.parametrize(
    ("name", "source"),
    [
        ("lane_create.py", "from agent_toolkit._atk.loop import runner\n"),
        ("loop/runner.py", "from agent_toolkit._atk import lane_records\n"),
        ("serve/app.py", "from agent_toolkit._atk.wi import entries\n"),
        ("wi/entries.py", "from agent_toolkit._atk.loop_state import state_file\n"),
        ("wi/entries_test.py", "from agent_toolkit._atk.loop import runner\n"),
    ],
)
def test_atk_upper_parts_and_tests_may_use_either_side(_isolate_repo_root: pathlib.Path, name: str, source: str) -> None:
    target = _isolate_repo_root / f"agent-toolkit/agent_toolkit/_atk/{name}"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source, encoding="utf-8")

    assert check_script_imports.main() == 0


def test_private_module_directly_under_agent_toolkit_is_reported(
    _isolate_repo_root: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    scripts_root = _isolate_repo_root / "agent-toolkit/agent_toolkit"
    (scripts_root / "atk.py").write_text("", encoding="utf-8")
    private_module = scripts_root / "_feature.py"
    private_module.write_text("", encoding="utf-8")

    assert check_script_imports.main() == 1

    assert private_module.relative_to(_isolate_repo_root).as_posix() in capsys.readouterr().err


def test_public_scripts_and_tests_directly_under_agent_toolkit_are_accepted(_isolate_repo_root: pathlib.Path) -> None:
    scripts_root = _isolate_repo_root / "agent-toolkit/agent_toolkit"
    for name in ("hook.py", "atk.py", "agents_server_mcp.py", "wait_ci.py", "__init__.py", "conftest.py"):
        (scripts_root / name).write_text("", encoding="utf-8")
    (scripts_root / "atk_test.py").write_text("", encoding="utf-8")

    assert check_script_imports.main() == 0


def test_unresolvable_import_reports_script_and_module(
    _isolate_repo_root: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_pep723_script(_isolate_repo_root / "scripts/broken.py", body="import nonexistent_package")
    assert check_script_imports.main() == 1
    captured = capsys.readouterr()
    assert "broken.py" in captured.err
    assert "nonexistent_package" in captured.err


@pytest.mark.parametrize(
    "path_expression",
    [
        "str(Path(__file__).resolve().parent.parent / 'lib')",
        "str(pathlib.Path(__file__).resolve().parents[1] / 'lib')",
    ],
)
def test_static_sys_path_forms_resolve_internal_module(_isolate_repo_root: pathlib.Path, path_expression: str) -> None:
    library = _isolate_repo_root / "lib"
    library.mkdir()
    (library / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
    _write_pep723_script(
        _isolate_repo_root / "scripts/main.py",
        body=(
            "import pathlib\nimport sys\nfrom pathlib import Path\n"
            f"MODULE_ROOT = {path_expression}\n"
            "sys.path.insert(0, MODULE_ROOT)\nimport helper"
        ),
    )
    assert check_script_imports.main() == 0


def test_indirect_external_import_is_reported_with_via_path(
    _isolate_repo_root: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (_isolate_repo_root / "scripts/helper.py").write_text("import indirect_dependency\n", encoding="utf-8")
    _write_pep723_script(_isolate_repo_root / "scripts/main.py", body="import helper")

    assert check_script_imports.main() == 1
    captured = capsys.readouterr()
    assert "scripts/main.py" in captured.err
    assert "scripts/helper.py経由" in captured.err
    assert "indirect_dependency" in captured.err


def test_package_submodule_and_intermediate_initializers_are_traversed(
    _isolate_repo_root: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    library = _isolate_repo_root / "lib"
    (library / "pkg/inner").mkdir(parents=True)
    (library / "pkg/__init__.py").write_text("import package_dependency\n", encoding="utf-8")
    (library / "pkg/inner/__init__.py").write_text("import inner_dependency\n", encoding="utf-8")
    (library / "pkg/inner/feature.py").write_text("import feature_dependency\n", encoding="utf-8")
    _write_pep723_script(
        _isolate_repo_root / "scripts/main.py",
        body=(
            "import sys\nfrom pathlib import Path\n"
            "sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))\n"
            "from pkg.inner import feature"
        ),
    )

    assert check_script_imports.main() == 1
    captured = capsys.readouterr()
    assert "package_dependency" in captured.err
    assert "inner_dependency" in captured.err
    assert "feature_dependency" in captured.err


def test_from_import_object_falls_back_to_parent_module(_isolate_repo_root: pathlib.Path) -> None:
    (_isolate_repo_root / "scripts/helper.py").write_text("VALUE = 1\n", encoding="utf-8")
    _write_pep723_script(_isolate_repo_root / "scripts/main.py", body="from helper import VALUE")
    assert check_script_imports.main() == 0


@pytest.mark.parametrize("importer", ["main", "bridge"])
def test_transitive_module_can_extend_search_paths(
    importer: str, _isolate_repo_root: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    use = "import destination\n"
    first = _isolate_repo_root / "first"
    second = _isolate_repo_root / "second"
    first.mkdir()
    second.mkdir()
    (first / "bridge.py").write_text(
        "import sys\nfrom pathlib import Path\nsys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'second'))\n"
        + (use if importer == "bridge" else ""),
        encoding="utf-8",
    )
    destination = second / "destination.py"
    destination.write_text("import missing_external\n", encoding="utf-8")
    _write_pep723_script(
        _isolate_repo_root / "scripts/main.py",
        body=(
            "import sys\nfrom pathlib import Path\n"
            "sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'first'))\nimport bridge\n"
            + (use if importer == "main" else "")
        ),
    )
    assert check_script_imports.main() == 1
    output = capsys.readouterr().err
    assert "missing_external" in output and "`destination`" not in output
    destination.write_text("VALUE = 1\n", encoding="utf-8")
    assert check_script_imports.main() == 0


def test_optional_imports_are_excluded_but_other_handlers_are_not(
    _isolate_repo_root: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_pep723_script(
        _isolate_repo_root / "scripts/main.py",
        body=(
            "try:\n    import optional_one\nexcept ImportError:\n    pass\n"
            "try:\n    import optional_two\nexcept (ValueError, ModuleNotFoundError):\n    pass\n"
            "try:\n    import required_dependency\nexcept ValueError:\n    pass"
        ),
    )

    assert check_script_imports.main() == 1
    captured = capsys.readouterr()
    assert "optional_one" not in captured.err
    assert "optional_two" not in captured.err
    assert "required_dependency" in captured.err


def test_distribution_name_mapping_resolves_import(_isolate_repo_root: pathlib.Path) -> None:
    _write_pep723_script(
        _isolate_repo_root / "scripts/main.py",
        dependencies=["Markdown-It-Py>=3", "PyYAML>=6"],
        body="import markdown_it\nimport yaml",
    )
    assert check_script_imports.main() == 0


def test_cyclic_internal_imports_terminate(_isolate_repo_root: pathlib.Path) -> None:
    scripts = _isolate_repo_root / "scripts"
    (scripts / "first.py").write_text("import second\n", encoding="utf-8")
    (scripts / "second.py").write_text("import first\n", encoding="utf-8")
    _write_pep723_script(scripts / "main.py", body="import first")
    assert check_script_imports.main() == 0


def test_non_pep723_module_is_not_an_entry_point(_isolate_repo_root: pathlib.Path) -> None:
    (_isolate_repo_root / "scripts/lib_only.py").write_text("import nonexistent_package\n", encoding="utf-8")
    assert check_script_imports.main() == 0


def test_test_files_are_excluded(_isolate_repo_root: pathlib.Path) -> None:
    _write_pep723_script(_isolate_repo_root / "scripts/main_test.py", body="import nonexistent_package")
    assert check_script_imports.main() == 0


def test_project_scripts_missing_module_reports(_isolate_repo_root: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    (_isolate_repo_root / "pyproject.toml").write_text(
        '[project.scripts]\nfoo-cmd = "pkg.missing_module:main"\n', encoding="utf-8"
    )
    assert check_script_imports.main() == 1
    captured = capsys.readouterr()
    assert "foo-cmd" in captured.err
    assert "missing_module" in captured.err


def test_project_scripts_missing_function_reports(_isolate_repo_root: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    pkg_dir = _isolate_repo_root / "pkg"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "tool.py").write_text("def run() -> None:\n    pass\n", encoding="utf-8")
    (_isolate_repo_root / "pyproject.toml").write_text('[project.scripts]\nfoo-cmd = "pkg.tool:main"\n', encoding="utf-8")
    assert check_script_imports.main() == 1
    captured = capsys.readouterr()
    assert "foo-cmd" in captured.err
    assert "main" in captured.err


def test_project_scripts_resolvable_returns_zero(_isolate_repo_root: pathlib.Path) -> None:
    pkg_dir = _isolate_repo_root / "pkg"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "tool.py").write_text("def main() -> None:\n    pass\n", encoding="utf-8")
    (_isolate_repo_root / "pyproject.toml").write_text('[project.scripts]\nfoo-cmd = "pkg.tool:main"\n', encoding="utf-8")
    assert check_script_imports.main() == 0


_SPLIT_PACKAGES = (
    "_atk/serve/plans",
    "_atk/managed_temp",
    "_atk/wi/mutations",
    "_plan/structure",
    "_hooks/pretooluse",
)
_REAL_TOOLKIT_ROOT = pathlib.Path(check_script_imports.__file__).resolve().parent.parent / _TOOLKIT_PREFIX


def _split_package_modules() -> list[str]:
    modules: list[str] = []
    for package in _SPLIT_PACKAGES:
        package_dir = _REAL_TOOLKIT_ROOT / "agent_toolkit" / package
        modules.extend(
            "agent_toolkit." + package.replace("/", ".") + "." + path.stem
            for path in sorted(package_dir.glob("*.py"))
            if not path.name.endswith("_test.py") and path.name not in {"__init__.py", "conftest.py"}
        )
    return modules


@pytest.mark.parametrize("module", _split_package_modules())
def test_agent_toolkit_split_packages_import_standalone(module: str) -> None:
    completed = subprocess.run(
        [sys.executable, "-c", f"import importlib; importlib.import_module({module!r})"],
        cwd=_REAL_TOOLKIT_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


def _write_toolkit_module(root: pathlib.Path, relative_path: str, body: str) -> pathlib.Path:
    path = root / "agent-toolkit/agent_toolkit" / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("relative_path", "header"),
    [
        ("_atk/feature/view.py", "# ruff: noqa: F401,F821,I001\n"),
        ("_hooks/check.py", "# ruff: noqa\n"),
        ("../skills/example/scripts/tool.py", "# ruff: noqa: E402, F821\n"),
    ],
)
def test_agent_toolkit_rejects_file_level_f821_noqa(
    _isolate_repo_root: pathlib.Path, capsys: pytest.CaptureFixture[str], relative_path: str, header: str
) -> None:
    _write_toolkit_module(_isolate_repo_root, relative_path, f'{header}"""対象。"""\n\nVALUE = missing_name\n')

    assert check_script_imports.main() == 1
    err = capsys.readouterr().err
    assert "`F821`（未定義名）の検出を抑止している" in err
    assert "次の操作: 使う名前を定義元から明示的にインポートし" in err


@pytest.mark.parametrize(
    ("body", "description"),
    [
        (
            "import sibling\nfor name, value in vars(sibling).items():\n    vars(sibling).setdefault(name, value)\n",
            "setdefault",
        ),
        ("import sibling\nvars(sibling)['name'] = 1\n", "への代入"),
        ("import sibling\nglobals().update(vars(sibling))\n", "update"),
        ("import sys\nimport types\nsys.modules[__name__].__class__ = types.ModuleType\n", "__class__"),
    ],
)
def test_agent_toolkit_rejects_namespace_injection(
    _isolate_repo_root: pathlib.Path, capsys: pytest.CaptureFixture[str], body: str, description: str
) -> None:
    _write_toolkit_module(_isolate_repo_root, "_atk/feature/__init__.py", body)

    assert check_script_imports.main() == 1
    err = capsys.readouterr().err
    assert "モジュールのトップレベルで名前空間へ書き込んでいる" in err
    assert description in err
    assert "次の操作: 名前を注入せず、名前を使うモジュールが定義元から明示的にインポートする" in err


def test_agent_toolkit_allows_line_level_f821_noqa(_isolate_repo_root: pathlib.Path) -> None:
    _write_toolkit_module(
        _isolate_repo_root,
        "_atk/feature/view.py",
        '"""対象。"""\n\nimport importlib\n\n'
        "VALUE: Later = None  # noqa: F821\n"
        'PRIVATE = vars(importlib.import_module("json"))["dumps"]\n\n\n'
        "def register(module: object) -> None:\n"
        '    """関数内の書き込みは読み込み時の注入ではない。"""\n'
        '    vars(module).setdefault("name", 1)\n',
    )
    _write_toolkit_module(_isolate_repo_root, "_atk/feature/view_test.py", "# ruff: noqa: F821\n")

    assert check_script_imports.main() == 0


@pytest.mark.parametrize(
    "statement", ["from . import entry", "def load():\n    from .._hooks import stop_gate", "lazy from . import entry"]
)
def test_agent_toolkit_layers_reject_relative_imports(
    _isolate_repo_root: pathlib.Path, capsys: pytest.CaptureFixture[str], statement: str
) -> None:
    _write_toolkit_module(_isolate_repo_root, "_common/consumer.py", statement + "\n")

    assert check_script_imports.main() == 1
    assert "_common/consumer.py:" in capsys.readouterr().err


@pytest.mark.parametrize(
    "relative_path",
    ["atk.py", "agents_server_mcp.py", "wait_ci.py", "../skills/example/scripts/tool.py"],
)
def test_agent_toolkit_entry_scripts_cannot_import_hooks(
    _isolate_repo_root: pathlib.Path, capsys: pytest.CaptureFixture[str], relative_path: str
) -> None:
    _write_toolkit_module(_isolate_repo_root, "_hooks/__init__.py", "")
    _write_toolkit_module(_isolate_repo_root, "_hooks/stop_gate.py", "")
    _write_toolkit_module(_isolate_repo_root, relative_path, "from agent_toolkit._hooks import stop_gate\n")

    assert check_script_imports.main() == 1
    err = capsys.readouterr().err
    assert "`_hooks`をインポートしている（`_hooks`をインポートできる起動スクリプトは`hook.py`だけ）" in err
    assert "次の操作: フック以外からも使う部品を前の層（`_common`など）へ移し、移動先からインポートする" in err


def test_agent_toolkit_hook_entry_may_import_hooks(_isolate_repo_root: pathlib.Path) -> None:
    for package in ("_common", "_hooks"):
        _write_toolkit_module(_isolate_repo_root, f"{package}/__init__.py", "")
    _write_toolkit_module(_isolate_repo_root, "_hooks/stop_gate.py", "")
    _write_toolkit_module(_isolate_repo_root, "_common/shell_tokens.py", "")
    _write_toolkit_module(_isolate_repo_root, "hook.py", "from agent_toolkit._hooks import stop_gate\n")
    _write_toolkit_module(_isolate_repo_root, "atk_test.py", "from agent_toolkit._hooks import stop_gate\n")
    _write_toolkit_module(_isolate_repo_root, "atk.py", "from agent_toolkit._common import shell_tokens\n")
    _write_toolkit_module(
        _isolate_repo_root, "../skills/example/scripts/tool_test.py", "from agent_toolkit._hooks import stop_gate\n"
    )

    assert check_script_imports.main() == 0


@pytest.mark.parametrize(
    ("relative_path", "call"),
    [
        ("_atk/feature.py", 'subprocess.run(["git", "status"])'),
        ("_hooks/check.py", 'subprocess.check_output(["git", "-C", ".", "rev-parse", "HEAD"])'),
        ("../skills/example/scripts/tool.py", 'subprocess.Popen(("git", "fetch"))'),
    ],
)
def test_agent_toolkit_rejects_direct_git_subprocess(
    _isolate_repo_root: pathlib.Path, capsys: pytest.CaptureFixture[str], relative_path: str, call: str
) -> None:
    _write_toolkit_module(_isolate_repo_root, relative_path, f'"""対象。"""\n\nimport subprocess\n\n{call}\n')

    assert check_script_imports.main() == 1
    err = capsys.readouterr().err
    assert "`git`を`subprocess`で直接起動している" in err
    assert "次の操作: `agent_toolkit._git.command`の共通関数（`run`など）で起動する" in err


def test_agent_toolkit_allows_git_subprocess_in_git_layer(_isolate_repo_root: pathlib.Path) -> None:
    body = '"""対象。"""\n\nimport subprocess\n\nsubprocess.run(["git", "status"])\n'
    _write_toolkit_module(_isolate_repo_root, "_git/command.py", body)
    _write_toolkit_module(_isolate_repo_root, "_testing/git_fakes.py", body)
    _write_toolkit_module(_isolate_repo_root, "_atk/feature_test.py", body)
    _write_toolkit_module(
        _isolate_repo_root, "_atk/feature.py", '"""対象。"""\n\nimport subprocess\n\nsubprocess.run(["gh", "run", "list"])\n'
    )

    assert check_script_imports.main() == 0


def _write_toolkit_dependencies(root: pathlib.Path) -> None:
    (root / "pyproject.toml").write_text(
        '[project]\ndependencies = ["pyyaml", "pyfltr>=3", "numpy"]\n\n'
        '[dependency-groups]\ndev = ["jsonschema>=4", "pyfltr[python]>=3", "hypothesis"]\n',
        encoding="utf-8",
    )
    (root / "agent-toolkit/scripts/launch.py.lock").write_text(
        'version = 1\n\n[[package]]\nname = "pyyaml"\nversion = "6.0"\n\n[[package]]\nname = "pyfltr"\nversion = "3.0"\n',
        encoding="utf-8",
    )


def test_agent_toolkit_dev_dependency_import_is_reported(
    _isolate_repo_root: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_toolkit_dependencies(_isolate_repo_root)
    for relative_path, import_line in (
        ("_common/schema.py", "import jsonschema"),
        ("_atk/contract.py", "from jsonschema import Draft202012Validator"),
        ("../skills/example/scripts/tool.py", "import hypothesis.strategies"),
        ("_common/array.py", "import numpy"),
    ):
        _write_toolkit_module(_isolate_repo_root, relative_path, f'"""対象。"""\n\n{import_line}\n')

    assert check_script_imports.main() == 1
    reported = [line for line in capsys.readouterr().err.splitlines() if "agent-toolkitの実行依存に無い" in line]

    assert len(reported) == 4
    for location in (
        "agent_toolkit/_common/schema.py:3:",
        "agent_toolkit/_atk/contract.py:3:",
        "skills/example/scripts/tool.py:3:",
        "agent_toolkit/_common/array.py:3:",
    ):
        assert any(f"{_TOOLKIT_PREFIX}/{location}" in line for line in reported), location
    assert all("次の操作: テストだけが使うコードなら`agent-toolkit/agent_toolkit/_testing/`へ移す" in line for line in reported)


def test_agent_toolkit_dev_dependency_import_is_accepted_in_testing_and_tests(_isolate_repo_root: pathlib.Path) -> None:
    _write_toolkit_dependencies(_isolate_repo_root)
    _write_toolkit_module(_isolate_repo_root, "_testing/contract.py", '"""対象。"""\n\nimport jsonschema\n')
    _write_toolkit_module(_isolate_repo_root, "_common/schema_test.py", '"""対象。"""\n\nimport hypothesis\n')
    _write_toolkit_module(_isolate_repo_root, "_common/tools.py", '"""対象。"""\n\nimport pyfltr\nimport yaml\n')

    assert check_script_imports.main() == 0


_BOUNDARY = check_script_imports._ImportBoundary(  # noqa: SLF001
    name="表CLIの内部",
    importers=("agent_toolkit._agents_server",),
    internals=("agent_toolkit._atk.table",),
    public_entry="`agent_toolkit._review.inputs`",
    allowed_edges=(("agent-toolkit/agent_toolkit/_agents_server/old.py", "agent_toolkit._atk.table"),),
)


def _use_boundary(monkeypatch: pytest.MonkeyPatch, root: pathlib.Path) -> None:
    monkeypatch.setattr(check_script_imports, "_IMPORT_BOUNDARIES", (_BOUNDARY,))
    _write_toolkit_module(root, "_atk/table.py", "")
    _write_toolkit_module(root, "_review/inputs.py", "")
    _write_toolkit_module(root, "_agents_server/old.py", "lazy from agent_toolkit._atk import table\n")


@pytest.mark.parametrize(
    "body",
    [
        "from agent_toolkit._atk import table\n",
        "lazy from agent_toolkit._atk import table\n",
        "import agent_toolkit._atk.table\n",
        "def run():\n    from agent_toolkit._atk.table import parse\n    return parse\n",
        "try:\n    from agent_toolkit._atk import table\nexcept ImportError:\n    table = None\n",
        'import importlib\n\n\ndef run():\n    return importlib.import_module("agent_toolkit._atk.table").parse\n',
    ],
)
def test_import_boundary_rejects_new_private_import(
    _isolate_repo_root: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], body: str
) -> None:
    _use_boundary(monkeypatch, _isolate_repo_root)
    _write_toolkit_module(_isolate_repo_root, "_agents_server/new.py", body)

    assert check_script_imports.main() == 1
    err = capsys.readouterr().err
    assert "agent-toolkit/agent_toolkit/_agents_server/new.py: 境界「表CLIの内部」の内部`agent_toolkit._atk.table`" in err
    assert "`agent_toolkit._review.inputs`" in err
    assert "old.py" not in err


def test_import_boundary_accepts_public_entry_and_unlisted_layers(
    _isolate_repo_root: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_boundary(monkeypatch, _isolate_repo_root)
    _write_toolkit_module(_isolate_repo_root, "_agents_server/new.py", "from agent_toolkit._review import inputs\n")
    _write_toolkit_module(_isolate_repo_root, "_hooks/view.py", "from agent_toolkit._atk import table\n")
    _write_toolkit_module(_isolate_repo_root, "_agents_server/new_test.py", "from agent_toolkit._atk import table\n")

    assert check_script_imports.main() == 0


@pytest.mark.parametrize("location", ["agent-toolkit/skills/example/scripts/tool.py", "pytools/_internal/tool.py"])
def test_import_boundary_covers_the_listed_places_outside_the_package(
    _isolate_repo_root: pathlib.Path, monkeypatch: pytest.MonkeyPatch, location: str
) -> None:
    _use_boundary(monkeypatch, _isolate_repo_root)
    path = _isolate_repo_root / location
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("from agent_toolkit._atk import table\n", encoding="utf-8")
    assert check_script_imports._check_import_boundaries() == []  # noqa: SLF001

    covering = dataclasses.replace(_BOUNDARY, outside=("agent-toolkit/skills", "pytools"))
    monkeypatch.setattr(check_script_imports, "_IMPORT_BOUNDARIES", (covering,))
    problems = check_script_imports._check_import_boundaries()  # noqa: SLF001
    assert len(problems) == 1 and problems[0].startswith(f"{location}: 境界「表CLIの内部」")


def test_import_boundary_reports_resolved_allowed_edge(
    _isolate_repo_root: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _use_boundary(monkeypatch, _isolate_repo_root)
    _write_toolkit_module(_isolate_repo_root, "_agents_server/old.py", "from agent_toolkit._review import inputs\n")

    assert check_script_imports.main() == 1
    assert (
        "許容辺`agent-toolkit/agent_toolkit/_agents_server/old.py` -> `agent_toolkit._atk.table`が現物に無い"
        in capsys.readouterr().err
    )


def test_import_boundaries_match_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(check_script_imports, "_REPO_ROOT", _REAL_REPO_ROOT)
    assert _REAL_IMPORT_BOUNDARIES
    assert check_script_imports._check_import_boundaries(_REAL_IMPORT_BOUNDARIES) == []  # noqa: SLF001
