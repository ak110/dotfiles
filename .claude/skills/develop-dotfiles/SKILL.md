---
name: develop-dotfiles
user-invocable: false
description: >
  dotfilesの環境・専用worktree・一時複製・mise状態の準備、変更したatkの起動、依存更新、検証の選定・実行・判定、
  テストの配置・新設・編集・レビュー、テストとCIの所要、統合・公開・push前検証に使う。
  makeのupdate・test・format・setup-browser・setup-pwsh・test-browser、pyfltr・pytestの直接起動、画面の実描画も含む。
  commit type・メッセージ方針・.gitmessageの編集、Claude Code・Codex本体のバイナリ調査、review-sessionの固有資料の特定、
  dotfilesを含むprocess-wi（all-repos統括を含む）の所要目標と完了条件の適用時にも使う。
---

# dotfilesの開発手順

環境準備・検証・commitを行う担当は、これから行う操作に当たる行を選び、判断や実行の前に該当資料を全文読む。
これにより、dotfiles固有の環境・検証・commitの決まりを外さずに、変更を壊さず統合・公開できる。
リリース運用は`release-dotfiles`、配布元と配布先の対応は`dotfiles-repo-layout`が扱う。

## 作業と資料

| 作業・条件 | 読む資料 |
| --- | --- |
| worktreeでのmise・uv・atkの動作と環境変数を確認する | `.claude/skills/develop-dotfiles/references/worktree.md` |
| `make update`・`make update-actions`を実行の候補にする | `.claude/skills/develop-dotfiles/references/dependency-update.md`、更新後の検証は`.claude/skills/develop-dotfiles/references/verification.md`「変更範囲の検証の値」 |
| テストを追加・変更・レビューする | `.claude/skills/develop-dotfiles/references/verification.md`「テスト配置」、`.claude/skills/develop-dotfiles/references/verification-execution.md`「テストとCIの所要基準」 |
| 変更を検証する（対象の選定、pyfltr・pytest・`make test`・`make format`の実行） | `.claude/skills/develop-dotfiles/references/verification.md`「変更範囲の検証の値」、`.claude/skills/develop-dotfiles/references/verification-execution.md`「検証コマンドの実行」 |
| 統合準備完了を返すか受理する | `.claude/skills/develop-dotfiles/references/verification-publishing.md`「統合準備での行数検査」 |
| 統合の最終検証（変更ファイルのlintと直接importする試験）、公開前・push前の検証、ローカルの`make test`が実行しないCIジョブの確認、Windowsの更新を最後まで試す | `.claude/skills/develop-dotfiles/references/verification-publishing.md`（全節） |
| テストやCIの結果を成功時も含めて判定する | `.claude/skills/develop-dotfiles/references/verification-execution.md`「テストとCIの所要基準」 |
| `agent-doc-tone`の報告へ対処する | `.claude/skills/develop-dotfiles/references/verification-values-tone.md` |
| 実ブラウザーで確認する操作の試験・起動例・証拠を探す | `.claude/skills/develop-dotfiles/references/browser.md` |
| `atk`のCLIの変更を、commit前に実プロセスで動かして確かめる | `.claude/skills/verify/SKILL.md` |
| Claude Code・Codex本体のバイナリを検索する | `.claude/skills/develop-dotfiles/references/host-binaries.md` |
| commitのtypeを判定する | `docs/development/commit-types.md`（判定例） |
| `/atk-mode review-session`で本リポジトリ固有の振り返りの参照文書（所要時間の目標と振り返りの観点）を読む | Claude Codeでは`~/.claude/docs/session-review-dotfiles.md`、Codexでは`~/.codex/docs/session-review-dotfiles.md`（原本は`.chezmoi-source/dot_claude/docs/session-review-dotfiles.md`） |

## 読込表

| 時点または条件 | 全文読む資料 |
| --- | --- |
| 不変条件のテストの検証対象を探索する時 | `agent-basics:check-execution/references/verification-scope.md` |

## 依存関係の更新

