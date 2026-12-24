"""`chezmoi apply`後処理のエントリポイント。

各ステップは独立して動作し、途中で失敗しても他のステップは継続する。
ステップ間の順序は先行工程の宣言（`_StepSpec.after`）で表し、互いの成果を使わない
ステップは同時に実行する。画面には各ステップの出力を列挙順にまとめて表示する。
同時実行は2026-11-11の測定で維持を決めた（同じcommit・同じホストで交互に実行し、同時実行は17.3〜23.7秒、
同時1工程の実行は31.4〜45.5秒で、平均の差16.4秒が同じ条件の回の幅を超えた）。  pyfltr: allow-comment
"""

import argparse
import contextlib
import functools
import io
import logging
import os
import sys
import threading
import time
import traceback
import types
from collections.abc import Callable, Generator, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from pathlib import Path

import filelock
from agent_toolkit._atk.environment import is_human_terminal
from agent_toolkit._common import dotfiles_mode, process_tree
from agent_toolkit._common.diagnostic_redaction import redact_secrets
from agent_toolkit._git.environment import REPOSITORY_NAMES

from pytools import update_ssh_config
from pytools._internal import (
    antigravity_plugin,
    apply_dotfiles_plugins,
    cleanup_user_path,
    codex_plugin_manifests,
    common,
    external_web_guidance,
    install_claude_plugins,
    install_codex_plugins,
    install_libarchive,
    install_opencode_toolkit,
    log_format,
    obfuscate_config_secrets,
    post_apply_outcome,
    prune_agents_generations,
    prune_claude_plugin_cache,
    prune_codex_sessions,
    prune_foreign_tools,
    prune_installation,
    remove_codex_claude_mcp,
    remove_legacy_codex_mcp_from_claude,
    removed_paths,
    restore_agent_toolkit_acl,
    restore_codex_logs,
    setup_agy_cli,
    setup_atk_launcher,
    setup_atk_serve,
    setup_bin_path,
    setup_claude_cli,
    setup_codex_cli,
    setup_codex_links,
    setup_commit_hook,
    setup_desktop_commander_mcp,
    setup_git_linux,
    setup_git_windows,
    setup_herdr_cli,
    setup_media_remote,
    setup_mise,
    setup_msys_env,
    setup_opencode_cli,
    setup_registry,
    setup_sendto_shortcuts,
    setup_statusline_binary,
    setup_tmpfiles_clean,
    setup_tmux_plugins,
    setup_user_env,
    sync_report,
    update_claude_settings,
    update_gemini_settings,
    update_log,
    update_npmrc,
    update_vscode_settings,
    warmup_agents_server,
)

logger = logging.getLogger(__name__)

_UPDATE_LOG_PATH = update_log.LOG_PATH
_UPDATE_RUN_ID_ENV = "UPDATE_DOTFILES_RUN_ID"
_UPDATE_LOG_MAX_BYTES = 2 * 1024 * 1024
_UPDATE_LOG_BACKUP_COUNT = 3

_RUNNING_NOTICE_SECONDS = 60.0


def _run_id() -> str:
    return os.environ.get(_UPDATE_RUN_ID_ENV, f"post-apply-{os.getpid()}")


class _DiagnosticFormatter(logging.Formatter):
    def formatMessage(self, record: logging.LogRecord) -> str:  # noqa: N802 -- logging.Formatterの契約
        if update_log.is_step_diagnostic(record):
            record.message = update_log.STEP_DIAGNOSTIC + record.message
        return super().formatMessage(record)

    def format(self, record: logging.LogRecord) -> str:
        return redact_secrets(super().format(record))


class _BelowWarningFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno < logging.WARNING


class _ScreenFilter(logging.Filter):
    def __init__(self, *, updating: bool, persistent_log_ready: bool) -> None:
        super().__init__()
        self.updating = updating
        self.persistent_log_ready = persistent_log_ready

    def filter(self, record: logging.LogRecord) -> bool:
        if log_format.is_log_only(record):
            return not self.persistent_log_ready and record.levelno >= logging.WARNING
        if self.updating and record.levelno < logging.WARNING:
            return getattr(record, log_format.LOG_ONLY_ATTR, None) is False

        return not (record.levelno < logging.WARNING and (record.name == "httpx" or record.name.startswith("httpx.")))


@contextlib.contextmanager
def _configure_logging() -> Generator[update_log.ProcessSafeRotatingFileHandler | None]:
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="backslashreplace")
    with contextlib.ExitStack() as cleanup:
        formatter = logging.Formatter("  %(message)s")
        stdout_handler = logging.StreamHandler(sys.stdout)
        cleanup.callback(stdout_handler.close)
        stdout_handler.setLevel(logging.DEBUG)
        stdout_handler.addFilter(_BelowWarningFilter())
        stdout_handler.setFormatter(formatter)
        stderr_handler = logging.StreamHandler(sys.stderr)
        cleanup.callback(stderr_handler.close)
        stderr_handler.setLevel(logging.WARNING)
        stderr_handler.setFormatter(formatter)
        run_id = _run_id()
        handlers: list[logging.Handler] = [stdout_handler, stderr_handler]
        file_handler = None
        try:
            _UPDATE_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            file_handler = update_log.ProcessSafeRotatingFileHandler(
                _UPDATE_LOG_PATH,
                max_bytes=_UPDATE_LOG_MAX_BYTES,
                backup_count=_UPDATE_LOG_BACKUP_COUNT,
                encoding="utf-8",
                diagnostic_hint=(
                    ""
                    if _UPDATE_RUN_ID_ENV in os.environ
                    else f"  post-applyの永続ログ: {_UPDATE_LOG_PATH}（run={run_id}、"
                    f"世代移動後は .1 から .{_UPDATE_LOG_BACKUP_COUNT}）"
                ),
            )
        except OSError as error:
            print(f"  post-applyの永続ログを開始できませんでした: {error}。この標準エラーに診断を表示します。", file=sys.stderr)
        else:
            cleanup.callback(file_handler.close)
            file_handler.setLevel(logging.INFO)
            file_handler.setFormatter(_DiagnosticFormatter(f"%(asctime)s run={run_id} %(levelname)s %(message)s"))
            handlers.append(file_handler)
        updating = file_handler is not None and (_UPDATE_RUN_ID_ENV in os.environ or "DOTFILES_PRUNE_READY_FILE" in os.environ)
        screen_filter = _ScreenFilter(updating=updating, persistent_log_ready=file_handler is not None)
        stdout_handler.addFilter(screen_filter)
        stderr_handler.addFilter(screen_filter)
        root_logger = logging.getLogger()
        previous_handlers = root_logger.handlers.copy()
        previous_level = root_logger.level
        cleanup.callback(root_logger.setLevel, previous_level)
        cleanup.callback(setattr, root_logger, "handlers", previous_handlers)
        root_logger.handlers[:] = handlers
        root_logger.setLevel(logging.INFO)
        yield file_handler


