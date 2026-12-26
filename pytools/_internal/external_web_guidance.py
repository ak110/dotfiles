import json
import logging
import os
import shutil
import stat
import subprocess
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Literal

from agent_toolkit._common import dotfiles_mode, private_directory

from pytools._internal import claude_common, common, post_apply_cache

logger = logging.getLogger(__name__)
PLUGIN = "modern-web-guidance@googlechrome"
SOURCE = "GoogleChrome/modern-web-guidance"
# 1.11.0はWindowsでgitへcore.hooksPath=\\.\nulを渡してクローンに失敗するため、動作を確かめたバージョンに固定する。
# pyfltr: allow-comment(外部制約)
SKILLS_CLI = "skills@1.10.1"
_AGY_SKILL = ".gemini/config/skills/modern-web-guidance"


def _restore_claude_registration(path: Path, previous: dict) -> None:
    try:
        current = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError, json.JSONDecodeError:
        current = previous
    if not isinstance(current, dict) or not isinstance(current.get("plugins"), dict):
        current = previous
    plugins = current.setdefault("plugins", {})
    original = previous.get("plugins", {}).get(PLUGIN, [])
    entries = plugins.get(PLUGIN, [])
    if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
        entries = original
    restored = [entry for entry in entries if entry.get("scope") != "user"]
    restored.extend(entry for entry in original if entry.get("scope") == "user")
    if restored:
        plugins[PLUGIN] = restored
    else:
        plugins.pop(PLUGIN, None)
    if not common.atomic_write_json(path, current, tag="web-guidance"):
        raise OSError(f"検証済みプラグインの登録を復元できません: {path}")


def _home(host: str) -> Path:
    variable = "CODEX_HOME" if host == "codex" else "CLAUDE_CONFIG_DIR"
    return Path(os.environ.get(variable, str(Path.home() / (".codex" if host == "codex" else ".claude"))))


def _is_installed(host: str, listing: claude_common.PluginListing | None) -> bool:
    """登録を外してもキャッシュの実体は残るため、実体だけでは判定しない。 pyfltr: allow-comment(外部制約)"""
    if host == "antigravity":
        return (Path.home() / _AGY_SKILL / "SKILL.md").is_file()
    cache = _home(host) / "plugins/cache/googlechrome/modern-web-guidance"
    if not any(cache.glob("*/skills/modern-web-guidance/SKILL.md")):
        return False
    if host == "claude":
        return (
            listing is not None
            and any(isinstance(entry, dict) and entry.get("id") == PLUGIN for entry in listing.plugins)
            and any(isinstance(entry, dict) and entry.get("name") == "googlechrome" for entry in listing.marketplaces)
        )
    try:
        config = tomllib.loads((_home(host) / "config.toml").read_text(encoding="utf-8-sig"))
        return PLUGIN in config["plugins"] and "googlechrome" in config["marketplaces"]
    except OSError, ValueError, KeyError, TypeError:
        return False


def _remove_tree(root: Path) -> None:
    def remove_readonly(function, path, error):
        target = Path(path)
        metadata = target.lstat()
        if (
            function is not os.unlink
            or not isinstance(error, PermissionError)
            or not stat.S_ISREG(metadata.st_mode)
            or not getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_READONLY
            or not target.parent.resolve().is_relative_to(root.resolve())
        ):
            raise error
        target.chmod(metadata.st_mode | stat.S_IWRITE)
        function(path)

    shutil.rmtree(root, onexc=remove_readonly)