GitHub Actionsのハッシュピンだけなら `make update-actions` を使う。
それ以外の依存には、現行の `Makefile` の `update` と子targetが依頼対象を含む時だけ `make update` を候補にする。
両uvロックの更新後は `ci-deps-check` でコンテナー内の導入を確かめ、 `prek autoupdate`、 `mise lock`、 `pinact` へ進む。
Rustのロックは `Cargo.toml` の制約内で更新し、fmt・clippy・testを実行する。
全量の検証はCIへ任せ、手元で全量のpytestを実行しない。
統合前に全体の結果が要れば `scripts/ci_candidate.py` を使う。

## ホスト本体のバイナリの検索

公式資料と提供元のIssueで判断できない挙動は、実体のバイナリの検索で補う。
検索対象のパスを解決し、件数は `rg` の固定文字列検索、前後の文は検索文字列をエスケープした正規表現で取得する。
タイムアウトと該当なしを区別し、件数が少なければ文字列テーブルとJavaScriptソースの両方の一致を調べるために `-m` で制限せず全件をmanaged-tempへ保存する。
検索例は `.claude/skills/develop-dotfiles/references/host-binaries.md` にある。
公式資料・Issue・バイナリの観測を合わせてbugfixで原因・回避策を判断する。

## 所要時間と完了条件

本リポジトリのWIは、選定（取り込み）から、そのWIを含む公開の反映検収までを原則180分以内に収める。
別cwdのall-repos統括にも適用する。
WIの選定はprocess-wiが担う。

各WIの実装・必要な品質確認と、そのWIを含む公開のCI・反映を検収した時点を計測の終点とする。
選定と統合は公開待ちでも続ける。
着手後は選んだ全件と必要な品質工程を保ち、完遂する。
目標と反映検収までの実績を比べ、超過した工程と原因を記録する。
繰り返す遅れや削れる負担のうち、改善策があり未登録の問題をAWIにする。
既存WIが扱う問題はそのWIへ追記する。
進行中の残件にも効く改善は、必要な品質を保った上で、追加の作業と短縮できる待ちを比べて着手時機を決める。

レーン数の上限は取り込み時点の対象系統の候補数から既存の式で決まる。
独立準備・先行レビュー・共有検証と成功再利用により、選んだ仕事を効率よく処理する。
同じホストで把握している方式・性能の全量比較も共有実行枠を占める有限資源として配分に含める。
この処理の統括（単回実行では選定メイン）が起動する計測は必須検証と重ならない時間へ置く（`.claude/skills/develop-dotfiles/references/verification-execution.md`「検証コマンドの実行」）。
別セッションが起動元の計測は制御できるとみなさず、その計測の担当と合意した空き時間で行う。
内部担当の読み取り・実装・レビューを合わせた同時数Cは資源・サービス・総費用から選ぶ。
マシン全体で作業中の委譲先の数は、役割を問わずagents_serverの上限（`atk config`の`agents_concurrency`。初期値は論理CPU数×2.5）で起動時に制限されるため、レーン担当と評価用担当を含めた合計がこの上限を超えるCを見込みに使わない。
進行中の30分点検では、残量・実測速度・待ち・依存を比較し、上限内で構成を見直す。
計測範囲は`.chezmoi-source/dot_claude/docs/session-review-dotfiles.md`「セッションの所要時間目標」に従う。

振り返りの比較には `.claude/skills/develop-dotfiles/references/process-wi-duration.md` に示す基準値を使う。

## コミットメッセージ方針

共通のメッセージ方針を変える時は、エージェント向けの方針とGit入力時の案内の両方へ反映する。
原本と配布先の対応は `.claude/skills/develop-dotfiles/references/commit-message.md` にある。

## atk serveの画面と実ブラウザー

- 端末ごとの比較・編集は1端末1行にし、端末の切替ドロップダウンで代用しない。
  一覧絞り込み、狭幅での移動、作成先を1つ選ぶ入力は端末別の比較と区別する。
  CLIと画面の表示値と表示条件をそろえ、件数・状態・案内は操作する対象の近くに置く。
  取得失敗では影響する対象と取れる操作を示す。
