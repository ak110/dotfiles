import json
import pathlib

import pytest
from agent_toolkit._testing.git_repository import commit_all, init_repository, run_git
from pyfltr_precommit import main as precommit_main
from verification_script_uses import required_script_tests

_REGISTRY = "agent-toolkit/agent_toolkit/_atk/run_script.py"
_PLUG = "agent-toolkit/agent_toolkit/"
_ENTRY = _PLUG + "entry.py"
_IMPL = _PLUG + "impl.py"
_REGISTRATIONS = """\
from pathlib import Path as P

SCRIPT_PATHS = {
    "delegation-prompt": P("agent_toolkit/entry.py"),
    "pick-wi-check": P("agent_toolkit/different_filename.py"),
}
"""
_ENTRY_SOURCE = """\
from agent_toolkit import facade as api

def main():
    return api.exported()
"""
_DISPATCH_TEST = """\
from argparse import Namespace as Arguments
from agent_toolkit._atk.run_script import dispatch as run

def test_script():
    assert run(Arguments(script_name="delegation-prompt", script_args=[])) == 0
"""
_IMPL_SOURCE = """\
MESSAGE = "INIT"

def build():
    return MESSAGE

def unrelated():
    return "other"
"""


def _snapshot(tmp_path: pathlib.Path, files: dict[str, str], changes: dict[str, str | None]) -> list[dict[str, str]]:
    init_repository(tmp_path, files=files)
    base = commit_all(tmp_path, "選定の基点")
    for name, text in changes.items():
        path = tmp_path / name
        if text is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
    return required_script_tests(tmp_path, sorted(tmp_path.rglob("*_test.py")), changes, base=base)


def test_selects_registered_script_and_direct_user_of_reexport(tmp_path: pathlib.Path) -> None:
    rows = _snapshot(
        tmp_path,
        {
            _REGISTRY: _REGISTRATIONS,
            _ENTRY: _ENTRY_SOURCE,
            _PLUG + "facade.py": 'from .middle import alias as exported, unused\n__all__ = ["exported", "unused"]',
            _PLUG + "middle.py": 'from .impl import build as alias, unrelated as unused\n__all__ = ("alias", "unused")',
            _IMPL: _IMPL_SOURCE,
            "dispatch_test.py": _DISPATCH_TEST,
            "alias_test.py": "from agent_toolkit.facade import exported as make\nmake()",
            "unused_test.py": "from agent_toolkit import facade as api\napi.unused()",
            "import_only_test.py": "from agent_toolkit.facade import exported\nREFERENCE = 'exported()'",
            "shadow_test.py": "from agent_toolkit import facade as api\ndef helper(api):\n    api.exported()",
            "dynamic_test.py": _DISPATCH_TEST.replace('script_name="delegation-prompt"', "script_name=select()"),
            "probe_test.py": _DISPATCH_TEST.replace('"delegation-prompt"', '"probe"'),
            "different_dispatch_test.py": (
                "from argparse import Namespace\ndispatch(Namespace(script_name='delegation-prompt'))"
            ),
            "other_script_test.py": _DISPATCH_TEST.replace('"delegation-prompt"', '"pick-wi-check"'),
            _PLUG + "different_filename.py": "",
        },
        {_IMPL: _IMPL_SOURCE.replace('"INIT"', '"CHANGED"')},
    )
    assert rows == [
        {"test": "alias_test.py", "reason": "static-reexport:agent_toolkit.facade.exported"},
        {"test": "dispatch_test.py", "reason": "registered-script:delegation-prompt"},
    ]


def test_uses_registered_target_name_not_command_spelling(tmp_path: pathlib.Path) -> None:
    rows = _snapshot(
        tmp_path,
        {
            _REGISTRY: _REGISTRATIONS,
            _ENTRY: "",
            _PLUG + "different_filename.py": "pass",
            "other_script_test.py": _DISPATCH_TEST.replace('"delegation-prompt"', '"pick-wi-check"'),
            "dispatch_test.py": _DISPATCH_TEST,
            "mention_test.py": 'MESSAGE = "pick-wi-check"',
        },
        {_PLUG + "different_filename.py": "print('更新')"},
    )
    assert rows == [{"test": "other_script_test.py", "reason": "registered-script:pick-wi-check"}]


def test_selects_local_namespace_when_the_command_stays_static(tmp_path: pathlib.Path) -> None:
    direct = _DISPATCH_TEST.replace(
        '    assert run(Arguments(script_name="delegation-prompt", script_args=[])) == 0',
        '    args = Arguments(script_name="delegation-prompt", script_args=[])\n'
        '    args.script_args = ["--help"]\n'
        "    assert run(args=args) == 0",
    )
    rows = _snapshot(
        tmp_path,
        {
            _REGISTRY: _REGISTRATIONS,
            _ENTRY: "",
            "local_test.py": direct,
            "rename_test.py": direct.replace("args.script_args", "args.script_name"),
            "dynamic_test.py": direct.replace('script_name="delegation-prompt"', "script_name=select()"),
            "rebind_test.py": direct.replace('args.script_args = ["--help"]', "args = choose()"),
            "escape_test.py": direct.replace('args.script_args = ["--help"]', "reset(args)"),
            "closure_test.py": direct.replace(
                'args.script_args = ["--help"]', "def change():\n        reset(args)\n    change()"
            ),
            "unused_test.py": direct.replace("run(args=args)", "ignore(args)"),
        },
        {_ENTRY: "print('更新')"},
    )
    assert rows == [{"test": "local_test.py", "reason": "registered-script:delegation-prompt"}]


