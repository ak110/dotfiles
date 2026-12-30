import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tomllib
import typing
from pathlib import Path

from agent_toolkit._common import dotfiles_mode

from pytools._internal import (
    common,
    log_format,
    setup_cli_common,
    setup_mise_binary,
    setup_mise_common,
    winutils,
)


def working_tree_with_config() -> Path | None:
    # `find_dotfiles_root()`を使わず`CHEZMOI_WORKING_TREE`を読む。
    # 値が作業ツリーの位置に加えて「chezmoiから起動された」ことの判定を兼ね、
    # `dotfiles-post-apply`の単独実行では作業ツリーの`mise.toml`を実行位置に使わないためである。
    # pyfltr: allow-comment(判断の理由)
    if dotfiles_mode.is_minimal():
        return Path.home()
    working_tree = os.environ.get("CHEZMOI_WORKING_TREE")
    if not working_tree:
        return None
    root = Path(working_tree)
    return root if (root / "mise.toml").is_file() else None


def ensure_working_tree_trusted(mise_bin: Path) -> bool:
    """副作用がないため、成功時はchanged判定も常にTrueを返す（サマリで「更新」扱いになるが、ノイズよりも実行事実を確認で
    きる方を優先する）。 pyfltr: allow-comment(判断の理由)
    """
    working_tree = os.environ.get("CHEZMOI_WORKING_TREE")
    if not working_tree:
        setup_mise_common.logger.info(
            log_format.format_status(
                "mise",
                "CHEZMOI_WORKING_TREE 未設定のため trust をスキップ。対象設定が無いため対応不要",
            ),
        )
        return False

    mise_toml = Path(working_tree) / "mise.toml"
    if not mise_toml.is_file():
        setup_mise_common.logger.info(
            log_format.format_status("mise", f"{mise_toml} が無いため trust をスキップ。対象設定が無いため対応不要"),
        )
        return False

    result = setup_mise_common.run_mise(mise_bin, ["trust", str(mise_toml)])
    if result is None or result.returncode != 0:
        raise setup_mise_common.SettingError(setup_mise_common.with_mise_output("`mise trust` に失敗", result))

    setup_mise_common.logger.info(log_format.format_status("mise", f"{mise_toml} を trust しました"))
    return True


def ensure_global_node(mise_bin: Path) -> bool:
    result = setup_mise_common.run_mise(mise_bin, ["ls", "--global", "--json"])
    if result is None or result.returncode != 0:
        setup_mise_common.logger.warning(
            log_format.format_status(
                "mise",
                setup_mise_common.with_mise_output(
                    "`ls --global --json` に失敗したため node 設定をスキップ（処理は継続した）。"
                    f"`mise use --global node@lts`を手動実行する。{_MISE_REPORT_FALLBACK}",
                    result,
                ),
            ),
        )
        return False

    try:
        data = json.loads(result.stdout) if result.stdout.strip() else {}
    except json.JSONDecodeError as e:
        setup_mise_common.logger.warning(
            log_format.format_status(
                "mise",
                f"`ls --global --json` の出力 JSON を解析できずスキップ: {e}。`mise use --global node@lts`を手動実行する",
            ),
            extra=log_format.SHOW,
        )
        return False

    if _has_global_node(data):
        setup_mise_common.logger.info(log_format.format_status("mise", "global Node は既に設定済み"))
        return False

    install_result = setup_mise_common.run_mise(mise_bin, ["use", "--global", "node@lts"])
    if install_result is None or install_result.returncode != 0:
        next_action = (
            _install_next_action(install_result)
            if install_result is not None and "os error 1314" in common.format_cli_error(install_result)
            else "表示された接続先へのネットワーク到達を確かめてから`update-dotfiles`を再実行する。"
        )
        setup_mise_common.logger.warning(
            log_format.format_status(
                "mise",
                setup_mise_common.with_mise_output(
                    "`use --global node@lts` に失敗（処理は継続した）。"
                    f"{next_action} 手動で設定する場合は`mise use --global node@lts`を実行する。"
                    f"{_MISE_REPORT_FALLBACK}",
                    install_result,
                ),
            ),
        )
        return False

    setup_mise_common.logger.info(log_format.format_status("mise", "global に node@lts を設定しました"))
    return True


