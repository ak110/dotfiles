import contextlib
import json
import ntpath
import os
import pathlib
import shutil
import subprocess
import time
import types
import typing
from collections.abc import Callable, Sequence
from pathlib import Path

import psutil
import pytest
from agent_toolkit._testing import isolation

from pytools._internal import claude_common as _claude_common
from pytools._internal import claude_marketplace as _claude_marketplace
from pytools._internal import claude_plugin_references as _claude_plugin_references
from pytools._internal import common as _common
from pytools._internal import install_claude_plugins as _install_claude_plugins
from pytools._internal import setup_cli_common as _setup_cli_common
from pytools._internal import sync_report as _sync_report
from pytools._internal.update_claude_settings import update_claude_settings

FakeRunFunc = Callable[..., subprocess.CompletedProcess[str] | None]


class _FakeResult:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def command_matches(cmd: list[str], expected: list[str]) -> bool:
    if len(cmd) < len(expected) or not cmd or not expected:
        return False
    return Path(cmd[0]).stem == expected[0] and cmd[1 : len(expected)] == expected[1:]


@pytest.fixture(name="resolve_claude", autouse=True)
def _resolve_claude(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_common, "resolve_executable", lambda name, **_kwargs: pathlib.Path(name))


@pytest.fixture(name="dotfiles_root", autouse=True)
def _dotfiles_root(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> pathlib.Path:
    """`.claude-plugin/marketplace.json`だけを持つ一時のrootを作り、dotfilesのrootとして返させる。

    開発機の作業ツリーにはGit管理外の`.local-plugin-marketplace`があり、実リポジトリをrootにすると登録先が変わる。
    pyfltr: allow-comment
    """
    root = tmp_path / "dotfiles"
    source = Path(__file__).resolve().parents[2] / ".claude-plugin" / "marketplace.json"
    (root / ".claude-plugin").mkdir(parents=True)
    shutil.copyfile(source, root / ".claude-plugin" / "marketplace.json")
    monkeypatch.setattr(_common, "find_dotfiles_root", lambda: root)
    return root


@pytest.fixture(name="marketplace_paths")
def _marketplace_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    known = tmp_path / "known_marketplaces.json"
    settings = tmp_path / "settings.json"
    monkeypatch.setattr(_claude_marketplace, "_KNOWN_MARKETPLACES_PATH", known)
    monkeypatch.setattr(_claude_marketplace, "_SETTINGS_JSON_PATH", settings)
    return known, settings


def _plugin_list_json(*entries: dict[str, object]) -> str:
    """テスト用の `claude plugin list --json` 出力を組み立てる。"""
    return json.dumps(list(entries), ensure_ascii=False)


def make_fresh_install_fake(calls: list[list[str]], *, version: str = "") -> typing.Callable[..., _FakeResult]:
    """未インストール環境からの新規導入を模した `claude` CLI フェイクを返す。

    `plugin list`は成功した`plugin install`を後続呼び出しへ反映し、`marketplace list`は空リスト、
    `marketplace add`/`plugin install`は成功する。それ以外のコマンドは失敗を返す。
    `version`は導入後の`plugin list`が示すバージョンで、導入後の確認まで行うテストでは目標のバージョンを渡す。
    install_claude_plugins 系テストの新規導入シナリオで共用する。
    """
    installed_plugin_ids: set[str] = set()

    def fake_run(cmd: list[str], **_kwargs: object) -> _FakeResult:
        calls.append(cmd)
        if command_matches(cmd, ["claude", "plugin", "list"]):
            entries: list[dict[str, object]] = [
                {"id": plugin_id, "scope": "user", "version": version} for plugin_id in sorted(installed_plugin_ids)
            ]
            return _FakeResult(returncode=0, stdout=_plugin_list_json(*entries))
        if command_matches(cmd, ["claude", "plugin", "marketplace", "list"]):
            return _FakeResult(returncode=0, stdout="[]")
        if command_matches(cmd, ["claude", "plugin", "marketplace", "add"]):
            return _FakeResult(returncode=0)
        if command_matches(cmd, ["claude", "plugin", "install"]):
            installed_plugin_ids.add(cmd[3])
            return _FakeResult(returncode=0)
        return _FakeResult(returncode=1)

    return fake_run


def make_installed_two_plugin_fake(
    calls: list[list[str]],
    extra: typing.Callable[[list[str]], _FakeResult | None] | None = None,
    *,
    default_returncode: int = 0,
    default_stderr: str = "",
) -> typing.Callable[..., _FakeResult]:
    """agent-toolkit / sample-plugin が scope=user で導入済みの `claude` CLI フェイクを返す。

    `plugin list`/`marketplace list`の共通応答を担い、それ以外のコマンドは`extra`へ委譲する。
    `extra`が`None`または`None`を返した場合は`default_returncode`/`default_stderr`の`_FakeResult`で応答する。
    """

    def fake_run(cmd: list[str], **_kwargs: object) -> _FakeResult:
        calls.append(cmd)
        if command_matches(cmd, ["claude", "plugin", "list"]):
            return _FakeResult(
                returncode=0,
                stdout=_plugin_list_json(
                    {"id": "agent-toolkit@ak110-dotfiles", "version": "0.2.0", "scope": "user"},
                    {"id": "sample-plugin@ak110-dotfiles", "version": "1.0.0", "scope": "user"},
                ),
            )
        if command_matches(cmd, ["claude", "plugin", "marketplace", "list"]):
            return _FakeResult(
                returncode=0,
                stdout=json.dumps([{"name": _claude_common.MARKETPLACE_NAME}], ensure_ascii=False),
            )
        if extra is not None:
            result = extra(cmd)
            if result is not None:
                return result
        return _FakeResult(returncode=default_returncode, stderr=default_stderr)

    return fake_run


def plugin_management_response(cmd: list[str], successful: tuple[tuple[str, ...], ...]) -> _FakeResult:
    if command_matches(cmd, ["claude", "plugin", "marketplace", "list"]):
        return _FakeResult(stdout=json.dumps([{"name": _claude_common.MARKETPLACE_NAME}], ensure_ascii=False))
    if any(command_matches(cmd, ["claude", "plugin", *suffix]) for suffix in successful):
        return _FakeResult()
    return _FakeResult(returncode=1)


def assert_scope_user_install_calls(calls: list[list[str]]) -> None:
    assert any(
        command_matches(
            command,
            ["claude", "plugin", "install", "agent-toolkit@ak110-dotfiles", "--scope=user", "-y"],
        )
        for command in calls
    )
    assert any(
        command_matches(
            command,
            ["claude", "plugin", "install", "sample-plugin@ak110-dotfiles", "--scope=user", "-y"],
        )
        for command in calls
    )


def write_known_entry(path: pathlib.Path, entry: dict[str, object]) -> None:
    """known_marketplaces.json に対象 marketplace のエントリを保存する。"""
    path.write_text(
        json.dumps({_claude_common.MARKETPLACE_NAME: entry}, ensure_ascii=False),
        encoding="utf-8",
    )


def write_settings_entry(path: pathlib.Path, entry: dict[str, object]) -> None:
    """settings.json.extraKnownMarketplaces に対象 marketplace のエントリを保存する。"""
    path.write_text(
        json.dumps({"extraKnownMarketplaces": {_claude_common.MARKETPLACE_NAME: entry}}, ensure_ascii=False),
        encoding="utf-8",
    )


def ok_result(stdout: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], returncode=returncode, stdout=stdout, stderr="")


