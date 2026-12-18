# 一時領域（managed-temp）の配置と公開操作

守る結果: OS別の一時root・自動掃引条件・所有登録・試行worktree操作を統一し、使用中データの誤削除と容量逼迫を防ぐ。

## 一時rootと自動削除

- Linux: `${XDG_CACHE_HOME:-~/.cache}/agent-toolkit/managed-temp`
- macOS: `~/Library/Caches/agent-toolkit/managed-temp`
- Windows: `%LOCALAPPDATA%\agent-toolkit\managed-temp`

一時root直下の各要素は最終更新から7日経過後に`atk`実行時の自動掃引で削除される。
終了確認済みセッションのmanaged-tempは最終更新1日経過後に削除される。
未回収結果を持つ担当・生存委譲元の子孫・処理中AWI着手会話・外部実在gitdirと一致する登録worktree・使用中配布物複製は保護される（設計記録は`docs/development/design-storage.md`）。

## セッションのmanaged-temp

SessionStartはセッション専用ディレクトリの絶対パスを通知し、同一`session_id`の再開・圧縮後も同じパスが維持される（`Agent`サブエージェントには専用子ディレクトリが通知される）。

## 作業用領域と試行用worktreeの操作

| 対象 | コマンドまたは仕様 |
| --- | --- |
| ディレクトリ作成 | `mktemp -d '<格納先の絶対パス>/<用途>-XXXXXXXX'`（PowerShellは`New-Item -ItemType Directory -Path <絶対パス>`） |
| 共有領域への作成 | `mktemp -d -p <共有先の絶対パス>` |
| 所有の印 | `atk run-script work-dir -- <作成した絶対パス>`（別プロセス継続は`--owner-pid`） |
| 印の対象外 | `atk-output-`・`quality-experiment`・`work-contract`・`handoff`・`pytest-verification-`開始名 |
| 試行の作成 | `atk trial-worktree create <作成先絶対パス> --repo <元worktree> --base <完全OID>`（`--branch`・`--hold`・`--discard`） |
| 試行の回収 | `atk trial-worktree finish <id\|作成先パス> [--expected-path <作成先>]`（`--consumed`・`--discard`） |
| 作業領域の回収 | `rm -r -- <作成した絶対パス>`（PowerShellは`Remove-Item -LiteralPath <作成した絶対パス> -Recurse -Force`） |

空き容量不足時の掃引では所有印付き領域が所有者終了後に回収されうる。
自動掃引警告の保護・猶予対象を「全て使用中で回収不能」の根拠と誤認せず、容量不足時は`agent-toolkit:run-commands/SKILL.md`「プロセス終了の安全規定」による当面の回収と生成元・回収処理の恒久修正（自力修正不能ならAWI化）を分けて進める。
