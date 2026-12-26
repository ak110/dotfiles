import ast
import json
import os
import pathlib

import pytest

from agent_toolkit._common import inherited_venv as _inherited_venv

pytestmark = pytest.mark.windows


@pytest.mark.parametrize("value", [None, "", "/project/.venv"])
def test_launch_restoration_preserves_caller_virtual_environment(value: str | None) -> None:
    caller = {key: value for key in ("PYTHONPATH", "UV_PROJECT_ENVIRONMENT", "VIRTUAL_ENV") if value is not None}
    caller["PATH"] = os.pathsep.join(["/project/.venv/bin", "", "/usr/bin"])
    launched = {**caller, "PYTHONPATH": "/distribution", "UV_PROJECT_ENVIRONMENT": "/shared", "PATH": "/runtime/bin"}
    launched.pop("VIRTUAL_ENV", None)
    _inherited_venv.record_launch_changes(launched, caller)
    _inherited_venv.restore_launch_environment(launched)
    assert launched == caller


def test_launch_restoration_keeps_later_edits_and_ignores_malformed_records() -> None:
    environment = {
        "PYTHONPATH": "/after-launch",
        "PATH": "unchanged",
        _inherited_venv.LAUNCH_RESTORE_KEY: json.dumps(
            {"PYTHONPATH": [None, "/distribution"], "PATH": [42, "unchanged"], "IGNORED": "invalid"}
        ),
    }
    _inherited_venv.restore_launch_environment(environment)
    assert environment == {"PYTHONPATH": "/after-launch", "PATH": "unchanged"}


class TestStripInheritedVenv:
    @pytest.mark.parametrize("bin_dir_name", ["bin", "Scripts"])
    def test_removes_venv_bin_dir_for_each_platform_layout(self, bin_dir_name: str) -> None:
        venv_root = "/tmp/launcher-venv"
        env = {
            "VIRTUAL_ENV": venv_root,
            "PATH": os.pathsep.join([f"{venv_root}/{bin_dir_name}", "/usr/local/bin", "", "/usr/bin"]),
        }
        _inherited_venv.strip_inherited_venv(env)
        assert "VIRTUAL_ENV" not in env
        assert env["PATH"] == os.pathsep.join(["/usr/local/bin", "", "/usr/bin"])

    def test_keeps_unrelated_entries_that_share_the_bin_dir_name(self) -> None:
        venv_root = "/tmp/launcher-venv"
        env = {
            "VIRTUAL_ENV": venv_root,
            "PATH": os.pathsep.join([f"{venv_root}/bin", "/opt/other-venv/bin", "/usr/bin"]),
        }
        _inherited_venv.strip_inherited_venv(env)
        assert env["PATH"] == os.pathsep.join(["/opt/other-venv/bin", "/usr/bin"])

    def test_keeps_path_unchanged_without_virtual_env(self) -> None:
        original = os.pathsep.join(["/usr/local/bin", "", "/usr/bin"])
        env: dict[str, str] = {"PATH": original}
        _inherited_venv.strip_inherited_venv(env)
        assert env["PATH"] == original

    def test_removes_virtual_env_without_path(self) -> None:
        env: dict[str, str] = {"VIRTUAL_ENV": "/tmp/launcher-venv"}
        _inherited_venv.strip_inherited_venv(env)
        assert not env

    @pytest.mark.parametrize("caller", [None, ""])
    def test_restores_added_key_to_absent_or_empty_caller_value(self, caller: str | None) -> None:
        env = {} if caller is None else {"FUTURE_KEY": caller}
        baseline = dict(env)
        env["FUTURE_KEY"] = "launch-value"
        _inherited_venv.record_launch_changes(env, baseline)
        _inherited_venv.strip_inherited_venv(env)
        assert env.get("FUTURE_KEY") == caller

    def test_keeps_value_changed_after_launch(self) -> None:
        env = {"FUTURE_KEY": "caller"}
        baseline = dict(env)
        env["FUTURE_KEY"] = "launch-value"
        _inherited_venv.record_launch_changes(env, baseline)
        env["FUTURE_KEY"] = "after-launch"
        _inherited_venv.strip_inherited_venv(env)
        assert env["FUTURE_KEY"] == "after-launch"

    @pytest.mark.parametrize("project_environment", ["/plugin/environment", "/user/environment"])
    def test_removes_only_the_plugin_project_override(self, project_environment: str) -> None:
        env = {
            "AGENT_TOOLKIT_RUNTIME_ENVIRONMENT": "/plugin/environment",
            "UV_PROJECT_ENVIRONMENT": project_environment,
            "PATH": "user-path",
        }
        _inherited_venv.strip_inherited_venv(env)
        assert "AGENT_TOOLKIT_RUNTIME_ENVIRONMENT" not in env
        assert env["PATH"] == "user-path"
        if project_environment == "/plugin/environment":
            assert "UV_PROJECT_ENVIRONMENT" not in env
        else:
            assert env["UV_PROJECT_ENVIRONMENT"] == project_environment


