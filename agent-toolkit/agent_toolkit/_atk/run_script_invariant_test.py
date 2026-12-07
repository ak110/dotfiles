import argparse
import pathlib

import pytest

from agent_toolkit._atk import run_script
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


def test_only_registered_analysis_scripts_run_at_lower_priority(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """分析・計測のスクリプトだけを優先度を下げて動かし、検証を起動するスクリプトは下げない。  pyfltr: allow-comment"""
    assert set(run_script.SCRIPT_PATHS) >= run_script.BACKGROUND_SCRIPTS
    assert not {"verification", "verify-command"} & run_script.BACKGROUND_SCRIPTS
    script = tmp_path / "script.py"
    script.write_text("", encoding="utf-8")
    monkeypatch.setattr(run_script, "registered_script_path", lambda _name: script)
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
    assert calls == [run_script.BACKGROUND_NICENESS]