def _has_global_node(data: object) -> bool:
    if isinstance(data, dict):
        if "node" in data:
            return True
        return any(_has_global_node(value) for value in data.values())
    if isinstance(data, list):
        return any(_list_item_is_node(item) for item in data)
    return False


def _list_item_is_node(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    item_dict = typing.cast("dict[object, object]", item)
    name = item_dict.get("name")
    return isinstance(name, str) and name == "node"


_LOCKED_INSTALL_ENV = {"MISE_LOCKED": "1", "MISE_LOCKED_SCOPES": "project"}

_MISE_REPORT_FALLBACK = "手動でも同じ失敗が続く場合は、表示されたmiseの出力を添えてmiseの開発元（GitHubの`jdx/mise`）へ報告する"


_INSTALL_NEXT_ACTION = (
    "表示された接続先へのネットワーク到達（プロキシ設定を含む）を確かめてから`update-dotfiles`を再実行する"
    "（手動で導入する場合は、chezmoiの作業ツリーで`MISE_LOCKED=1 MISE_LOCKED_SCOPES=project mise install`を実行する。"
    "Windowsでは両環境変数を設定して`mise install`を実行する）。"
    f"{_MISE_REPORT_FALLBACK}"
)


def _install_next_action(result: subprocess.CompletedProcess[str]) -> str:
    if "os error 1314" in common.format_cli_error(result):
        return (
            "シンボリックリンクの作成権限を確認する。Windowsの設定で「開発者モード」を検索して有効にし、"
            "新しいターミナルで`update-dotfiles`を再実行する。組織管理端末では管理者に設定変更を依頼する。"
            "post-applyはOS設定を自動変更しない。"
        )
    return _INSTALL_NEXT_ACTION


class MissingTools(typing.NamedTuple):
    absent: tuple[str, ...]
    outdated: dict[str, list[str]]


def missing_tools(mise_bin: Path, *, cwd: Path | None) -> MissingTools | None:
    current = _list_tools(mise_bin, ["--current"], cwd)
    installed = _list_tools(mise_bin, ["--installed"], cwd)
    if current is None or installed is None:
        return None
    missing = [
        name
        for name, entries in current.items()
        if any(not entry.get("installed") or not setup_mise_common.is_installed(entry) for entry in entries)
        and (not dotfiles_mode.is_minimal() or name in setup_mise_common.LIGHTWEIGHT_TOOLS)
    ]
    versions = {
        name: [
            str(entry["version"])
            for entry in installed.get(name, [])
            if entry.get("version") and setup_mise_common.is_installed(entry)
        ]
        for name in missing
    }
    return MissingTools(
        tuple(name for name in missing if not versions[name]), {name: versions[name] for name in missing if versions[name]}
    )


def _list_tools(mise_bin: Path, options: list[str], cwd: Path | None) -> dict[str, list[dict[str, object]]] | None:
    result = setup_mise_common.run_mise(mise_bin, ["ls", *options, "--json"], cwd=cwd)
    if result is None or result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout) if result.stdout.strip() else {}
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    return {
        name: [entry for entry in entries if isinstance(entry, dict)]
        for name, entries in data.items()
        if isinstance(entries, list)
    }


def _dotfiles_config_directory() -> Path | None:
    root = common.find_dotfiles_root()
    return root if root is not None and not dotfiles_mode.is_minimal() and (root / "mise.toml").is_file() else None


def unusable_working_tree_tools(mise_bin: Path) -> tuple[str, ...]:
    root = _dotfiles_config_directory()
    missing = missing_tools(mise_bin, cwd=root) if root is not None else None
    return tuple(missing.outdated) if missing is not None else ()


