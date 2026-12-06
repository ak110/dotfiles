# WI保存前のCLI引数と出力

## 保存前の確認

実行順と条件はdraft-wi本文「保存前の確認」にある。
以下は手順3で使うCLIの引数と出力である。

- 新規は`atk wi add --dry-run --body-file <原稿の絶対パス> --source <source>`を使う。
  調査の基点を固定した新規AWIは`--target-repo <宛先worktree> --draft-base <調査したブランチ> <完全OID>`も指定する。
  統合先を指定できる条件はdraft-wiの「対象の調査基点」に従う。
  宛先ブランチは`refs/heads/<ブランチ>`か、宛先に実在し、`/`を含まないブランチ名で指定する。
  系統を登録した宛先では、初回・再検収のどちらも本保存と同じ`--target-branch <系統>`を渡す。
- 更新は`atk wi edit <ファイル名> --dry-run --body-file <原稿の絶対パス>`を使う。
  処理中AWIの初回詳細化では`--detail`を加える。
- 既存AWIや質問UWIの経過への追記は`atk wi edit <ファイル名> --append --dry-run --body-file <追記原稿の絶対パス> --target-repo <対象リポジトリ>`を使う。
  元の本文と手作業で合成して置換として検証しない。
  冒頭の抽出は出ず、追記原稿の所在と実際に挿入される追記本文が出るので、それを抽出の代わりに後続の検収へ渡す。
- 宛先を調べ直して更新する場合は、`--draft-base <宛先ブランチ> <完全OID>`を指定し、原稿のfrontmatterへ`target_commit`を書かない。
  同じ宛先を更新する場合は`--target-repo <宛先worktree>`でも宛先worktreeを指定できる。
  宛先リポジトリを変える場合は、原稿のfrontmatterの`target_repo`を新しい宛先の識別子（例: `github.com/org/new-repo`）にする。
  新しい宛先worktreeで`atk wi edit <ファイル名> --dry-run --body-file <原稿の絶対パス> --draft-base <宛先ブランチ> <完全OID>`を実行する（`--target-repo`は付けない）。
  本保存は同じ入力から`--dry-run`だけを外す。
- `source`は`agent-toolkit:draft-wi/references/origin-and-approval.md`「由来と`source`」で決め、原稿のfrontmatterに指定済みなら`--source`を省く。
- UWIの新規では`--type=uwi`と、その問いに必要な回答形式の指定を加える。
- 作業用の抽出先を固定する場合は`--opening-output <抽出先の絶対パス>`を付け、複数原稿では`--body-file`と同じ順に反復する。
  作業用の抽出は入力の原稿と別のパスにする。

dry-runは標準出力と標準エラーの警告・次の操作を発生順に保存し、最後の行の`出力保存先:`に絶対パスを示す。
冒頭の抽出先は原稿ごとに出力する。
`情報:`は先送りの候補を示す。
