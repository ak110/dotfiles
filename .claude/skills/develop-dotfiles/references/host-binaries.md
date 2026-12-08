# ホスト本体のバイナリ検索の操作例

| 対象 | パス・コマンド |
| --- | --- |
| 実体 | `B=$(readlink -f "$(command -v claude)")`、 `C=$(readlink -f "$(command -v codex)")`、 `A=$(readlink -f "$(command -v agy)")`（版は`agy --version`） |
| 特定版のClaude Code | `~/.local/share/claude/versions/<バージョン>` |
| 件数 | `timeout 60 rg -a -c -F -- '<検索文字列>' "$B"` |
| 前後の文 | `timeout 60 rg -a -o -- '.{0,200}<正規表現にエスケープした検索文字列>.{0,200}' "$B"` |

正規表現の `.` は改行や不正なUTF-8シーケンスで止まるため、前後の文は指定より短いことがある。

`rg`を使うのは、組み込みのugrepとGNU grepでは`.{0,N}`の取得が30秒以内に終わらなかったためである。
観測と再検証は `docs/development/audit-records-project-environment.md`「develop-dotfiles：ホスト本体のバイナリの検索：2026年10月4日」にある。
