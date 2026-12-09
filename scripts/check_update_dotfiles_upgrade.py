#!/usr/bin/env -S uv run --no-cache --script
# /// script
# requires-python = ">=3.15"
# dependencies = ["psutil==7.2.2"]
# ///
"""約3日前のdotfilesから現行HEADへの実更新経路を隔離環境で検証する。"""

from __future__ import annotations

import argparse
import importlib
import io
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import typing
from collections.abc import Callable, Mapping, Sequence

import psutil

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "agent-toolkit"))
from agent_toolkit._common.diagnostic_redaction import redact_secrets  # noqa: E402  # pylint: disable=wrong-import-position

_BRANCH = "upgrade-check"
_AGE_HOURS = 72


class UpgradeCheckError(RuntimeError):
    pass


class UnsafeWindowsUpgradeEnvironment(UpgradeCheckError):
    """フル更新検証がWindowsの実ユーザーの状態を変えうる。"""


Runner = Callable[..., subprocess.CompletedProcess[str]]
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


def _configure_standard_streams() -> None:
    """標準出力と標準エラーをUTF-8へ統一する。"""
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if isinstance(sys.stderr, io.TextIOWrapper):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def run_command(
    arguments: Sequence[str | os.PathLike[str]],
    *,
    cwd: pathlib.Path | None = None,
    env: dict[str, str] | None = None,
    runner: Runner = subprocess.run,
) -> subprocess.CompletedProcess[str]:
    """子プロセスを実行し、失敗時は診断出力を保った例外を送出する。"""
    command = [os.fspath(argument) for argument in arguments]
    started = time.perf_counter()
    status: int | str = "起動失敗"
    try:
        result = runner(command, cwd=cwd, env=env, check=False, capture_output=True, text=True, encoding="utf-8")
        status = result.returncode
    except OSError as error:
        raise UpgradeCheckError(
            f"子プロセスを起動できなかった: {command!r}: {error}。"
            "先頭の実行ファイルの導入状況・PATHと作業ディレクトリの権限を修正して検証を再実行する。"
        ) from error
    finally:
        print(
            redact_secrets(f"工程計測: 所要={time.perf_counter() - started:.3f}秒 終了状態={status} コマンド={command!r}"),
            file=sys.stderr,
        )
    if result.returncode == 0:
        return result
    if result.stdout:
        sys.stdout.write(redact_secrets(result.stdout))
    if result.stderr:
        sys.stderr.write(redact_secrets(result.stderr))
    raise UpgradeCheckError(
        f"子プロセスが終了コード{result.returncode}で失敗した: {command!r}。"
        "直前の標準出力・標準エラーにあるGit・依存導入・chezmoi適用の問題を解消して検証を再実行する。"
    )


def _git_value(repo: pathlib.Path, *arguments: str, runner: Runner = subprocess.run) -> str:
    value = run_command(("git", "-C", repo, *arguments), runner=runner).stdout.strip()
    if not value:
        raise UpgradeCheckError(
            f"Gitが値を返さなかった: {arguments!r}。git logで対象commitと履歴を確認し、"
            "浅いcloneならgit fetch --unshallowで履歴を取得して検証を再実行する。"
        )
    return value


def resolve_old_commit(repo: pathlib.Path, current_oid: str, *, runner: Runner = subprocess.run) -> str:
    timestamp = int(_git_value(repo, "show", "-s", "--format=%ct", current_oid, runner=runner))
    cutoff = timestamp - (_AGE_HOURS * 60 * 60)
    return _git_value(repo, "rev-list", "-1", f"--before=@{cutoff}", current_oid, runner=runner)


