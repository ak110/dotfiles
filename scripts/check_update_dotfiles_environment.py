from __future__ import annotations

import importlib
import json
import os
import pathlib
import shutil
import typing
from collections.abc import Mapping, Sequence

from check_rejection import Check
from check_update_dotfiles_diagnostics import UpgradeCheckError

RegistryValues = dict[str, tuple[object, int]]
ProfileSnapshot = dict[pathlib.Path, frozenset[str] | None]


class UserEnvironmentRegistry(typing.Protocol):
    def read(self) -> RegistryValues: ...

    def write(self, name: str, value: object, kind: int) -> None: ...

    def delete(self, name: str) -> None: ...


def _import_winreg() -> typing.Any:
    return importlib.import_module("winreg")


class WindowsUserEnvironment:
    r"""`HKCU\Environment`を標準ライブラリ`winreg`で読み書きする。
    Windowsのユーザー環境変数はこのキーへ保存され、環境変数を付け替えても書込先は変わらない。
    pyfltr: allow-comment(外部制約)
    """

    _KEY = "Environment"

    def read(self) -> RegistryValues:
        winreg = _import_winreg()
        values: RegistryValues = {}
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self._KEY, 0, winreg.KEY_READ) as key:
            index = 0
            while True:
                try:
                    name, value, kind = winreg.EnumValue(key, index)
                except OSError:
                    break
                values[name] = (value, kind)
                index += 1
        return values

    def write(self, name: str, value: object, kind: int) -> None:
        winreg = _import_winreg()
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self._KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, name, 0, kind, value)

    def delete(self, name: str) -> None:
        winreg = _import_winreg()
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self._KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, name)


def _parent_mise_data_dirs(environ: Mapping[str, str], platform_name: str) -> list[pathlib.Path]:
    if mise_data_dir := environ.get("MISE_DATA_DIR"):
        dirs = [pathlib.Path(mise_data_dir)]
    elif xdg_data_home := environ.get("XDG_DATA_HOME"):
        dirs = [pathlib.Path(xdg_data_home) / "mise"]
    else:
        dirs = [_parent_home(environ, platform_name) / ".local" / "share" / "mise"]
    if platform_name == "windows" and (local_app_data := environ.get("LOCALAPPDATA")):
        dirs.append(pathlib.Path(local_app_data) / "mise")
    return dirs


def _without_mise_entries(path_value: str, mise_dirs: Sequence[pathlib.Path]) -> str:
    excluded = [
        os.path.normcase(os.path.abspath(directory / name)) for directory in mise_dirs for name in ("shims", "installs")
    ]

    def is_excluded(entry: str) -> bool:
        normalized = os.path.normcase(os.path.abspath(entry))
        return any(normalized == base or normalized.startswith(base + os.sep) for base in excluded)

    return os.pathsep.join(entry for entry in path_value.split(os.pathsep) if not (entry and is_excluded(entry)))


def _parent_home(environ: Mapping[str, str], platform_name: str) -> pathlib.Path:
    home_value = environ.get("USERPROFILE" if platform_name == "windows" else "HOME")
    return pathlib.Path(home_value) if home_value else pathlib.Path.home()


def _without_entries_under(path_value: str, base: pathlib.Path, kept: Sequence[pathlib.Path] = ()) -> str:
    excluded = os.path.normcase(os.path.abspath(base))
    kept_entries = {os.path.normcase(os.path.abspath(path)) for path in kept}

    def is_excluded(entry: str) -> bool:
        normalized = os.path.normcase(os.path.abspath(entry))
        if normalized in kept_entries:
            return False
        return normalized == excluded or normalized.startswith(excluded.rstrip(os.sep) + os.sep)

    return os.pathsep.join(entry for entry in path_value.split(os.pathsep) if not (entry and is_excluded(entry)))


_PREVIOUS_SKIP_UV_UPDATE = "AGENT_TOOLKIT_PROCESS_LOOP_SESSION"


def _parent_tool_settings(env: Mapping[str, str]) -> set[str]:
    return {
        name
        for name in env
        if name.startswith("AGENT_TOOLKIT_")
        or name in {"CLAUDE_CONFIG_DIR", "MISE_DATA_DIR", "MISE_CONFIG_DIR", "PNPM_HOME", "HERDR_INSTALL_DIR", "NVM_DIR"}
    }


