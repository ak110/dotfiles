"""Claude Code設定ファイルを管理対象設定とマージするコマンド。

`~/dotfiles/share/`配下のmanaged JSONを対応する設定ファイルへマージする。
OS別の差分（主にhookコマンドのshell/PowerShellラッパー）は
`*.posix.json`/`*.win32.json`のオーバーライドで上乗せする。
"""

import copy
import datetime
import json
import logging
import re
import sys
import typing
from pathlib import Path

lazy import pytilpack.jsonc
lazy from agent_toolkit._atk import claude_code_mode

from pytools._internal import (
    common,
    log_format,
    post_apply_outcome,
    removal_registry,
    remove_legacy_codex_mcp_from_claude,
)

logger = logging.getLogger(__name__)


_MANAGED_SETTINGS_RELATIVE = Path("share") / "claude_settings_json_managed.json"
_SETTINGS_PATH = Path.home() / ".claude" / "settings.json"
_MANAGED_CONFIG_RELATIVE = Path("share") / "claude_json_managed.json"
_CONFIG_PATH = Path.home() / ".claude.json"
_BELL_COMMAND = r"""printf %s '{"terminalSequence":"\u0007"}'"""
_INPUT_BELL_MATCHER = "permission_prompt|elicitation_dialog|elicitation_url_dialog|agent_needs_input"

_REMOVED_POSIX_AUTONOMOUS_EXIT_COMMAND = "uv run --no-project --script ~/dotfiles/scripts/claude_hook.py autonomous_exit"
_REMOVED_WINDOWS_AUTONOMOUS_EXIT_COMMAND = (
    "uv run --no-project --script $env:USERPROFILE\\dotfiles\\scripts\\claude_hook.py autonomous_exit"
)

# settings.json の hooks 配下から除去する command 部分文字列。
# share/claude_settings_json_managed.* から廃止したエントリを列挙する。
# union マージは削除を反映しないため、ここで明示的に除去する。
# Windows向けPreToolUseは、複合構文を外側のシェルへ渡さず、`-File`でPowerShellスクリプトを起動する。
# `-Command`の引用符は起動経路によって除去の有無が異なり、argvへ引用符が残る経路では実行されない。
_REMOVED_HOOK_COMMAND_SUBSTRINGS: tuple[removal_registry.Registered[str], ...] = (
    # 2026-07: 共通エントリポイント (claude_hook.py <subcommand>) へ集約したため旧エントリを除去
    removal_registry.Registered(
        "uv run --no-project --script ~/dotfiles/scripts/claude_hook_pretooluse.py", datetime.date(2026, 7, 27)
    ),
    removal_registry.Registered(
        "uv run --no-project --script ~/dotfiles/scripts/claude_hook_posttooluse.py", datetime.date(2026, 7, 27)
    ),
    removal_registry.Registered(
        "uv run --no-project --script ~/dotfiles/scripts/claude_hook_stop.py", datetime.date(2026, 7, 27)
    ),
    removal_registry.Registered(
        "uv run --no-project --script ~/dotfiles/scripts/claude_hook_autonomous_exit.py", datetime.date(2026, 7, 27)
    ),
    removal_registry.Registered(
        "uv run --no-project --script $env:USERPROFILE\\dotfiles\\scripts\\claude_hook_pretooluse.py",
        datetime.date(2026, 7, 27),
    ),
    removal_registry.Registered(
        "uv run --no-project --script $env:USERPROFILE\\dotfiles\\scripts\\claude_hook_posttooluse.py",
        datetime.date(2026, 7, 27),
    ),
    removal_registry.Registered(
        "uv run --no-project --script $env:USERPROFILE\\dotfiles\\scripts\\claude_hook_stop.py", datetime.date(2026, 7, 27)
    ),
    removal_registry.Registered(
        "uv run --no-project --script $env:USERPROFILE\\dotfiles\\scripts\\claude_hook_autonomous_exit.py",
        datetime.date(2026, 7, 27),
    ),
    removal_registry.Registered(_REMOVED_POSIX_AUTONOMOUS_EXIT_COMMAND, datetime.date(2026, 8, 27)),
    removal_registry.Registered(_REMOVED_WINDOWS_AUTONOMOUS_EXIT_COMMAND, datetime.date(2026, 8, 27)),
    removal_registry.Registered(
        "uv run --no-project --script $env:USERPROFILE\\dotfiles\\scripts\\claude_hook.py", datetime.date(2026, 8, 23)
    ),
    removal_registry.Registered(
        'pretooluse; if ($LASTEXITCODE -eq 2) { exit 2 } else { exit 0 } }"', datetime.date(2026, 8, 23)
    ),
    removal_registry.Registered("claude_hook.py stop;", datetime.date(2026, 8, 7)),
    removal_registry.Registered(
        "sh -c 'uv run --no-project --script ~/dotfiles/scripts/claude_hook.py pretooluse;", datetime.date(2026, 9, 2)
    ),
    removal_registry.Registered("dotfiles/scripts/claude_hook.py", datetime.date(2026, 8, 27)),
    removal_registry.Registered("dotfiles\\scripts\\claude_hook.py", datetime.date(2026, 9, 9)),
    removal_registry.Registered("sh -c 'dotfiles-claude-hook ", datetime.date(2026, 9, 26)),
    removal_registry.Registered("dotfiles-claude-hook posttooluse", datetime.date(2026, 9, 26)),
    removal_registry.Registered("claude-hook-posttooluse.ps1", datetime.date(2026, 9, 26)),
    # 2026-10: Windowsの個人用PreToolUseの実体をlibexec/へ移したため、scripts/を指す旧登録を除去する
    removal_registry.Registered("\\dotfiles\\scripts\\claude-hook-pretooluse.ps1", datetime.date(2026, 10, 7)),
    removal_registry.Registered(
        "dotfiles-claude-hook pretooluse; code=$?; [ $code -eq 2 ] && exit 2", datetime.date(2026, 10, 7)
    ),
    removal_registry.Registered("dotfiles-claude-hook stop_bell", datetime.date(2026, 11, 28)),
)
_REMOVED_HOOK_REGISTRATIONS: tuple[removal_registry.Registered[tuple[str, str, str]], ...] = (
    removal_registry.Registered(("PreToolUse", "AskUserQuestion", _BELL_COMMAND), datetime.date(2026, 11, 28)),
)