def test_follows_static_dispatch_wrapper_bindings(tmp_path: pathlib.Path) -> None:
    wrapper = """\
from argparse import Namespace
from agent_toolkit._atk import run_script

def invoke(args, script="delegation-prompt"):
    return run_script.dispatch(Namespace(script_name=script, script_args=args))
"""
    cases = {
        "default": "def test_call():\n    invoke([])",
        "positional": "def test_call():\n    invoke([], 'delegation-prompt')",
        "keyword": "def test_call():\n    invoke([], script='delegation-prompt')",
        "different": "def test_call():\n    invoke([], 'pick-wi-check')",
        "unknown": "def test_call():\n    invoke([], query())",
        "unused": "def test_call():\n    return 'delegation-prompt'",
        "unpacked": "def test_call():\n    invoke([], **params())",
        "shadowed": "def test_call(invoke):\n    invoke([])",
        "rebound": "invoke = other\ndef test_call():\n    invoke([])",
    }
    rows = _snapshot(
        tmp_path,
        {
            _REGISTRY: _REGISTRATIONS,
            _ENTRY: "",
            **{f"{name}_test.py": wrapper + body for name, body in cases.items()},
            "modified_test.py": wrapper.replace("    return", '    script = "pick-wi-check"\n    return') + cases["default"],
            "nonlocal_test.py": wrapper.replace(
                "    return",
                '    def change():\n        nonlocal script\n        script = "pick-wi-check"\n    change()\n    return',
            )
            + cases["default"],
            "later_definition_test.py": cases["default"] + "\n" + wrapper,
            "replaced_globally_test.py": wrapper
            + "def replace():\n    global invoke\n    invoke = lambda _: None\nreplace()\n"
            + cases["default"],
            "local_namespace_test.py": wrapper.replace(
                "    return run_script.dispatch(Namespace(script_name=script, script_args=args))",
                "    namespace = Namespace(script_name=script, script_args=args)\n    return run_script.dispatch(namespace)",
            )
            + cases["default"],
        },
        {_ENTRY: "print('更新')"},
    )
    assert rows == [
        {"test": f"{name}_test.py", "reason": "registered-script:delegation-prompt"}
        for name in ("default", "keyword", "later_definition", "local_namespace", "positional")
    ]


def test_follows_registered_cli_through_wrappers(tmp_path: pathlib.Path) -> None:
    cli = """\
from agent_toolkit import atk

def invoke(arguments):
    return atk.main(["run-script", *arguments])

def test_cli():
    invoke(["delegation-prompt", "--", "--help"])
"""
    process = """\
import pathlib
import subprocess
import sys

def invoke(name):
    return subprocess.run([sys.executable, str(pathlib.Path(__file__).parents[1] / "atk.py"), "run-script", name, "--"])

def test_subprocess():
    invoke("delegation-prompt")
"""
    process_path = f"{_PLUG}_common/"
    rows = _snapshot(
        tmp_path,
        {
            _REGISTRY: _REGISTRATIONS,
            _ENTRY: "",
            "cli_test.py": cli,
            "unknown_prefix_test.py": cli.replace('["delegation-prompt",', '[*choose(), "delegation-prompt",'),
            "mutated_test.py": cli.replace("    return", '    arguments[0] = "pick-wi-check"\n    return'),
            "not_atk_test.py": cli.replace("from agent_toolkit import atk", "import unrelated as atk"),
            "other_path_test.py": process,
            process_path + "subprocess_test.py": process,
            process_path + "shell_test.py": process.replace('name, "--"])', 'name, "--"], shell=True)'),
        },
        {_ENTRY: "print('更新')"},
    )
    assert rows == [
        {"test": name, "reason": "registered-script:delegation-prompt"}
        for name in (process_path + "subprocess_test.py", "cli_test.py")
    ]


def test_selects_remapped_command_without_script_edits(tmp_path: pathlib.Path) -> None:
    rows = _snapshot(
        tmp_path,
        {
            _REGISTRY: _REGISTRATIONS,
            _ENTRY: "",
            _PLUG + "different_filename.py": "",
            "other_script_test.py": _DISPATCH_TEST.replace('"delegation-prompt"', '"pick-wi-check"'),
            "dispatch_test.py": _DISPATCH_TEST,
        },
        {_REGISTRY: _REGISTRATIONS.replace("agent_toolkit/entry.py", "agent_toolkit/different_filename.py")},
    )
    assert rows == [{"test": "dispatch_test.py", "reason": "registered-script:delegation-prompt"}]