def _preserve_cache(host: str, operation: Callable[[], bool]) -> bool:
    home = _home(host)
    registry = home / "plugins/installed_plugins.json"
    previous: dict = {"version": 2, "plugins": {}}
    if host == "claude" and registry.exists():
        previous = json.loads(registry.read_text(encoding="utf-8"))
        if not isinstance(previous, dict) or not isinstance(previous.get("plugins"), dict):
            raise ValueError("Claudeプラグイン登録を復元できる形式で取得できないため更新を保留します")
        entries = previous["plugins"].get(PLUGIN, [])
        if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
            raise ValueError("Claude対象プラグインの登録形式が不正なため更新を保留します")
    root = home / "plugins/cache/googlechrome/modern-web-guidance"
    paths = (
        [path for path in root.iterdir() if path.is_dir() and not common.is_link_like(path)]
        if root.is_dir() and not common.is_link_like(root)
        else []
    )
    # Codexの公開一覧が示すgit marketplace実体も、upgradeで直接書き換えられる。 pyfltr: allow-comment(外部制約)
    marketplace = home / ".tmp/marketplaces/googlechrome"
    if host == "codex" and marketplace.is_dir() and not common.is_link_like(marketplace):
        paths.append(marketplace)
    saved = private_directory.make_temporary(home, ".web-guidance-backup-") if paths else None
    try:
        for number, path in enumerate(paths):
            assert saved is not None
            shutil.copytree(path, saved / str(number), symlinks=True)
        try:
            success = operation()
        except ValueError:
            success = False
        for number, path in enumerate(paths):
            if not success or not path.exists():
                assert saved is not None
                if common.is_link_like(path):
                    common.remove_link_like(path)
                elif path.is_file():
                    path.unlink()
                elif path.is_dir():
                    _remove_tree(path)
                shutil.copytree(saved / str(number), path, symlinks=True)
        if not success and host == "claude":
            _restore_claude_registration(registry, previous)
    except OSError as error:
        logger.warning(
            "旧プラグインキャッシュの復旧用実体を保持: %s (%s)。このパスを保持してdotfiles作者へ報告する", saved, error
        )
        raise
    else:
        if saved is not None:
            _remove_tree(saved)
    return success


def _run_agy(executable: Path) -> bool:
    destination = Path.home() / _AGY_SKILL
    destination.parent.mkdir(parents=True, exist_ok=True)
    with private_directory.temporary(destination.parent, ".web-guidance-") as staging:
        result = common.run_subprocess(
            [
                str(executable),
                "--yes",
                SKILLS_CLI,
                "add",
                SOURCE,
                "--global",
                "--agent",
                "antigravity",
                "--skill",
                "modern-web-guidance",
                "--yes",
                "--copy",
            ],
            timeout=300,
            tag="web-guidance",
            env_overrides={
                "HOME": str(staging),
                "USERPROFILE": str(staging),
                "DISABLE_TELEMETRY": "1",
                "NPM_CONFIG_USERCONFIG": os.environ.get("NPM_CONFIG_USERCONFIG", str(Path.home() / ".npmrc")),
            },
        )
        source = staging / _AGY_SKILL
        if result is None or result.returncode:
            raise ValueError(f"skills CLIの取得に失敗しました: {common.format_cli_error(result)}")
        if not (source / "SKILL.md").is_file():
            raise ValueError("導入後のスキル実体を確認できません")
        backup = staging / "previous"
        had_previous = destination.exists() or destination.is_symlink()
        if had_previous:
            destination.rename(backup)
        try:
            source.rename(destination)
        except OSError:
            if had_previous:
                backup.rename(destination)
            raise
    return True


def _verify_plugin(host: str, execute: Callable[[list[str]], subprocess.CompletedProcess[str] | None]) -> bool:
    result = execute(["plugin", "list", "--json", *(["--marketplace", "googlechrome"] if host == "codex" else [])])
    if result is None or result.returncode:
        raise ValueError(f"導入後の状態を取得できません: {common.format_cli_error(result)}")
    data = json.loads(result.stdout)
    entries = data.get("installed") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        raise ValueError("導入後の状態の形式が不正です")
    verified = False
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("pluginId", entry.get("id")) != PLUGIN:
            continue
        version = entry.get("version")
        path = entry.get("installPath", entry.get("path"))
        source = entry.get("source")
        if not isinstance(path, str) and isinstance(source, dict):
            path = source.get("path")
        if entry.get("enabled") is True and isinstance(version, str) and version and isinstance(path, str):
            root = Path(path)
            verified = all(
                (root / "skills" / name / "SKILL.md").is_file() for name in ("modern-web-guidance", "chrome-extensions")
            )
        if verified:
            break
    if not verified:
        raise ValueError("導入後の有効状態・バージョン・2スキルの実体を確認できません")
    return True