def require_ancestor(repo: pathlib.Path, old_oid: str, current_oid: str, *, runner: Runner = subprocess.run) -> None:
    """更新元が更新先の祖先であることを確かめる。 pyfltr: allow-comment

    masterのリリースがdevelopへ取り込まれる前のdevelopを更新先にすると、配布物のバージョンが更新元より下がり、
    dotfilesユーザーの更新では起きない降格を検証する。
    2026-12-06には、降格でWindowsの`codex plugin add`が失敗し、原因を取り込み漏れと区別できなかった。
    """
    command = ["git", "-C", os.fspath(repo), "merge-base", "--is-ancestor", old_oid, current_oid]
    try:
        result = runner(command, check=False, capture_output=True, text=True, encoding="utf-8")
    except OSError as error:
        raise UpgradeCheckError(
            f"子プロセスを起動できなかった: {command!r}: {error}。Gitの導入状況とPATHを修正して検証を再実行する。"
        ) from error
    if result.returncode == 0:
        return
    if result.returncode == 1:
        raise UpgradeCheckError(
            f"更新元{old_oid}が更新先{current_oid}の祖先ではない。"
            "masterのリリースが更新先のbranchへ取り込まれていないと、配布物のバージョンが更新元より下がる。"
            "リリースの取り込み漏れなら統合先のworktreeで"
            f"atk lane merge-release --target-worktree <統合先> --release-head {old_oid}を実行し、"
            "取り込んだcommitで検証を再実行する。意図した更新元なら更新先の祖先を--old-refへ指定する"
        )
    raise UpgradeCheckError(
        f"更新元と更新先の関係を判定できなかった（終了コード{result.returncode}）: {command!r}: {result.stderr.strip()}。"
        "git logで両commitが手元にあるかを確かめ、浅いcloneならgit fetch --unshallowで履歴を取得して検証を再実行する。"
    )


def old_python_pin(repo: pathlib.Path, old_oid: str, *, runner: Runner = subprocess.run) -> str | None:
    listed = run_command(("git", "-C", repo, "ls-tree", "--name-only", old_oid, "--", ".python-version"), runner=runner)
    if not listed.stdout.strip():
        return None
    return _git_value(repo, "show", f"{old_oid}:.python-version", runner=runner)


def platform_entrypoint(repo: pathlib.Path, platform_name: str) -> list[str]:
    if platform_name == "windows":
        return ["cmd.exe", "/d", "/c", str(repo / "bin" / "update-dotfiles.cmd")]
    if platform_name == "linux":
        return ["bash", str(repo / "bin" / "update-dotfiles")]
    raise UpgradeCheckError(f"未対応のプラットフォームである: {platform_name}")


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
        # 通常のユーザー環境と異なり`PATH`に無いため、導入したツールを名前で起動できない。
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


def verify_updated_oid(actual_oid: str, expected_oid: str) -> None:
    if actual_oid != expected_oid:
        raise UpgradeCheckError(
            f"更新後HEADが現行HEADと一致しない: expected={expected_oid} actual={actual_oid}。"
            "成功として扱わず、git pull工程のログと両commit IDを添えてdotfilesの作者へ報告する。"
        )


def create_local_remote(
    source_repo: pathlib.Path,
    bare_repo: pathlib.Path,
    old_oid: str,
    *,
    runner: Runner = subprocess.run,
) -> None:
    run_command(("git", "clone", "--bare", source_repo, bare_repo), runner=runner)
    run_command(("git", "--git-dir", bare_repo, "update-ref", f"refs/heads/{_BRANCH}", old_oid), runner=runner)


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