@dataclass
class _StepResult:
    name: str
    ok: bool
    changed: bool
    notices: tuple[post_apply_outcome.PostApplyNotice, ...] = ()
    # 失敗の内容は同期結果の記録へ残すため、ログ出力とは別に保持する。
    reason: str | None = None
    detail: str | None = None
    deferred: bool = False
    postponed: str | None = None

    reclaim_failed: bool = False
    warned: bool = False


@dataclass(frozen=True)
class _StepSpec:
    """post-applyの1ステップ。

    `after`は開始前に完了している必要があるステップ名、`after_all_preceding`は列挙順で前にある
    全ステップを先行工程とする指定、`platforms`は実行対象の`sys.platform`値（空なら全OS）を表す。
    `after`は、同じ資源（設定ファイル、PATH、npmとmiseの管理領域、plugin cache、`agent-toolkit/`、依存環境のデータ領域、
    systemd、codexプロセスの稼働判定。サービスの再起動などで間接的に書き換えるものを含む）を扱う工程の組と、
    先行工程が導入する実行ファイルを使う工程に宣言する。  pyfltr: allow-comment
    `host_resources`は、HOMEで解決されない実機の共有資源（systemdのユーザーマネージャー、`/dev/shm`など）を
    操作するステップであることを表す。HOMEを差し替えた実行（手動観測やテスト）ではこのステップを実行しない。
    `systemctl --user`は`XDG_RUNTIME_DIR`とD-Busで接続先を決めるため、HOMEの差し替えでは隔離できない。
    `run`の戻り値と失敗の分類の基準は`post_apply_outcome.PostApplyOutcome`が定める。
    対象OSは`platforms`だけで宣言し、`run`の側では対象OSを判定しない。
    """

    name: str
    run: Callable[[], post_apply_outcome.PostApplyOutcome]
    after: tuple[str, ...] = ()
    after_all_preceding: bool = False
    platforms: tuple[str, ...] = ()
    host_resources: bool = False
    full_only: bool = False


def _sync_codex_plugin_manifests() -> post_apply_outcome.PostApplyOutcome:
    root = codex_plugin_manifests.repo_root()
    setup = setup_atk_launcher.setup_atk_launcher(root)
    projected = codex_plugin_manifests.sync_install(
        root, published_head=os.environ.get(codex_plugin_manifests.PUBLISHED_HEAD_ENV) or None
    )
    notices = setup.notices
    if projected.held_commits:
        notices += (
            post_apply_outcome.PostApplyNotice(
                f"dotfilesのHEADに追跡先へ未pushのcommitが{projected.held_commits}件あるため、"
                "ローカル導入用の配布物の更新を見送り、公開中の配布物を残した。"
                "pushするか上流へ合わせてから`update-dotfiles`を再実行すると更新する。"
            ),
        )
    if projected.uncommitted_files:
        notices += (
            post_apply_outcome.PostApplyNotice(
                f"agent-toolkitとagent-basicsの未commitの変更{projected.uncommitted_files}件は、配布物に入れていない。"
                "使うには、commitしてpushしてから`update-dotfiles`を再実行する。"
            ),
        )
    if projected.kept_reason is not None:
        notices += (
            post_apply_outcome.PostApplyNotice(
                f"{projected.kept_reason}ため、ローカル導入用の配布物を作り直さず、公開中の配布物を残した。"
                "古い版へ戻さないための扱いで、次の検収済み公開で更新する。",
                warning=False,
            ),
        )
    return replace(setup, changed=setup.changed or projected.changed, notices=notices)


def _install_antigravity_web_guidance() -> post_apply_outcome.PostApplyOutcome:
    """Antigravityへ対象を限定した外部Web品質スキルを導入する。"""
    return post_apply_outcome.PostApplyOutcome(changed=external_web_guidance.run("antigravity"))


_STAGE_DEADLINE_ENV = "UPDATE_DOTFILES_STAGE_DEADLINE"
"""`update-dotfiles`がこの段を打ち切る時刻（UNIX時刻の秒）。単独の実行では無い。  pyfltr: allow-comment"""

_AFTER_UPDATES_SECONDS = 120.0
"""更新の期限から段の打ち切りまでに、使えるかの確認と後の工程（PATHの整理など）を終える時間。  pyfltr: allow-comment"""


def _update_deadline() -> float | None:
    value = os.environ.get(_STAGE_DEADLINE_ENV)
    if value is None:
        return None
    return time.monotonic() + float(value) - time.time() - _AFTER_UPDATES_SECONDS