def isolated_environment(
    home: pathlib.Path, uv_executable: pathlib.Path, platform_name: str, verification_root: pathlib.Path
) -> dict[str, str]:
    """親のmiseのshimやツールを子が名前で起動すると、shimと検証ホームの実行ファイルの間でexecが往復して止まらないため、子
    へ渡す`PATH`から親のmiseのデータディレクトリ配下を除く。 pyfltr: allow-comment(外部制約)
    """
    uv_name = "uv.exe" if platform_name == "windows" else "uv"
    uv_target = home / ".local" / "bin" / uv_name
    uv_target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(uv_executable, uv_target)

    uvx_name = "uvx.exe" if platform_name == "windows" else "uvx"
    if (uvx_source := uv_executable.with_name(uvx_name)).is_file():
        shutil.copy2(uvx_source, uv_target.parent / uvx_name)
    codex_home = home / ".codex"
    codex_home.mkdir(parents=True, exist_ok=True)
    # Windowsのインストーラーは可視binのディレクトリ全体をジャンクションへ置き換えるため、uvの共有binと分ける。
    # pyfltr: allow-comment(外部制約)
    codex_bin = home / ".local" / "share" / "codex" / "bin" if platform_name == "windows" else uv_target.parent
    env = os.environ.copy()
    mise_dirs = _parent_mise_data_dirs(env, platform_name)
    parent_home = _parent_home(env, platform_name)
    # 更新処理はWindowsでmise本体の導入にwingetを名前で起動する。wingetなどのアプリ実行エイリアスは実ホームの
    # `%LOCALAPPDATA%\Microsoft\WindowsApps`にあり、OSが管理する起動口でユーザーのツール配置ではないため、
    # 実ホーム配下を`PATH`から除く対象から外す。 pyfltr: allow-comment(外部制約)
    kept_path_entries = (
        [pathlib.Path(parent_local_app_data) / "Microsoft" / "WindowsApps"]
        if platform_name == "windows" and (parent_local_app_data := env.get("LOCALAPPDATA"))
        else []
    )

    for name in _parent_tool_settings(env) | {"NPM_CONFIG_PREFIX", "npm_config_prefix"}:
        env.pop(name, None)
    visible_bins = [str(codex_bin), str(uv_target.parent)]
    if platform_name == "windows":
        # 通常プロファイルのAppDataを継承すると、検証ホームの回収後も通常プロファイルに検証用の配置が残る。
        # pyfltr: allow-comment(判断の理由)
        local_app_data = home / "AppData" / "Local"
        roaming_app_data = home / "AppData" / "Roaming"
        local_app_data.mkdir(parents=True, exist_ok=True)
        roaming_app_data.mkdir(parents=True, exist_ok=True)
        env["LOCALAPPDATA"] = str(local_app_data)
        # platformdirsは通常、環境変数よりWindowsの既知フォルダーを優先する。 pyfltr: allow-comment(外部制約)
        env["WIN_PD_OVERRIDE_LOCAL_APPDATA"] = str(local_app_data)
        env["APPDATA"] = str(roaming_app_data)
        visible_bins.append(str(local_app_data / "Programs" / "Herdr" / "bin"))
        # Windowsのnpmは全体導入先の直下へランチャーを置く。
        # 親の導入先を外すと既定の`%APPDATA%\npm`（検証ホーム内）になるが、通常のユーザー環境と異なり`PATH`にないため、導
        # 入したツールを名前で起動できない。 pyfltr: allow-comment(外部制約)
        npm_prefix = roaming_app_data / "npm"
        env["NPM_CONFIG_PREFIX"] = str(npm_prefix)
        visible_bins.append(str(npm_prefix))
    else:
        # npmの全体導入先は、実ホーム配下のNode（nvmなど）を`PATH`から外すとシステムのNodeの`/usr`などになり、書き込め
        # ずに導入が失敗する。 pyfltr: allow-comment(外部制約)
        env["NPM_CONFIG_PREFIX"] = str(home / ".local")
    env.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "HERDR_HOME": str(home / ".herdr"),
            "XDG_BIN_HOME": str(uv_target.parent),
            "XDG_CACHE_HOME": str(home / ".cache"),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_DATA_HOME": str(home / ".local" / "share"),
            "XDG_STATE_HOME": str(home / ".local" / "state"),
            "UV_TOOL_BIN_DIR": str(uv_target.parent),
            "UV_TOOL_DIR": str(home / ".local" / "share" / "uv" / "tools"),
            "UV_CACHE_DIR": str(home / ".cache" / "uv"),
            "UV_PYTHON_BIN_DIR": str(uv_target.parent),
            "UV_PYTHON_INSTALL_DIR": str(home / ".local" / "share" / "uv" / "python"),
            "CODEX_HOME": str(codex_home),
            "CODEX_INSTALL_DIR": str(codex_bin),
            "UPDATE_DOTFILES_SKIP_UV_UPDATE": "1",
            # 更新元のランチャーが前の名前の印だけを読む間は、両方を渡す。 pyfltr: allow-comment(外部制約)
            _PREVIOUS_SKIP_UV_UPDATE: "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "PYTHONIOENCODING": "utf-8",
            # miseは作業ディレクトリの祖先から設定を探す。
            # 一時ディレクトリが実ホーム配下にあると、祖先の`~/.config/mise/config.toml`を未信頼のプロジェクト設定とし
            # て読み終了コード1になるため、探索を検証ルートで止める。 pyfltr: allow-comment(外部制約)
            "MISE_CEILING_PATHS": str(verification_root),
        }
    )
    parent_path = _without_mise_entries(env.get("PATH", ""), mise_dirs)
    # 検証自身が名前で起動するchezmoiは実ホームの`~/.local/bin`に導入されることが多いため、
    # 実ホーム配下を`PATH`から外す前に、uvと同じく検証ホームへ複製する。
    # 解決にmise配下を除いた`PATH`を使うのは、shimを複製すると検証ホームとの間でexecが往復するためである。
    # pyfltr: allow-comment(判断の理由)
    chezmoi = shutil.which("chezmoi", path=parent_path)
    if chezmoi is None:
        raise UpgradeCheckError(
            "chezmoiが見つからない（親のmise配下を除いた`PATH`で解決した）。"
            "chezmoiを導入し、`PATH`から起動できることを確かめて検証を再実行する。"
            "miseでだけ導入している場合は、chezmoiの実体があるディレクトリを`PATH`へ加えて再実行する。"
            "CIでは`.github/actions/install-chezmoi`の導入ステップが成功し、導入先が`PATH`にあることを確かめる。"
        )
    shutil.copy2(chezmoi, uv_target.parent / pathlib.Path(chezmoi).name)

    parent_path = _without_entries_under(parent_path, parent_home, kept_path_entries)
    env["PATH"] = os.pathsep.join((*dict.fromkeys(visible_bins), parent_path))
    return env


