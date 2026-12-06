# 週次の設計点検で使う例

境界に原因がある設計の提案例（`github.com/ak110/dotfiles`の`agent-toolkit/agent_toolkit/_atk/`配下）: UWI本文のどの行を問いとするかを、`atk wi`と`atk serve`が別々の規則で選んでいる。
問いを選ぶ判断は`wi/formatters.py`に戻す。
これで画面側の`serve/wi_operations.py`の独自抽出を省き、CLIの`--summary-only`の出力形式は保てる。