def prune_arguments(mise_bin: Path, *, tools: tuple[str, ...] | None = None) -> list[str] | None:
    kept: set[str] = set()
    for directory in (Path.home(), _dotfiles_config_directory()):
        if directory is None:
            continue
        missing = missing_tools(mise_bin, cwd=directory)
        if missing is None:
            return None
        kept |= missing.outdated.keys()
    if kept:
        if tools is None:
            installed = _list_tools(mise_bin, ["--installed"], Path.home())
            if installed is None:
                return None
            tools = tuple(installed)
        tools = tuple(name for name in tools if name not in kept)
    if tools is None:
        return ["prune", "-y"]
    return ["prune", "-y", "--tools", *tools] if tools else ["prune", "-y", "--configs"]


def _global_lock_path() -> Path:
    return Path.home() / ".config" / "mise" / "mise.lock"


def keep_installed_versions(mise_bin: Path) -> None:
    """miseは、ロックのバージョンが未導入なら、ほかのバージョンが導入済みでも起動に失敗する。
    全体の設定のロックのバージョンを導入済みのバージョンに替えると、`latest`・`lts`・固定のバージョンのどの指定でも、通信なしで導入済みのバージョンに決
    まる（ロックから該当のツールを除く形では、`lts`が通信で得た新しいバージョンに決まり、使えない）。
    pyfltr: allow-comment(外部制約)
    """
    missing = missing_tools(mise_bin, cwd=Path.home())
    path = _global_lock_path()
    if missing is None or not missing.outdated or not path.is_file():
        return
    original = path.read_text(encoding="utf-8")
    kept = _with_installed_versions(original, missing.outdated)
    if kept != original:
        common.atomic_write_text(path, kept, tag="mise")


def _shipped_lock_path() -> Path | None:
    root = common.find_dotfiles_root()
    return None if root is None else root / ".chezmoi-source" / "dot_config" / "mise" / "mise.lock"


def config_paths(mise_bin: Path) -> list[Path] | None:
    result = setup_mise_common.run_mise(mise_bin, ["config", "ls", "--json"], cwd=working_tree_with_config())
    if result is None or result.returncode != 0:
        return None
    try:
        entries = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(entries, list):
        return None
    paths: list[Path] = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            return None
        config = Path(entry["path"])
        paths.extend((config, config.with_suffix(".lock"), config.parent / "mise.lock"))
    return paths


def update_inputs(mise_bin: Path) -> list[Path] | None:
    """miseの更新の結果を決める設定とロックを返す。

    全体の設定のロックは`keep_installed_versions`が導入状態に合わせて書き換えるため、配布元のロックで代える。
    pyfltr: allow-comment(判断の理由)
    """
    paths = config_paths(mise_bin)
    shipped = _shipped_lock_path()
    if paths is None or shipped is None:
        return paths
    return [*(path for path in paths if path != _global_lock_path()), shipped]


def restore_shipped_lock() -> None:
    shipped_path = _shipped_lock_path()
    path = _global_lock_path()
    if shipped_path is None or not path.is_file():
        return
    shipped = shipped_path.read_text(encoding="utf-8")
    if path.read_text(encoding="utf-8") != shipped:
        common.atomic_write_text(path, shipped, tag="mise")


def _with_installed_versions(lock: str, installed: dict[str, list[str]]) -> str:
    kept: list[str] = []
    replaced = False
    for block in re.split(r"(?m)^(?=\[)", lock):
        if replaced and not block.startswith("[["):
            if block.partition("\n")[0].endswith(".options]"):
                kept.append(block)
            continue
        replaced = False
        tools = tomllib.loads(block).get("tools", {}) if block.startswith("[[tools.") else {}
        for name, entries in tools.items():
            entry = entries[0]
            versions = installed.get(name)
            if versions is None or entry["version"] in versions:
                continue
            replaced = True
            values = {**entry, "version": _newest_for(entry.get("specifiers", []), versions)}
            lines = [f"{key} = {json.dumps(values[key])}\n" for key in ("version", "backend", "specifiers") if key in values]
            block = f"[[tools.{json.dumps(name)}]]\n{''.join(lines)}\n"
        kept.append(block)
    return "".join(kept)


