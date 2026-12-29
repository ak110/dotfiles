# GitHub Actions

GitHub Actionsのワークフローと公開設計で注入脆弱性・二重リリース・不要なCI待機を防ぐ基準を示す（`actionlint`・`yamllint`診断に従う）。

## 検証・依存・CIと公開の設計

- 外部actionは改ざんを防ぐため`uses: owner/repo@<commit-sha> # vX.Y.Z`で固定し、Renovateやpinact等でメジャーバージョンまで更新する。
- 変更検証・統合・全体CI・配布の順に守る対象と品質を定め、初公開と全公開までの所要時間・Runner稼働量・手作業・保守費の計測と見込みから重複削除・集約・結果再利用（条件はcheck-executionで確認）を比べる。
  統合ブランチ経由のリリース制御方式と既定ブランチ直結方式はリリース分離の要否で選ぶ。
- キャッシュの採否は`agent-basics:coding-standards/SKILL.md`「依存と自動生成物」で判断する。
- 準備を共有できる独立した処理を別ジョブに分ける前に、同じジョブで同時に動かす案と比べる。
  実行機に余裕があれば同時に動かし、前の処理の結果を使う時や書き込みが競合する時、資源の取り合いで遅くなる時は順に動かす。
  独立した一群をまとめて待つには`parallel`を使い、準備を後続の処理と重ねるには`background: true`で始めて結果が要る前に`wait`で待つ。
  どちらも複合アクションの内部や未対応のGitHubでは使えない。
  必須チェックが失敗したらジョブも失敗させる。
- `actionlint`だけが未対応なら、対象のワークフローで新しい構文による誤診断だけを一時的に除外し、各処理を引き続きチェックできる`background`と`wait`を優先する。
  `parallel`の内側をチェックできない場合は、必須チェックを別の方法で保ち、見逃しのリスクに短縮が見合う時だけ使う。

## 権限と秘密情報

- `permissions:`はワークフローかジョブ単位で最小（基本は`contents: read`）にし、シークレットは`${{ secrets.NAME }}`で参照する。
  クラウド配備ロールは`agent-basics:design-standards/references/cloud-account-baseline.md`で点検する。
- シェル注入と特権奪取を防ぐため、`${{ github.event.* }}`等の外部値は`run`へ直接展開せず`env:`経由で`"$VAR"`として引用し、外部PRのコードや入力を`pull_request_target`等の特権環境で実行しない。

## 並行制御・破壊的ステップ・シェル実行

- 同一資源を扱うワークフローには`concurrency:`を設定し（リリースは`cancel-in-progress: false`、PR CIは`true`）、リリース処理は既存タグ・Release・公開済みパッケージを確かめて冪等にする。
- 取り消せない公開ステップ（タグプッシュ・PyPI公開・レジストリプッシュ・Release作成）の前に事前検証を置いて復旧費が高いものほど後ろへ並べる。
  リリース直後の自パッケージ解決は`agent-basics:coding-standards/references/dependencies.md`「公開待機設定」に従う。
- ステップ間出力は`$GITHUB_OUTPUT`で渡し、`run`シェルは未定義変数・途中失敗停止と`pipefail`を有効にする。
  期待する非0終了は個別条件式か最小区間の`set +e`で判定し、入力打ち切りパイプは`agent-basics:coding-standards/references/bash.md`に従う。