def run_upgrade_check(
    source_repo: pathlib.Path,
    platform_name: str,
    *,
    runner: Runner = subprocess.run,
    registry: UserEnvironmentRegistry | None = None,
    profile_env: Mapping[str, str] | None = None,
    keep_verification_root: bool = False,
    old_ref: str | None = None,
) -> None:
    r"""ローカルremoteから更新元コミットを導入し、検証対象コミットへの更新を最後まで試す。

    検証はユーザーの永続状態を前後で変えないことも成功条件とする。
    `keep_verification_root`は、job終了時に破棄される使い捨てのCI runnerで検証rootの削除を省く。
    Windowsでは導入物を含む検証rootの削除だけで約1分を要するためである。
    Windowsでは使い捨てのGitHub-hosted runnerに限り、`HKCU\\Environment`を検証前の状態へ戻す。
    両プラットフォームで通常profile側の監視ディレクトリの直下の項目名を前後で比べ、差分があれば検証を失敗させる。
    """
    if (platform_name == "windows" or sys.platform == "win32") and not (
        os.environ.get("GITHUB_ACTIONS") == "true"
        and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
        and os.environ.get("RUNNER_OS") == "Windows"
    ):
        raise UnsafeWindowsUpgradeEnvironment(
            "Windowsの更新経路の検証は、HOMEを分けてもWinGetなどのユーザー単位の登録を共有し、実環境を変更し得るため開始しない。"
            "使い捨てのGitHub-hosted Windows CIの update-dotfiles-upgrade (windows) ジョブで実行してください。"
        )
    # 名前解決は親のmiseのshimを返し得るため、このスクリプトを起動したuv本体を環境変数`UV`から取る。
    # uvは0.6.0以降、起動した全ての子プロセスへ`UV`を渡す（https://docs.astral.sh/uv/reference/environment/ ）。
    uv_path = os.environ.get("UV")
    if not uv_path:
        raise UpgradeCheckError(
            "環境変数UVが無い。uv run --no-cache --script scripts/check_update_dotfiles_upgrade.py で起動し直す。"
        )
    current_oid = _git_value(source_repo, "rev-parse", "HEAD", runner=runner)
    old_oid = (
        resolve_old_commit(source_repo, current_oid, runner=runner)
        if old_ref is None
        else _git_value(source_repo, "rev-parse", "--verify", "--end-of-options", f"{old_ref}^{{commit}}", runner=runner)
    )
    if old_oid == current_oid:
        raise UpgradeCheckError(
            "更新元と更新先が同じcommitのため更新を検証できない。更新先より前のコミットを指定してください。"
        )
    require_ancestor(source_repo, old_oid, current_oid, runner=runner)
    print(f"更新検証を開始する: old={old_oid} current={current_oid}")

    if platform_name == "windows" and registry is None:
        registry = WindowsUserEnvironment()
    elif platform_name != "windows":
        registry = None
    watch_dirs = profile_watch_dirs(os.environ if profile_env is None else profile_env, platform_name)
    profile_before = snapshot_profile(watch_dirs)
    saved_registry = registry.read() if registry is not None else None
    try:
        _run_isolated_upgrade(
            source_repo,
            platform_name,
            old_oid,
            current_oid,
            pathlib.Path(uv_path),
            runner=runner,
            keep_verification_root=keep_verification_root,
        )
    except BaseException:
        # 検証自体の失敗を優先して返すため、差分は元の例外を保ったまま標準エラーへ書く。
        leaks = _restore_and_compare(registry, saved_registry, watch_dirs, profile_before)
        if leaks:
            print(_leak_message(leaks), file=sys.stderr)
        raise
    leaks = _restore_and_compare(registry, saved_registry, watch_dirs, profile_before)
    if leaks:
        raise UpgradeCheckError(_leak_message(leaks))


def _restore_and_compare(
    registry: UserEnvironmentRegistry | None,
    saved_registry: RegistryValues | None,
    watch_dirs: Sequence[pathlib.Path],
    profile_before: ProfileSnapshot,
) -> list[pathlib.Path]:
    if registry is not None and saved_registry is not None:
        for name in restore_registry(registry, saved_registry):
            print(f"検証前の値へ戻したユーザー環境変数: {name}")
    return profile_changes(profile_before, snapshot_profile(watch_dirs))


def _leak_message(leaks: Sequence[pathlib.Path]) -> str:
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


def _require_inside(root: pathlib.Path, label: str, value: str | pathlib.Path) -> pathlib.Path:
    path = pathlib.Path(value)
    if not path.is_absolute() or not (resolved := path.resolve()).is_relative_to(root):
        raise UpgradeCheckError(f"検証領域外の{label}: {path}。更新を起動しない。")
    return resolved


def _verify_upgrade_environment(root: pathlib.Path, env: Mapping[str, str], platform_name: str) -> pathlib.Path:
    names = ["HOME", "USERPROFILE", "XDG_CONFIG_HOME", "UV_PYTHON_INSTALL_DIR", "UV_CACHE_DIR", "UV_TOOL_BIN_DIR"]
    if platform_name == "windows":
        names.extend(("LOCALAPPDATA", "APPDATA", "WIN_PD_OVERRIDE_LOCAL_APPDATA"))
    for name in names:
        _require_inside(root, name, env[name])
    return _require_inside(root, "設定ファイル", _upgrade_config_path(env, platform_name))


def script_python_requirement(script: pathlib.Path) -> str:
    try:
        text = script.read_text(encoding="utf-8")
        (block,) = re.findall(r"(?m)^# /// script\n((?:^#(?: .*)?\n)+?)^# ///$", text)
        requirement = tomllib.loads("\n".join(line[2:] for line in block.splitlines())).get("requires-python")
    except (OSError, ValueError) as error:
        raise UpgradeCheckError(f"更新スクリプトのPython要件を読めない: {script}。更新を起動しない。") from error
    if not isinstance(requirement, str) or not requirement.strip():
        raise UpgradeCheckError(f"更新スクリプトのPython要件が無い: {script}。更新を起動しない。")
    return requirement


