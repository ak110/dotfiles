"""Claude接続の共有settings関数を既存の呼び出し元へ公開する。"""

from agent_toolkit._common import claude_connection

SettingsFile = claude_connection.SettingsFile
cleanup_settings = claude_connection.cleanup_settings
merge_settings = claude_connection.merge_settings
