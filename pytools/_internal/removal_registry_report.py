"""撤去表の期限切れ・期限間近の項目を報告するCLI。

定期実行のAuditワークフローが`uv run --frozen python -m pytools._internal.removal_registry_report`で毎日実行する。
該当項目があれば項目と対処を標準エラーへ出して終了1、なければ終了0とする。
規則と、コミットフックで判定しない理由は`removal_registry.py`の説明を参照する。
"""

import argparse
import datetime
import sys

from agent_toolkit._atk import config_keys, outcome

from pytools import update_ssh_config
from pytools._internal import connect_personal_norms, removal_registry, removed_paths
from pytools._internal import update_claude_settings as ucs


def tables() -> dict[str, list[removal_registry.HasRegistered]]:
    return {
        "config_keys.RENAMED_KEYS": list(config_keys.RENAMED_KEYS.values()),
        "config_keys.SHARED_COPY": [config_keys.SHARED_COPY],
        "connect_personal_norms.MOVED_RULES": list(connect_personal_norms.MOVED_RULES),
        "connect_personal_norms.MOVED_SKILLS": list(connect_personal_norms.MOVED_SKILLS),
        "removed_paths._REMOVED_PATHS": [entry for entries in removed_paths._REMOVED_PATHS.values() for entry in entries],  # noqa: SLF001
        "removed_paths._REMOVED_PATHS_IF_CONTENT": [
            entry
            for entries in removed_paths._REMOVED_PATHS_IF_CONTENT.values()  # noqa: SLF001
            for entry in entries
        ],
        "update_ssh_config._REMOVED_AUTHORIZED_KEYS": list(update_ssh_config._REMOVED_AUTHORIZED_KEYS),  # noqa: SLF001
        "update_claude_settings._REMOVED_HOOK_COMMAND_SUBSTRINGS": list(ucs._REMOVED_HOOK_COMMAND_SUBSTRINGS),  # noqa: SLF001
        "update_claude_settings._REMOVED_HOOK_REGISTRATIONS": list(ucs._REMOVED_HOOK_REGISTRATIONS),  # noqa: SLF001
        "update_claude_settings._REMOVED_ENV_KEYS": list(ucs._REMOVED_ENV_KEYS),  # noqa: SLF001
        "update_claude_settings._REMOVED_KEYS": list(ucs._REMOVED_KEYS),  # noqa: SLF001
        "update_claude_settings._REMOVED_KEY_VALUES": list(ucs._REMOVED_KEY_VALUES),  # noqa: SLF001
        "update_claude_settings._REMOVED_CONFIG_KEYS": list(ucs._REMOVED_CONFIG_KEYS),  # noqa: SLF001
        "update_claude_settings._REMOVED_LIST_ITEM_SUBSTRINGS": list(ucs._REMOVED_LIST_ITEM_SUBSTRINGS),  # noqa: SLF001
        "update_claude_settings._REMOVED_LIST_ITEMS": list(ucs._REMOVED_LIST_ITEMS),  # noqa: SLF001
    }


def main(argv: list[str] | None = None) -> int:
    outcome.force_utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--today",
        type=datetime.date.fromisoformat,
        default=None,
        help="判定の基準日（YYYY-MM-DD）。省略時は実行した日",
    )
    args = parser.parse_args(argv)
    today = args.today if args.today is not None else datetime.date.today()
    report = removal_registry.due_report(tables(), today)
    if report:
        print(
            f"撤去表に期限切れまたは期限まで{removal_registry.NOTICE_DAYS}日以内の項目がある（基準日 {today}）:",
            file=sys.stderr,
        )
        for line in report:
            print(line, file=sys.stderr)
        print(
            "次の操作: 報告された項目をpytools/_internal/removed_paths.pyと"
            "pytools/_internal/update_claude_settings.pyと"
            "pytools/_internal/connect_personal_norms.pyと"
            "pytools/update_ssh_config.pyと"
            "agent-toolkit/agent_toolkit/_atk/config_keys.pyの表から外してコミットする。"
            "SHARED_COPYは、参照する控えの処理も一緒に外す"
            "（公開担当が未登録の間に端末の値を残す条件は、docs/development/design-session-review.mdに従って残す）",
            file=sys.stderr,
        )
        return 1
    print(f"撤去表の全項目は期限まで{removal_registry.NOTICE_DAYS}日より先にある（基準日 {today}）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