- WIファイル名だけを太字にせず、詳細題名は本文以上のサイズにし、狭幅の折り返しで状態や閉じる操作を覆わない。
  同じ役割の部品は既存の配置・余白・文字階層を使い、実装前とユーザビリティレビューで通常幅・狭幅を同種画面と比べる。
- UI・ブラウザー経由のサーバー処理・静的資産・実ブラウザーテストを変えたら、 `make test-browser` と同条件で影響操作を確かめる。
  試験の対応と起動例は `.claude/skills/develop-dotfiles/references/browser.md` にある。
  代表操作をテストの入力とassertionへ対応付け、表示と最終の保存結果を区別して検収する。
  レーンではブラウザー受入の手順を使い、全量と統合の判定はCIの `browser-e2e` に任せる。
  システム依存がなければ端末所有者に導入を任せ、不足と未実施の検証を報告する。
- 手動描画は空の一時領域と空きポートで前景起動し、importの前にホームと状態を隔離する。
  WI・索引・計画・セッション記録とキャッシュ・計測ログの実体を確かめ、領域外のパスや実リモートを拒否する。
  CLIでは本番と同じ設定解決で現行・旧形式の設定も一時領域に閉じる。
  Web Pushとホストを操作する週次処理を起動せず、試験アプリでは合成データと代替操作を使う。
  時刻表示を変えたら資料のように前日・日付またぎ・冷却を含むデータで確かめる。
  描画はブラウザーツールか既存のPlaywrightで観測し、終了と回収はrun-commandsで行う。
- 失敗時はpytest末尾かCI job要約の「ブラウザー試験の失敗」から初回失敗箇所と証拠の所在を読み、 `failure.txt` と `*-trace.zip` で操作を調べる。

## 文書の語調の診断

`agent-doc-tone` の報告では `.claude/skills/develop-dotfiles/references/verification-values-tone.md` の終了状態と閾値を参照し、指示語を対象が分かる語へ変え、不要な否定を肯定形へ直す。
明確な禁止、専門用語、正式名称、引用、検出データと保存形式名は用途を区別して保つ。

## 作業ツリーの準備

1. 恒久環境と回収する検証用の環境を分ける。
   試行用worktreeはrun-commandsで所有と回収条件を登録し、裸の `git worktree add` や通常のファイルコピーで代用しない。
   回収予定の領域はローカル依存の同期だけを行い、CLI導入、bootstrap、Git hook・テンプレート変更は恒久環境に限る。
   Windowsの実更新の検証は公開前検証のWindowsの手順を選ぶ。
2. 複製元と異なる `mise.toml` や専用状態領域を使う場合は、作成者が検証前に設定の絶対パスを `mise trust` へ渡す。
   linked worktreeは元checkoutのルートの設定、複製なら複製先を指定する。
   専用状態領域の利用・信頼登録が許可されなければmiseが要る検証を未実施とし、許可される時は検証にも同じ環境変数を渡す。
   既存登録を上書きする `MISE_TRUSTED_CONFIG_PATHS` は使わない。
3. 信頼登録後にルートの `make sync` を使い、専用のルート `.venv` を `uv.lock` と `.python-version` に合わせる。
   `agent-toolkit/` には別の仮想環境を作らず、miseのツール・shimは別に用意する。
   PyPIの名前解決に失敗し、許可されたローカルキャッシュが使える時だけ `UV_OFFLINE=1 make sync` を試し、後続のuvにも同じ値を渡す。
   キャッシュ不足・同期不可なら依存する検証を未実施とする。
   Makeの外からuvを起動する時も専用環境を確認する。
4. 変更した `atk` を動かす担当とその委譲先・入れ子の操作へ、対象worktreeの `agent-toolkit/scripts/atk` の絶対パスを渡す。
   `info` のrootを対象に照合し、 `agents_server` を直接動かす時は親子とも通常の世代登録簿と分ける。
   実装の解決順と分離に使う環境変数は `.claude/skills/develop-dotfiles/references/worktree.md` にある。
5. プロセス終了後にrun-commandsの `finish` で回収し、空の領域を削除する。
   無視対象の生成物は一緒に捨て、変更・合成コミットを捨てる時だけ `--discard` を使い、保持理由を解消して再実行する。
