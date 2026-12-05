from __future__ import annotations

import pathlib

import check_entry_imports
import pytest


@pytest.fixture(name="_isolate_repo_root")
def _isolate_repo_root_fixture(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    (tmp_path / "agent-toolkit/scripts").mkdir(parents=True)
    (tmp_path / "agent-toolkit/agent_toolkit").mkdir()
    monkeypatch.setattr(check_entry_imports, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(check_entry_imports, "_STDLIB_ALLOWED_EDGES", {})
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
    entry = check_entry_imports._StdlibEntry(  # pylint: disable=protected-access
        "転送側",
        scripts=("agent-toolkit/scripts/launch.py", "agent-toolkit/agent_toolkit/agents_server_mcp.py"),
        modules=tuple(f"agent_toolkit._agents_server.{name}" for name in loaded),
    )
    monkeypatch.setattr(check_entry_imports, "_STDLIB_ENTRIES", (entry,))


_FORWARD = "lazy from agent_toolkit._agents_server import delivery\n\n\ndef run():\n    return delivery.wait()\n"
_LAZY_PSUTIL = "lazy import psutil\n\n\ndef wait():\n    return psutil.Process()\n"


def test_stdlib_entry_points_reject_external_import_reached_lazily(
    _isolate_repo_root: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """負の対照: 遅延importでたどれる外部依存を、静的な経路と遅延なしの読み込みの両方で不合格にする。  pyfltr: allow-comment"""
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
    """負の対照: 遅延importが隠す循環importを、遅延なしの読み込みで不合格にする。  pyfltr: allow-comment"""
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
    """型検査専用、失敗を捕捉するimport、許容した遅延の辺は、依存の無いPythonでも起動を妨げない。  pyfltr: allow-comment"""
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
    allowed = {("agent_toolkit._agents_server.delivery", "psutil"): "管理サービスだけが呼ぶ"}
    monkeypatch.setattr(check_entry_imports, "_STDLIB_ALLOWED_EDGES", allowed)
    assert check_entry_imports.main() == 0


def test_stdlib_entry_points_allowed_edge_must_be_deferred_and_in_use(
    _isolate_repo_root: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """起動時に読み込む辺と、読み込み範囲から消えた辺は、許容一覧にあっても不合格にする。  pyfltr: allow-comment"""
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