def profile_watch_dirs(profile_env: Mapping[str, str], platform_name: str) -> list[pathlib.Path]:
    home_value = profile_env.get("USERPROFILE" if platform_name == "windows" else "HOME")
    dirs: list[pathlib.Path] = []
    if home_value:
        home = pathlib.Path(home_value)
        dirs.extend((home, home / ".local" / "bin", home / ".local" / "share"))
    if platform_name == "windows":
        if local_app_data := profile_env.get("LOCALAPPDATA"):
            dirs.extend((pathlib.Path(local_app_data), pathlib.Path(local_app_data) / "Programs"))
        if app_data := profile_env.get("APPDATA"):
            dirs.append(pathlib.Path(app_data))
    return list(dict.fromkeys(dirs))


def snapshot_profile(dirs: Sequence[pathlib.Path]) -> ProfileSnapshot:
    """比較は項目名だけとし、既存ファイルの内容と更新時刻は比べない。
    検証の外の主体が既存ファイルを更新しても、検証の失敗として扱わないためである。
    pyfltr: allow-comment(判断の理由)
    """
    return {
        directory: frozenset(entry.name for entry in directory.iterdir()) if directory.is_dir() else None for directory in dirs
    }


def profile_changes(before: ProfileSnapshot, after: ProfileSnapshot) -> list[pathlib.Path]:
    changes: list[pathlib.Path] = []
    for directory, names_before in before.items():
        names_after = after.get(directory)
        if (names_before is None) != (names_after is None):
            changes.append(directory)
            continue
        changes.extend(directory / name for name in sorted((names_before or frozenset()) ^ (names_after or frozenset())))
    return changes


def restore_registry(registry: UserEnvironmentRegistry, saved: RegistryValues) -> list[str]:
    current = registry.read()
    restored: list[str] = []
    for name in sorted(current.keys() - saved.keys()):
        registry.delete(name)
        restored.append(name)
    for name, (value, kind) in sorted(saved.items()):
        if current.get(name) != (value, kind):
            registry.write(name, value, kind)
            restored.append(name)
    return sorted(restored)