def _no_notices() -> tuple[post_apply_outcome.PostApplyNotice, ...]:
    return ()


@dataclass(frozen=True)
class _Update:
    """期限までに終わらなければ次回へ見送る、導入済みのツールの更新。  pyfltr: allow-comment"""

    target: str
    update: Callable[[], post_apply_outcome.PostApplyOutcome]
    is_installed: Callable[[], bool]
    is_usable: Callable[[], bool]
    postponed_notices: Callable[[], tuple[post_apply_outcome.PostApplyNotice, ...]] = _no_notices
    """見送った時だけ添える、使えない範囲の案内。  pyfltr: allow-comment"""


def _run_update(spec: _Update) -> post_apply_outcome.PostApplyOutcome:
    installed = spec.is_installed()
    started = False
    try:
        with common.deadline(_update_deadline()):
            started = True
            return spec.update()
    except common.DeadlineError:
        if not installed:
            return post_apply_outcome.PostApplyOutcome()
        if started and not spec.is_usable():
            return post_apply_outcome.PostApplyOutcome(
                failure=f"時間内に終わらず更新を止めた後、{spec.target}を使えることを確かめられない",
                next_action="通信が安定してから`update-dotfiles`を再実行する",
            )
    logger.info("    時間内に終わらないため、%sの更新を次回へ見送った", spec.target)
    return post_apply_outcome.PostApplyOutcome(postponed=spec.target, notices=spec.postponed_notices())


def _update_step(name: str, spec: _Update, *, platforms: tuple[str, ...] = (), full_only: bool = True) -> _StepSpec:
    return _StepSpec(
        name, functools.partial(_run_update, spec), after_all_preceding=True, platforms=platforms, full_only=full_only
    )


def _cli_update(target: str, module: types.ModuleType) -> _Update:
    return _Update(target, module.update, module.is_installed, module.is_usable)


_WINDOWS = ("win32",)
_LINUX = ("linux",)
_MISE = "mise セットアップ"
_MISE_UPDATE = "mise 管理ツールの更新"
_CODEX_CLI = "Codex CLI の導入"
_CODEX_CLI_UPDATE = "Codex CLI の更新"
_CLAUDE_CLI = "Claude Code CLI の導入"
_AGY_CLI = "Antigravity CLI の導入"
_AGY_PLUGIN = "Antigravity plugin の生成と登録"
_OPENCODE_CLI = "OpenCode CLI の導入"
_GEMINI_SETTINGS = "Gemini 設定"
_CLAUDE_PLUGIN = "Claude Code plugin のインストール"
_CODEX_PLUGIN = "Codex plugin のインストール"
_CODEX_LINKS = "Codex リンクの同期"
_CLEANUP = "旧配布物の削除"
_NPM_SUPPLY_CHAIN = "npm/pnpm サプライチェーン対策"
_BIN_PATH = "bin PATH 登録 (Windows)"
_CODEX_LOGS = "Codex 診断ログの通常ストレージ復元 (Linux)"
_CODEX_CLAUDE_MCP = "Codex の Claude MCP 登録削除"
_CODEX_SNAPSHOT = "Codex plugin snapshot の生成"
_LEGACY_CODEX_MCP = "旧Codex User scope MCP登録の移行"
_ATK_SERVE = "atk serve の導入設定"
_AGENTS_WARMUP = "agents_serverのuv環境ウォームアップ"
_ATK_ACL = "agent-toolkit 状態ディレクトリのACL修復 (Windows)"
_FOREIGN_TOOLS = "mise 管理ツールと重複する導入物の削除"

