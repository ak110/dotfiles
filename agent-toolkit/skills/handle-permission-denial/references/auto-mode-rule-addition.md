# auto modeの設定を調べるCLI

| サブコマンド | 出力 |
| --- | --- |
| `claude auto-mode defaults` | デフォルトの全ルールのJSON |
| `claude auto-mode config` | 現在有効な設定（デフォルトとカスタム） |
| `claude auto-mode critique` | カスタムルールの曖昧さ・冗長さ・偽陽性のリスク。非決定的で、終了コード0でも出力が欠ける場合がある。再試行と代替の評価は本スキル「auto modeの許可ルールの追加」の手順5に従う |
