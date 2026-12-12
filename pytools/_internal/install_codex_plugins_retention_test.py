# pylint: disable=useless-import-alias  # pytestのfixtureを試験モジュールの名前空間へ登録するため。
"""install_codex_pluginsが旧versionを回収する試験。 pyfltr: allow-comment

期待値は「導入中・目標のversion、直近3導入版、
稼働中のCodexの起動より後に後継が導入されたversion、使用中で移動できないversionは残す」という規則から導く。
ただし目標より名前の文字列の順で後ろに並ぶversionは、Codexが目標より優先して選ぶため、使用中でなければ残さない。
導入時刻は各versionの`.codex-plugin/plugin.json`のmtimeとする。
"""

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from pytools._internal import claude_plugin_references, codex_plugin_cache, codex_processes, common, install_codex_plugins
from pytools._internal.install_codex_plugins_test_helpers import (
    _SESSION,
    _installed_state,
    _local_marketplace,
    _recording_success,
    _set_json_responses,
)
from pytools._internal.install_codex_plugins_test_helpers import _empty_unused_plugins as _empty_unused_plugins
from pytools._internal.install_codex_plugins_test_helpers import plugin_env_fixture as plugin_env_fixture

pytestmark = pytest.mark.usefixtures("own_process_tree")

_DAY = 86400


def _cache() -> Path:
    return install_codex_plugins.CODEX_HOME / "plugins/cache/ak110-dotfiles/agent-toolkit"


def _version(name: str, installed_days_ago: float) -> Path:
    root = _cache() / name
    (root / ".codex-plugin").mkdir(parents=True, exist_ok=True)
    manifest = root / ".codex-plugin/plugin.json"
    manifest.write_text(f'{{"name": "agent-toolkit", "version": "{name}"}}', encoding="utf-8")
    (root / "marker").write_text(name, encoding="utf-8")
    installed_at = time.time() - installed_days_ago * _DAY
    os.utime(manifest, (installed_at, installed_at))
    return root