# settings.json の env 配下から除去するキー。
# share/claude_settings_json_managed.* から廃止した env キーを列挙する。
# dict は再帰マージのため、配布元から削除してもユーザー設定に残り続ける。ここで明示的に除去する。
_REMOVED_ENV_KEYS: tuple[removal_registry.Registered[str], ...] = (
    removal_registry.Registered("AGENT_TOOLKIT_CONFIG_CLAUDE_STOP_BELL", datetime.date(2026, 12, 1)),
    removal_registry.Registered("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE", datetime.date(2026, 11, 18)),
    removal_registry.Registered("CLAUDE_CODE_AUTO_COMPACT_WINDOW", datetime.date(2026, 11, 18)),
    removal_registry.Registered("CLAUDE_CODE_ENABLE_FUNCTION_HOOKS", datetime.date(2026, 11, 15)),
    removal_registry.Registered("AGENT_TOOLKIT_SESSION_REVIEW_EXTENSION", datetime.date(2026, 8, 7)),
    removal_registry.Registered("CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS", datetime.date(2026, 8, 24)),
)


_REMOVED_KEYS: tuple[removal_registry.Registered[str], ...] = (
    removal_registry.Registered("autoMode.allowMode", datetime.date(2026, 8, 16)),
    removal_registry.Registered("subagentStatusLine", datetime.date(2026, 11, 23)),
)

_REMOVED_KEY_VALUES: tuple[removal_registry.Registered[tuple[str, str]], ...] = (
    removal_registry.Registered(("skillOverrides.verify", "user-invocable-only"), datetime.date(2026, 12, 23)),
)

# `~/.claude.json`から除去する設定キーのドット区切りパス。
# `verbose`は`~/.claude/settings.json`が管理するため、`~/.claude.json`側に残ると
# 両方が同じ表示を指定し、どちらの値が適用されるかをユーザーが判別できない。
_REMOVED_CONFIG_KEYS: tuple[removal_registry.Registered[str], ...] = (
    *_REMOVED_KEYS,
    removal_registry.Registered("verbose", datetime.date(2026, 9, 17)),
)

# settings.json 配下のリスト要素から除去する部分文字列のペア。
# ドット区切りパスで対象配列を指定し、配列要素のうち部分文字列を含むものを除去する。
# share/claude_settings_json_managed.* から廃止した配列項目を列挙する。
# union マージは削除を反映しないため、ここで明示的に除去する。
_REMOVED_LIST_ITEMS: tuple[removal_registry.Registered[tuple[str, str]], ...] = (
    # 2026-12: 待機の定期再確認（Cronのtask）を撤去したため、その装着・回収に使った許可を除去
    removal_registry.Registered(("permissions.allow", "CronCreate"), datetime.date(2026, 12, 5)),
    removal_registry.Registered(("permissions.allow", "CronList"), datetime.date(2026, 12, 5)),
    removal_registry.Registered(("permissions.allow", "CronDelete"), datetime.date(2026, 12, 5)),
)

