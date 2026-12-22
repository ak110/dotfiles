"""agent-toolkit/agent_toolkit/_common/inherited_venv.py のテスト。"""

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
    """`VIRTUAL_ENV`と対応する`PATH`要素だけを取り除く契約。"""

    @pytest.mark.parametrize("bin_dir_name", ["bin", "Scripts"])
    def test_removes_venv_bin_dir_for_each_platform_layout(self, bin_dir_name: str) -> None:
        """POSIXの`bin`とWindowsの`Scripts`のどちらの配置でも、対応する要素だけを取り除く。"""
        venv_root = "/tmp/launcher-venv"
        env = {
            "VIRTUAL_ENV": venv_root,
            "PATH": os.pathsep.join([f"{venv_root}/{bin_dir_name}", "/usr/local/bin", "", "/usr/bin"]),
        }
        _inherited_venv.strip_inherited_venv(env)
        assert "VIRTUAL_ENV" not in env
        assert env["PATH"] == os.pathsep.join(["/usr/local/bin", "", "/usr/bin"])

    def test_keeps_unrelated_entries_that_share_the_bin_dir_name(self) -> None:
        """除去対象は`VIRTUAL_ENV`から導いたパスに限り、同名ディレクトリを持つ他の要素は残す。"""
        venv_root = "/tmp/launcher-venv"
        env = {
            "VIRTUAL_ENV": venv_root,
            "PATH": os.pathsep.join([f"{venv_root}/bin", "/opt/other-venv/bin", "/usr/bin"]),
        }
        _inherited_venv.strip_inherited_venv(env)
        assert env["PATH"] == os.pathsep.join(["/opt/other-venv/bin", "/usr/bin"])

    def test_keeps_path_unchanged_without_virtual_env(self) -> None:
        """`VIRTUAL_ENV`が無い環境では`PATH`を変更しない。"""
        original = os.pathsep.join(["/usr/local/bin", "", "/usr/bin"])
        env: dict[str, str] = {"PATH": original}
        _inherited_venv.strip_inherited_venv(env)
        assert env["PATH"] == original

    def test_removes_virtual_env_without_path(self) -> None:
        """`PATH`が無い環境でも`VIRTUAL_ENV`は取り除き、`PATH`を新設しない。"""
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
    """記録の作成後に起動層が差し替えたPYTHONPATHも、共有依存環境と同じく呼出元の値へ戻す。

    管理サービスは共有依存環境を指す環境を記録した後に、PYTHONPATHを保持rootへ差し替えて起動する。
    差し替えが記録から漏れると、委譲先のBashへ共有依存環境とコード配置が残り、
    対象worktreeでの`uv run`が共有依存環境を書き換えた（2026-11-17の観測）。
    """
    caller = {"PATH": "/usr/bin", **({"PYTHONPATH": caller_pythonpath} if caller_pythonpath else {})}
    env = {**caller, "UV_PROJECT_ENVIRONMENT": "/shared/env", "PYTHONPATH": "/dotfiles/agent-toolkit"}
    _inherited_venv.record_launch_changes(env, caller)
    env["PYTHONPATH"] = "/managed-temp/plugin-root-copy/agent-toolkit"
    _inherited_venv.record_launch_value(env, "PYTHONPATH", caller.get("PYTHONPATH"))
    _inherited_venv.strip_inherited_venv(env)
    assert env == caller


def _pythonpath_assignments(function: ast.AST) -> list[ast.Assign]:
    return [
        node
        for node in ast.walk(function)
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant) and target.slice.value == "PYTHONPATH"
            for target in node.targets
        )
    ]


def _records_launch_value(function: ast.AST) -> bool:
    for node in ast.walk(function):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute | ast.Name):
            name = node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id
            if name == "record_launch_changes" or (
                name == "record_launch_value"
                and any(isinstance(argument, ast.Constant) and argument.value == "PYTHONPATH" for argument in node.args)
            ):
                return True
    return False


_NARROWING_ONLY = frozenset({"strip_distribution_pythonpath"})
"""要素を外すだけで起動のための値を足さないため、戻す記録が要らない関数。  pyfltr: allow-comment"""


def test_launch_pythonpath_assignments_record_caller_value() -> None:
    package = pathlib.Path(_inherited_venv.__file__).resolve().parents[1]
    violations: list[str] = []
    for path in sorted(package.rglob("*.py")):
        relative = path.relative_to(package)
        if path.name.endswith("_test.py") or relative.parts[0] == "_testing":
            continue
        text = path.read_text(encoding="utf-8")
        if '"PYTHONPATH"]' not in text:
            continue
        for function in ast.walk(ast.parse(text)):
            if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef) or function.name in _NARROWING_ONLY:
                continue
            if not _records_launch_value(function):
                violations.extend(f"{relative}:{node.lineno}" for node in _pythonpath_assignments(function))
    assert not violations, f"`inherited_venv.record_launch_value`なしで`PYTHONPATH`を設定している: {violations}"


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
