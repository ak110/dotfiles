# Claude Codeの機能と週次調査

Claude Codeで使う拡張機能（Mods）、常時有効なフックの働き、手動で起動する主なスキル、週次X調査の承認残額登録手順をまとめる。
導入と更新は[Claude Code利用ガイド](claude-code-guide.md)を参照。

## 構成と機能

### ModsでClaude Codeを拡張する

Modsは、Claude Codeの画面やツール呼び出しを拡張するプラグインである。
既存のstatusline表示、`atk agents`の委譲操作、[費用集計](claude-code-models.md#費用とレビュー指標の集計)はそのまま使い、独自のペインや操作が必要な場合に検討する。

- 作成と確認: 対話セッションで`/plugin-authoring`を起動して作成する（API・サンプル・手順は[公式サンプル](https://code.claude.com/docs/en/plugins/mods/overview#try-a-sample-mod)と[公式作成ガイド](https://code.claude.com/docs/en/plugins/mods/create)）。
  読み込み確認・停止・再読み込みは[Modsの確認と停止](claude-code-settings.md#modsの確認と停止)を参照
- 注意点: Modは実行中のOSアカウント権限で動くため、試す前にコードを確認し信頼できるものだけを読み込む。
  `claude -p`やAgent SDKなどの非対話セッションではhooksは動くがペイン表示は利用できない（[公式の対応範囲](https://code.claude.com/docs/en/plugins/mods/overview#where-mods-run)）

### 常時有効な仕組み

セッション開始時と会話圧縮の後には、フックが入口スキル`atk-mode`の起動を求める1行を通知し、エージェントが規範を読み直せるようにする（配置と配送は[入口のスキル](../../agent-toolkit/skills/atk-mode/SKILL.md)・[規範の配送の設計](../development/design-hosts-rules-delivery.md)、スキル・フック・MCPの役割は[READMEの構成と機能](../../agent-toolkit/README.md#構成と機能)を参照）。

- 途中報告と完了の見分け方: 作業途中の報告は会話内Modが表示し、最後の回答はClaude Codeの通常テキストで表示される。
  完了は末尾の`以上で、このセッションの作業は全て終わった。`で見分けられる。
  会話内の表示を担う`send_to_user`の本文検査が誤検出したときの扱いは[本文送信と再送](../../agent-toolkit/skills/confirm-with-user/references/presentation.md#claude-codeの本文送信と再送)を参照
- フック仕様とCodex対応: 各フックの判定条件は[design-hooks-host-support.md](../development/design-hooks-host-support.md#フックごとの処理とcodexの対応範囲)、Codexでの信頼操作は[フックの信頼確認](codex-guide.md#フックの信頼確認)を参照

### 手動で起動する主なスキル

Claude Codeでは`/`、Codexでは`$`を付けて起動する（最初の操作は[READMEの最初の操作](../../agent-toolkit/README.md#最初の操作)、運用例は[推奨ワークフロー](claude-code-workflows.md#推奨ワークフロー)を参照）。

| スキル・引数 | 用途 |
| --- | --- |
| `agent-toolkit:atk-mode <作業> [入力]` | 作業の入口（一覧は[入口の場面とスキル](../../agent-toolkit/skills/atk-mode/SKILL.md#場面とスキル)）。例: `add-awi-by-user <要求>`、`process-wi [single-lane\|all-repos]` |
| `agent-toolkit:atk-mode review-session [着眼点]` | 現在のセッションを振り返り、原因と恒久対策をAWIとして登録する |
| `agent-toolkit:atk-mode review-session batch` | 振り返り待ちのセッションをまとめて分析する（既定で自動起動。停止は`atk config set session_review_auto_start false`）。Claude Codeなどのエージェントがツール（シェル実行など）から直接起動した`claude`・`codex`の会話は待ちに入らない（`atk run-skill`経由は入る） |
| `agent-toolkit:atk-mode review-session meta`・`research`・`architecture`・`ui-sweep` | 週次のメタ分析・外部情報調査・設計点検・画面巡回（設定は次項） |
| `agent-toolkit:atk-mode export-session` | Claude CodeとCodexのセッション記録をMarkdownへ出力する |
| `agent-toolkit:continue [追加の指示]` | 利用上限や誤操作による割り込みで止まった作業を、中断前の指示に従って再開させる（ユーザーだけが起動でき、エージェントからは起動されない） |

#### 週次分析と外部情報の調査

週次ジョブ（`meta`・`research`・`architecture`・`ui-sweep`）は、Claude週間上限リセットの12時間後に始まる週枠ごとに1回、`atk serve`常駐か`atk weekly install`で登録したOSスケジューラから起動する。
未完了時はセッション開始・終了時にも起動し、利用枠を観測できないときは見送るため`atk config usage --refresh`で取得する（詳細は[週枠による週次の起動](../development/design-session-review-startup.md#週枠による週次の起動)）。

- 自動起動の切替（ホスト別設定。同じキューの複数ホストでは1台だけ残して止める）:
  - `weekly_meta_auto_start`: 初期値`true`（`session_review_auto_start`が`false`でも停止）
  - `weekly_research_auto_start`・`weekly_architecture_auto_start`・`weekly_ui_sweep_auto_start`: いずれも初期値`false`
- 外部情報調査（`research`）の前提とX購読:
  - dotfilesへのAWI投入が可能な環境では、モデルの評判に差分があれば調査担当がモデル使い分け指針の更新AWIを自動で投入する。
    結果に「指針の更新:」とAWI名が表示され、回答で選ぶ必要はない
  - `atk config repos`の登録先を対象とするため、起動ホストに1件以上の実在Git作業ツリーを登録する
  - X購読はprivate-notesの`research-subscriptions.json`で共有する。
    結果UWIの回答、または`atk run-script research-sources -- --add-account=<アカウント>` / `--add-query=<検索語>`（削除は`--remove-account` / `--remove-query`）で編集する
  - X APIは`weekly_research_x_api`を`true`にし、担当ホストへ週次専用の承認残額を登録するまで呼ばない（1回上限は100投稿・20ユーザー。枠超過時は週ごとに輪番、直近7日対象のため読まない週の投稿は欠ける場合がある）
  - `X_BEARER_TOKEN=値`は担当端末の`weekly_research_x_env`へ保存する（設定画面または`atk config set weekly_research_x_env <KEY=VALUE>`。扱いは[認証の用意](claude-code-connections.md#認証の用意)と同じ）

### 週次Xの承認残額を登録する

週次X調査で有料X APIを使うには、週次の設定担当が承認残額を事前照合して登録する（既存の有効設定や件数・レート制限からは引き継がない。Xが未設定・残額不足でも他情報源の調査は続く）。
全体の流れは「1. 有料送信と自動起動の停止 → 2. 課金状況の確認 → 3. 承認JSONの作成 → 4. 事前照合と登録 → 5. 全入口のバージョン確認と再開」の5段階である。

#### 1. 有料送信と自動起動を止め、実行中の終了を確かめる

1. 週次調査を起動できる全端末で`atk config set weekly_research_x_api false`と`atk config set weekly_research_auto_start false`を実行し、環境変数による上書きも外して手動起動もしない
2. 端末ごとに`atk config get state_dir`配下の`session-review/launches/`で起動記録を確認する。
   開始済みの実行と子プロセスがすべて終了したことをOSのプロセス一覧で確認する（Linux: `ps -eo pid,ppid,lstart,comm`、Windows: `Get-CimInstance Win32_Process`）
3. Linuxの`atk-serve-weekly.service`（`atk serve`が起動。定時用`atk-weekly.service`とは別）は終了を確認する。
   `systemctl --user show atk-serve-weekly.service -p LoadState -p ActiveState -p MainPID -p ControlGroup`を実行し、制御グループが残る場合は`systemd-cgls --user-unit atk-serve-weekly.service`で配下プロセスまで待つ
4. 起動元をたどれない、または実行全体の終了を確認できない場合は、有料送信を停止したままにする

#### 2. 請求周期・消費額・単価を確かめる

有料送信を止めた状態で、[X Developer Consoleの課金](https://docs.x.com/x-api/getting-started/pricing#spending-limits)から現行請求周期・上限・確定消費・投稿とユーザーの読取単価を確認する。
共通上限がある場合は手動と週次を事前配分し、既送信・進行中・課金不明のうち確定消費に含まれると確認できない最大費用を未確定分として控除に含める。

#### 3. 承認JSONを作成する

指定された1台の同じOSユーザー・状態領域で、確認値をJSONファイルへ書く（資格情報は書かない）。
金額の単位は100万分の1米ドル（消費額・単価は切り上げ、上限は切り捨て）とする。

| 項目 | 内容 |
| --- | --- |
| `host` | 実行ホストの`socket.gethostname()`の値 |
| `approval_id` | 承認記録を一意に示す英数字（`_`・`-`・`.`可）。同じ承認には同じ値 |
| `billing_start`・`billing_end`・`expires_at` | 時差付き日時（終了時刻は枠に含まない） |
| `weekly_cap`・`weekly_spent` | 週次配分とその確定消費（同請求周期の更新時は累計） |
| `billing_cap`・`billing_spent`・`unconfirmed` | 請求枠、その確定消費、未確定分 |
| `post_price`・`user_price` | 承認期間を通じた投稿・ユーザーごとの上限単価 |
| `uncertain_slot` | 移行時に課金不明要求がある週の回識別子（起動時の`AGENT_TOOLKIT_WEEKLY_SLOT`や週次の記録からそのままコピーする。`research@2026-11-29`や`research@u2026-12-01`）。該当なしと確認できたときのみ`null`（特定不能・複数時は停止のまま） |

#### 4. 事前照合して登録する

有料送信を止めたまま、事前照合で残額を計算してから登録する（`--preview-x-approval`は状態変更も通信もしない）。
次の例では、`5000000`を事前照合の出力に表示された残額へ置き換えて実行する。

```bash
atk run-script research-sources -- --preview-x-approval approval.json
atk run-script research-sources -- --install-x-approval approval.json --expected-x-remaining 5000000
```

- 既存枠の更新なのに`x_approval.has_previous_approval`が`false`の場合や既存状態を読めない場合は登録しない
- 登録時は計算値が`--expected-x-remaining`と一致しなければ書き換えずに止まる。
  登録後の`x_approval.remaining_microusd`が事前照合と一致することを確かめる

#### 5. 全入口のバージョンを確認して再開する

有料送信を止めたまま、各起動元が残額事前照合に対応する配布物を指していることを確認してから再開する。

- セッションフック: 旧フックを使うセッションを終了し、新セッションで配布先を確認
- 常駐プロセス: `atk serve versions`で公開OIDとの一致を確認（[公開単位ごとの反映の確認](../development/operations-services.md#公開単位ごとの反映と稼働中のバージョンの確認)）
- OSスケジューラ: Linuxは`systemctl --user cat atk-weekly.service`の`ExecStart`、Windowsは`(Get-ScheduledTask -TaskName agent-toolkit-weekly).Actions`を確認
- 常駐以外の各入口（手動起動を含む）: 各入口と同じ起動先の`atk info`で`plugin root`を照合

全入口の照合と残額一致を確認できた場合だけ、指定ホストの`weekly_research_x_api`を`true`へ戻し、更新済み入口の週次自動起動を戻す（他情報源の調査は有料送信の有無によらず再開可）。

#### 登録後の運用上の制約

- 同じ承認は上書きできず、別承認は旧承認の期限後に登録できる（同じ請求周期では確保済みの最大費用を差し引いた残額を超えない）
- 状態ファイル（`state_dir`配下の`session-review/weekly/research-x-approval.sqlite3`）の削除・複製・巻き戻しで残額を補充しない
- 送信前に最大費用を確保し、成功や通信切断でも返却しない（課金不明の同情報源や停止済み旧回は再送しない）
- 残額・認可・単価が不明になったときは`weekly_research_x_api`を`false`にして有料分だけを止め、結果へ確認項目を残す