_REMOVED_LIST_ITEM_SUBSTRINGS: tuple[removal_registry.Registered[tuple[str, str]], ...] = (
    removal_registry.Registered(("permissions.allow", "mcp__plugin_agent-toolkit_pyfltr"), datetime.date(2026, 11, 30)),
    removal_registry.Registered(("autoMode.allow", "Reconsidered Retry Approval: "), datetime.date(2026, 10, 8)),
    # 2026-08: agents_serverへ移行したため旧Codex App Serverの許可項目を除去
    removal_registry.Registered(
        ("permissions.allow", "mcp__plugin_agent-toolkit_codex_app_server__"), datetime.date(2026, 8, 24)
    ),
    # 2026-07: Exit-Session Termination の文面を数回改訂した際、union マージで
    # 旧文面が除去されず`~/.claude/settings.json`に重複蓄積していたため除去する
    # （`claude auto-mode critique`実測で4件の重複を検出）
    removal_registry.Registered(
        (
            "autoMode.allow",
            "自律実行系CLIからの間接起動セッションの完遂条件を満たしたときの正当な自律終了操作",
        ),
        datetime.date(2026, 7, 16),
    ),
    removal_registry.Registered(
        (
            "autoMode.allow",
            "呼び出し元スキルから明示的に呼ばれた場合、またはユーザーがSkill名を明示指定した場合の正当な自律終了操作",
        ),
        datetime.date(2026, 7, 16),
    ),
    removal_registry.Registered(
        (
            "autoMode.allow",
            "自律終了再促フックからの誘導・ユーザーのSkill名明示指定のいずれか",
        ),
        datetime.date(2026, 7, 16),
    ),
    removal_registry.Registered(
        (
            "autoMode.allow",
            "ak110の個人リポジトリ（dotfiles, pytilpack",
        ),
        datetime.date(2026, 8, 16),
    ),
    removal_registry.Registered(
        (
            "permissions.deny",
            "Read(./.env)",
        ),
        datetime.date(2026, 8, 9),
    ),
    # 2026-08: 旧Codex User scope MCPの登録廃止に伴い、そのMCPツールの許可項目を除去
    removal_registry.Registered(
        (
            "permissions.allow",
            "mcp__codex",
        ),
        datetime.date(2026, 8, 23),
    ),
    removal_registry.Registered(
        (
            "permissions.deny",
            "Read(*.key)",
        ),
        datetime.date(2026, 9, 3),
    ),
    removal_registry.Registered(
        (
            "permissions.deny",
            "Read(*.crt)",
        ),
        datetime.date(2026, 9, 3),
    ),
    removal_registry.Registered(
        (
            "permissions.deny",
            "Read(//**/.credentials.json)",
        ),
        datetime.date(2026, 9, 3),
    ),
    # 2026-09: autoMode.allow を4件の包括ルールへ再編したため、廃止したラベルの旧文面を除去する。
    # `_strip_stale_labeled_list_items`は配布原本に現存するラベルの旧文面だけを除去するため、
    # 配布原本から消えたラベルはここで明示しないとユーザー設定に残り続ける
    # （配布原本14件に対し`~/.claude/settings.json`が16件を保持していた実測による。
    # 残留していたのは下記の`Feedback-`で始まる2件）。
    removal_registry.Registered(("autoMode.allow", "Session-Owned Amend: "), datetime.date(2026, 9, 17)),
    removal_registry.Registered(("autoMode.allow", "Exit-Session Termination: "), datetime.date(2026, 9, 17)),
    removal_registry.Registered(("autoMode.allow", "AWI-Originated Gate Revision: "), datetime.date(2026, 9, 17)),
    removal_registry.Registered(("autoMode.allow", "Feedback-Originated Gate Revision: "), datetime.date(2026, 9, 17)),
    removal_registry.Registered(("autoMode.allow", "Background Operator Auto-Approval: "), datetime.date(2026, 9, 17)),
    removal_registry.Registered(("autoMode.allow", "External Marketplace Registration: "), datetime.date(2026, 9, 17)),
    removal_registry.Registered(("autoMode.allow", "Agent Config Read: "), datetime.date(2026, 9, 17)),
    removal_registry.Registered(("autoMode.allow", "Delegation Continuation Message: "), datetime.date(2026, 9, 17)),
    removal_registry.Registered(("autoMode.allow", "Release Workflow Dispatch: "), datetime.date(2026, 9, 17)),
    removal_registry.Registered(("autoMode.allow", "Personal Repo Default-Branch Push: "), datetime.date(2026, 9, 17)),
    removal_registry.Registered(("autoMode.allow", "Merge Approval: "), datetime.date(2026, 9, 17)),
    removal_registry.Registered(("autoMode.allow", "Plan File Write: "), datetime.date(2026, 9, 17)),
    removal_registry.Registered(("autoMode.allow", "WI Queue State Transition: "), datetime.date(2026, 9, 17)),
    removal_registry.Registered(("autoMode.allow", "Feedback Queue State Transition: "), datetime.date(2026, 9, 17)),
)


_LABELED_LIST_ITEM_PATTERN = re.compile(r"^([A-Za-z][A-Za-z0-9 -]*): ")

# `_strip_stale_labeled_list_items`の対象パス一覧（ドット区切り）。
# managed側がその配列を管理していない設定ファイルでの誤削除を防ぐため、
# `_SETTINGS_PATH`向けの呼び出しでのみ明示指定する（`_REMOVED_LIST_ITEM_SUBSTRINGS`と同じ設計）。
_STALE_LABELED_LIST_PATHS: tuple[str, ...] = ("autoMode.allow",)

_MODEL_SETTINGS_KEY = "modelSettings"
_MODEL_SETTINGS_AUTO_COMPACT_KEY = "autoCompactWindow"

_MAX_VALUE_LEN = 60
_MAX_INLINE_DIFF = 3


_IGNORED_KEYS: frozenset[str] = frozenset({"$schema"})

# 設定コマンド文字列内でホームディレクトリ絶対パスへ置換するプレースホルダー。
# share/claude_settings_json_managed.*.json の statusLine command で使う。
# JSONマージはテンプレートエンジンを介さない生のdictマージのため、シェルの`~`展開に
# よらずバイナリを直接起動できるよう本関数で明示的に絶対パスへ解決する。
# Windows環境ではGit Bash経由でシェルへ渡される場合バックスラッシュがエスケープシーケンスとして
# 解釈されるため、command側はフォワードスラッシュ表記に統一する（_substitute_home_placeholder参照）。
_HOME_PLACEHOLDER = "__HOME__"