def verify_upgrade_inputs(
    root: pathlib.Path,
    checkout: pathlib.Path,
    bare_repo: pathlib.Path,
    env: dict[str, str],
    platform_name: str,
    *,
    runner: Runner,
) -> None:
    checkout = _require_inside(root, "checkout", checkout)
    bare_repo = _require_inside(root, "検証用の上流", bare_repo)
    config = _verify_upgrade_environment(root, env, platform_name)
    try:
        settings = json.loads(config.read_text(encoding="utf-8"))
        registered = json.loads(settings["repositories"])["github.com/ak110/dotfiles"]["path"]
    except (KeyError, OSError, ValueError, TypeError) as error:
        raise UpgradeCheckError(f"検証用のcheckout登録を確認できない: {config}。更新を起動しない。") from error
    if _require_inside(root, "checkout登録", registered) != checkout:
        raise UpgradeCheckError(f"検証用のcheckoutと登録が一致しない: {config}。更新を起動しない。")
    branch = run_command(("git", "symbolic-ref", "HEAD"), cwd=checkout, env=env, runner=runner).stdout.strip()
    if branch != f"refs/heads/{_BRANCH}":
        raise UpgradeCheckError(f"検証用でないGitのブランチ: {branch}。更新を起動しない。")
    upstream = run_command(
        ("git", "for-each-ref", "--format=%(upstream:remotename) %(upstream:remoteref)", branch),
        cwd=checkout,
        env=env,
        runner=runner,
    ).stdout.strip()
    if upstream != f"origin refs/heads/{_BRANCH}":
        raise UpgradeCheckError(f"検証用でないGitの上流ブランチ: {branch} -> {upstream}。更新を起動しない。")
    for command in (("remote", "get-url", "--all", "origin"), ("remote", "get-url", "--push", "--all", "origin")):
        urls = run_command(("git", *command), cwd=checkout, env=env, runner=runner).stdout.splitlines()
        if len(urls) != 1 or _require_inside(root, "Gitの上流", urls[0]) != bare_repo:
            raise UpgradeCheckError("Gitの上流が検証用の上流と一致しない。更新を起動しない。")
    uv_name = "uv.exe" if platform_name == "windows" else "uv"
    uv = _require_inside(root, "uv", pathlib.Path(env["UV_TOOL_BIN_DIR"]) / uv_name)
    env["UV_MANAGED_PYTHON"] = "1"
    install_dir = _require_inside(root, "管理Pythonの導入先", env["UV_PYTHON_INSTALL_DIR"])
    script = _require_inside(root, "更新スクリプト", checkout / "libexec" / "update_dotfiles.py")
    requirement = script_python_requirement(script)
    env.pop("UV_PYTHON", None)
    if platform_name == "windows":
        # 初期適用が成功しても検証先に管理Pythonが無い場合がある。  # pyfltr: allow-comment
        run_command(
            (uv, "python", "install", "--no-bin", "--no-registry", "--", requirement), cwd=checkout, env=env, runner=runner
        )
    python = run_command(
        (uv, "python", "find", "--no-project", "--system", "--", requirement), cwd=checkout, env=env, runner=runner
    ).stdout.strip()
    env["UV_PYTHON"] = str(_require_inside(install_dir, "Python", python))


# 単独起動のためagent_toolkitをimportせず、_agents_server/service_context.pyの_NAMESPACE_NAMEを写す。  pyfltr: allow-comment
_SERVICE_NAMESPACE = re.compile(r"agents-server(?:-(?:standard|elevated))?(?:-isolated-[0-9a-f]{64})?")


def _upgrade_service_processes(root: pathlib.Path) -> tuple[list[psutil.Process], list[psutil.Process]]:
    launchers, services = [], []
    for process in psutil.process_iter():
        try:
            args = process.cmdline()
            if len(args) < 4:
                continue
            target = pathlib.Path(args[-3])
            if target.parts[-3:] != ("agent_toolkit", "_agents_server", "service.py"):
                continue
            directory = pathlib.Path(args[-2])
            if (
                not directory.is_absolute()
                or directory.parent.name != "services"
                or directory.parent.parent.name != "agent-toolkit"
                or not _SERVICE_NAMESPACE.fullmatch(directory.name)
                or not directory.resolve().is_relative_to(root)
            ):
                continue
            if "--agents-service" in args[:-3]:
                launchers.append(process)
            elif len(args) == 4:
                services.append(process)
        except psutil.NoSuchProcess, psutil.AccessDenied:
            continue
    return launchers, services