def _newest_for(specifiers: list[str], versions: list[str]) -> str:
    matching = [version for version in versions if any(version.startswith(f"{specifier}.") for specifier in specifiers)]
    return (matching or versions)[-1]


def ensure_tools_installed(mise_bin: Path, *, enabled_tools: tuple[str, ...] | None = None) -> bool:
    """miseは実行時のカレントディレクトリから設定ファイルを探索するため、chezmoi後処理のカレントディレクトリ（配布先ホー
    ム）のままでは作業ツリーの`mise.toml` が対象外になり、そこにだけ定義されたツールが恒久的に未導入のまま残る。
    lockedモードで失敗しても、ロックの書き戻しを招くためlockedを外した再実行はしない。
    pyfltr: allow-comment(外部制約)
    """
    environment = _LOCKED_INSTALL_ENV.copy()
    if enabled_tools is not None:
        environment["MISE_ENABLE_TOOLS"] = ",".join(enabled_tools)
    result = setup_mise_common.run_mise(
        mise_bin,
        ["install", *(enabled_tools or setup_mise_common.LIGHTWEIGHT_TOOLS if dotfiles_mode.is_minimal() else ())],
        timeout=setup_mise_common.MISE_INSTALL_TIMEOUT,
        cwd=working_tree_with_config(),
        extra_env=environment,
    )
    if result is None:
        setup_mise_common.logger.warning(
            log_format.format_status(
                "mise",
                f"`install` が{setup_mise_common.MISE_INSTALL_TIMEOUT}秒以内に終わらないか"
                "起動できず中断した（処理は継続した）。"
                f"{_INSTALL_NEXT_ACTION}",
            ),
        )
        return False
    if result.returncode != 0:
        setup_mise_common.logger.warning(
            log_format.format_status(
                "mise",
                setup_mise_common.with_mise_output(
                    f"`install` に失敗（処理は継続した）。{_install_next_action(result)}", result
                ),
            ),
        )
        return False
    setup_mise_common.logger.info(log_format.format_status("mise", "`install` を実行しました"))
    if not dotfiles_mode.is_minimal():
        installs = _installed_tool_paths(mise_bin, working_tree_with_config())
        if installs is None or not _connect_typescript_lsp(installs):
            return False
    return True


def _stored_target(link: Path) -> Path:
    return Path(os.fspath(link.readlink()).removeprefix("\\\\?\\"))


def _connect_typescript_lsp(installs: dict[Path, tuple[str, str]]) -> bool:
    servers = [path for path, (tool, _) in installs.items() if tool == "npm:typescript-language-server"]
    typescripts = [path for path, (tool, version) in installs.items() if tool == "npm:typescript" and version.startswith("6.")]
    if not servers:
        return True
    try:
        if len(typescripts) != 1:
            raise OSError("現行のTypeScript 6導入先を一意に取得できない")
        source = typescripts[0] / "node_modules" / "typescript"
        # SSH配下のWindowsはRedirectionGuardにより、非管理者が作ったジャンクションの通過をWinError 448で拒否するため、
        # 格納先を読んで実体で確かめる。 pyfltr: allow-comment(外部制約)
        package = source.parent / _stored_target(source) if source.is_symlink() or source.is_junction() else source
        if not (package / "lib" / "tsserver.js").is_file():
            raise OSError(f"tsserver.jsが見つからない: {source}")
        for server in servers:
            link = server / "node_modules" / "typescript"
            linked = link.is_symlink() or link.is_junction()
            if linked:
                previous = _stored_target(link)
                if previous == source:
                    continue
                if (
                    not previous.is_absolute()
                    or previous.parent.name != "node_modules"
                    or previous.name != "typescript"
                    or previous.parent.parent.parent != typescripts[0].parent
                ):
                    if (link / "lib" / "tsserver.js").is_file():
                        continue
                    raise OSError(f"独自リンクを保持した: {link} -> {previous}")
            elif link.exists():
                if (link / "lib" / "tsserver.js").is_file():
                    continue
                raise OSError(f"既存の実体を保持した: {link}")
            temporary = link.with_name(f".typescript-{secrets.token_hex(8)}")
            try:
                if sys.platform == "win32":
                    import _winapi  # noqa: PLC0415 -- Windows専用

                    _winapi.CreateJunction(str(source), str(temporary))
                    if linked:
                        # Windowsの置換は既存のディレクトリ項目へ上書きできない。 pyfltr: allow-comment(外部制約)
                        link.unlink()
                else:
                    temporary.symlink_to(source, target_is_directory=True)
                temporary.replace(link)
            finally:
                temporary.unlink(missing_ok=True)
        return True
    except OSError as error:
        setup_mise_common.logger.warning(
            log_format.format_status(
                "mise",
                f"TypeScript LSPの接続を完了できない（処理は継続した）: {error}。"
                "導入先とリンクの権限・独自設定を確認して`update-dotfiles`を再実行する",
            ),
        )
        return False