def restore_and_compare(
    registry: UserEnvironmentRegistry | None,
    saved_registry: RegistryValues | None,
    watch_dirs: Sequence[pathlib.Path],
    profile_before: ProfileSnapshot,
) -> list[pathlib.Path]:
    if registry is not None and saved_registry is not None:
        for name in restore_registry(registry, saved_registry):
            print(f"検証前の値へ戻したユーザー環境変数: {name}")
    leaks: list[pathlib.Path] = []
    for path in profile_changes(profile_before, snapshot_profile(watch_dirs)):
        if path.name.casefold() == "crashdumps":
            _report_crash_dumps(path)
        else:
            leaks.append(path)
    return leaks


def _report_crash_dumps(directory: pathlib.Path) -> None:
    """検証中にクラッシュしたプロセスのダンプは、Windowsが通常プロファイルへ書く（`curl.exe`のダンプで観測）。
    更新が配置した項目ではないため、隔離の漏れとして扱わない。更新への影響は終了コードと警告の検査が判定する。
    pyfltr: allow-comment(外部制約)
    """
    try:
        names = sorted(item.name for item in directory.iterdir() if item.suffix.lower() == ".dmp")
    except OSError as error:
        print(f"検証中に増減したクラッシュのダンプの名前を取得できない: {error}")
    else:
        print(f"検証中にクラッシュしたプロセスのダンプ（合否には含めない）: {directory} {names}")


def leak_message(leaks: Sequence[pathlib.Path]) -> str:
    paths = "\n".join(f"  {path}" for path in leaks)
    return (
        "通常プロファイル側の次の項目が検証の前後で追加または削除された:\n"
        f"{paths}\n"
        "書込主体として次の2つを確認する。\n"
        "  (1) 検証が起動した処理: どの環境変数から書込先を決めたかを調べ、`isolated_environment`で検証ホームへ向ける。\n"
        "  (2) 検証と無関係なランナー側の常駐プロセスや予約タスク: 同じ実行者で動くため`isolated_environment`では解消しない。"
        "`.github/workflows/common-checks.yaml`の`update-dotfiles-upgrade-windows`などで、検証より前に発生源を止める。"
    )


def _upgrade_config_path(env: Mapping[str, str], platform_name: str) -> pathlib.Path:
    name = "WIN_PD_OVERRIDE_LOCAL_APPDATA" if platform_name == "windows" else "XDG_CONFIG_HOME"
    return pathlib.Path(env[name]) / "agent-toolkit" / "config.json"


def register_upgrade_checkout(checkout: pathlib.Path, env: Mapping[str, str], platform_name: str) -> None:
    config = _upgrade_config_path(env, platform_name)
    config.parent.mkdir(parents=True, exist_ok=True)
    settings = json.loads(config.read_text(encoding="utf-8")) if config.exists() else {}
    repositories = json.loads(settings.get("repositories", "{}"))
    repositories["github.com/ak110/dotfiles"] = {"path": str(checkout.resolve()), "edit": "allow"}
    settings["repositories"] = json.dumps(repositories)
    config.write_text(json.dumps(settings), encoding="utf-8")


def require_inside(root: pathlib.Path, label: str, value: str | pathlib.Path) -> pathlib.Path:
    path = pathlib.Path(value)
    if not path.is_absolute() or not (resolved := path.resolve()).is_relative_to(root):
        raise UpgradeCheckError(Check.DATA.explain(f"検証領域外の{label}: {path}。更新を起動しない。"))
    return resolved


def verify_upgrade_environment(root: pathlib.Path, env: Mapping[str, str], platform_name: str) -> pathlib.Path:
    foreign = _parent_tool_settings(env)
    if env.get(_PREVIOUS_SKIP_UV_UPDATE) == "1":
        foreign.discard(_PREVIOUS_SKIP_UV_UPDATE)
    if foreign:
        raise UpgradeCheckError(Check.DATA.explain(f"検証環境に親の設定が残っている: {', '.join(sorted(foreign))}"))
    names = ["HOME", "USERPROFILE", "XDG_CONFIG_HOME", "UV_PYTHON_INSTALL_DIR", "UV_CACHE_DIR", "UV_TOOL_BIN_DIR"]
    if platform_name == "windows":
        names.extend(("LOCALAPPDATA", "APPDATA", "WIN_PD_OVERRIDE_LOCAL_APPDATA"))
    for name in names:
        require_inside(root, name, env[name])
    return require_inside(root, "設定ファイル", _upgrade_config_path(env, platform_name))
