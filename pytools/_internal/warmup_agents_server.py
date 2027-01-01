import asyncio
import logging
import os
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from agent_toolkit._agents_server import plugin_root, steward
from agent_toolkit._atk import config_settings, managed_temp
from agent_toolkit._common import (
    dotfiles_mode,
    mcp_environment,
    plugin_manifest,
    process_tree,
    published_distribution,
    windows_security,
)
from agent_toolkit._git import command as git

from pytools._internal import (
    antigravity_plugin,
    claude_common,
    common,
    install_codex_plugins,
    log_format,
    plugin_warmup,
    post_apply_outcome,
)

_TAG = "agent-toolkit warmup"
_SCRIPT_RELATIVE = Path("agent_toolkit") / "agents_server_mcp.py"
_STARTUP_TIMEOUT = 30.0
_REPO_ID = "github.com/ak110/dotfiles"
_UPDATE_ONLY_PREFIXES = (
    "CHEZMOI",
    "DOTFILES_PRUNE_",
    "DOTFILES_PYTOOLS_",
    "DOTFILES_SHOW_CACHE_WAIT",
    "MISE_AUTO_INSTALL",
    "PYTHONIOENCODING",
    "UPDATE_DOTFILES_",
    "UV_LOCK_TIMEOUT",
)
logger = logging.getLogger(__name__)


def run() -> post_apply_outcome.PostApplyOutcome:
    if dotfiles_mode.is_minimal():
        return post_apply_outcome.PostApplyOutcome()
    checkout = common.find_dotfiles_root()
    try:
        registered = _registered_checkout()
    except (OSError, ValueError) as error:
        return post_apply_outcome.PostApplyOutcome(
            failure=f"{_REPO_ID} の永続リポジトリ登録を解決できません ({config_settings.config_file_path()}): {error}",
            next_action=post_apply_outcome.CHECK_UPDATE_LOG,
        )
    checkout_skip = _checkout_skip(checkout, registered)
    if checkout_skip is not None:
        _warn_skip(checkout_skip, registered, checkout)
        return post_apply_outcome.PostApplyOutcome()
    approved: set[Path] = set()

    def targets() -> list[Path]:
        candidates = _targets()
        approved.update(_approved_scripts(registered, candidates))
        paths = []
        for candidate in candidates:
            try:
                physical = candidate.resolve(strict=True)
            except OSError:
                continue
            if physical in approved:
                paths.append(physical)
            elif registered is not None:
                logger.warning("agents_serverの起動確認を省略: %s: 通常のプラグイン配布先と一致しません", candidate)
        return paths

    prepared = plugin_warmup.prepare_targets(targets, tag=_TAG)
    failures = list(prepared.failures)
    commands = []
    for command in prepared.commands:
        try:
            script = Path(command[-1]).resolve(strict=True)
            project = Path(command[command.index("--project") + 1]).resolve(strict=True)
            if script not in approved or script != project / _SCRIPT_RELATIVE:
                raise ValueError("起動対象が登録済みの主チェックアウトまたは通常のプラグイン配布先と一致しません")
        except (OSError, ValueError, IndexError) as error:
            failures.append(f"{command[-1]}: 準備済みの起動対象を検証できません: {error}")
            continue
        commands.append(command)
    if not commands:
        return post_apply_outcome.PostApplyOutcome(
            failure="; ".join(failures) if failures else None,
            next_action=post_apply_outcome.CHECK_UPDATE_LOG if failures else None,
        )
    started = time.monotonic()
    for command in commands:
        common.read_ahead(Path(command[command.index("--project") + 1]))
    outcomes = asyncio.run(_check_targets(commands))
    logger.info("依存とMCPの起動の確認: %.3f秒", time.monotonic() - started, extra=log_format.LOG_ONLY)
    reclaim_errors = [outcome for outcome in outcomes if isinstance(outcome, process_tree.ReclaimError)]
    for command, outcome in zip(commands, outcomes, strict=True):
        if isinstance(outcome, BaseException):
            logger.error("%s の確認に失敗", command[-1], exc_info=outcome, extra=log_format.LOG_ONLY)
            failures.append(f"{command[-1]}: 依存・起動確認に失敗: {_exception_summary(outcome)}")
            continue
        dependency, startup = outcome
        dependency.report(target=log_format.home_short(Path(command[-1])), tag=_TAG)
        if not dependency.ok:
            failures.append(f"{command[-1]}: 依存確認（--check-dependencies）に失敗: {dependency.failure_reason()}")
        if startup is not None:
            if startup.ok:
                logger.info(log_format.format_status(_TAG, startup.message), extra=log_format.LOG_ONLY)
            else:
                failures.append(startup.message)
    if reclaim_errors:
        raise reclaim_errors[0]
    if failures:
        return post_apply_outcome.PostApplyOutcome(
            failure="; ".join(failures),
            next_action=post_apply_outcome.CHECK_UPDATE_LOG,
        )
    plugin_warmup.cleanup_prepared(prepared, approved_commands=commands)
    _replace_steward([command[command.index("--project") + 1] for command in commands])
    return post_apply_outcome.PostApplyOutcome()