def _stop_upgrade_services(root: pathlib.Path) -> None:
    root = root.resolve()

    def stop_selected_services(processes: Sequence[psutil.Process]) -> None:
        for process in processes:
            try:
                process.terminate()
            except psutil.NoSuchProcess:
                continue
        _, remaining = psutil.wait_procs(processes, timeout=36)
        if remaining:
            raise UpgradeCheckError(f"管理サービスが終了しません: PID {[p.pid for p in remaining]}")

    launchers, _ = _upgrade_service_processes(root)
    stop_selected_services(launchers)
    _, services = _upgrade_service_processes(root)
    stop_selected_services(services)
    remaining_launchers, remaining_services = _upgrade_service_processes(root)
    if remaining_launchers or remaining_services:
        raise UpgradeCheckError("停止確認時に検証用の管理サービスが残っています")


def _run_isolated_upgrade(
    source_repo: pathlib.Path,
    platform_name: str,
    old_oid: str,
    current_oid: str,
    uv_path: pathlib.Path,
    *,
    runner: Runner,
    keep_verification_root: bool,
) -> None:
    with tempfile.TemporaryDirectory(prefix="update-dotfiles-upgrade-", delete=False) as temp_name:
        if keep_verification_root:
            print(f"検証rootを削除せずに残す: {temp_name}")
        try:
            _perform_isolated_upgrade(
                source_repo, platform_name, old_oid, current_oid, uv_path, runner=runner, temp_name=temp_name
            )
        finally:
            original_error = sys.exception()
            try:
                _stop_upgrade_services(pathlib.Path(temp_name))
            except (UpgradeCheckError, OSError, psutil.Error) as error:
                original = f"。元の診断: {original_error}" if original_error is not None else ""
                raise UpgradeCheckError(
                    f"管理サービスの回収に失敗したため検証rootを保持: {temp_name}: {error}{original}"
                ) from error
            if not keep_verification_root:
                shutil.rmtree(temp_name)


def _perform_isolated_upgrade(
    source_repo: pathlib.Path,
    platform_name: str,
    old_oid: str,
    current_oid: str,
    uv_path: pathlib.Path,
    *,
    runner: Runner,
    temp_name: str,
) -> None:
    temp_root = pathlib.Path(temp_name)
    bare_repo = temp_root / "remote.git"
    home = temp_root / "home"
    checkout = home / "dotfiles"
    home.mkdir(parents=True)
    create_local_remote(source_repo, bare_repo, old_oid, runner=runner)
    run_command(("git", "clone", "--branch", _BRANCH, bare_repo, checkout), runner=runner)
    env = isolated_environment(home, pathlib.Path(uv_path), platform_name, temp_root)
    _verify_upgrade_environment(temp_root.resolve(), env, platform_name)
    # 更新元のlockに対応するwheelが無いPythonをuvが選ばないよう、初期適用だけ固定する。  pyfltr: allow-comment
    initial_env = dict(env)
    if (pin := old_python_pin(source_repo, old_oid, runner=runner)) is not None:
        initial_env["UV_PYTHON"] = pin
    initial_apply = ("chezmoi", "init", f"--source={checkout}", "--apply")
    try:
        run_command(initial_apply, cwd=checkout, env=initial_env, runner=runner)
    except UpgradeCheckError as first_error:
        # 更新元の並行起動の競合は検証対象で直せないため、同じ検証homeで1回だけ再試行する。  pyfltr: allow-comment
        print(
            redact_secrets(
                f"更新元コミット{old_oid}の初期適用に失敗したため、同じコミットで1回だけ再試行する。元の診断: {first_error}"
            ),
            file=sys.stderr,
        )
        try:
            run_command(initial_apply, cwd=checkout, env=initial_env, runner=runner)
        except UpgradeCheckError as error:
            old_time = _git_value(source_repo, "show", "-s", "--format=%cI", old_oid, runner=runner)
            raise UpgradeCheckError(
                "更新元の初期適用が1回の再試行でも失敗し、検証対象への更新は未実行である。"
                f"更新元コミット={old_oid}、更新元コミット時刻={old_time}、検証対象コミット={current_oid}。"
                "更新元の不具合が後で修正されている場合、同じ検証対象で再実行しても同じ更新元が選ばれるため解消しない。"
                "更新元から検証対象までのgit logで該当工程の修正コミットを探す。"
                "修正を含む公開コミットを更新元に指定すると、初期適用を再確認できる。"
                "更新元自体の不具合でなければ、子プロセスの出力にある問題を解消して再実行する。"
                f"元の診断: {error}"
            ) from error
    run_command(("git", "--git-dir", bare_repo, "update-ref", f"refs/heads/{_BRANCH}", current_oid), runner=runner)
    _verify_upgrade_environment(temp_root.resolve(), env, platform_name)
    register_upgrade_checkout(checkout, env, platform_name)
    verify_upgrade_inputs(temp_root.resolve(), checkout, bare_repo, env, platform_name, runner=runner)
    # 初期適用の警告は、検証対象への更新の判定から分離する。
    for log in home.rglob("update-dotfiles.log*"):
        if log.is_file():
            log.unlink()
    updated = run_command(platform_entrypoint(checkout, platform_name), cwd=checkout, env=env, runner=runner)
    verify_update_logs(
        home,
        stdout=updated.stdout,
        stderr=updated.stderr,
        platform_name=platform_name,
        unpublished_release_tags=release_tags(source_repo, current_oid, runner=runner),
    )
    actual_oid = _git_value(checkout, "rev-parse", "HEAD", runner=runner)
    verify_updated_oid(actual_oid, current_oid)
    print(f"更新経路を確認した: {old_oid} -> {actual_oid}")