def run() -> post_apply_outcome.PostApplyOutcome:
    """Claude 設定ファイル 2 件をマージ更新する。書き込みの失敗と作業ツリーを解決できない場合は失敗と数える。"""
    dotfiles_root = common.find_dotfiles_root()
    if dotfiles_root is None:
        return post_apply_outcome.PostApplyOutcome(
            changed=False,
            failure="dotfilesの作業ツリーを解決できない",
            next_action="問題を解消した後に`update-dotfiles`を再実行する。",
        )
    managed_settings_path = dotfiles_root / _MANAGED_SETTINGS_RELATIVE
    overrides = _platform_overrides(managed_settings_path)
    changed_settings = update_claude_settings(
        managed_settings_path,
        _SETTINGS_PATH,
        overrides=overrides,
        removed_list_item_substrings=removal_registry.values(_REMOVED_LIST_ITEM_SUBSTRINGS),
        removed_list_items=removal_registry.values(_REMOVED_LIST_ITEMS),
        stale_labeled_list_paths=_STALE_LABELED_LIST_PATHS,
        strip_model_auto_compact_window=True,
    )
    changed_config = update_claude_settings(
        dotfiles_root / _MANAGED_CONFIG_RELATIVE,
        _CONFIG_PATH,
        removed_keys=removal_registry.values(_REMOVED_CONFIG_KEYS),
        strip_legacy_codex_timeout=True,
    )
    failures = [
        f"{log_format.home_short(path)} の書き込みに失敗"
        for path, changed in ((_SETTINGS_PATH, changed_settings), (_CONFIG_PATH, changed_config))
        if changed is None
    ]
    return post_apply_outcome.PostApplyOutcome(
        changed=bool(changed_settings) or bool(changed_config),
        failure=" / ".join(failures) or None,
        next_action="問題を解消した後に`update-dotfiles`を再実行する。" if failures else None,
    )


def _platform_overrides(base_path: Path, *, platform: str | None = None) -> list[Path]:
    plat = platform or sys.platform
    suffix = "win32" if plat == "win32" else "posix"
    override = base_path.with_suffix(f".{suffix}.json")
    return [override] if override.exists() else []


def effective_managed_settings(base: dict, overrides: list[dict]) -> dict:
    managed = copy.deepcopy(base)
    for override in overrides:
        _merge(managed, override)
    if isinstance(env := managed.get("env"), dict) and claude_code_mode.ENV in env and not claude_code_mode.enabled():
        managed["env"] = {**env, claude_code_mode.ENV: "0"}
    return typing.cast("dict[str, typing.Any]", _substitute_home_placeholder(managed))


def _updated_settings_data(
    original: dict,
    managed: dict,
    removed_hook_substrings: tuple[str, ...],
    removed_env_keys: tuple[str, ...],
    removed_keys: tuple[str, ...],
    removed_list_item_substrings: tuple[tuple[str, str], ...],
    removed_list_items: tuple[tuple[str, str], ...],
    stale_labeled_list_paths: tuple[str, ...],
    *,
    strip_legacy_codex_timeout: bool,
    strip_model_auto_compact_window: bool,
) -> dict:
    data = copy.deepcopy(original)
    if strip_legacy_codex_timeout:
        _strip_legacy_codex_timeout(data)
    if strip_model_auto_compact_window:
        _strip_model_auto_compact_window(data)
    _strip_removed_hooks(data, removed_hook_substrings)
    _strip_managed_hooks(data, managed)
    _strip_removed_env_keys(data, removed_env_keys)
    _strip_removed_keys(data, removed_keys)
    _strip_removed_key_values(data, removal_registry.values(_REMOVED_KEY_VALUES))
    if (
        isinstance(attribution := data.get("attribution"), dict)
        and attribution.get("commit") == "Co-Authored-By: {model} / {effort} <noreply@anthropic.com>"
    ):
        del attribution["commit"]
        if not attribution:
            del data["attribution"]
    _strip_removed_list_items(data, removed_list_item_substrings)
    _strip_removed_list_items(data, removed_list_items, exact=True)
    _strip_stale_labeled_list_items(data, managed, stale_labeled_list_paths)
    _merge(data, managed)
    return data


def preview_managed_settings_update(original: dict, managed: dict) -> dict:
    """通常の settings.json と同じ除去指定を使い、ファイルを書かずに結果を得る。"""
    return _updated_settings_data(
        original,
        managed,
        removal_registry.values(_REMOVED_HOOK_COMMAND_SUBSTRINGS),
        removal_registry.values(_REMOVED_ENV_KEYS),
        removal_registry.values(_REMOVED_KEYS),
        removal_registry.values(_REMOVED_LIST_ITEM_SUBSTRINGS),
        removal_registry.values(_REMOVED_LIST_ITEMS),
        _STALE_LABELED_LIST_PATHS,
        strip_legacy_codex_timeout=False,
        strip_model_auto_compact_window=True,
    )