def test_follows_old_export_when_implementation_is_deleted(tmp_path: pathlib.Path) -> None:
    rows = _snapshot(
        tmp_path,
        {
            _REGISTRY: _REGISTRATIONS,
            _ENTRY: _ENTRY_SOURCE,
            _PLUG + "facade.py": 'from .impl import build as exported\n__all__ = ["exported"]',
            _IMPL: _IMPL_SOURCE,
            "dispatch_test.py": _DISPATCH_TEST,
        },
        {_IMPL: None},
    )
    assert rows == [{"test": "dispatch_test.py", "reason": "registered-script:delegation-prompt"}]


def test_ignores_conditional_import_without_static_export(tmp_path: pathlib.Path) -> None:
    rows = _snapshot(
        tmp_path,
        {
            _REGISTRY: _REGISTRATIONS,
            _ENTRY: _ENTRY_SOURCE,
            _PLUG + "facade.py": 'if enabled:\n    from .impl import build as exported\n__all__ = ["exported"]',
            _IMPL: _IMPL_SOURCE,
            "dispatch_test.py": _DISPATCH_TEST,
        },
        {_IMPL: _IMPL_SOURCE.replace('"INIT"', '"CHANGED"')},
    )
    assert not rows


def test_resolves_symbol_used_through_a_reexported_module(tmp_path: pathlib.Path) -> None:
    rows = _snapshot(
        tmp_path,
        {
            _PLUG + "facade.py": 'from . import impl as public_api\n__all__ = ["public_api"]',
            _IMPL: _IMPL_SOURCE,
            "through_module_test.py": "from agent_toolkit.facade import public_api as api\napi.build()",
            "unrelated_test.py": "from agent_toolkit.facade import public_api as api\napi.unrelated()",
        },
        {_IMPL: _IMPL_SOURCE.replace('"INIT"', '"CHANGED"')},
    )
    assert rows == [{"test": "through_module_test.py", "reason": "static-reexport:agent_toolkit.facade.public_api.build"}]


def test_changed_global_shadowed_by_exported_functions_parameter_is_not_used(tmp_path: pathlib.Path) -> None:
    source = "MESSAGE = 0\n\ndef build(MESSAGE=0):\n    return MESSAGE\n"
    rows = _snapshot(
        tmp_path,
        {
            _PLUG + "facade.py": 'from .impl import build as exported\n__all__ = ["exported"]',
            _IMPL: source,
            "direct_test.py": "from agent_toolkit.facade import exported\nexported()",
        },
        {_IMPL: source.replace("MESSAGE = 0", "MESSAGE = 1")},
    )
    assert not rows


def test_resolves_package_reexport_with_no_package_name_in_test(tmp_path: pathlib.Path) -> None:
    rows = _snapshot(
        tmp_path,
        {
            _PLUG + "__init__.py": 'from .impl import build as exported\n__all__ = ["exported"]',
            _IMPL: _IMPL_SOURCE,
            _PLUG + "relative_test.py": "from . import exported\nexported()",
        },
        {_IMPL: _IMPL_SOURCE.replace('"INIT"', '"CHANGED"')},
    )
    assert rows == [{"test": _PLUG + "relative_test.py", "reason": "static-reexport:agent_toolkit.exported"}]


def test_script_wrapper_is_required_from_explicit_source_and_integration_diff(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plugin = "agent-toolkit/"
    source = plugin + "entry.py"
    consumer = "wrapper_test.py"
    root = init_repository(
        tmp_path,
        files={
            source: "VALUE = 1\n",
            plugin + "agent_toolkit/_atk/run_script.py": (
                'from pathlib import Path\nSCRIPT_PATHS = {"example": Path("entry.py")}\n'
            ),
            consumer: (
                "import argparse\nfrom agent_toolkit._atk import run_script\n"
                "def run(script='example'):\n"
                "    return run_script.dispatch(argparse.Namespace(script_name=script))\n"
                "def test_run():\n    assert run() == 0\n"
            ),
        },
        commit_message="基点",
    )
    base = run_git(root, "rev-parse", "HEAD").stdout.strip()
    monkeypatch.chdir(root)
    expected = {"test": consumer, "reason": "registered-script:example"}
    assert precommit_main(["--consumer-tests", source]) == 0
    assert expected in json.loads(capsys.readouterr().out)["cross_contracts"]
    (root / source).write_text("VALUE = 2\n", encoding="utf-8")
    assert precommit_main(["--consumer-tests", "--against", base]) == 0
    assert expected in json.loads(capsys.readouterr().out)["cross_contracts"]
    argv = ["run", "--no-always-targets", "--commands=pytest", source]
    assert precommit_main(["--check-argv", json.dumps(argv), "--against", base]) == 1
    assert consumer in capsys.readouterr().err
