# auto modeの設定を調べるCLI

| サブコマンド | 出力 |
| --- | --- |
| `claude auto-mode defaults` | デフォルト全ルールのJSON |
| `claude auto-mode config` | 現在有効な設定（デフォルトとカスタム） |
| `claude auto-mode critique` | カスタムルールの曖昧さ・冗長さ・偽陽性リスク（非決定的で終了0でも欠損しうるため、`agent-toolkit:handle-permission-denial/SKILL.md`「カスタムルール追加のワークフロー」手順5で扱う） |