def make_static_fake(
    calls: list[list[str]],
    response: subprocess.CompletedProcess[str] | None = None,
) -> FakeRunFunc:
    fixed = response if response is not None else ok_result()

    def fake(
        cmd: list[str],
        *,
        timeout: float | None = None,
        cwd: pathlib.Path | None = None,
        tag: str | None = None,
        **kwargs: typing.Any,
    ) -> subprocess.CompletedProcess[str] | None:
        del timeout, cwd, tag, kwargs
        calls.append(list(cmd))
        return fixed

    return fake


def make_branching_fake(
    calls: list[list[str]],
    create_result: subprocess.CompletedProcess[str],
    read_result: subprocess.CompletedProcess[str],
) -> FakeRunFunc:

    def fake(
        cmd: list[str],
        *,
        timeout: float | None = None,
        cwd: pathlib.Path | None = None,
        tag: str | None = None,
        **kwargs: typing.Any,
    ) -> subprocess.CompletedProcess[str] | None:
        del timeout, cwd, tag, kwargs
        calls.append(list(cmd))
        script = " ".join(cmd)
        return create_result if "Save()" in script else read_result

    return fake


def run_update_claude_settings(tmp_path: Path, managed: dict, existing: dict | None = None) -> dict:
    """update_claude_settings でマージしてターゲット結果を返す（テストヘルパー）。

    削除対象引数を空タプルで明示し、実装定数からのテスト隔離を行う。
    """
    managed_path = tmp_path / "managed.json"
    managed_path.write_text(json.dumps(managed, ensure_ascii=False), encoding="utf-8")
    target_path = tmp_path / "target.json"
    if existing is not None:
        target_path.write_text(json.dumps(existing, ensure_ascii=False), encoding="utf-8")
    update_claude_settings(
        managed_path,
        target_path,
        removed_hook_substrings=(),
        removed_env_keys=(),
        removed_list_item_substrings=(),
    )
    return json.loads(target_path.read_text(encoding="utf-8"))


