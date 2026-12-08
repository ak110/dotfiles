import argparse
import importlib.machinery
import os
import pathlib
import sys
import types

import pytest

from agent_toolkit._atk import run_script
from agent_toolkit._common import background_priority
from agent_toolkit._testing import cli_examples


def test_registry_stays_inside_plugin_root() -> None:
    for relative in run_script.SCRIPT_PATHS.values():
        target = (run_script.PLUGIN_ROOT / relative).resolve()
        assert target.is_relative_to(run_script.PLUGIN_ROOT)
        assert target.is_file()


def _registered_parser(monkeypatch: pytest.MonkeyPatch, script_name: str) -> argparse.ArgumentParser:
    del monkeypatch
    return cli_examples.registered_parser(script_name)


def test_public_documents_examples_use_real_parsers() -> None:
    roots = [run_script.PLUGIN_ROOT / "skills"]
    guide = run_script.PLUGIN_ROOT.parent / "docs" / "guide"
    if guide.is_dir():
        roots.append(guide)
    parsers: dict[str, argparse.ArgumentParser] = {}
    checked = 0
    for root in roots:
        for path in sorted(root.rglob("*.md")):
            checked += cli_examples.validate_document(path, parsers=parsers)
    assert checked > 20


def test_every_registered_script_argument_states_its_value(monkeypatch: pytest.MonkeyPatch) -> None:
    checked: list[str] = []
    for script_name in sorted(run_script.SCRIPT_PATHS):
        parser = _registered_parser(monkeypatch, script_name)
        for action in parser._actions:  # pylint: disable=protected-access
            if isinstance(action, argparse._HelpAction):  # pylint: disable=protected-access
                continue
            assert action.help, (script_name, action.dest)
            if action.type is pathlib.Path:
                assert action.metavar in {"PATH", "DIR"}, (script_name, action.dest, action.metavar)
        checked.append(script_name)

    assert checked == sorted(run_script.SCRIPT_PATHS)


@pytest.mark.skipif(not hasattr(os, "setpriority"), reason="優先度の引き下げはPOSIXだけで行う")
def test_dispatch_from_the_same_process_keeps_caller_priority_output_and_exit_code(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """同じプロセスから呼んでも呼び出し元の優先度は変わらず、出力と終了コードは従来と同じ。  pyfltr: allow-comment"""
    before = os.getpriority(os.PRIO_PROCESS, 0)
    if before >= background_priority.NICENESS:
        pytest.skip("呼び出し元が既に下げた優先度で動いており、引き下げを観測できない")
    script = tmp_path / "script.py"
    script.write_text("import sys\nprint(sys.argv[1:])\nraise SystemExit(3)\n", encoding="utf-8")
    monkeypatch.setattr(run_script, "registered_script_path", lambda _name: script)
    for _ in range(2):
        assert run_script.dispatch(argparse.Namespace(script_name="wi-stage-costs", script_args=["--", "x"])) == 3
        assert capsys.readouterr().out == "['x']\n"
        assert os.getpriority(os.PRIO_PROCESS, 0) == before


@pytest.mark.parametrize(
    ("spec", "file", "expected"),
    [
        ("agent_toolkit.atk", None, True),
        (None, "agent_toolkit/atk.py", True),
        ("pytest", None, False),
        (None, "other.py", False),
        (None, None, False),
    ],
)
def test_only_the_atk_cli_process_counts_as_dedicated(
    monkeypatch: pytest.MonkeyPatch, spec: str | None, file: str | None, expected: bool
) -> None:
    entry = types.ModuleType("__main__")
    entry.__spec__ = None if spec is None else importlib.machinery.ModuleSpec(spec, None)
    if file is not None:
        entry.__file__ = str(run_script.PLUGIN_ROOT / file)
    monkeypatch.setitem(sys.modules, "__main__", entry)
    assert run_script._dedicated_process() is expected  # pylint: disable=protected-access


def test_only_registered_analysis_scripts_run_at_lower_priority(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """CLIのプロセスでは分析・計測のスクリプトだけ優先度を下げ、検証を起動するスクリプトは下げない。  pyfltr: allow-comment"""
    assert set(run_script.SCRIPT_PATHS) >= run_script.BACKGROUND_SCRIPTS
    assert not {"verification", "verify-command"} & run_script.BACKGROUND_SCRIPTS
    script = tmp_path / "script.py"
    script.write_text("", encoding="utf-8")
    monkeypatch.setattr(run_script, "registered_script_path", lambda _name: script)
    monkeypatch.setattr(run_script, "_dedicated_process", lambda: True)
    priority = [0]
    calls: list[int] = []

    def set_priority(_which: int, _who: int, value: int) -> None:
        calls.append(value)
        priority[0] = value

    monkeypatch.setattr(run_script.os, "getpriority", lambda _which, _who: priority[0], raising=False)
    monkeypatch.setattr(run_script.os, "setpriority", set_priority, raising=False)
    monkeypatch.setattr(run_script.os, "PRIO_PROCESS", 0, raising=False)
    for name in ("wi-stage-costs", "verification", "wi-stage-costs"):
        assert run_script.dispatch(argparse.Namespace(script_name=name, script_args=[])) == 0
    # 同じプロセスで2回目を呼んでも累積しない。  pyfltr: allow-comment
    assert calls == [background_priority.NICENESS]