def _replace_steward(roots: Sequence[str]) -> None:
    if windows_security.is_elevated_above_user_processes() or (release := steward.newest_release(roots)) is None:
        return
    # 配布先の古いバージョンは次の更新で消えるため、担当と同じく保持する複製から始める。
    # 常駐は次の更新まで動き、担当のシェルへ自分の環境を引き継ぐ。 pyfltr: allow-comment(判断の理由)
    lasting = {name: value for name, value in os.environ.items() if not name.startswith(_UPDATE_ONLY_PREFIXES)}
    try:
        root = plugin_root.resolve_stable_plugin_root(release, independent=True)
    except (OSError, ValueError, managed_temp.ManagedTempError) as error:
        logger.warning(
            "配布物を複製できないため、担当を始める常駐を%sから直接始める: %s", release, error, extra=log_format.LOG_ONLY
        )
        root = release
    if steward.replace_older(root, environment=lasting):
        logger.info(
            log_format.format_status(_TAG, f"担当を始める常駐を{plugin_manifest.required_text(release, 'version')}へ交代"),
            extra=log_format.SHOW,
        )


@dataclass(frozen=True)
class _StartupOutcome:
    ok: bool
    message: str


type _Outcome = tuple[plugin_warmup.CommandOutcome, _StartupOutcome | None] | BaseException


def _exception_summary(error: BaseException) -> str:
    while isinstance(error, BaseExceptionGroup):
        error = error.exceptions[0]
    reason = str(error).partition("\n")[0][:240]
    return f"{type(error).__name__}: {reason}" if reason else type(error).__name__


async def _check_targets(commands: Sequence[Sequence[str]]) -> list[_Outcome]:
    async def check(command: Sequence[str]) -> _Outcome:
        dependency = await plugin_warmup.check_command([*command, "--check-dependencies"])
        if not dependency.ok:
            return dependency, None
        return dependency, await _check_startup(command)

    return await asyncio.gather(*(check(command) for command in commands), return_exceptions=True)


async def _check_startup(command: Sequence[str]) -> _StartupOutcome:
    import anyio  # noqa: PLC0415
    from mcp import ClientSession  # noqa: PLC0415
    from mcp.client.stdio import StdioServerParameters, stdio_client  # noqa: PLC0415

    started = time.monotonic()
    phase = "process-start"
    # 委譲先には公開するツールがないため、担当のシェルから更新した時も、メインの会話として確かめる。
    # pyfltr: allow-comment(判断の理由)
    environment = dict(os.environ)
    mcp_environment.strip_conversation_context(environment)
    parameters = StdioServerParameters(
        command=command[0], args=list(command[1:]), env={**environment, "PYTHONIOENCODING": "utf-8"}
    )
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as errors:
        try:
            with anyio.fail_after(_STARTUP_TIMEOUT):
                async with stdio_client(parameters, errlog=errors) as (read, write), ClientSession(read, write) as client:
                    phase = "initialize"
                    await client.initialize()
                    phase = "tools/list"
                    tools = await client.list_tools()
                    if not tools.tools:
                        raise RuntimeError("MCPの公開ツールが0件")
                    phase = "close"
        except Exception as exc:  # noqa: BLE001  # 公開トランスポートの例外群と標準エラー出力をpost-applyへ伝える。
            errors.seek(0)
            output = errors.read()
            message = f"MCP起動確認に失敗 (段階={phase}、対象={command[-1]}): {_exception_summary(exc)}"
            if reason := plugin_warmup.output_summary(output):
                message += f" / 子の出力: {reason}"
            logger.error(
                "%s (%.1f秒)\n子の出力:\n%s",
                message,
                time.monotonic() - started,
                output,
                exc_info=True,
                extra=log_format.LOG_ONLY,
            )
            return _StartupOutcome(False, message)
    elapsed = time.monotonic() - started
    return _StartupOutcome(True, f"MCPのinitialize・tools/list・終了を確認 ({elapsed:.1f}秒): {command[-1]}")


