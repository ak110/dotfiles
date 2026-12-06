# WI保存前のCLI引数と出力

## 保存前の確認

実行順と、引数を加える条件はdraft-wi本文「保存前の確認」にある。
以下は手順3で使うコマンドの形と出力である。

| 用途 | コマンドの形 |
| --- | --- |
| 新規 | `atk wi add --dry-run --body-file <原稿の絶対パス> --source <source>` |
| 基点を固定した新規AWIへ加える引数 | `--target-repo <宛先worktree> --draft-base <調査したブランチ> <完全OID>` |
| 更新 | `atk wi edit <ファイル名> --dry-run --body-file <原稿の絶対パス>` |
| 追記 | `atk wi edit <ファイル名> --append --dry-run --body-file <追記原稿の絶対パス> --target-repo <対象リポジトリ>` |
| 宛先リポジトリを変える更新（新しい宛先worktreeで実行） | `atk wi edit <ファイル名> --dry-run --body-file <原稿の絶対パス> --draft-base <宛先ブランチ> <完全OID>` |
| 抽出先の固定 | `--opening-output <抽出先の絶対パス>` |

同じ宛先を更新する場合は`--target-repo <宛先worktree>`でも宛先worktreeを指定できる。
宛先を変える時のfrontmatterの`target_repo`は`github.com/org/new-repo`の形式で書く。
`--draft-base`の宛先ブランチは`refs/heads/<ブランチ>`か、宛先に実在し、`/`を含まないブランチ名で指定する。
統合先を指定できる条件はdraft-wiの「対象の調査基点」にある。
本保存は同じ入力から`--dry-run`だけを外す。

dry-runは標準出力と標準エラーの`警告:`・`次の操作:`を発生順に1つのファイルへ保存し、最後の行の`出力保存先:`に絶対パスを示す。
冒頭の抽出先は原稿ごとに出力する。
`情報:`は先送りの候補を示す。