def run(host: Literal["claude", "codex", "antigravity"], listing: claude_common.PluginListing | None = None) -> bool:
    if dotfiles_mode.is_minimal():
        return False
    refresh_record = f"modern-web-guidance-{host}"
    if post_apply_cache.external_is_fresh(refresh_record) and _is_installed(host, listing):
        return False
    # Nodeはmise shimが唯一の提供元になり得る。 pyfltr: allow-comment(外部制約)
    executable = {
        "antigravity": lambda: shutil.which("npx"),
        "claude": claude_common.resolve_claude,
        "codex": lambda: common.resolve_executable("codex"),
    }[host]()
    if executable is None:
        return False
    executable = Path(executable)

    def execute(args: list[str]) -> subprocess.CompletedProcess[str] | None:
        return common.run_subprocess(
            [str(executable), *args],
            timeout=300,
            tag="web-guidance",
            env_overrides={"DISABLE_TELEMETRY": "1"},
        )

    def command(args: list[str]) -> bool:
        result = execute(args)
        if result is None or result.returncode != 0:
            logger.warning("Modern Web Guidance CLI: %s: %s", args, common.format_cli_error(result))
        return result is not None and result.returncode == 0

    try:
        if host == "antigravity":
            changed = _run_agy(executable)
        else:
            if host == "claude":
                if listing is None:
                    raise ValueError("導入状態を取得できません")
                entries: object = listing.plugins
                markets: object = listing.marketplaces
            else:
                result = execute(["plugin", "list", "--json", "--marketplace", "googlechrome"])
                if result is None or result.returncode != 0:
                    raise ValueError(f"導入状態を取得できません: {common.format_cli_error(result)}")
                data = json.loads(result.stdout)
                entries = data.get("installed") if isinstance(data, dict) else data
                markets = None
            if not isinstance(entries, list):
                raise ValueError("導入状態の形式が不正です")
            installed = [
                entry for entry in entries if isinstance(entry, dict) and entry.get("pluginId", entry.get("id")) == PLUGIN
            ]
            if any(entry.get("enabled") is False for entry in installed):
                return False
            if markets is None:
                result = execute(["plugin", "marketplace", "list", "--json"])
                if result is None or result.returncode != 0:
                    raise ValueError(f"マーケットプレイス一覧を取得できません: {common.format_cli_error(result)}")
                data = json.loads(result.stdout)
                markets = data.get("marketplaces") if isinstance(data, dict) else data
            if not isinstance(markets, list):
                raise ValueError("マーケットプレイス一覧の形式が不正です")
            registered = any(isinstance(entry, dict) and entry.get("name") == "googlechrome" for entry in markets)
            operation = ["upgrade" if host == "codex" else "update", "googlechrome"] if registered else ["add", SOURCE]
            args = (
                ["plugin", "add", PLUGIN]
                if host == "codex"
                else ["plugin", "update" if installed else "install", PLUGIN, "--scope=user"]
            )
            if host == "claude" and installed and registered:
                if not command(["plugin", "marketplace", *operation]):
                    raise ValueError("マーケットプレイスを更新できません")
                latest = claude_common.advertised_version(markets, "googlechrome", PLUGIN.partition("@")[0])
                if latest is not None and all(entry.get("version") == latest for entry in installed):
                    post_apply_cache.mark_external_refreshed(refresh_record)
                    return False
                operation = []
            changed = _preserve_cache(
                host,
                lambda: (
                    (not operation or command(["plugin", "marketplace", *operation]))
                    and command(args)
                    and _verify_plugin(host, execute)
                ),
            )
        if not changed:
            raise ValueError("導入または更新に失敗しました")
        post_apply_cache.mark_external_refreshed(refresh_record)
        return True
    except (ValueError, OSError) as error:
        logger.warning("Modern Web Guidance: %s。既存配置を削除せずagent-basicsを利用する。update-dotfilesで再試行する", error)
        return False
