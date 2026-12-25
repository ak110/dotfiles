# Claude Codeの機能と週次調査

Claude Codeで使える拡張・フック・スキルを[構成と機能](#構成と機能)にまとめる。
X APIを使う週次調査の設定は[週次分析と外部情報の調査](#週次分析と外部情報の調査)にある。

## 構成と機能

### ModsでClaude Codeを拡張する

Modsは、Claude Codeの画面やツール呼び出しを拡張するプラグインである。
既存のstatusline表示、`atk agents`の委譲操作、[コスト集計](claude-code-models.md#コストとレビュー指標の集計)はそのまま使い、独自のペインや操作が必要な場合に検討する。

- 作成と確認: 対話セッションで`/plugin-authoring`を起動して作成する（API・サンプル・手順は[公式サンプル](https://code.claude.com/docs/en/plugins/mods/overview#try-a-sample-mod)と[公式作成ガイド](https://code.claude.com/docs/en/plugins/mods/create)）。
  読み込み確認・停止・再読み込みは[Modsの確認と停止](claude-code-settings.md#modsの確認と停止)を参照
- 注意点: Modは実行中のOSアカウント権限で動くため、試す前にコードを確認し信頼できるものだけを読み込む。
  `claude -p`やAgent SDKなどの非対話セッションではhooksは動くがペイン表示は利用できない（[公式の対応範囲](https://code.claude.com/docs/en/plugins/mods/overview#where-mods-run)）

### 常時有効な仕組み

セッション開始時とセッションの圧縮の後には、フックが最初に読むスキル`atk-mode`の起動を求める1行を通知し、エージェントが規範を読み直せるようにする（配置と配送は[最初に読むスキル](../../agent-toolkit/skills/atk-mode/SKILL.md)・[規範の配送の設計](../development/design-hosts.md#ルールの配置と配送)、スキル・フック・MCPの役割は[READMEの構成と機能](../../agent-toolkit/README.md#構成と機能)を参照）。

- 途中報告と完了の見分け方: 作業途中の報告は会話内Modが表示し、最後の回答はClaude Codeの通常テキストで表示される。
  完了は末尾の`以上で、このセッションの作業は全て終わった。`で見分けられる。
  会話内の表示を担う`send_to_user`の本文チェックが誤検出したときの扱いは[本文送信と再送](../../agent-toolkit/skills/confirm-with-user/references/presentation.md#claude-codeの本文送信と再送)を参照
- フック仕様とCodex対応: 各フックの処理とホストごとの対応状況は[フックのホスト対応](codex-guide.md#フックのホスト対応)、Codexでの信頼操作は[フックの信頼確認](codex-guide.md#フックの信頼確認)を参照

### 手動で起動する主なスキル

Claude Codeでは`/`、Codexでは`$`を付けて起動する（最初の操作は[READMEの最初の操作](../../agent-toolkit/README.md#最初の操作)、運用例は[推奨ワークフロー](claude-code-workflows.md#推奨ワークフロー)を参照）。

| スキル・引数 | 用途 |
| --- | --- |
| `agent-toolkit:atk-mode <作業> [入力]` | 各作業を起動する共通スキル。作業は`add-awi-by-user`・`implement`・`process-user-comments`・`process-wi`・`process-loop`・`intervene`・`review-session`・`export-session`。例: `add-awi-by-user <要求>`、`process-wi [single-lane\|all-repos]` |
| `agent-toolkit:atk-mode implement --uwi <要求>` | 方針の確認の後の質問と完了報告を、端末ではなく1つのUWIで受け取る。`atk serve`で答えると続きが進む（会話は開いたままにする） |
| `agent-toolkit:atk-mode review-session [着眼点]` | 現在のセッションを振り返り、原因と恒久対策をAWIとして登録する |
| `agent-toolkit:atk-mode review-session batch` | 振り返り待ちのセッションをまとめて分析する（初期設定では自動起動。停止は`atk config set session_review_auto_start false`）。Claude Codeなどのエージェントがツール（シェル実行など）から直接起動した`claude`・`codex`のセッションは待ちに入らない（`atk run-skill`経由は入る） |
| `agent-toolkit:atk-mode review-session meta`・`research`・`architecture`・`ablation` | 週次のメタ分析・外部情報調査・設計点検・指示の削減の試行（設定は次項） |
| `agent-toolkit:atk-mode export-session` | Claude CodeとCodexのセッション記録をMarkdownへ出力する |
| `agent-toolkit:continue [追加の指示]` | 利用上限や誤操作による割り込みで止まった作業を、中断前の指示に従って再開させる（ユーザーだけが起動でき、エージェントからは起動されない） |

#### 週次分析と外部情報の調査

週次ジョブ（`meta`・`research`・`architecture`・`ablation`）は、Claude週間上限リセットの12時間後に始まる1週間ごとに1回、`atk serve`常駐か`atk weekly install`で登録したOSスケジューラから起動する。
未完了時はセッション開始・終了時にも起動し、利用枠を観測できないときは見送る。
見送りが1日以上続くとUWIで1回だけ知らせるので、`atk config usage --refresh`で利用枠を取得する。

- 自動起動の切替（ホスト別設定。同じキューの複数ホストでは1台だけ残して止める）:
  - `weekly_meta_auto_start`: 初期値`true`（`session_review_auto_start`が`false`でも停止）
  - `weekly_research_auto_start`・`weekly_architecture_auto_start`・`weekly_ablation_auto_start`: いずれも初期値`false`。
    この3つは、同じ回が2回続けて失敗すると、以後の自動の再実行が1日1回になる
- 指示の削減の試行（`ablation`）は、`agent-toolkit`と`agent-basics`の指示を毎週1ファイル選び、大きく短くした版を試す。
  使用中の指示は書き換えず、結果が落ちなかった版の反映をAWIとして登録する。
  dotfilesを登録していない環境では試行せず、その旨を報告する
- 外部情報調査（`research`）の前提とX購読:
  - dotfilesへのAWI投入が可能な環境では、モデルの評判に差分があれば調査担当がモデル使い分け指針の更新AWIを自動で投入する。
    結果に「指針の更新:」とAWI名が表示され、回答で選ぶ必要はない
  - `atk config repos`の登録先を対象とするため、起動ホストに1件以上の実在Git作業ツリーを登録する
  - X購読はprivate-notesの`research-subscriptions.json`で共有する。
    結果UWIの回答、または`atk run-script research-sources -- --add-account=<アカウント>` / `--add-query=<検索語>`（削除は`--remove-account` / `--remove-query`）で編集する
  - X APIは`weekly_research_x_api`を`true`にし、下の`X_BEARER_TOKEN`を設定したホストだけで呼ぶ。
    支出の上限は、有効にする前に[X Developer Consoleの支出上限](https://docs.x.com/x-api/getting-started/pricing#spending-limits)で設定する。
    調査が1回に読む件数は100投稿・20ユーザーまでである。
    購読1件ごとに最低でもアカウントは5投稿、検索語は10投稿を割り当てる。
    その合計が100投稿を超えるか、アカウントが20を超えると、週ごとに対象を入れ替える（読まない週の投稿は欠ける場合がある）
  - `X_BEARER_TOKEN=値`は担当端末の`weekly_research_x_env`へ保存する（設定画面または`atk config set weekly_research_x_env <KEY=VALUE>`。扱いは[認証の用意](claude-code-connections.md#認証の用意)と同じ）
