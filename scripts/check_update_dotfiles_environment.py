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
"""値の名前から、値と値型の組への対応。"""
ProfileSnapshot = dict[pathlib.Path, frozenset[str] | None]
"""監視ディレクトリから直下の項目名の集合への対応。ディレクトリが無い場合は`None`とする。"""


class UserEnvironmentRegistry(typing.Protocol):
    """ユーザー環境変数を保持するレジストリキーの読み書き。テストは偽の実装を渡す。"""

    def read(self) -> RegistryValues: ...

    def write(self, name: str, value: object, kind: int) -> None: ...

    def delete(self, name: str) -> None: ...


def _import_winreg() -> typing.Any:
    """`winreg`を`typing.Any`として読み込む。

    `winreg`はWindowsにだけ存在し、Linux上の型チェッカーが属性を解決できないため、`importlib`経由で読み込む。
    """
    return importlib.import_module("winreg")


class WindowsUserEnvironment:
    r"""`HKCU\Environment`を標準ライブラリ`winreg`で読み書きする。

    Windowsのユーザー環境変数はこのキーへ保存され、環境変数を付け替えても書込先は変わらない。
    `winreg`はWindowsにだけ存在するため、使う時点で読み込む。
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
    """親プロセスの環境変数からmiseのデータディレクトリの候補を返す。

    順序と既定値はmise公式文書のディレクトリ表（https://mise.jdx.dev/directories.html ）に合わせる。
    """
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


def isolated_environment(
    home: pathlib.Path, uv_executable: pathlib.Path, platform_name: str, verification_root: pathlib.Path
) -> dict[str, str]:
    """ユーザー環境から状態を分離し、ランチャーが参照するuvとchezmoiを配置する。

    検証homeの中の処理は、実ホームのユーザー設定とツール配置を読み書きせず、
    一時ディレクトリの置き場所や実ホームの中身によらず同じ結果になる必要がある。
    そのため、実ホームを探索起点・参照先とする経路（祖先探索、親から引き継ぐ`PATH`、配置先を示す環境変数）を遮断する。

    `XDG_DATA_HOME`の差し替えで、子の中のmiseは親が導入したツールを認識しない。
    親のmiseのshimやツールを子が名前で起動すると、shimと検証homeの実行ファイルの間でexecが往復して止まらないため、
    子へ渡す`PATH`から親のmiseのデータディレクトリ配下を除く。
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
    # Windowsのinstallerは可視binのdirectory全体をjunctionへ置き換えるため、uvの共有binと分ける。
    # 専用binはinstallerが作成するため、ここでは作成しない。
    codex_bin = home / ".local" / "share" / "codex" / "bin" if platform_name == "windows" else uv_target.parent
    env = os.environ.copy()
    # 差し替える前の親の環境変数から、親のmiseのデータディレクトリと実ホームを求める。
    mise_dirs = _parent_mise_data_dirs(env, platform_name)
    parent_home = _parent_home(env, platform_name)
    # 更新処理はWindowsでmise本体の導入にwingetを名前で起動する。wingetなどのapp execution aliasは実ホームの
    # `%LOCALAPPDATA%\Microsoft\WindowsApps`にあり、OSが管理する起動口でユーザーのツール配置ではないため、
    # 実ホーム配下を`PATH`から除く対象から外す。
    kept_path_entries = (
        [pathlib.Path(parent_local_app_data) / "Microsoft" / "WindowsApps"]
        if platform_name == "windows" and (parent_local_app_data := env.get("LOCALAPPDATA"))
        else []
    )

    env.pop("HERDR_INSTALL_DIR", None)

    env.pop("NVM_DIR", None)

    for name in ("NPM_CONFIG_PREFIX", "npm_config_prefix"):
        env.pop(name, None)
    visible_bins = [str(codex_bin), str(uv_target.parent)]
    if platform_name == "windows":
        # Windowsの消費側は可視binをAppData配下へ置くため、HOMEと同じ検証homeへそろえる。
        # 通常profileのAppDataを継承すると、検証homeの回収後も通常profileに検証用の配置が残る。
        local_app_data = home / "AppData" / "Local"
        roaming_app_data = home / "AppData" / "Roaming"
        local_app_data.mkdir(parents=True, exist_ok=True)
        roaming_app_data.mkdir(parents=True, exist_ok=True)
        env["LOCALAPPDATA"] = str(local_app_data)
        # platformdirsは通常、環境変数よりWindowsの既知フォルダーを優先する。検証設定も同じ検証homeへ向ける。
        env["WIN_PD_OVERRIDE_LOCAL_APPDATA"] = str(local_app_data)
        env["APPDATA"] = str(roaming_app_data)
        visible_bins.append(str(local_app_data / "Programs" / "Herdr" / "bin"))
        # Windowsのnpmは全体導入先の直下へランチャーを置く。親の導入先を外すと既定の`%APPDATA%\npm`（検証home内）になるが、
        # 通常のユーザー環境と異なり`PATH`にないため、導入したツールを名前で起動できない。
        # 導入先を明示して可視binへ加え、Nodeの導入時にユーザーの`PATH`へ加わる通常の配置を再現する。
        npm_prefix = roaming_app_data / "npm"
        env["NPM_CONFIG_PREFIX"] = str(npm_prefix)
        visible_bins.append(str(npm_prefix))
    else:
        # npmの全体導入先は、実ホーム配下のNode（nvmなど）を`PATH`から外すとシステムのNodeの`/usr`などになり、
        # 書き込めずに導入が失敗する。実ホームのNodeのままでは実ホームへ導入する。検証homeの可視binへ導入先を向ける。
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
            "AGENT_TOOLKIT_PROCESS_LOOP_SESSION": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "PYTHONIOENCODING": "utf-8",
            # miseは作業ディレクトリの祖先から設定を探す。一時ディレクトリが実ホーム配下にあると、
            # 祖先の`~/.config/mise/config.toml`を未信頼のプロジェクト設定として読み終了コード1になるため、
            # 探索を検証rootで止める。グローバル設定は`XDG_CONFIG_HOME`経由で検証home内を読むため影響しない。
            "MISE_CEILING_PATHS": str(verification_root),
        }
    )
    parent_path = _without_mise_entries(env.get("PATH", ""), mise_dirs)
    # 検証自身が名前で起動するchezmoiは実ホームの`~/.local/bin`に導入されることが多いため、
    # 実ホーム配下を`PATH`から外す前に、uvと同じく検証homeへ複製する。
    # 解決にmise配下を除いた`PATH`を使うのは、shimを複製すると検証homeとの間でexecが往復するためである。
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
    """検証を起動したプロセスの環境変数が指す通常profile側の監視ディレクトリを返す。

    過去に隔離が漏れた書込先（uv toolの配置、Codexの状態root、Herdrの可視bin）の親を対象とする。
    """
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
    """各監視ディレクトリの直下の項目名を記録する。

    比較は項目名だけとし、既存ファイルの内容と更新時刻は比べない。
    検証の外の主体が既存ファイルを更新しても、検証の失敗として扱わないためである。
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
    return profile_changes(profile_before, snapshot_profile(watch_dirs))


def leak_message(leaks: Sequence[pathlib.Path]) -> str:
    paths = "\n".join(f"  {path}" for path in leaks)
    return (
        "通常profile側の次の項目が検証の前後で追加または削除された:\n"
        f"{paths}\n"
        "書込主体として次の2つを確認する。\n"
        "  (1) 検証が起動した処理: どの環境変数から書込先を決めたかを調べ、`isolated_environment`で検証homeへ向ける。\n"
        "  (2) 検証と無関係なランナー側の常駐プロセスや予約タスク: 同じ実行者で動くため`isolated_environment`では解消しない。"
        "`.github/workflows/ci.yaml`の`update-dotfiles-upgrade-windows`などで、検証より前に発生源を止める。"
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
    names = ["HOME", "USERPROFILE", "XDG_CONFIG_HOME", "UV_PYTHON_INSTALL_DIR", "UV_CACHE_DIR", "UV_TOOL_BIN_DIR"]
    if platform_name == "windows":
        names.extend(("LOCALAPPDATA", "APPDATA", "WIN_PD_OVERRIDE_LOCAL_APPDATA"))
    for name in names:
        require_inside(root, name, env[name])
    return require_inside(root, "設定ファイル", _upgrade_config_path(env, platform_name))