def patch_windows_processes(monkeypatch: pytest.MonkeyPatch, processes: Sequence[object]) -> None:
    """Windowsの列挙と、列挙したPIDからのProcess構築を、同じ偽のプロセス集合へ差し替える。"""
    monkeypatch.setattr(_setup_cli_common.sys, "platform", "win32")
    monkeypatch.setattr(
        _setup_cli_common.psutil, "process_iter", lambda: [types.SimpleNamespace(pid=pid) for pid in range(len(processes))]
    )
    monkeypatch.setattr(_setup_cli_common.psutil, "Process", lambda pid: processes[pid])


def windows_process(exe: str, *arguments: str, denied: Sequence[str] = ()) -> types.SimpleNamespace:
    """Windowsのpsutilが返す形の実行名・実行ファイル・command lineを持つプロセスを作る。

    `denied`に挙げた属性は、権限のないプロセスと同じく`psutil.AccessDenied`を送出する。
    """

    def reader(key: str, value: object) -> Callable[[], object]:
        def read() -> object:
            if key in denied:
                raise psutil.AccessDenied()
            return value

        return read

    values = {"name": ntpath.basename(exe), "exe": exe, "cmdline": [exe, *arguments]}
    return types.SimpleNamespace(**{key: reader(key, value) for key, value in values.items()})


_NPM_CMD_SHIM_FORMS = Path(_setup_cli_common.__file__).with_name("npm_cmd_shim_forms.json")


def npm_cmd_shim_kinds() -> list[tuple[str, str]]:
    data = json.loads(_NPM_CMD_SHIM_FORMS.read_text(encoding="utf-8"))
    return [(version, program) for version in data["cmd_shim_versions"] for program in data["programs"]]


def npm_windows_shims(target: str, *, version: str = "8.0.0", program: str = "node") -> dict[str, str]:
    """Windowsのグローバル導入でcmd-shimの`version`がprefix直下に生成する起動スクリプトを、拡張子ごとに返す。

    `target`はprefixから見たbinの実体の相対パス（`/`区切り）、`program`は実体の先頭行の種類である
    （`node`は`#!/usr/bin/env node`、`direct`はshebangなし）。
    本文は、`scripts/gen_npm_cmd_shim_forms.py`が各バージョンの配布物に生成させたデータ（`npm_cmd_shim_forms.json`）から作る。
    入力の既定はnpm 11.20.0が同梱する8.0.0である。
    """
    data = json.loads(_NPM_CMD_SHIM_FORMS.read_text(encoding="utf-8"))
    shims = {
        form["suffix"]: target.replace("/", form["separator"]).join(form["parts"])
        for form in data["forms"]
        if version in form["versions"] and program in form["programs"]
    }
    assert shims, f"cmd-shim {version}（{program}）の形がデータに無い"
    return shims


class FakeEnvironmentRegistry:
    """`winutils`のレジストリ読み書きを置き換える、ユーザー側とシステム側の環境変数の記憶域。

    `install`で`winutils`の関数を差し替え、`writes`で書き込みの記録を観測する。
    """

    REG_SZ = 1
    REG_EXPAND_SZ = 2

    def __init__(self, *, user_path: str = "", system_path: str = "", user_path_type: int = REG_EXPAND_SZ) -> None:
        self.user: dict[str, tuple[str, int]] = {"Path": (user_path, user_path_type)} if user_path else {}
        self.system: dict[str, tuple[str, int]] = {"Path": (system_path, self.REG_EXPAND_SZ)}
        self.writes: list[tuple[str, str, int]] = []

    def install(self, monkeypatch: typing.Any) -> None:
        from pytools._internal import winutils  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

        monkeypatch.setattr(winutils, "import_winreg", lambda: self)
        monkeypatch.setattr(winutils, "read_user_env_var", self.read_user)
        monkeypatch.setattr(winutils, "read_system_env_var", self.read_system)
        monkeypatch.setattr(winutils, "write_user_env_var", self.write_user)
        monkeypatch.setattr(winutils, "broadcast_environment_change", lambda: None)

    def read_user(self, name: str) -> tuple[str | None, int]:
        return self.user.get(name, (None, self.REG_SZ))

    def read_system(self, name: str) -> tuple[str | None, int]:
        return self.system.get(name, (None, self.REG_SZ))

    def write_user(self, name: str, value: str, reg_type: int) -> None:
        self.user[name] = (value, reg_type)
        self.writes.append((name, value, reg_type))

    def user_path(self) -> str:
        return self.user.get("Path", ("", self.REG_SZ))[0]


