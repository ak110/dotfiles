from __future__ import annotations

import pathlib
import sys
import textwrap
import threading

import check_entry_imports
import pytest


@pytest.fixture(name="_isolate_repo_root")
def _isolate_repo_root_fixture(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    (tmp_path / "agent-toolkit/scripts").mkdir(parents=True)
    (tmp_path / "agent-toolkit/agent_toolkit").mkdir()
    monkeypatch.setattr(check_entry_imports, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(check_entry_imports, "_STDLIB_ALLOWED_EDGES", {})
    monkeypatch.setattr(check_entry_imports, "_ENTRIES", ())
    monkeypatch.setattr(check_entry_imports, "_project_python", lambda: pathlib.Path(sys.executable))
    return tmp_path


def _write_forward_tree(root: pathlib.Path, modules: dict[str, str], monkeypatch: pytest.MonkeyPatch, *loaded: str) -> None:
    package = root / "agent-toolkit/agent_toolkit"
    (package / "__init__.py").write_text("", encoding="utf-8")
    (root / "agent-toolkit/scripts/launch.py").write_text("import json\n", encoding="utf-8")
    (package / "agents_server_mcp.py").write_text(
        "def main():\n    from agent_toolkit._agents_server import forward\n\n    return forward.run()\n", encoding="utf-8"
    )
    (package / "_agents_server").mkdir()
    (package / "_agents_server/__init__.py").write_text("", encoding="utf-8")
    for name, body in modules.items():
        (package / "_agents_server" / f"{name}.py").write_text(body, encoding="utf-8")
    entry = check_entry_imports._Entry(
        "転送側",
        scripts=("agent-toolkit/scripts/launch.py", "agent-toolkit/agent_toolkit/agents_server_mcp.py"),
        modules=tuple(f"agent_toolkit._agents_server.{name}" for name in loaded),
        package="agent-toolkit/agent_toolkit",
    )
    monkeypatch.setattr(check_entry_imports, "_ENTRIES", (entry,))


_FORWARD = "lazy from agent_toolkit._agents_server import delivery\n\n\ndef run():\n    return delivery.wait()\n"
_LAZY_PSUTIL = "lazy import psutil\n\n\ndef wait():\n    return psutil.Process()\n"


def test_stdlib_entry_points_reject_external_import_reached_lazily(
    _isolate_repo_root: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_forward_tree(_isolate_repo_root, {"forward": _FORWARD, "delivery": _LAZY_PSUTIL}, monkeypatch, "forward")
    assert check_entry_imports.main() == 1
    err = capsys.readouterr().err
    assert "`psutil`を読み込みうる" in err
    assert (
        "agent_toolkit._agents_server.delivery <- agent_toolkit._agents_server.forward <- agent_toolkit.agents_server_mcp"
        in err
    )
    assert "agent_toolkit._agents_server.forwardを遅延なしに読み込むと失敗する（ModuleNotFoundError" in err


def test_stdlib_entry_points_reject_cycle_hidden_by_lazy_import(
    _isolate_repo_root: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    modules = {
        "forward": "from agent_toolkit._agents_server import delivery\n\nVALUE = 1\n",
        "delivery": "lazy from agent_toolkit._agents_server.forward import VALUE\n",
    }
    _write_forward_tree(_isolate_repo_root, modules, monkeypatch, "forward")
    assert check_entry_imports.main() == 1
    assert "ImportError: cannot import name 'VALUE'" in capsys.readouterr().err


def test_stdlib_entry_points_accept_guarded_type_only_and_allowed_lazy_imports(
    _isolate_repo_root: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    guarded = (
        "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    import yaml\n\n\n"
        "def load():\n    try:\n        import yaml\n    except Exception:\n        return None\n    return yaml\n"
    )
    modules = {
        "forward": _FORWARD + "from agent_toolkit._agents_server import guarded\n",
        "delivery": _LAZY_PSUTIL,
        "guarded": guarded,
    }
    _write_forward_tree(_isolate_repo_root, modules, monkeypatch, "forward")
    allowed = {
        ("agent_toolkit._agents_server.delivery", "psutil"): "管理サービスだけが呼ぶ",
        ("agent_toolkit._agents_server.guarded", "yaml"): "失敗を捕捉してNoneを返す",
    }
    monkeypatch.setattr(check_entry_imports, "_STDLIB_ALLOWED_EDGES", allowed)
    assert check_entry_imports.main() == 0


@pytest.mark.parametrize(
    "handler", ["except ImportError:\n        raise", "except Exception as error:\n        raise RuntimeError() from error"]
)
def test_stdlib_entry_points_reject_guarded_import_that_reraises(
    _isolate_repo_root: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], handler: str
) -> None:
    required = f"def send():\n    try:\n        import psutil\n    {handler}\n    return psutil.Process()\n"
    modules = {
        "forward": "from agent_toolkit._agents_server import delivery\n\n\ndef run():\n    return delivery.send()\n",
        "delivery": required,
    }
    _write_forward_tree(_isolate_repo_root, modules, monkeypatch, "forward")
    assert check_entry_imports.main() == 1
    assert "依存を入れていないPythonで動く入口から`psutil`を読み込みうる" in capsys.readouterr().err


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="Linuxではpyfltrのcheck-entry-importsが同じ検査を実行する")
@pytest.mark.timeout(600)
@pytest.mark.cpu_limit(10.0, reason="実在の全部の入口について、読み込む範囲を解析する")
def test_real_entries_load_on_windows() -> None:
    assert check_entry_imports.main() == 0


def test_stdlib_entry_points_allowed_edge_must_be_deferred_and_in_use(
    _isolate_repo_root: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_forward_tree(_isolate_repo_root, {"forward": _FORWARD, "delivery": "import psutil\n"}, monkeypatch)
    allowed = {
        ("agent_toolkit._agents_server.delivery", "psutil"): "起動時に読み込む",
        ("agent_toolkit._agents_server.forward", "yaml"): "削除済みの辺",
    }
    monkeypatch.setattr(check_entry_imports, "_STDLIB_ALLOWED_EDGES", allowed)
    assert check_entry_imports.main() == 1
    err = capsys.readouterr().err
    assert "('agent_toolkit._agents_server.delivery', 'psutil')は起動時に読み込む辺のため許容できない" in err
    assert "('agent_toolkit._agents_server.forward', 'yaml')は読み込み範囲に無い" in err


def _write_package(root: pathlib.Path, modules: dict[str, str], monkeypatch: pytest.MonkeyPatch, lock: str) -> None:
    package = root / "src/pkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    for name, body in modules.items():
        (package / f"{name}.py").write_text(textwrap.dedent(body), encoding="utf-8")
    (root / "entry.lock").write_text(textwrap.dedent(lock), encoding="utf-8")
    entry = check_entry_imports._Entry("パッケージ", paths=("src",), package="src/pkg", lock="entry.lock")
    monkeypatch.setattr(check_entry_imports, "_ENTRIES", (entry,))


def test_package_entry_rejects_installed_distribution_missing_from_lock(
    _isolate_repo_root: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_package(_isolate_repo_root, {"reader": "lazy import yaml\n"}, monkeypatch, "version = 1\n")
    assert check_entry_imports.main() == 1
    assert (
        "pkg.readerを遅延なしに読み込むと失敗する（ModuleNotFoundError: No module named 'yaml'"
        "（入口の固定内容に無い配布物: pyyaml）" in (capsys.readouterr().err)
    )


def test_package_entry_accepts_distribution_in_lock(_isolate_repo_root: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock = """
        [[package]]
        name = "pyyaml"
    """
    _write_package(_isolate_repo_root, {"reader": "lazy import yaml\n"}, monkeypatch, lock)
    assert check_entry_imports.main() == 0


def test_package_entry_rejects_cycle_hidden_by_load_order(
    _isolate_repo_root: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    modules = {"a": "lazy from pkg.b import VALUE\n", "b": "from pkg import a\n\nVALUE = 2\n"}
    _write_package(_isolate_repo_root, modules, monkeypatch, "version = 1\n")
    assert check_entry_imports.main() == 1
    err = capsys.readouterr().err
    assert "pkg.bを遅延なしに読み込むと失敗する（ImportError: cannot import name 'VALUE'" in err
    assert "pkg.aを遅延なしに" not in err


def test_lazy_syntax_outside_entries_is_rejected(
    _isolate_repo_root: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_package(_isolate_repo_root, {"inside": "lazy import json\n"}, monkeypatch, "version = 1\n")
    (_isolate_repo_root / "tool.py").write_text("lazy import json\n", encoding="utf-8")
    (_isolate_repo_root / "tool_test.py").write_text("lazy import json\n", encoding="utf-8")
    assert check_entry_imports.main() == 1
    err = capsys.readouterr().err
    assert "error: tool.py: `lazy`構文を使うが、遅延なしの読み込みを調べる入口に属さない" in err
    assert "inside.py" not in err
    assert "tool_test.py" not in err


def test_lock_distributions_follow_project_extras_without_dev_dependencies(tmp_path: pathlib.Path) -> None:
    lock = tmp_path / "uv.lock"
    lock.write_text(
        textwrap.dedent(
            """
            [[package]]
            name = "project"
            dependencies = [{ name = "web", extra = ["server"] }]
            [package.dev-dependencies]
            dev = [{ name = "linter" }]

            [[package]]
            name = "web"
            dependencies = [{ name = "core" }]
            [package.optional-dependencies]
            server = [{ name = "engine" }]

            [[package]]
            name = "core"
            [[package]]
            name = "engine"
            [[package]]
            name = "linter"
            """
        ),
        encoding="utf-8",
    )
    assert check_entry_imports._lock_distributions(lock, "project") == ["core", "engine", "web"]
    assert check_entry_imports._lock_distributions(lock, None) == ["core", "engine", "linter", "project", "web"]


@pytest.mark.parametrize(
    ("source", "probes", "expected"),
    [
        ("import broken\n", {"broken": "import broken\nbroken.Client()"}, "broken: 全インポートの遅延の下で失敗する"),
        ("import broken\n", {}, "`_DEFERRED_PROBES`へ加える"),
        ("lazy import httpx\n", {}, "httpxは全インポートの遅延の下で壊れる"),
        ("import json\n", {}, None),
    ],
)
def test_external_package_that_breaks_under_deferral_is_rejected(
    _isolate_repo_root: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    source: str,
    probes: dict[str, str],
    expected: str | None,
) -> None:
    root = _isolate_repo_root
    library = root / "library"
    library.mkdir()
    (library / "implementation.py").write_text("class Client: pass\n", encoding="utf-8")
    (library / "broken.py").write_text(
        "from implementation import Client\nsetattr(globals()['Client'], '__module__', 'broken')\n", encoding="utf-8"
    )
    probes = {name: f"sys.path.insert(0, {str(library)!r})\n{code}" for name, code in probes.items()}
    monkeypatch.setattr(check_entry_imports, "_DEFERRED_PROBES", probes)
    (root / "agent-toolkit/agent_toolkit/__init__.py").write_text("", encoding="utf-8")
    (root / "agent-toolkit/agent_toolkit/user.py").write_text(source, encoding="utf-8")

    imports = check_entry_imports._package_imports(check_entry_imports._DEFERRED_PACKAGE)
    problems = check_entry_imports._check_deferred_use(imports.external)
    assert (len(problems) == 1 and expected in problems[0]) if expected else not problems
    if expected is None:
        assert check_entry_imports.main() == 0
        user = root / "agent-toolkit/agent_toolkit/user.py"
        user.write_text("def load():\n    import new_dependency\n", encoding="utf-8")
        assert check_entry_imports.main() == 1
        errors = capsys.readouterr().err
        assert errors.count("error: ") == 1 and "new_dependency" in errors


def test_missing_script_of_an_entry_with_dependencies_fails_and_the_rest_is_checked(
    _isolate_repo_root: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (_isolate_repo_root / "agent-toolkit/scripts/broken.py").write_text("import no_such_module\n", encoding="utf-8")
    scripts = ("agent-toolkit/scripts/renamed.py", "agent-toolkit/scripts/broken.py")
    entry = check_entry_imports._Entry("依存を持つ入口", scripts=scripts, distributions=("pytest",))
    monkeypatch.setattr(check_entry_imports, "_ENTRIES", (entry,))
    assert check_entry_imports.main() == 1
    err = capsys.readouterr().err
    assert "agent-toolkit/scripts/renamed.py" in err and "no_such_module" in err


def test_parallel_checks_keep_all_results_with_at_most_two_workers() -> None:
    barrier = threading.Barrier(min(2, check_entry_imports.os.cpu_count() or 1))
    workers: set[int] = set()

    def check() -> list[str]:
        workers.add(threading.get_ident())
        barrier.wait()
        return ["problem"]

    assert check_entry_imports._run_together([check] * 8) == ["problem"] * 8
    assert len(workers) <= 2