_LEGACY_ANTIGRAVITY_UPDATE_WARNING = "Antigravityのプラグインを更新しました。新しいagyセッションで反映を確認してください。"

_CODEX_HOOK_TRUST_NOTICE = (
    "Codexの入力欄で`/hooks`を実行し、agent-toolkitの未信頼・変更済みフックの定義を確認して信頼してください。"
    "その後、そのセッションを終了して新しいセッションを開始してください。"
    "セッションの開始時（SessionStart）に、入口のスキル`agent-toolkit:atk-mode`を起動する案内が届きます。"
    "新しいセッションでエージェントに「起動時にatk-modeを起動する案内を受け取ったか確認して」と尋ねてください。"
)
"""`install_codex_plugins.py`の同名案内の本文。上記と同じ制約により一致を試験する。"""

_INHERITED_JOB_WARNING = (
    "起動元のWindows Jobは離脱を許可していません。起動元のJobの制限を継承して管理サービスを起動しました。"
    "そのJob終了後のサービス生存は保証しません。\n"
    "次の操作: Claude/Codexを起動した端末・IDE・サービスのJob離脱可否を、その起動元の管理者へ確認してください。"
    "確認できない場合は、起動元とこの診断を添えてagent-toolkitの管理者へ問い合わせてください。"
)


_MCP_WARMUP_SUCCESS = re.compile(
    r" run=(?P<run>\S+) INFO +agent-toolkit warmup: "
    r"MCPのinitialize・tools/list・終了(?P<published>・管理サービスの公開)?を確認 \(\d+\.\d秒\): (?P<target>.+)$"
)

_MCP_WARNING_TARGET_SEPARATOR = re.compile(r"(?<=[/\\]agents_server_mcp\.py), ")


def _is_installed_mcp_target(target: str, home: pathlib.Path) -> bool:
    path = pathlib.Path(target)
    if not (path.is_absolute() and path.is_file()):
        return False
    try:
        parts = path.resolve().relative_to(home.resolve()).parts
    except OSError, ValueError:
        return False
    if parts[-2:] != ("agent_toolkit", "agents_server_mcp.py"):
        return False
    if len(parts) == 4 and parts[0] == "dotfiles":
        return parts[1] in {"agent-toolkit", "agent-toolkit-agy"}
    return (
        len(parts) == 8
        and parts[0] in {".claude", ".codex"}
        and parts[1:5] == ("plugins", "cache", "ak110-dotfiles", "agent-toolkit")
    )