def _run_without_update(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_json_responses(monkeypatch, [_local_marketplace(plugin_env), _installed_state()])
    monkeypatch.setattr(install_codex_plugins, "_command", _recording_success([]))
    install_codex_plugins.run()


def _remaining() -> set[str]:
    return {path.name for path in _cache().iterdir()}


def test_keeps_three_most_recent_installs(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(codex_processes, "codex_processes", lambda: ())
    _version("1.0.0", 6)

    _version("1.2.3", 5.5)
    _version("1.1.0", 5.25)

    leftover = _cache() / ".1.2.0-restore-abcd1234"
    leftover.mkdir()
    eight_days_ago = time.time() - 8 * _DAY
    os.utime(leftover, (eight_days_ago, eight_days_ago))

    _version("1.2.0", 5)

    _run_without_update(plugin_env, monkeypatch)

    assert _remaining() == {"1.2.3", "1.1.0", ".1.2.0-restore-abcd1234", "1.2.0"}
    assert (_cache() / "1.1.0/marker").read_text(encoding="utf-8") == "1.1.0"


def test_keeps_installed_version_while_updating_to_target(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(codex_processes, "codex_processes", lambda: ())
    _version("1.0.0", 40)
    _version("1.1.0", 35)
    _version("1.2.2", 38)
    _version("1.3.0", 20)
    _version("1.4.0", 15)
    current: dict[str, Any] = {"version": "1.2.2", "enabled": True}

    def command(args: list[str]) -> bool:
        if args[:2] == ["plugin", "add"]:
            current.update(version="1.2.3")
        return True

    monkeypatch.setattr(
        install_codex_plugins,
        "_codex_json",
        lambda args: _local_marketplace(plugin_env) if args[1] == "marketplace" else _installed_state(**current),
    )
    monkeypatch.setattr(install_codex_plugins, "_command", command)
    install_codex_plugins.run()

    assert current["version"] == "1.2.3"
    # 1.3.0と1.4.0は目標の1.2.3より名前の順で後ろに並び、残すとCodexが目標より優先して選ぶ。  # pyfltr: allow-comment
    assert _remaining() == {"1.2.2", "1.2.3"}


@pytest.mark.parametrize("running", [False, True], ids=["unused", "in-use"])
def test_removes_version_that_codex_selects_by_name_over_target(
    plugin_env: Path, monkeypatch: pytest.MonkeyPatch, running: bool
) -> None:
    """第4成分の桁が増えても、Codexは名前順で後ろのキャッシュを選ぶ。 pyfltr: allow-comment

    Codex 0.172.0は版ディレクトリの名前を文字列の順で比べて最大のものを使う（`2.326.0.9995`を`2.326.0.10035`より優先する）。
    使用中でない以前のキャッシュは削除して新しい導入先を選ばせ、使用中なら残して延期を伝える。
    """
    target = "2.326.0.10035"
    (plugin_env / "agent-toolkit-codex/.codex-plugin/plugin.json").write_text(
        json.dumps({"name": "agent-toolkit", "version": target}), encoding="utf-8"
    )
    monkeypatch.setattr(codex_processes, "codex_processes", lambda: (_SESSION,) if running else ())
    _version("2.326.0.9995", 1)

    def selected() -> str:
        return max(path.name for path in _cache().iterdir() if codex_plugin_cache.valid_version_name(path.name))

    def codex_json(args: list[str]) -> dict[str, Any]:
        return _local_marketplace(plugin_env) if args[1] == "marketplace" else _installed_state(version=selected())

    def run(args: list[str], *, env_overrides: dict[str, str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert (_cache() / "2.326.0.9995/marker").read_text(encoding="utf-8") == "2.326.0.9995"
        if args[1:3] == ["plugin", "add"]:
            home = Path(env_overrides["CODEX_HOME"])
            cache = home / "plugins/cache/ak110-dotfiles/agent-toolkit"
            assert cache != _cache()
            (cache / target / "agent_toolkit").mkdir(parents=True)
            (cache / target / "agent_toolkit/hook.py").write_text("hook", encoding="utf-8")
            assert not (_cache() / target).exists()
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(install_codex_plugins, "_codex_json", codex_json)
    monkeypatch.setattr(install_codex_plugins, "_command", lambda args: False)
    monkeypatch.setattr(common, "run_subprocess", run)
    monkeypatch.setattr(install_codex_plugins, "_hooks_list", lambda **_kwargs: {"data": []})

    outcome = install_codex_plugins.run()

    assert outcome.deferred is running
    assert ("2.326.0.9995" in _remaining()) is running
    assert selected() == ("2.326.0.9995" if running else target)
    deferral = [notice for notice in outcome.notices if "2.326.0.9995" in notice.message]
    assert len(deferral) == (1 if running else 0)
    assert "/hooks" not in [notice.command for notice in outcome.notices]


@pytest.mark.parametrize(
    ("processes", "expected"),
    [
        # 25日前に起動したCodexは、その後に現行でなくなった1.1.0を使い得る。
        # 更新ループはplugin実体を使わないため、起動時刻が古くても保持の根拠にしない。
        pytest.param(
            (("session", 25), ("update-loop", 60)),
            {"1.1.0", "1.2.0", "1.2.1", "1.2.3"},
            id="session-started-before-retirement",
        ),
        # 最も早く起動したCodex（管理daemonを含む）を基準にする。
        pytest.param(
            (("session", 1), ("managed-daemon", 35)), {"1.0.0", "1.1.0", "1.2.0", "1.2.1", "1.2.3"}, id="earliest-start"
        ),
        # 起動時刻を取得できないCodexは、全versionを使い得るものとして扱う。
        pytest.param((("session", None),), {"1.0.0", "1.1.0", "1.2.0", "1.2.1", "1.2.3"}, id="unknown-start"),
    ],
)
def test_keeps_versions_that_running_codex_may_use(
    plugin_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    processes: tuple[tuple[codex_processes.CodexRole, float | None], ...],
    expected: set[str],
) -> None:
    """稼働中のCodexの起動より後に後継が導入された版は、期間を過ぎても残す。"""
    now = time.time()
    running = tuple(
        codex_processes.CodexProcess(
            4242 + index, "codex", role, started_at=None if days_ago is None else now - days_ago * _DAY
        )
        for index, (role, days_ago) in enumerate(processes)
    )
    monkeypatch.setattr(codex_processes, "codex_processes", lambda: running)
    for name, installed_days_ago in (("1.0.0", 40), ("1.1.0", 30), ("1.2.0", 20), ("1.2.1", 10)):
        _version(name, installed_days_ago)

    _run_without_update(plugin_env, monkeypatch)

    assert _remaining() == expected


def test_keeps_old_version_while_a_process_refers_to_it(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(codex_processes, "codex_processes", lambda: ())
    old = _version("1.0.0", 6)
    for name, installed_days_ago in (("1.1.0", 5), ("1.2.0", 4), ("1.2.3", 3)):
        _version(name, installed_days_ago)
    process = claude_plugin_references.ReferencingProcess(42, "python", False, (str(old / "script.py"),), True)
    monkeypatch.setattr(claude_plugin_references, "scan", lambda: (process,))

    _run_without_update(plugin_env, monkeypatch)
    assert old.is_dir()

    monkeypatch.setattr(claude_plugin_references, "scan", lambda: ())
    _run_without_update(plugin_env, monkeypatch)
    assert _remaining() == {"1.1.0", "1.2.0", "1.2.3"}


def test_keeps_version_in_use_and_finishes_interrupted_removal(plugin_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(codex_processes, "codex_processes", lambda: ())
    locked = _version("1.0.0", 40)
    _version("1.1.0", 30)
    _version("1.2.0", 20)
    _version("1.2.1", 10)
    original_rename = Path.rename
    original_rmtree = shutil.rmtree

    def rename(self: Path, target: Path) -> Path:
        if self == locked:
            raise PermissionError("in use")
        return original_rename(self, target)

    def rmtree(path: Any, ignore_errors: bool = False) -> None:
        if Path(path).name == "1.1.0~removing":
            raise PermissionError("injected removal failure")
        original_rmtree(path, ignore_errors=ignore_errors)

    monkeypatch.setattr(Path, "rename", rename)
    monkeypatch.setattr(install_codex_plugins.shutil, "rmtree", rmtree)
    _run_without_update(plugin_env, monkeypatch)

    assert _remaining() == {"1.0.0", "1.1.0~removing", "1.2.0", "1.2.1", "1.2.3"}
    assert (locked / "marker").read_text(encoding="utf-8") == "1.0.0"

    monkeypatch.setattr(install_codex_plugins.shutil, "rmtree", original_rmtree)
    _run_without_update(plugin_env, monkeypatch)

    assert _remaining() == {"1.0.0", "1.2.0", "1.2.1", "1.2.3"}


__all__ = ["plugin_env_fixture"]


@pytest.mark.parametrize("failure", ["marketplace", "add", "missing", "success"])
def test_update_keeps_live_hook_available(
    plugin_env: Path, monkeypatch: pytest.MonkeyPatch, failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    previous = _version("1.2.3", 1) / "agent_toolkit/hook.py"
    previous.write_text("old", encoding="utf-8")
    target = _cache() / "1.2.4"
    homes = []

    def run(args: list[str], *, env_overrides: dict[str, str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        home = Path(env_overrides["CODEX_HOME"])
        homes.append(home)
        assert previous.read_text(encoding="utf-8") == "old"
        assert not target.exists()
        if args[2] == "add" and failure != "missing":
            hook = home / "plugins/cache/ak110-dotfiles/agent-toolkit/1.2.4/agent_toolkit/hook.py"
            hook.parent.mkdir(parents=True)
            hook.write_text("new", encoding="utf-8")
        return subprocess.CompletedProcess(args, int(failure == args[2]))

    monkeypatch.setattr(common, "run_subprocess", run)
    monkeypatch.setattr(install_codex_plugins, "_codex_json", lambda _args: _installed_state(version="1.2.4"))
    monkeypatch.setattr(install_codex_plugins, "_hooks_list", lambda **_kwargs: {"data": []})
    sync = install_codex_plugins._sync_local_plugin  # pylint: disable=protected-access
    args = (plugin_env, "ak110-dotfiles", "agent-toolkit", "1.2.4", {"version": "1.2.3", "enabled": True})
    if failure == "success":
        assert sync(*args, []) == (True, False)
        assert (target / "agent_toolkit/hook.py").read_text(encoding="utf-8") == "new"
    else:
        with caplog.at_level("INFO"), pytest.raises(RuntimeError) as raised:
            sync(*args, [])
        if failure != "missing":
            operation = "plugin marketplace add" if failure == "marketplace" else "plugin add"
            assert f"{operation}を含む" in str(raised.value)
            assert operation in caplog.text
        assert not target.exists()
    assert homes and not any(home.exists() for home in homes)
    assert previous.read_text(encoding="utf-8") == "old"