def ensure_tool_bin_paths_present(mise_bin: Path, *, keep_gcloud: bool = False) -> bool:
    """`symlink_bins`など配置先を変えるツールオプションは導入時にだけ配置を生成し、導入済みのバージョンへ遡及しない。
    `mise bin-paths --json`は実在しない配置先を含まないため、引数なしの出力を使う。
    pyfltr: allow-comment(外部制約)
    """
    cwd = working_tree_with_config()
    missing = _missing_bin_paths(mise_bin, cwd)
    if not missing:
        return False
    installs = _installed_tool_paths(mise_bin, cwd)
    if installs is None:
        return False

    targets: dict[tuple[str, str], list[Path]] = {}
    for directory in missing:
        owner = _owning_tool(directory, installs)
        if keep_gcloud and owner is not None and owner[0] == "gcloud":
            continue
        if dotfiles_mode.is_minimal() and (owner is None or owner[0] not in setup_mise_common.LIGHTWEIGHT_TOOLS):
            continue
        if owner is None:
            setup_mise_common.logger.warning(
                log_format.format_status(
                    "mise",
                    "実行ファイルの配置先が無いが、導入先を特定できないため再導入しない: "
                    f"{directory}（処理は継続した）。"
                    "`mise bin-paths`と`mise ls --current --installed "
                    "--json`で配置先と導入ツールを確認し、該当ツールを手動導入する",
                ),
            )
            continue
        targets.setdefault(owner, []).append(directory)
    if not targets:
        return False

    changed = False
    for tool, version in targets:
        spec = f"{tool}@{version}"
        # mise 2026.9.17では、ロックにURLがあってもlockedモードの`install --force <ツール>@<バージョン>`は
        # 「No lockfile URL found」で失敗する。
        # 同じmiseでバージョンを明示した再導入はロックファイルを書き戻さないと確かめた。 pyfltr: allow-comment(外部制約)
        result = setup_mise_common.run_mise(
            mise_bin, ["install", "--force", spec], timeout=setup_mise_common.MISE_INSTALL_TIMEOUT, cwd=cwd
        )
        if result is None:
            setup_mise_common.logger.warning(
                log_format.format_status(
                    "mise",
                    f"`install --force {spec}` がタイムアウトまたは例外で中断。手動で`mise install --force {spec}`を実行する",
                ),
            )
            continue
        if result.returncode != 0:
            setup_mise_common.logger.warning(
                log_format.format_status(
                    "mise",
                    setup_mise_common.with_mise_output(
                        f"`install --force {spec}` に失敗（処理は継続した）。"
                        f"{_install_next_action(result)} 手動で`mise install --force {spec}`を実行する。",
                        result,
                    ),
                ),
            )
            continue
        setup_mise_common.logger.info(
            log_format.format_status(
                "mise",
                f"実行ファイルの配置先を再生成するため `install --force {spec}` を実行しました",
            ),
        )
        changed = True

    remaining = _missing_bin_paths(mise_bin, cwd)
    if remaining is None:
        return changed
    for directory in remaining:
        owner = _owning_tool(directory, installs)
        if owner is None or owner not in targets:
            continue
        tool, version = owner
        setup_mise_common.logger.warning(
            log_format.format_status(
                "mise",
                f"{tool}の実行ファイルの配置先が再導入後も見つからない: {directory}。"
                f"手動で`mise install --force {tool}@{version}`を実行する",
            ),
        )
    return changed