def update_claude_settings(
    managed_path: Path,
    settings_path: Path,
    overrides: list[Path] | None = None,
    removed_hook_substrings: tuple[str, ...] = removal_registry.values(_REMOVED_HOOK_COMMAND_SUBSTRINGS),
    removed_env_keys: tuple[str, ...] = removal_registry.values(_REMOVED_ENV_KEYS),
    removed_keys: tuple[str, ...] = removal_registry.values(_REMOVED_KEYS),
    removed_list_item_substrings: tuple[tuple[str, str], ...] = (),
    removed_list_items: tuple[tuple[str, str], ...] = (),
    stale_labeled_list_paths: tuple[str, ...] = (),
    strip_legacy_codex_timeout: bool = False,
    strip_model_auto_compact_window: bool = False,
) -> bool | None:
    """`managed_path` の設定を `settings_path` にマージして書き込む。

    `overrides` が与えられた場合は、`managed_path` の内容に上乗せしてからマージする。
    マージ前に `settings_path` から `removed_hook_substrings` に該当する hooks エントリ、
    `removed_env_keys` に該当する env キー、`removed_keys` に該当する設定キー、
    `removed_list_item_substrings` を含む配列要素、`removed_list_items` と完全一致する配列要素を
    除去することで、配布元から削除されたエントリが残り続けるのを防ぐ。
    現行の管理対象フックもイベント別に一度除去してから再追加し、管理対象側のグループ
    構造を変更した場合に旧構造が残るのを防ぐ。

    `removed_list_item_substrings` と `removed_list_items` は省略すると空タプルになる。
    settings.json 専用の配列項目を対象とする場合は呼び出し元で明示指定する（managed JSON がその配列を管理していない
    .claude.json などで誤削除が起きるのを防ぐため）。

    `stale_labeled_list_paths` は `managed_path` 側の対象配列からラベル
    （`_LABELED_LIST_ITEM_PATTERN`が捕捉する`ラベル: `形式の接頭辞）を抽出し、
    `settings_path` 側の同一配列からラベルが一致する要素をマージ前に全件除去する。
    配布元でラベル本文を改訂した場合に、通常のunionマージ（文字列完全一致判定）では
    残り続ける旧文面をラベル単位で自動除去するために使う。省略すると空タプルになり、
    `removed_list_item_substrings`と同じ理由で呼び出し元が明示指定する。

    Returns:
        実際にファイルを書き換えた場合は `True`、変更がない場合は `False`、書き込みに失敗した場合は `None`。
    """
    managed = effective_managed_settings(
        json.loads(managed_path.read_text(encoding="utf-8")),
        [json.loads(path.read_text(encoding="utf-8")) for path in overrides or []],
    )

    def read_and_merge() -> tuple[str | None, dict, dict]:
        try:
            source = settings_path.read_text(encoding="utf-8", newline="")
        except FileNotFoundError:
            source = None
        original = (
            pytilpack.jsonc.loads(source.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n"))
            if source is not None
            else {}
        )
        data = _updated_settings_data(
            original,
            managed,
            removed_hook_substrings,
            removed_env_keys,
            removed_keys,
            removed_list_item_substrings,
            removed_list_items,
            stale_labeled_list_paths,
            strip_legacy_codex_timeout=strip_legacy_codex_timeout,
            strip_model_auto_compact_window=strip_model_auto_compact_window,
        )
        return source, original, data

    short = log_format.home_short(settings_path)
    source, original, data = read_and_merge()
    if not common.json_values_equal(original, data):
        try:
            source, original, data = read_and_merge()
        except OSError, ValueError:
            return None
    _warn_orphan_dotfiles_hook_commands(data, managed_path)
    if common.json_values_equal(original, data):
        logger.info(log_format.format_status(short, "変更なし"))
        return False
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    if not common.write_settings_hybrid(
        settings_path, original, data, tag=short, source=source, preserve_bom=True, check_source=True
    ):
        return None
    logger.info(log_format.format_status(short, "更新しました"))
    for line in _diff_lines(original, data):
        logger.info(line)
    return True


def _strip_legacy_codex_timeout(data: dict) -> None:
    """完全な旧User scope Codex定義から管理値のtimeoutだけを除去する。"""
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        return
    codex = servers.get("codex")
    if not remove_legacy_codex_mcp_from_claude.is_legacy_definition(codex):
        return
    assert isinstance(codex, dict)
    codex.pop("timeout", None)


def _strip_model_auto_compact_window(data: dict) -> None:
    """`/autocompact`が`modelSettings`の各モデルへ保存した自動圧縮の境界を除去する。

    モデルごとの値は配布したトップレベルの`autoCompactWindow`より優先される。
    agent-toolkitの会話の容量の区切りは配布値での自動圧縮より前に置かれているため、
    上書きが残ると区切りの判定より先に自動圧縮が起きる。
    `"auto"`もモデル標準の値へ戻す指定で配布値へは戻らないため、値を問わず除去する。
    空になったモデルの項目と、除去で空になった`modelSettings`も除去する。
    `_diff_lines`は`modelSettings`配下で削除したdictだけを葉まで展開するため、消えた値は更新の出力に表れる。
    """
    model_settings = data.get(_MODEL_SETTINGS_KEY)
    if not isinstance(model_settings, dict):
        return
    removed = False
    for model in list(model_settings):
        entry = model_settings[model]
        if not isinstance(entry, dict) or _MODEL_SETTINGS_AUTO_COMPACT_KEY not in entry:
            continue
        del entry[_MODEL_SETTINGS_AUTO_COMPACT_KEY]
        removed = True
        if not entry:
            del model_settings[model]
    if removed and not model_settings:
        del data[_MODEL_SETTINGS_KEY]


def _substitute_home_placeholder(value: object) -> object:
    """`_HOME_PLACEHOLDER` をホームディレクトリの絶対パスへ再帰的に置換する。

    Windows環境ではGit Bash経由でシェルへ渡される場合バックスラッシュがエスケープ
    シーケンスとして解釈され`command`文字列が破壊されるため、置換後の絶対パスは
    フォワードスラッシュ表記へ正規化する。
    """
    if isinstance(value, str):
        home = str(Path.home()).replace("\\", "/") if sys.platform == "win32" else str(Path.home())
        return value.replace(_HOME_PLACEHOLDER, home) if _HOME_PLACEHOLDER in value else value
    if isinstance(value, dict):
        return {k: _substitute_home_placeholder(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_substitute_home_placeholder(v) for v in value]
    return value


def _diff_lines(before: dict, after: dict, path: str = "") -> list[str]:
    lines = []
    for key in sorted(set(before) | set(after)):
        full_path = f"{path}.{key}" if path else key
        b_exists = key in before
        a_exists = key in after
        bv = before.get(key)
        av = after.get(key)
        if not b_exists:
            lines.append(f"      {full_path}: (新規) {_value_summary(av)}")
        elif not a_exists:
            if isinstance(bv, dict) and bv and full_path.split(".", 1)[0] == _MODEL_SETTINGS_KEY:
                lines.extend(_diff_lines(bv, {}, path=full_path))
            else:
                lines.append(f"      {full_path}: {_value_summary(bv)} → (削除)")
        elif bv != av:
            if isinstance(bv, dict) and isinstance(av, dict):
                lines.extend(_diff_lines(bv, av, path=full_path))
            elif isinstance(bv, list) and isinstance(av, list):
                lines.append(f"      {full_path}: {_list_diff_summary(bv, av)}")
            else:
                lines.append(f"      {full_path}: {_value_summary(bv)} → {_value_summary(av)}")
    return lines


def _list_diff_summary(before: list, after: list) -> str:
    """リストの件数差と追加・削除アイテムを文字列化する。

    全要素が文字列かつ差分が`_MAX_INLINE_DIFF`件以下の場合のみ内容を表示し、それ以外は件数のみ。
    """
    summary = f"{len(before)} → {len(after)} 件"
    if all(isinstance(x, str) for x in before + after):
        b_set, a_set = set(before), set(after)
        added = [x for x in after if x not in b_set]
        removed = [x for x in before if x not in a_set]
        parts = []
        if 0 < len(added) <= _MAX_INLINE_DIFF:
            parts.append("+" + ", ".join(json.dumps(x, ensure_ascii=False) for x in added))
        if 0 < len(removed) <= _MAX_INLINE_DIFF:
            parts.append("-" + ", ".join(json.dumps(x, ensure_ascii=False) for x in removed))
        if parts:
            summary += " " + " ".join(parts)
    return summary


def _value_summary(value: object) -> str:
    if isinstance(value, dict):
        return f"{{...}} ({len(value)} keys)"
    if isinstance(value, list):
        return f"[...] ({len(value)} 件)"
    s = json.dumps(value, ensure_ascii=False)
    return s[:_MAX_VALUE_LEN] + "..." if len(s) > _MAX_VALUE_LEN else s


def _strip_removed_hooks(data: dict, substrings: tuple[str, ...]) -> None:
    registrations = set(removal_registry.values(_REMOVED_HOOK_REGISTRATIONS))
    windows_autonomous_exit_pattern = _windows_autonomous_exit_pattern(substrings)

    def should_remove(event: str, matcher: object, command: str) -> bool:
        if isinstance(matcher, str) and (event, matcher, command) in registrations:
            return True
        if any(substring in command for substring in substrings):
            return True
        return windows_autonomous_exit_pattern is not None and windows_autonomous_exit_pattern.search(command) is not None

    _strip_hooks(data, should_remove)


def _windows_autonomous_exit_pattern(substrings: tuple[str, ...]) -> re.Pattern[str] | None:
    """置換済みWindowsホーム絶対パスの旧autonomous_exit command検出正規表現を返す。"""
    if sys.platform != "win32" or not (
        _REMOVED_POSIX_AUTONOMOUS_EXIT_COMMAND in substrings or _REMOVED_WINDOWS_AUTONOMOUS_EXIT_COMMAND in substrings
    ):
        return None
    home = str(Path.home()).replace("\\", "/")
    if not re.match(r"^(?:[A-Za-z]:/|//)", home):
        return None
    home_pattern = re.escape(home).replace("/", r"[\\/]")
    return re.compile(
        rf"uv\s+run\s+--no-project\s+--script\s+['\"]?{home_pattern}[\\/]+dotfiles[\\/]+scripts[\\/]claude_hook\.py['\"]?\s+autonomous_exit(?=$|[\s;])",
        re.IGNORECASE,
    )


def _strip_managed_hooks(data: dict, managed: dict) -> None:
    managed_hooks = managed.get("hooks")
    if not isinstance(managed_hooks, dict):
        return
    commands_by_event: dict[str, set[str]] = {}
    manages_input_bell = False
    for event_name, matchers in managed_hooks.items():
        if not isinstance(event_name, str) or not isinstance(matchers, list):
            continue
        commands: set[str] = set()
        for matcher in matchers:
            if not isinstance(matcher, dict):
                continue
            inner_hooks = matcher.get("hooks")
            if not isinstance(inner_hooks, list):
                continue
            group_commands = {
                hook["command"] for hook in inner_hooks if isinstance(hook, dict) and isinstance(hook.get("command"), str)
            }
            commands.update(group_commands)
            if event_name == "Notification" and matcher.get("matcher") == _INPUT_BELL_MATCHER:
                manages_input_bell |= _BELL_COMMAND in group_commands
        if event_name == "Notification" and manages_input_bell:
            commands.discard(_BELL_COMMAND)
        if commands:
            commands_by_event[event_name] = commands
    if not commands_by_event and not manages_input_bell:
        return

    def is_managed(event: str, matcher: object, command: str) -> bool:
        if event == "Notification" and manages_input_bell and command == _BELL_COMMAND:
            return matcher == _INPUT_BELL_MATCHER
        event_commands = commands_by_event.get(event)
        return event_commands is not None and command in event_commands

    _strip_hooks(data, is_managed)


def _strip_hooks(data: dict, should_remove: typing.Callable[[str, object, str], bool]) -> None:
    hooks_root = data.get("hooks")
    if not isinstance(hooks_root, dict):
        return
    for event_name in list(hooks_root.keys()):
        if not isinstance(event_name, str):
            continue
        matchers = hooks_root.get(event_name)
        if not isinstance(matchers, list):
            continue
        kept_matchers: list = []
        for matcher in matchers:
            if not isinstance(matcher, dict):
                kept_matchers.append(matcher)
                continue
            inner_hooks = matcher.get("hooks")
            if not isinstance(inner_hooks, list):
                kept_matchers.append(matcher)
                continue
            kept_inner = []
            for hook in inner_hooks:
                command = hook.get("command") if isinstance(hook, dict) else None
                if isinstance(command, str) and should_remove(event_name, matcher.get("matcher"), command):
                    continue
                kept_inner.append(hook)
            if not kept_inner:
                continue
            matcher["hooks"] = kept_inner
            kept_matchers.append(matcher)
        if kept_matchers:
            hooks_root[event_name] = kept_matchers
        else:
            del hooks_root[event_name]


def _strip_removed_env_keys(data: dict, keys: tuple[str, ...]) -> None:
    if not keys:
        return
    env = data.get("env")
    if not isinstance(env, dict):
        return
    for key in keys:
        env.pop(key, None)
    if not env:
        del data["env"]


def _resolve_dict_container(value: dict, keys: list[str]) -> tuple[dict, str] | None:
    target: object = value
    for key in keys[:-1]:
        if not isinstance(target, dict):
            return None
        target = target.get(key)
    if not isinstance(target, dict):
        return None
    return target, keys[-1]


def _strip_removed_keys(data: dict, paths: tuple[str, ...]) -> None:
    for path in paths:
        resolved = _resolve_dict_container(data, path.split("."))
        if resolved is None:
            continue
        target, last_key = resolved
        target.pop(last_key, None)


def _strip_removed_key_values(data: dict, mappings: tuple[tuple[str, str], ...]) -> None:
    """配布していた値のままのキーだけを除去し、ユーザーが別の値へ変えたキーを残す。  pyfltr: allow-comment"""
    for path, value in mappings:
        resolved = _resolve_dict_container(data, path.split("."))
        if resolved is None:
            continue
        target, last_key = resolved
        if target.get(last_key) == value:
            del target[last_key]


def _strip_removed_list_items(data: dict, mappings: tuple[tuple[str, str], ...], *, exact: bool = False) -> None:
    for path, value in mappings:
        resolved = _resolve_dict_container(data, path.split("."))
        if resolved is None:
            continue
        target, last_key = resolved
        array = target.get(last_key)
        if not isinstance(array, list):
            continue
        target[last_key] = [
            item for item in array if not (isinstance(item, str) and (item == value if exact else value in item))
        ]


def _get_list_at_path(value: dict, keys: list[str]) -> list:
    resolved = _resolve_dict_container(value, keys)
    if resolved is None:
        return []
    container, last_key = resolved
    array = container.get(last_key)
    return array if isinstance(array, list) else []


def _strip_stale_labeled_list_items(data: dict, managed: dict, paths: tuple[str, ...]) -> None:
    """ラベル付き配列要素を、配布原本の現行ラベル集合に基づき配布先から一括除去する。

    `_strip_managed_hooks` と同じ考え方をラベル付き配列要素へ適用する。`paths` で指定した
    ドット区切りパスごとに、配布原本（`managed`）側の配列要素から先頭ラベルを
    `_LABELED_LIST_ITEM_PATTERN` で抽出し、配布先（`data`）側の同一配列からラベルが一致する
    要素をマージ前に全件除去する。通常のunionマージ（`_union_list`）は文字列完全一致でしか
    重複判定しないため、配布原本側でラベル本文を改訂すると旧文面が残り続ける。本関数は
    改訂のたびに `_REMOVED_LIST_ITEM_SUBSTRINGS` へ旧文面を手動追記する運用に頼らず、
    ラベル単位で旧文面を自動除去する。ラベルを持たない要素（ユーザー独自エントリ）は
    除去対象にならず保護される。

    `paths` は省略すると空タプルになる。settings.json 専用の配列項目を対象とする場合は呼び出し元で
    明示指定する（managed JSON がその配列を管理していない .claude.json などで誤削除が
    起きるのを防ぐため。`removed_list_item_substrings` と同じ設計とする）。
    """
    if not paths:
        return
    for path in paths:
        keys = path.split(".")
        managed_array = _get_list_at_path(managed, keys)
        labels = {
            match.group(1)
            for item in managed_array
            if isinstance(item, str) and (match := _LABELED_LIST_ITEM_PATTERN.match(item))
        }
        if not labels:
            continue
        resolved = _resolve_dict_container(data, keys)
        if resolved is None:
            continue
        target, last_key = resolved
        array = target.get(last_key)
        if not isinstance(array, list):
            continue
        target[last_key] = [
            item
            for item in array
            if not (isinstance(item, str) and (match := _LABELED_LIST_ITEM_PATTERN.match(item)) and match.group(1) in labels)
        ]


def _warn_orphan_dotfiles_hook_commands(settings: dict, managed_path: Path) -> None:
    """配布原本のいずれにも存在しない`dotfiles/scripts/`参照のフックコマンドを警告する。

    対象は`~/.claude/settings.json`のフックコマンドのうち`dotfiles/scripts/`を参照するものに限る。
    ユーザーが手動で追加したフックやプラグイン由来のフックを誤検出しないためである。
    `_platform_overrides`は`sys.platform`により片方の原本しか返さないため、
    本検査では`.posix.json`・`.win32.json`の両方とbase JSONを明示的に読む。
    """

    managed_commands: set[str] = set()

    base_json = json.loads(managed_path.read_text(encoding="utf-8"))
    _collect_hook_commands(base_json, managed_commands)

    # .posix.json があれば読む
    posix_path = managed_path.with_suffix(".posix.json")
    if posix_path.exists():
        posix_json = json.loads(posix_path.read_text(encoding="utf-8"))
        _collect_hook_commands(posix_json, managed_commands)

    # .win32.json があれば読む
    win32_path = managed_path.with_suffix(".win32.json")
    if win32_path.exists():
        win32_json = json.loads(win32_path.read_text(encoding="utf-8"))
        _collect_hook_commands(win32_json, managed_commands)

    # settings.json のフックコマンドから dotfiles/scripts/ 参照を抽出
    settings_hooks = settings.get("hooks")
    if not isinstance(settings_hooks, dict):
        return

    for _event_name, matchers in settings_hooks.items():
        if not isinstance(matchers, list):
            continue
        for matcher in matchers:
            if not isinstance(matcher, dict):
                continue
            inner_hooks = matcher.get("hooks")
            if not isinstance(inner_hooks, list):
                continue
            for hook in inner_hooks:
                if not isinstance(hook, dict):
                    continue
                command = hook.get("command")
                if not isinstance(command, str):
                    continue
                if "dotfiles/scripts/" not in command:
                    continue

                if command not in managed_commands:
                    logger.warning(
                        "配布原本に存在しないフックコマンド（settings.json）: "
                        f"{command}。"
                        "~/.claude/settings.jsonのhooksでこのコマンドの参照先を確認し、"
                        "不要なら該当フックを削除する",
                    )


def _collect_hook_commands(data: dict, commands: set[str]) -> None:
    hooks_root = data.get("hooks")
    if not isinstance(hooks_root, dict):
        return
    for _event_name, matchers in hooks_root.items():
        if not isinstance(matchers, list):
            continue
        for matcher in matchers:
            if not isinstance(matcher, dict):
                continue
            inner_hooks = matcher.get("hooks")
            if not isinstance(inner_hooks, list):
                continue
            for hook in inner_hooks:
                if not isinstance(hook, dict):
                    continue
                command = hook.get("command")
                if isinstance(command, str):
                    commands.add(command)


def _merge(data: dict, managed: dict) -> None:
    """managedの設定をdataに再帰的にマージする。

    dictは再帰マージ、listはunionマージ（順序維持・重複排除）、
    それ以外はmanaged側で上書き。`_IGNORED_KEYS` はマージ対象外。
    """
    for key, value in managed.items():
        if key in _IGNORED_KEYS:
            continue
        if key in data and isinstance(data[key], dict) and isinstance(value, dict):
            _merge(data[key], value)
        elif key in data and isinstance(data[key], list) and isinstance(value, list):
            data[key] = _union_list(data[key], value)
        else:
            data[key] = value


def _union_list(existing: list, managed: list) -> list:
    result: list = []
    seen: set = set()
    for item in existing + managed:
        try:
            key: object = ("h", item)
            hash(key)
        except TypeError:
            key = ("j", json.dumps(item, sort_keys=True, ensure_ascii=False))
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result