def _installed_mcp_job_warning(
    message: str,
    continuation: list[str],
    home: pathlib.Path,
    published_targets: set[str],
    isolated_targets: set[str],
) -> bool:
    targets, separator, warning = message.strip().partition(": ")
    if not separator or "\n".join((warning, *continuation)) != _INHERITED_JOB_WARNING:
        return False
    if (
        len(published_targets) != 1
        or published_targets & isolated_targets
        or not all(_is_installed_mcp_target(target, home) for target in published_targets)
    ):
        return False
    warned = _MCP_WARNING_TARGET_SEPARATOR.split(targets)
    successful_targets = published_targets | isolated_targets
    return len(warned) == len(set(warned)) and all(
        target in successful_targets and _is_installed_mcp_target(target, home) for target in warned
    )


_UV_HARDLINK_FALLBACK = "warning: Failed to hardlink files; falling back to full copy. This may lead to degraded performance."
"""uvがhardlinkできず複製へ切り替えたときの診断。導入は完了しており、更新の失敗ではない。"""

_SHADOWING_INSTALL = re.compile(r"重複ツールの削除: (?P<found>.+?)がmise管理の\S+より先にPATHへあるため、")

_MISSING_RELEASE = re.compile(
    r"(?:atk-launcher|statusline): 対応するCI成果物が見つからない（(?P<tags>[^）]+)）。対象タグのCIと公開の状態を確認する。"
    r"(?:既設のランチャーを維持した。|ランチャーを導入せず、既存のuv経路を使う。|既存のバイナリを維持した。)"
)


def release_tags(repo: pathlib.Path, current_oid: str, *, runner: Runner = subprocess.run) -> frozenset[str]:
    """検証対象のcommitのランチャーとstatusLineに対応する配布タグを返す。

    配布物はCIの成功後にリリースのワークフローが公開するため、同じCIの検証の時点では存在しない場合がある。
    このタグだけを探して見つからない案内に限り、更新の失敗と区別する。  pyfltr: allow-comment
    """
    oid = _git_value(repo, "rev-parse", f"{current_oid}:rust/atk-launcher", runner=runner)
    manifest = _git_value(repo, "show", f"{current_oid}:rust/claude-statusline/Cargo.toml", runner=runner)
    version = tomllib.loads(manifest)["package"]["version"]
    return frozenset({f"atk-launcher-{oid}", f"atk-launcher-develop-{oid}", f"statusline-v{version}"})


_MISSING_PATH_ENTRY = re.compile(r"PATH 整理: ユーザー PATH に存在しないエントリーを検出: \S.* \(展開: (?P<expanded>.+?)\)。")


def _is_expected_log_warning(
    message: str, home: pathlib.Path, platform_name: str, unpublished_release_tags: frozenset[str] = frozenset()
) -> bool:
    """正常な更新でも出る警告と、検証の隔離環境が作り出す警告だけを個別に許容する。

    許容しない警告は全て検証失敗とし、警告一般の検出は保つ。
    """
    # 比較用の更新では配布物のバージョンが変わるため、dotfilesユーザー向けの更新案内が毎回出る。
    if message == _LEGACY_ANTIGRAVITY_UPDATE_WARNING:
        return True
    if message == _CODEX_HOOK_TRUST_NOTICE:
        return platform_name != "linux"
    if (match := _MISSING_RELEASE.fullmatch(message)) is not None:
        return set(match["tags"].split(", ")) <= unpublished_release_tags
    # 隔離homeへUSERPROFILE等を差し替えると、ランナー本来のユーザーPATHの`%USERPROFILE%`などを含む項目が
    # 隔離home配下へ展開され、実在しない項目として報告される。展開先が隔離home配下の項目だけを許容する。
    # 検証はmiseを有効化しないPATHで動くため、ランナーに導入済みの同名コマンドがmiseで管理するコマンドより先に見つかる。
    # 隔離home外の導入物への削除案内だけを許容し、隔離home内の導入物（dotfilesが作ったもの）の警告は失敗とする。
    if (match := _SHADOWING_INSTALL.match(message)) is not None:
        found = os.path.normcase(os.path.normpath(match["found"]))
        root = os.path.normcase(os.path.normpath(home))
        return not (found == root or found.startswith(root + os.sep))
    if (match := _MISSING_PATH_ENTRY.match(message)) is not None:
        expanded = os.path.normcase(os.path.normpath(match["expanded"]))
        root = os.path.normcase(os.path.normpath(home))
        return expanded == root or expanded.startswith(root + os.sep)
    return False