class ResidentProcesses:
    """指定した実行名の常駐プロセスを起動し、psutilによるプロセス走査の結果をこれらのプロセスだけに限る。

    走査は実プロセスの情報（実行名、command line、作業ディレクトリ、環境変数、起動時刻）を経由する。
    開発機で動く他のClaude CodeやCodexを判定へ混ぜないため、走査結果を起動したpidに限定する。
    実行名は`sleep`へのsymlinkの名前で与えるため、Linuxでだけ使う。
    """

    def __init__(self, tmp_path: Path, monkeypatch: typing.Any) -> None:
        sleep = shutil.which("sleep")
        assert sleep is not None, "sleepコマンドが無い"
        self._sleep = sleep
        self._bin = tmp_path / "resident-bin"
        self._processes: list[subprocess.Popen[bytes]] = []
        self._resources = contextlib.ExitStack()
        real_process_iter = isolation.unrestricted_process_iter

        def own_processes(*args: typing.Any, **kwargs: typing.Any) -> list[typing.Any]:
            pids = {process.pid for process in self._processes if process.poll() is None}
            return [item for item in real_process_iter(*args, **kwargs) if item.pid in pids]

        monkeypatch.setattr(psutil, "process_iter", own_processes)

    def __enter__(self) -> typing.Self:
        return self

    def __exit__(self, *_error: object) -> None:
        self.stop_all()

    def start(self, name: str, *, cwd: Path | None = None, env: dict[str, str] | None = None) -> subprocess.Popen[bytes]:
        link = self._bin / name
        if not link.exists():
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(self._sleep)
        process = self._resources.enter_context(
            _common.process_scope([str(link), "600"], cwd=cwd, env=None if env is None else {**os.environ, **env})
        )
        self._processes.append(process)
        # Popen直後の子PIDでpytestの実体・引数が見えたため、execと環境の公開を確認してから走査へ渡す。
        deadline = time.monotonic() + 5
        while True:
            observed = psutil.Process(process.pid)
            if (
                observed.exe() == str(Path(self._sleep).resolve())
                and observed.cmdline() == [str(link), "600"]
                and all(observed.environ().get(key) == value for key, value in (env or {}).items())
            ):
                break
            assert process.poll() is None and time.monotonic() < deadline, "常駐プロセスの起動状態を観測できない"
            time.sleep(0.01)
        return process

    def stop(self, process: subprocess.Popen[bytes]) -> None:
        residual = _common.stop_process_tree(process)
        assert not residual, f"常駐プロセスを回収できない: {residual}"

    def stop_all(self) -> None:
        self._resources.close()


@pytest.fixture(name="fake_which_present")
def _fake_which_present(monkeypatch: pytest.MonkeyPatch) -> None:
    """Claude と uv の両方が存在する状態に見せかける。"""
    monkeypatch.setattr(_common, "resolve_executable", lambda name, **_kwargs: pathlib.Path(name))


@pytest.fixture(name="fake_target_info")
def _fake_target_info(monkeypatch: pytest.MonkeyPatch) -> None:
    """marketplace.json の読み込み結果を固定値に差し替える。

    テストを実際の marketplace.json の内容から切り離すため。
    対象プラグインは marketplace.json 由来で決まるため、
    複数プラグインが正しくループで処理されることを検証できるよう 2 件返す。
    """
    monkeypatch.setattr(
        _install_claude_plugins,
        "_read_target_info",
        lambda _root: ({"agent-toolkit": "0.2.0", "sample-plugin": "1.0.0"}, set()),
    )


@pytest.fixture(name="isolate_plugin_cleanup", autouse=True)
def _isolate_plugin_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_install_claude_plugins.external_web_guidance, "run", lambda _host, _listing=None: False)
    monkeypatch.setattr(_install_claude_plugins.external_pstack, "run", lambda _listing: False)
    monkeypatch.setattr(_install_claude_plugins, "_remove_unused_plugins", lambda _listing: False)
    monkeypatch.setattr(_install_claude_plugins.claude_common, "list_plugins", lambda: None)
    monkeypatch.setattr(_claude_plugin_references, "scan", lambda: ())


@pytest.fixture(name="disable_auto_managed_plugins")
def _disable_auto_managed_plugins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_install_claude_plugins, "_auto_disable_plugins", lambda _raw, _enabled: (0, 0))
    monkeypatch.setattr(_install_claude_plugins, "compute_recommended_commands", lambda _raw, _enabled: [])


def redirect_sync_report(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """同期結果の記録先を試験の一時領域へ向けて返す。  pyfltr: allow-comment

    記録先は収集時に定数へ確定するため、共通の隔離では試験ごとに分かれない。
    """
    report_path = tmp_path / "state" / "sync-report.json"
    monkeypatch.setattr(_sync_report, "REPORT_PATH", report_path)
    return report_path