@pytest.mark.parametrize("caller_pythonpath", [None, "/caller/lib"])
def test_value_changed_after_recording_is_restored_for_children(caller_pythonpath):
    caller = {"PATH": "/usr/bin", **({"PYTHONPATH": caller_pythonpath} if caller_pythonpath else {})}
    env = {**caller, "UV_PROJECT_ENVIRONMENT": "/shared/env", "PYTHONPATH": "/dotfiles/agent-toolkit"}
    _inherited_venv.record_launch_changes(env, caller)
    _inherited_venv.strip_inherited_venv(env)
    assert env == caller


def _is_pythonpath(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Constant) and node.value == "PYTHONPATH"


def _pythonpath_writes(tree: ast.AST) -> list[int]:
    lines = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "strip_distribution_pythonpath":
            lines.extend(-line for line in _pythonpath_writes(ast.Module(node.body, [])))
        elif (
            (isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store) and _is_pythonpath(node.slice))
            or (isinstance(node, ast.Dict) and any(map(_is_pythonpath, node.keys)))
            or (
                isinstance(node, ast.Call)
                and (
                    any(keyword.arg == "PYTHONPATH" for keyword in node.keywords)
                    or isinstance(node.func, ast.Attribute)
                    and node.func.attr in {"setdefault", "__setitem__", "putenv"}
                    and bool(node.args)
                    and _is_pythonpath(node.args[0])
                )
            )
        ):
            lines.append(node.lineno)
    allowed = {-line for line in lines if line < 0}
    return [line for line in lines if line > 0 and line not in allowed]


@pytest.mark.parametrize(
    "source",
    [
        'env["PYTHONPATH"] = root',
        'env = {**env, "PYTHONPATH": root}',
        "env.update(PYTHONPATH=root)",
        'env.setdefault("PYTHONPATH", root)',
    ],
)
def test_pythonpath_write_is_detected(source: str) -> None:
    assert _pythonpath_writes(ast.parse(source)) == [1]


def test_product_code_never_passes_modules_through_pythonpath() -> None:
    package = pathlib.Path(_inherited_venv.__file__).resolve().parents[1]
    violations = [
        f"{path.relative_to(package)}:{line}"
        for path in sorted(package.rglob("*.py"))
        if not path.name.endswith("_test.py") and path.relative_to(package).parts[0] != "_testing"
        for line in _pythonpath_writes(ast.parse(path.read_text(encoding="utf-8")))
    ]
    assert not violations, f"`PYTHONPATH`は担当のシェルまで伝わる。`module_launch.command`で渡す: {violations}"


def test_strip_distribution_pythonpath_drops_only_foreign_agent_toolkit_roots(tmp_path: pathlib.Path) -> None:
    distribution = tmp_path / "dist"
    worktree = tmp_path / "worktree"
    release = worktree / ".local-plugin-marketplace" / "releases" / "0123" / "agent-toolkit"
    nested = worktree / ".claude" / "worktrees" / "lane" / "agent-toolkit"
    for root in (distribution, worktree / "agent-toolkit", release, nested):
        (root / "agent_toolkit").mkdir(parents=True)
        (root / "agent_toolkit" / "__init__.py").write_text("", encoding="utf-8")
    missing = tmp_path / "removed-copy"
    entries = [distribution, release, nested, missing, worktree / "agent-toolkit"]
    env = {"PYTHONPATH": os.pathsep.join(map(str, entries))}
    _inherited_venv.strip_distribution_pythonpath(env, keep_under=worktree)
    assert env["PYTHONPATH"] == os.pathsep.join([str(missing), str(worktree / "agent-toolkit")])
    _inherited_venv.strip_distribution_pythonpath(env)
    assert env["PYTHONPATH"] == str(missing)
    only = {"PYTHONPATH": str(distribution)}
    _inherited_venv.strip_distribution_pythonpath(only)
    assert "PYTHONPATH" not in only