# 先行工程は、同じ資源（設定ファイルの読み書き、プロセスとユーザーのPATH、npmとmiseの管理領域、
# plugin cache、Claude Code pluginの複製元である`agent-toolkit/`（`.venv`を含む）、systemd、
# codexプロセスの稼働判定）を扱うステップの組と、先行ステップが導入する実行ファイルを使うステップへ宣言する。
# 資源は子プロセスやサービスの再起動を経由して間接的に書き換える場合も含める。
# 宣言のないステップは他と同時に実行してよい。
DEFAULT_STEPS: list[_StepSpec] = [
    _StepSpec(_BIN_PATH, setup_bin_path.run, platforms=_WINDOWS),
    _StepSpec("MSYS 環境変数 (Windows)", setup_msys_env.run, platforms=_WINDOWS),
    _StepSpec("user.env 環境変数 (Windows)", setup_user_env.run, platforms=_WINDOWS),
    _StepSpec(_ATK_ACL, restore_agent_toolkit_acl.run, platforms=_WINDOWS),
    _StepSpec("VSCode 設定", update_vscode_settings.run),
    _StepSpec("SSH config", update_ssh_config.run),
    _StepSpec(_CLEANUP, removed_paths.cleanup),
    _StepSpec(_NPM_SUPPLY_CHAIN, update_npmrc.run),
    # Windowsでは bin PATH 登録と同じユーザーPATHを読んで書き戻す。
    _StepSpec(_MISE, setup_mise.run, after=(_NPM_SUPPLY_CHAIN, _BIN_PATH)),
    _StepSpec(_FOREIGN_TOOLS, prune_foreign_tools.run, after=(_MISE, _BIN_PATH)),
    _StepSpec("pnpm サプライチェーン対策", update_npmrc.configure_pnpm, after=(_MISE, _FOREIGN_TOOLS)),
    # miseのinstalls・shimsを操作し、codexを起動するため診断ログの復元後に実行する。
    _StepSpec(_CODEX_CLI, setup_codex_cli.run, after=(_MISE, _CODEX_LOGS), full_only=True),
    _StepSpec(_CODEX_CLAUDE_MCP, remove_codex_claude_mcp.run, after=(_CODEX_CLI,), full_only=True),
    _StepSpec(_CLAUDE_CLI, setup_claude_cli.run, after=(_MISE,), full_only=True),
    _StepSpec(_AGY_CLI, setup_agy_cli.run, full_only=True),
    _StepSpec(_OPENCODE_CLI, setup_opencode_cli.run, after=(_MISE, _CODEX_CLI, _CLAUDE_CLI), full_only=True),
    _StepSpec("OpenCode toolkit の同期", install_opencode_toolkit.run, after=(_OPENCODE_CLI,), full_only=True),
    _StepSpec("Herdr CLI の導入", setup_herdr_cli.run, full_only=True),
    _StepSpec(_CODEX_LINKS, setup_codex_links.run, full_only=True),
    _StepSpec(
        _CODEX_LOGS, restore_codex_logs.run, after=(_CODEX_LINKS,), platforms=_LINUX, host_resources=True, full_only=True
    ),
    _StepSpec("Git の版の確認 (Linux)", setup_git_linux.run, platforms=_LINUX),
    _StepSpec("tmux プラグインの導入 (Linux)", setup_tmux_plugins.run, platforms=_LINUX),
    _StepSpec(_CODEX_SNAPSHOT, _sync_codex_plugin_manifests, after=(_CODEX_CLI,), full_only=True),
    _StepSpec(_CLAUDE_PLUGIN, install_claude_plugins.run, after=(_CLAUDE_CLI, _CODEX_SNAPSHOT), full_only=True),
    # 更新後に installed_plugins.json が参照するプラグインを現行として判定する。
    _StepSpec("Claude Code plugin cache の旧版削除", prune_claude_plugin_cache.run, after=(_CLAUDE_PLUGIN,), full_only=True),
    # 稼働判定の前にCodex CLI工程とMCP照会を終え、後続のwarmupのCodex照会と重ねない。
    # 診断ログの稼働判定もCodex CLI工程より先に終わるため、この順序を共有する。
    _StepSpec(
        _CODEX_PLUGIN,
        install_codex_plugins.run,
        after=(_CODEX_CLAUDE_MCP, _CODEX_SNAPSHOT, _CODEX_LINKS, _CLEANUP),
        full_only=True,
    ),
    _StepSpec(
        _AGENTS_WARMUP, warmup_agents_server.run, after=(_CLAUDE_PLUGIN, _CODEX_PLUGIN, _AGY_PLUGIN, _ATK_ACL), full_only=True
    ),
    # 新しい版のMCPが動くことを確かめた後に、古い版の管理サービスへ終了を求める。 pyfltr: allow-comment
    _StepSpec("agents_server 旧世代の片付け", prune_agents_generations.run, after=(_AGENTS_WARMUP,), full_only=True),
    # 旧世代の片付けの後に、旧版の読み手が残っていないかを判定する。 pyfltr: allow-comment
    _StepSpec(
        "atk config の資格情報の難読化", obfuscate_config_secrets.run, after=("agents_server 旧世代の片付け",), full_only=True
    ),
    _StepSpec(_LEGACY_CODEX_MCP, remove_legacy_codex_mcp_from_claude.run, after=(_CLAUDE_CLI, _CODEX_PLUGIN), full_only=True),
    # settings.json（plugin導入）と~/.claude.json（MCP移行）を読んでマージして書き戻す。
    _StepSpec("Claude 設定", update_claude_settings.run, after=(_CLAUDE_PLUGIN, _LEGACY_CODEX_MCP), full_only=True),
    _StepSpec(_GEMINI_SETTINGS, update_gemini_settings.run, full_only=True),
    _StepSpec(
        _AGY_PLUGIN,
        antigravity_plugin.run,
        after=(_AGY_CLI, _CODEX_SNAPSHOT, _GEMINI_SETTINGS),
        full_only=True,
    ),
    _StepSpec("Antigravity Web品質ガイド", _install_antigravity_web_guidance, after=(_AGY_CLI,), full_only=True),
    _StepSpec("libarchive (Windows)", install_libarchive.run, after=(_MISE,), platforms=_WINDOWS),
    # claude-statuslineの開発ビルドの取得はmise経由でcargoを使うため、Codex CLI工程のmise操作の後に行う。
    _StepSpec("claude-statusline バイナリの取得", setup_statusline_binary.run, after=(_CODEX_CLI,), full_only=True),
    # サービスの再起動は`<dotfiles>/agent-toolkit/scripts/launch.py`から配布物を起動するため、
    # `claude plugin install`・`update`が同じ`agent-toolkit/`を複製し終えてから実行する。
    _StepSpec(
        _ATK_SERVE,
        setup_atk_serve.run,
        after=(_CLAUDE_PLUGIN, _AGENTS_WARMUP),
        host_resources=True,
        full_only=True,
    ),
    _StepSpec(
        "一時ファイルの経過削除タイマー セットアップ (Linux)",
        setup_tmpfiles_clean.run,
        after=(_ATK_SERVE,),
        platforms=_LINUX,
        host_resources=True,
    ),
    _StepSpec("Windowsレジストリ設定", setup_registry.run, platforms=_WINDOWS),
    _StepSpec("SendTo ショートカット (Windows)", setup_sendto_shortcuts.run, platforms=_WINDOWS),
    _StepSpec("メディアリモコン自動起動 (Windows/media_remote)", setup_media_remote.run, platforms=_WINDOWS),
    _StepSpec("dotfilesプラグインの反映", apply_dotfiles_plugins.run, after_all_preceding=True),
    # 導入済みのツールの更新は、回線が遅い日にも上の工程が終わるよう、最後に1つずつ期限付きで行う。  pyfltr: allow-comment
    # 1つずつ行うのは、npmとmiseの管理領域を同時に書き換えないためである。  pyfltr: allow-comment
    _update_step(_CODEX_CLI_UPDATE, _cli_update("Codex CLI", setup_codex_cli)),
    _update_step("Claude Code CLI の更新", _cli_update("Claude Code CLI", setup_claude_cli)),
    # Linuxの更新は、Antigravity CLI自身が行う。  pyfltr: allow-comment
    _update_step("Antigravity CLI の更新", _cli_update("Antigravity CLI", setup_agy_cli), platforms=_WINDOWS),
    _update_step("Herdr CLI の更新", _cli_update("Herdr CLI", setup_herdr_cli)),
    _update_step(
        _MISE_UPDATE,
        replace(_cli_update("miseとmiseが管理するツール", setup_mise), postponed_notices=setup_mise.working_tree_notices),
        full_only=False,
    ),
    # 作業ツリーのlockが指す版のprekを使う。  pyfltr: allow-comment
    _StepSpec("dotfiles の commit・push 検査 hook", setup_commit_hook.run, after=(_MISE_UPDATE,)),
    # codex deleteは稼働中のCodexと数えられるため、稼働判定を使うplugin工程とCLIの更新の後に起動する。 pyfltr: allow-comment
    _StepSpec("Codex 古いセッションの削除", prune_codex_sessions.run, after=(_CODEX_PLUGIN, _CODEX_CLI_UPDATE), full_only=True),
    # Gitを使う他の工程が全て終わってから更新する。  pyfltr: allow-comment
    # 確認の後に動くGitのインストーラーは管理者の権限を持つため、  pyfltr: allow-comment
    # 期限で`winget`を止めても、そのまま終わりうる。  pyfltr: allow-comment
    _update_step(
        "Git の更新 (Windows)",
        _Update("Git for Windows", setup_git_windows.run, setup_git_windows.is_installed, setup_git_windows.is_usable),
        platforms=_WINDOWS,
        full_only=False,
    ),
    # bootstrapが止めたタスクを、miseの更新（mise.exeの`winget upgrade`）を含む他の工程の後に再開する。  pyfltr: allow-comment
    _StepSpec(
        "DesktopCommanderBridge・McpAuthProxy (Windows/desktop_commander_mcp)",
        setup_desktop_commander_mcp.run,
        after_all_preceding=True,
        platforms=_WINDOWS,
    ),
    _StepSpec("ユーザー PATH 整理 (Windows)", cleanup_user_path.run, after_all_preceding=True, platforms=_WINDOWS),
]


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: Callable[[], tuple[list[_StepResult], list[str]]] | None = None,
) -> None:
    parser = argparse.ArgumentParser(description="chezmoi apply後のdotfiles設定を更新する。")
    parser.add_argument(
        "--allow-non-canonical-root",
        action="store_true",
        help="linked worktreeからの実行を明示的に許可する",
    )
    parser.add_argument("--mode", choices=dotfiles_mode.MODES, help="導入モードを保存して適用する")
    parser.add_argument("--prune", action="store_true", help="互換入力。不要ツールとキャッシュは通常更新でも整理する")
    parser.add_argument("--no-sudo", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--prune-only", action="store_true", help="更新後に不要な導入済みツールとキャッシュだけを削除する")
    parser.add_argument("--prune-only-if-minimal", action="store_true", help="互換入力。モードによらず更新後の整理を実行する")
    parser.add_argument("--published-head", help=argparse.SUPPRESS)
    parser.add_argument("--internal-uv-cache-maintenance", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(prune_codex_sessions.INTERNAL_OPTION, action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args([] if runner is not None and argv is None else argv)
    if args.published_head is not None and not args.prune_only_if_minimal:
        parser.error("--published-headはupdate-dotfilesで指定してください")
    if args.internal_uv_cache_maintenance:
        # 整理が起動した独立プロセス。モードは起動元が環境変数で渡す。
        with _configure_logging():
            prune_installation.maintain_caches()
        return
    if args.internal_codex_session_prune:
        with _configure_logging():
            prune_codex_sessions.maintain()
        return
    if args.prune_only and (args.prune or args.mode is not None):
        parser.error("--prune-onlyは--pruneおよび--modeと同時に指定できません")
    if args.prune_only and args.prune_only_if_minimal:
        parser.error("--prune-onlyと--prune-only-if-minimalは同時に指定できません")
    dotfiles_mode.select(args.mode)
    if runner is None:
        # どの工程も対象をcwdか`-C`で選ぶため、呼び出し元のリポジトリの指定を子へ渡さない。  # pyfltr: allow-comment
        for name in REPOSITORY_NAMES:
            os.environ.pop(name, None)
        root = common.find_dotfiles_root()
        if root is None:
            print(
                "dotfilesの実行ルートを特定できませんでした。"
                "次の操作: dotfilesのGit作業ツリーへ移動し、git statusを確認してdotfiles-post-applyを再実行してください。",
                file=sys.stderr,
            )
            sys.exit(2)
        git_result = common.run_subprocess(["git", "-C", str(root), "rev-parse", "--path-format=absolute", "--git-common-dir"])
        if git_result is None or git_result.returncode != 0:
            detail = common.format_cli_error(git_result)
            print(
                f"正規のdotfilesルートを特定できませんでした: {root}: {detail}。"
                f'次の操作: git -C "{root}" statusでGit作業ツリーを確認し、dotfiles-post-applyを再実行してください。',
                file=sys.stderr,
            )
            sys.exit(2)
        canonical_root = Path(git_result.stdout.strip()).parent
        if root != canonical_root and not args.allow_non_canonical_root:
            print(
                f"複製作業ツリーからの実行を停止しました: 検出したルート: {root}; "
                f"正規ルート: {canonical_root}。実行する場合は--allow-non-canonical-rootを指定してください。",
                file=sys.stderr,
            )
            sys.exit(2)
    if args.prune_only or args.prune_only_if_minimal:
        if ready := os.environ.get("DOTFILES_PRUNE_READY_FILE"):
            Path(ready).unlink(missing_ok=True)
        lock = prune_installation.update_lock_path()
        lock.parent.mkdir(parents=True, exist_ok=True)
        with _configure_logging():
            try:
                result = prune_installation.run(lock=filelock.FileLock(str(lock), timeout=600, preserve_lock_file=True))
            except filelock.Timeout:
                print("他の更新が実行中のため整理を保留。次回のupdate-dotfilesで再試行します。", file=sys.stderr)
                return
            _print_post_apply_notices(list(result.notices))
            if result.failure is not None:
                logger.error("%s。次の操作: %s", result.failure, result.next_action)
                sys.exit(1)
        return

    with _configure_logging():
        logger.info("post-apply開始", extra=log_format.LOG_ONLY)
        results, recommendations = (runner or run)()
        failed = [r for r in results if not r.ok]
        updated = [r for r in results if r.ok and r.changed]
        skipped = [r for r in results if r.ok and not r.changed]
        notices = _pytools_install_notices() + [notice for result in results for notice in result.notices]
        warned = list(dict.fromkeys(result.name for result in results if result.ok and result.warned))
        if warned:
            notices.append(
                post_apply_outcome.PostApplyNotice(
                    f"警告が出た工程: {'、'.join(warned)}。各工程の警告にある原因を解消し、`update-dotfiles`を再実行する"
                )
            )
        if postponed := [result.postponed for result in results if result.postponed is not None]:
            notices.append(
                post_apply_outcome.PostApplyNotice(
                    f"時間内に終わらないため更新を見送ったツール: {'、'.join(postponed)}。"
                    "今の版のまま使える。次回の`update-dotfiles`で更新する。",
                    warning=False,
                )
            )
        _record_sync_report(updated=updated, skipped=skipped, failed=failed, notices=notices)
        logger.info(
            "完了: 更新 %d 件 / スキップ %d 件 / 失敗 %d 件",
            len(updated),
            len(skipped),
            len(failed),
            extra=log_format.SHOW if failed else log_format.LOG_ONLY,
        )
        _print_plugin_recommendations(recommendations, windows=sys.platform == "win32")
        if failed:
            logger.error("失敗したステップ: %s", ", ".join(r.name for r in failed))
        if failed and _UPDATE_RUN_ID_ENV not in os.environ:
            logger.error("次の操作: 失敗理由を確認し、update-dotfilesを再実行してください。")
        _print_post_apply_notices(notices)
        logger.info("post-apply終了: exit=%d", 1 if failed else 0, extra=log_format.LOG_ONLY)
        sys.exit(1 if failed else 0)


def _record_sync_report(
    *,
    updated: list[_StepResult],
    skipped: list[_StepResult],
    failed: list[_StepResult],
    notices: list[post_apply_outcome.PostApplyNotice],
) -> None:
    """post-apply段の結果を同期結果の記録へ残す。

    次に起動するコーディングエージェントが、失敗したステップと例外の内容から
    AWIの処理を完遂できるかを判定するための入力とする。
    """
    sync_report.write_post_apply(
        _run_id(),
        {
            "updated": len(updated),
            "skipped": len(skipped),
            "failed": len(failed),
            "failed_steps": [{"name": result.name, "reason": result.reason, "detail": result.detail} for result in failed],
            "notices": list(dict.fromkeys(notice.message for notice in notices)),
        },
    )


def _print_plugin_recommendations(recommendations: list[str], *, windows: bool) -> None:
    if not recommendations:
        return
    print(flush=True)
    logger.info("推奨プラグイン設定:", extra=log_format.SHOW)
    # コマンド行はそのままコピー&ペーストで実行されるため、ログのformatterが付けるインデントを避けて
    # stdout に直接出力する。cmd.exe では `^` 継続後に行頭空白が前行へ連結されたまま残り、
    # `&& <空白>...` の空白がコマンド名として解釈されて貼り付けが失敗するため、行頭は無インデントとする。
    if len(recommendations) == 1:
        print(recommendations[0], flush=True)
        return

    continuation = "^" if windows else "\\"
    last_index = len(recommendations) - 1
    for index, cmd in enumerate(recommendations):
        if index == last_index:
            print(cmd, flush=True)
        else:
            print(f"{cmd} && {continuation}", flush=True)


def _print_post_apply_notices(notices: list[post_apply_outcome.PostApplyNotice]) -> None:
    unique_notices = tuple(dict.fromkeys(notices))
    if not unique_notices:
        return
    if any(notice.warning for notice in unique_notices):
        print(file=sys.stderr, flush=True)
    for notice in unique_notices:
        if notice.warning:
            logger.warning("%s", notice.render())
        else:
            logger.info("%s", notice.render(), extra=log_format.SHOW)


def _pytools_install_notices() -> list[post_apply_outcome.PostApplyNotice]:
    state = os.environ.get("DOTFILES_PYTOOLS_INSTALL_STATE", "")
    if not state:
        return []
    messages = {
        "deferred": "pytoolsの再インストールを延期した。更新担当は使用中のプロセスの終了を待ってupdate-dotfilesを再実行する。",
        "failed": "pytoolsの再インストールに失敗しました。失敗理由を確認してupdate-dotfilesを再実行してください。",
    }
    try:
        message = messages[state]
    except KeyError as error:
        raise ValueError(f"未知のpytools再導入状態です: {state}") from error
    detail = os.environ.get("DOTFILES_PYTOOLS_INSTALL_DETAIL", "")
    if detail:
        message = f"{message} 詳細: {detail}"
    return [post_apply_outcome.PostApplyNotice(message, command="update-dotfiles")]


_step_log_state = threading.local()


class _StepLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        del record
        return not getattr(_step_log_state, "active", False)


class _StepLogCapture(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        if getattr(_step_log_state, "active", False):
            _step_log_state.records.append(record)


@dataclass
class _StepOutcome:
    result: _StepResult
    recommendations: list[str]
    duration: float
    records: list[logging.LogRecord]

    skip_reason: str | None = None


_RECLAIM_BLOCKED = (
    "先行工程が起動した子プロセスを回収できないため開始しない。"
    "失敗した工程の診断にあるPIDと起動コマンドを確認して終了させ、update-dotfilesを再実行する"
)


def _execute_step(step: _StepSpec) -> tuple[_StepResult, list[str], float]:
    """1ステップを実行し、例外、戻り値、所要時間を共通形式へ変換する。

    失敗の数え方は戻り値の`failure`で決め、予期しない例外も失敗と数える。
    """
    started_at = time.monotonic()
    try:
        ret = step.run()
    except Exception as error:  # noqa: BLE001 -- 他ステップを止めないため広く捕捉する
        # 画面へは1行の理由だけを出力し、Tracebackは永続ログだけへ残す。案内は実行の最後に1回だけ出力する。
        logger.error("    %s: 失敗: %s: %s", step.name, type(error).__name__, error)
        logger.error("    %s: Traceback", step.name, exc_info=True, extra=log_format.LOG_ONLY)
        failure = _StepResult(
            name=step.name,
            ok=False,
            changed=False,
            reason=f"{type(error).__name__}: {error}",
            detail=sync_report.truncate_tail(traceback.format_exc()),
            reclaim_failed=isinstance(error, (common.ProcessReclaimError, process_tree.ReclaimError)),
        )
        return failure, [], time.monotonic() - started_at
    if not isinstance(ret, post_apply_outcome.PostApplyOutcome):
        # 型注釈は実行時に検査されないため、契約に反する戻り値を工程の失敗として扱い、後続の集計を止めない。
        ret = post_apply_outcome.PostApplyOutcome(
            failure=f"戻り値が PostApplyOutcome ではない: {ret!r}",
            next_action="工程の実装が返す値をPostApplyOutcomeへ直してください。",
        )
    if ret.failure is not None:
        if ret.next_action == post_apply_outcome.CHECK_UPDATE_LOG:
            logger.error("    %s: 失敗: %s", step.name, ret.failure)
            logger.info("    %s: 次の操作: %s", step.name, ret.next_action, extra=log_format.LOG_ONLY)
        else:
            logger.error("    %s: 失敗: %s。次の操作: %s", step.name, ret.failure, ret.next_action, extra=log_format.SHOW)
        failure = _StepResult(
            name=step.name, ok=False, changed=ret.changed, notices=ret.notices, reason=ret.failure, deferred=ret.deferred
        )
        return failure, list(ret.recommendations), time.monotonic() - started_at
    return (
        _StepResult(
            name=step.name, ok=True, changed=ret.changed, notices=ret.notices, deferred=ret.deferred, postponed=ret.postponed
        ),
        list(ret.recommendations),
        time.monotonic() - started_at,
    )


def _execute_captured_step(label: str, step: _StepSpec) -> _StepOutcome:
    records: list[logging.LogRecord] = []
    _step_log_state.active = True
    _step_log_state.records = records
    try:
        logger.info("%s", label, extra=log_format.LOG_ONLY)
        result, recommendations, duration = _execute_step(step)
        result.warned = any(record.levelno >= logging.WARNING for record in records)
        return _StepOutcome(result, recommendations, duration, records)
    finally:
        _step_log_state.active = False


def _normalize_step(step: _StepSpec | tuple[str, Callable[[], post_apply_outcome.PostApplyOutcome]]) -> _StepSpec:
    if isinstance(step, _StepSpec):
        return step
    name, step_runner = step
    return _StepSpec(name, step_runner)


def _resolve_predecessors(steps: Sequence[_StepSpec]) -> list[frozenset[int]]:
    """各ステップの先行工程を添字の集合へ解決し、未知の名前と循環を拒否する。"""
    index_by_name = {step.name: index for index, step in enumerate(steps)}
    predecessors: list[frozenset[int]] = []
    for index, step in enumerate(steps):
        resolved = set(range(index)) if step.after_all_preceding else set()
        for name in step.after:
            if name not in index_by_name:
                raise ValueError(f"先行工程が見つかりません: {step.name} -> {name}")
            resolved.add(index_by_name[name])
        predecessors.append(frozenset(resolved))
    # 全ステップを処理できる順序が存在しなければ循環がある。
    done: set[int] = set()
    while len(done) < len(steps):
        ready = {index for index in range(len(steps)) if index not in done and predecessors[index] <= done}
        if not ready:
            names = ", ".join(steps[index].name for index in range(len(steps)) if index not in done)
            raise ValueError(f"先行工程が循環しています: {names}")
        done |= ready
    return predecessors


_SKIP_OTHER_PLATFORM = "実行中のOSは対象外のため実行しない"
_SKIP_SUBSTITUTED_HOME = (
    "HOMEが実行ユーザーのホームと異なるため、実機の共有資源を操作せず実行しない。対応不要（後続処理は継続する）"
)


def _home_is_substituted() -> bool:
    """HOMEが実行ユーザーのパスワードデータベース上のホームと異なるかを返す。

    `pwd`を持たないWindowsでは判定せず偽を返す。`host_resources`を持つステップはいずれもLinux専用である。
    """
    if sys.platform == "win32":
        return False
    import pwd  # noqa: PLC0415  # POSIX専用でありWindowsには存在しない。

    return Path.home().resolve() != Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()


def _skip_reason(step: _StepSpec, *, home_substituted: bool) -> str | None:
    if step.full_only and dotfiles_mode.is_minimal():
        return "minimalモードのため導入対象外"
    if step.platforms and sys.platform not in step.platforms:
        return _SKIP_OTHER_PLATFORM
    if step.host_resources and home_substituted:
        return _SKIP_SUBSTITUTED_HOME
    return None


def _emit_outcome(label: str, outcome: _StepOutcome) -> None:
    root_logger = logging.getLogger()
    if outcome.skip_reason == _SKIP_OTHER_PLATFORM:
        logger.info("%s: %s", label, outcome.skip_reason, extra=log_format.LOG_ONLY)
        return
    if outcome.skip_reason is not None:
        logger.info(
            "%s: %s",
            label,
            outcome.skip_reason,
            extra=log_format.SHOW if not outcome.result.ok or outcome.skip_reason == _SKIP_SUBSTITUTED_HOME else None,
        )
        return
    start_record, *rest = outcome.records
    root_logger.handle(start_record)
    logger.info("%s (%.1f秒)", label, outcome.duration)
    for record in rest:
        root_logger.handle(record)


def run(
    steps: Sequence[_StepSpec | tuple[str, Callable[[], post_apply_outcome.PostApplyOutcome]]] | None = None,
) -> tuple[list[_StepResult], list[str]]:
    """各ステップを先行工程の順序を守って並列に実行し、`(results, recommendations)` を返す。

    先行工程が失敗しても後続ステップは実行する。出力と`results`は列挙順に並べ、
    各ステップの出力はそのステップと列挙順でそれより前の全ステップが完了した時点で出力する。
    `recommendations` は各ステップが`PostApplyOutcome.recommendations`で返した推奨コマンドを列挙順に並べたもの。
    """
    selected_steps = list(DEFAULT_STEPS if steps is None else steps)
    if steps is None and os.environ.get("DOTFILES_PRUNE_OUTSIDE_UV") != "1":
        selected_steps.append(
            _StepSpec("不要ツールとキャッシュの削除", prune_installation.run, after_all_preceding=True, host_resources=True)
        )
    effective_steps = [_normalize_step(step) for step in selected_steps]
    predecessors = _resolve_predecessors(effective_steps)
    total = len(effective_steps)
    labels = [f"[{index}/{total}] {step.name}" for index, step in enumerate(effective_steps, start=1)]
    home_substituted = _home_is_substituted()
    root_logger = logging.getLogger()
    exclusion = _StepLogFilter()
    capture = _StepLogCapture()
    original_handlers = root_logger.handlers.copy()
    for handler in original_handlers:
        handler.addFilter(exclusion)
    root_logger.addHandler(capture)
    outcomes: dict[int, _StepOutcome] = {}
    started: set[int] = set()
    running: dict[Future[_StepOutcome], int] = {}
    started_at: dict[int, float] = {}
    human = is_human_terminal()
    first_wait = True
    emitted = 0
    last_notice = time.monotonic()
    try:
        with ThreadPoolExecutor(max_workers=max(total, 1)) as executor:
            while True:
                progressed = True
                while progressed:
                    progressed = False
                    for index, step in enumerate(effective_steps):
                        if index in started or not predecessors[index].issubset(outcomes):
                            continue
                        started.add(index)
                        if any(outcome.result.reclaim_failed for outcome in outcomes.values()):
                            result = _StepResult(name=step.name, ok=False, changed=False, reason=_RECLAIM_BLOCKED)
                            outcomes[index] = _StepOutcome(result, [], 0.0, [], skip_reason=_RECLAIM_BLOCKED)
                            progressed = True
                            continue
                        reason = _skip_reason(step, home_substituted=home_substituted)
                        if reason is None:
                            running[executor.submit(_execute_captured_step, labels[index], step)] = index
                            started_at[index] = time.monotonic()
                            continue

                        result = _StepResult(name=step.name, ok=True, changed=False)
                        outcomes[index] = _StepOutcome(result, [], 0.0, [], skip_reason=reason)
                        progressed = True
                while emitted < total and emitted in outcomes:
                    _emit_outcome(labels[emitted], outcomes[emitted])
                    emitted += 1
                if not running:
                    break
                if human and first_wait:
                    longest = min(running.values(), key=lambda index: started_at[index])
                    print(f"  post-apply実行中: {effective_steps[longest].name}", file=sys.stderr, flush=True)
                first_wait = False
                now = time.monotonic()
                if now - last_notice >= _RUNNING_NOTICE_SECONDS:
                    last_notice = now
                    names = "、".join(
                        f"{effective_steps[index].name}（{now - started_at[index]:.0f}秒）"
                        for index in sorted(running.values())
                    )
                    logger.info(
                        "post-apply実行中: 完了 %d/%d、未完了の工程: %s",
                        len(outcomes),
                        total,
                        names,
                        extra=log_format.SHOW if human else None,
                    )
                done, _ = wait(
                    running,
                    timeout=max(_RUNNING_NOTICE_SECONDS - (time.monotonic() - last_notice), 0),
                    return_when=FIRST_COMPLETED,
                )
                for future in done:
                    outcomes[running.pop(future)] = future.result()
    finally:
        root_logger.removeHandler(capture)
        for handler in original_handlers:
            handler.removeFilter(exclusion)
    ordered = [outcomes[index] for index in range(total)]
    return [outcome.result for outcome in ordered], [item for outcome in ordered for item in outcome.recommendations]


if __name__ == "__main__":
    main()