def verify_update_logs(
    home: pathlib.Path,
    *,
    stdout: str = "",
    stderr: str = "",
    platform_name: str = "",
    unpublished_release_tags: frozenset[str] = frozenset(),
) -> None:
    """隔離homeの永続ログから、更新が警告として継続した失敗も検出する。"""
    diagnostics: list[str] = []
    logs = {
        path: path.read_text(encoding="utf-8").splitlines()
        for path in sorted(home.rglob("update-dotfiles.log*"))
        if path.is_file()
    }
    if not logs:
        raise UpgradeCheckError("更新処理の永続ログが作成されず、警告以上の有無を確認できない")
    published: dict[str, set[str]] = {}
    isolated: dict[str, set[str]] = {}
    if platform_name == "windows":
        for lines in logs.values():
            for line in lines:
                if (match := _MCP_WARMUP_SUCCESS.search(line)) is not None:
                    records = published if match["published"] else isolated
                    records.setdefault(match["run"], set()).add(match["target"])
    for path, lines in logs.items():
        for index, line in enumerate(lines):
            if (match := re.search(r" run=(?P<run>\S+) (?P<level>WARNING|ERROR|CRITICAL) (?P<message>.*)$", line)) is None:
                continue
            if match["level"] == "WARNING" and _is_expected_log_warning(
                match["message"].strip(), home, platform_name, unpublished_release_tags
            ):
                continue
            # 失敗したコマンドの出力は次のログ行の前まで続く行へ記録されるため、原因の特定に要る本文として添える。
            continuation: list[str] = []
            for following in lines[index + 1 :]:
                if re.search(r" run=\S+ [A-Z]+ ", following):
                    break
                continuation.append(following)
            diagnostic = "\n".join([f"{path}: {line}", *continuation])
            if match["level"] == "WARNING" and _installed_mcp_job_warning(
                match["message"], continuation, home, published.get(match["run"], set()), isolated.get(match["run"], set())
            ):
                print(
                    redact_secrets(f"同じMCPの起動確認が完了しているため、Job制約を更新自体の失敗と区別する: {diagnostic}"),
                    file=sys.stderr,
                )
                continue
            diagnostics.append(diagnostic)
    # severityを明示するCLIの診断だけを拾い、進捗や説明中の単語を誤検出しない。
    for stream, output in (("stdout", stdout), ("stderr", stderr)):
        for line in output.splitlines():
            if line.strip() == _UV_HARDLINK_FALLBACK:
                continue
            if re.match(r"\s*(?:warning|error|critical):\s|\s*\[(?:WARNING|ERROR|CRITICAL)\]\s", line, re.IGNORECASE):
                diagnostics.append(f"{stream}: {line}")
    if diagnostics:
        raise UpgradeCheckError("更新処理が警告以上を記録した:\n" + "\n".join(diagnostics))


def main() -> int:
    _configure_standard_streams()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", choices=("linux", "windows"), required=True)
    parser.add_argument("--repo", type=pathlib.Path, default=pathlib.Path.cwd())
    parser.add_argument("--old-ref", help="更新元のcommit。省略時は約3日前のcommit")
    parser.add_argument(
        "--keep-verification-root",
        action="store_true",
        help="検証rootを削除せずに終了する。job終了時に破棄される使い捨てのCI runnerだけで指定する",
    )
    args = parser.parse_args()
    try:
        run_upgrade_check(
            args.repo.resolve(), args.platform, keep_verification_root=args.keep_verification_root, old_ref=args.old_ref
        )
    except UnsafeWindowsUpgradeEnvironment as error:
        print(error, file=sys.stderr)
        return 1
    except (OSError, ValueError, UpgradeCheckError) as error:
        old_argument = f' --old-ref "{args.old_ref}"' if args.old_ref is not None else ""
        print(
            f"update-dotfilesの更新経路の検証に失敗した: {redact_secrets(str(error)).removesuffix('。')}。上記の対処を行い、"
            "uv run --no-cache --script scripts/check_update_dotfiles_upgrade.py "
            f'--platform {args.platform} --repo "{args.repo}"{old_argument}'
            "を再実行してください。解消しない場合はこの失敗ログをdotfilesの作者へ報告してください。",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