def _registered_checkout() -> Path | None:
    path = config_settings.persistent_repository_registration(_REPO_ID).get("path")
    return Path(path).resolve(strict=True) if isinstance(path, str) and path else None


def _is_primary_checkout(checkout: Path) -> bool:
    result = git.run(
        ["-C", str(checkout), "rev-parse", "--show-toplevel", "--path-format=absolute", "--git-common-dir"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        return False
    worktree, common_dir = (Path(value).resolve() for value in result.stdout.splitlines())
    return checkout == worktree == common_dir.parent


def _checkout_skip(checkout: Path | None, registered: Path | None) -> str | None:
    if checkout is None:
        return "起動元のチェックアウトを確認できません"
    if registered is not None:
        return None if checkout == registered else "更新元が登録先と一致しません"
    try:
        primary = _is_primary_checkout(checkout)
    except (OSError, ValueError) as error:
        return f"起動元 {checkout} のGit作業ツリーを確認できません: {error}"
    if primary:
        return None
    return "未登録の更新元をGitの主チェックアウトとも確認できません"


def _warn_skip(reason: str, registered: Path | None, checkout: Path | None) -> None:
    logger.warning(
        "agents_serverの起動確認を省略: %s。登録先: %s、更新元: %s。"
        "atk config repos add または atk config repos set の --path で登録を主チェックアウトに合わせ、"
        "通常どおり更新してください。"
        "linked worktreeを登録したまま通常の更新で復旧することには対応していません",
        reason,
        registered if registered is not None else "なし・未確認",
        checkout if checkout is not None else "未確認",
    )


def _approved_scripts(registered: Path | None, installed: Sequence[Path]) -> set[Path]:
    codex_cache = Path(install_codex_plugins.CODEX_HOME, "plugins", "cache", claude_common.MARKETPLACE_NAME, "agent-toolkit")
    published = _published_root()
    approved = set(_checkout_targets(registered))
    for script in installed:
        try:
            project = script.parents[1].resolve(strict=True)
            physical = script.resolve(strict=True)
            if (project == published or project.parent == codex_cache.resolve()) and physical == project / _SCRIPT_RELATIVE:
                approved.add(physical)
        except OSError:
            continue
    return approved


def _published_root() -> Path | None:
    checkout = common.find_dotfiles_root()
    return None if checkout is None else published_distribution.published_root(checkout / "agent-toolkit")


def _checkout_targets(checkout: Path | None) -> tuple[Path, ...]:
    if checkout is None:
        return ()
    toolkit = checkout / "agent-toolkit"
    published = published_distribution.published_root(toolkit)
    if published is None:
        return (toolkit / _SCRIPT_RELATIVE,)
    return (published.parent / antigravity_plugin.PLUGIN_DIRECTORY / _SCRIPT_RELATIVE, toolkit / _SCRIPT_RELATIVE)


def _targets() -> list[Path]:
    published = _published_root()
    codex = plugin_warmup.codex_plugin_script(
        plugin_id=f"agent-toolkit@{claude_common.MARKETPLACE_NAME}",
        plugin_name="agent-toolkit",
        relative_path=_SCRIPT_RELATIVE,
        tag=_TAG,
    )
    return plugin_warmup.existing_targets(
        [
            None if published is None else published / _SCRIPT_RELATIVE,
            codex,
            *_checkout_targets(common.find_dotfiles_root()),
        ],
        tag=_TAG,
    )