def _missing_bin_paths(mise_bin: Path, cwd: Path | None) -> list[Path] | None:
    result = setup_mise_common.run_mise(mise_bin, ["bin-paths"], cwd=cwd)
    if result is None:
        setup_mise_common.logger.warning(
            log_format.format_status(
                "mise",
                "`bin-paths` がタイムアウトまたは例外で中断したため配置先の確認を省いた（処理は継続した）。"
                "`update-dotfiles`を再実行する",
            ),
        )
        return None
    if result.returncode != 0:
        setup_mise_common.logger.warning(
            log_format.format_status(
                "mise",
                setup_mise_common.with_mise_output(
                    "`bin-paths` に失敗したため配置先の確認を省いた（処理は継続した）。"
                    f"`update-dotfiles`を再実行する。{_MISE_REPORT_FALLBACK}",
                    result,
                ),
            ),
        )
        return None
    return [Path(line.strip()) for line in result.stdout.splitlines() if line.strip() and not Path(line.strip()).is_dir()]


def _installed_tool_paths(mise_bin: Path, cwd: Path | None) -> dict[Path, tuple[str, str]] | None:
    result = setup_mise_common.run_mise(mise_bin, ["ls", "--current", "--installed", "--json"], cwd=cwd)
    if result is None:
        setup_mise_common.logger.warning(
            log_format.format_status(
                "mise",
                "`ls --current --installed --json` がタイムアウトまたは例外で中断したため再導入を省いた（処理は継続した）。"
                "`update-dotfiles`を再実行する",
            ),
        )
        return None
    if result.returncode != 0:
        setup_mise_common.logger.warning(
            log_format.format_status(
                "mise",
                setup_mise_common.with_mise_output(
                    "`ls --current --installed --json` に失敗したため再導入を省いた（処理は継続した）。"
                    f"`update-dotfiles`を再実行する。{_MISE_REPORT_FALLBACK}",
                    result,
                ),
            ),
        )
        return None
    try:
        data = json.loads(result.stdout) if result.stdout.strip() else {}
    except json.JSONDecodeError as error:
        setup_mise_common.logger.warning(
            log_format.format_status(
                "mise",
                "`ls --current --installed --json` の出力を解析できないため再導入を省いた（処理は継続した）。"
                f"`update-dotfiles`を再実行する: {error}",
            ),
        )
        return None
    installs: dict[Path, tuple[str, str]] = {}
    if not isinstance(data, dict):
        return installs
    for tool, entries in typing.cast("dict[object, object]", data).items():
        if not isinstance(tool, str) or not isinstance(entries, list):
            continue
        for entry in typing.cast("list[object]", entries):
            if not isinstance(entry, dict):
                continue
            entry_dict = typing.cast("dict[object, object]", entry)
            install_path = entry_dict.get("install_path")
            version = entry_dict.get("version")
            if isinstance(install_path, str) and install_path and isinstance(version, str) and version:
                installs[Path(install_path)] = (tool, version)
    return installs


def _owning_tool(directory: Path, installs: dict[Path, tuple[str, str]]) -> tuple[str, str] | None:
    owners = [install_path for install_path in installs if directory.is_relative_to(install_path)]
    if not owners:
        return None
    return installs[max(owners, key=lambda install_path: len(install_path.parts))]


