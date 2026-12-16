# 一時領域（managed-temp）の配置と公開操作

## 一時rootと自動削除

managed-tempの一時rootは次のディレクトリである。

- Linux: `${XDG_CACHE_HOME:-~/.cache}/agent-toolkit/managed-temp`
- macOS: `~/Library/Caches/agent-toolkit/managed-temp`
- Windows: `%LOCALAPPDATA%\agent-toolkit\managed-temp`

一時root直下の各ディレクトリと通常ファイルは、配下の最終更新から7日を過ぎると`atk`の実行時に自動で削除される。
終了を確かめられた会話のセッションのmanaged-tempは、配下の最終更新から1日を過ぎると領域ごと削除される（未回収の結果を持つ担当、生存する委譲元の子孫、処理中のAWIの着手した会話の領域は残る）。
領域外の実在するgitdirと逆参照が一致する登録済みworktreeを含む領域と、使用中の配布物の複製は削除の対象から外れる。
判定の設計記録は、agent-toolkitの開発リポジトリ（`github.com/ak110/dotfiles`）の`docs/development/design-storage.md`にある。

## セッションのmanaged-temp

SessionStartは、セッションごとに一時root直下へ専用のディレクトリを準備し、その絶対パスをコンテキストへ通知する。
同じ`session_id`で再開した会話と会話の圧縮の後も、同じパスが通知される。
`Agent`ツールで起動されたサブエージェントには担当専用の子ディレクトリが通知される。

## 作業用領域と試行用worktreeの操作

| 対象 | コマンドまたは仕様 |
| --- | --- |
| ディレクトリの作成 | `mktemp -d '<格納先の絶対パス>/<用途>-XXXXXXXX'`。Windows PowerShellでは `New-Item -ItemType Directory -Path <絶対パス>` |
| 共有領域への作成 | `mktemp -d -p <共有先の絶対パス>` |
| 所有の印 | `atk run-script work-dir -- <作成した絶対パス>`。既定の所有者は祖先のClaude Code・Codexの対話CLI本体。作業を続ける別のプロセスは `--owner-pid` で指定 |
| 印の対象外 | `atk-output-`・`quality-experiment`・`work-contract`・`handoff`で始まる名前と `pytest-verification-` |
| 試行の作成 | `atk trial-worktree create <作成先の絶対パス> --repo <元のworktree> --base <完全OID>`。 `--branch` は `refs/heads/atk-trial/<id>` を作成、 `--hold` は消費待ちを登録、 `--discard` は中断時に変更ごと回収できるよう登録 |
| 試行の回収 | `atk trial-worktree finish <id\|作成先パス> [--expected-path <作成先>]`。 `--consumed` は消費済み、 `--discard` は未保存の変更や合成コミットを含めて回収を許可 |
| 作業用ディレクトリの回収 | `rm -r -- <作成した絶対パス>`。Windows PowerShellでは `Remove-Item -LiteralPath <作成した絶対パス> -Recurse -Force` |

空き不足時の掃引では、所有の印を付けた領域は所有者の終了後に中身ごと回収されうる。
容量不足の警告は自動掃引の観測範囲に限られるため、保護・猶予・削除失敗や対象外の領域を、回収できないことや残存がすべて使用中であることの根拠にしない。
容量の不足に気付いた担当は、今の不足を`agent-toolkit:run-commands/SKILL.md`「プロセス終了の安全規定」で回収する作業と、不足を生んだ生成元や回収処理を恒久的に直す作業を分ける。
自分で直せない恒久修正は、不具合として既存の手段（process-wiの不良の振り分け、なければAWI）へ渡す。
中断などで残った試行用worktreeは、日次の自動掃引と `atk lane delete` でも `finish` と同じ判定で回収される。