def ensure_orphan_shims_removed(mise_bin: Path, *, prune_tools: tuple[str, ...] | None = None) -> bool:
    arguments = prune_arguments(mise_bin, tools=prune_tools)
    if arguments is None:
        setup_mise_common.logger.warning(
            log_format.format_status(
                "mise",
                "設定が選ぶバージョンを確かめられないため、使わないバージョンを残した（処理は継続した）。"
                "`update-dotfiles`を再実行する",
            )
        )
        return False
    operation = "`prune -y` "
    next_action = f"`mise prune -y`を手動実行する。{_MISE_REPORT_FALLBACK}"
    if prune_tools is not None:
        operation = "gcloudを除いた整理"
        next_action = "導入済みのgcloudを残すには対象を限定しない整理を行わず、次回の通常更新で再試行する。"
    prune = setup_mise_common.run_mise(mise_bin, arguments, timeout=setup_mise_common.MISE_INSTALL_TIMEOUT)
    if prune is None:
        setup_mise_common.logger.warning(
            log_format.format_status(
                "mise",
                f"{operation}がタイムアウトまたは例外で中断（処理は継続した）。{next_action}",
            ),
        )
        return False
    if prune.returncode != 0:
        setup_mise_common.logger.warning(
            log_format.format_status(
                "mise",
                setup_mise_common.with_mise_output(
                    f"{operation}に失敗（処理は継続した）。{next_action}",
                    prune,
                ),
            ),
        )
        return False
    return reshim(mise_bin)


def reshim(mise_bin: Path) -> bool:
    result = setup_mise_common.run_mise(mise_bin, ["reshim", "--force"])
    if result is None:
        setup_mise_common.logger.warning(
            log_format.format_status(
                "mise",
                "`reshim --force` がタイムアウトまたは例外で中断（処理は継続した）。`mise reshim --force`を手動実行する。"
                f"{_MISE_REPORT_FALLBACK}",
            ),
        )
        return False
    if result.returncode != 0:
        setup_mise_common.logger.warning(
            log_format.format_status(
                "mise",
                setup_mise_common.with_mise_output(
                    f"`reshim --force` に失敗（処理は継続した）。`mise reshim --force`を手動実行する。{_MISE_REPORT_FALLBACK}",
                    result,
                ),
            ),
        )
        return False
    setup_mise_common.logger.info(log_format.format_status("mise", "`reshim --force` を実行しました"))
    return True


def ensure_windows_user_path_has_shims() -> bool:
    localappdata = os.environ.get("LOCALAPPDATA")
    if not localappdata:
        setup_mise_common.logger.info(
            log_format.format_status(
                "mise",
                "LOCALAPPDATA 環境変数が無いため shims 追加をスキップ。対象設定が無いため対応不要",
            ),
        )
        return False

    shims_dir = Path(localappdata) / "mise" / "shims"
    if not shims_dir.is_dir():
        setup_mise_common.logger.info(
            log_format.format_status(
                "mise",
                f"{shims_dir} が無いため shims 追加をスキップ。対象設定が無いため対応不要",
            ),
        )
        return False

    try:
        appended = winutils.append_user_path(setup_mise_common.WINDOWS_SHIMS_ENTRY)
    except OSError as e:
        raise setup_mise_common.SettingError(f"ユーザー PATH の更新に失敗: {e}") from e
    if appended:
        setup_mise_common.logger.info(
            log_format.format_status("mise", f"ユーザー PATH に {setup_mise_common.WINDOWS_SHIMS_ENTRY} を追加しました")
        )
        winutils.broadcast_environment_change()
    else:
        setup_mise_common.logger.info(
            log_format.format_status("mise", f"ユーザー PATH に {setup_mise_common.WINDOWS_SHIMS_ENTRY} は既に登録済み")
        )

    # shimはPATHからmise本体を探して起動するため、本体の配置（WinGetのLinksなど）が現プロセスのPATHになければ併
    # せて加える。 pyfltr: allow-comment(外部制約)
    mise_bin = setup_mise_binary.find_mise_binary()
    with setup_cli_common.PROCESS_PATH_LOCK:
        entries = [entry for entry in os.environ.get("PATH", "").split(os.pathsep) if entry]
        additions = [str(shims_dir)] if str(shims_dir) not in entries else []
        if mise_bin is not None and shutil.which("mise") is None:
            additions.append(str(mise_bin.parent))
        if additions:
            os.environ["PATH"] = os.pathsep.join([*entries, *additions])

    return appended
