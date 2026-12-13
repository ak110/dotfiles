# agent-toolkitの作業パターン

agent-toolkitでは、作業の頻度や進め方に合わせて4つのワークフローから選ぶ。
どのパターンでも、技術的に決められる事項はエージェントが判断して報告し、ユーザーの判断・資料・操作が必要な事項だけを確認する（回答できなかった確認はUWIとして保存される）。
リポジトリ登録は`atk serve`の「設定」→「リポジトリ」からも行える。

## 推奨ワークフロー

| パターン | 向く場面 | 主な入口 |
| --- | --- | --- |
| 対話型 | 要件をその場で確定しながら進めたい | 会話で直接依頼 |
| 自律型 | AWIが継続して発生し、常駐実行で順に処理させたい | `atk wi process-loop run` |
| まとめ処理型 | 数日に数件たまったAWIをまとめて処理したい | `/agent-toolkit:atk-mode process-wi` |
| 定期実行型 | 決まったスキルを一定間隔で自動実行したい | `atk run-skill`（cronなど） |

### 対話型

作業名を覚えなくても、会話で依頼できる。
作業名を省いた変更依頼や不具合の指摘は、通常は作業項目（AWI）として登録する。
今の作業に必要な場合や、すぐ使いたい場合だけ、この会話で実装する。
目的・要件・選好・認可はユーザーが決める。
処理費用はユーザーの選好とせず、エージェントが費用と成果を比べて進め方を選ぶ。
明示した作業名があれば、その指定が優先される。

| 依頼の例 | エージェントの対応 |
| --- | --- |
| この不具合を後で直せるよう残して | AWIを登録する |
| この不具合を今直して | 認可された範囲で実装し、検証する |
| この指示を巡回担当に伝えて | 指示を送り、どこまで届いたかを確かめる |
| 巡回の状況を教えて | 伝言を送らずに状況を調べる |
| `/agent-toolkit:atk-mode add-awi-by-user` | 起票に限定する。途中の「修正して」は原稿への指示になる |

今の実装を頼むときは、目標と対象リポジトリを伝える。
公開を除外した場合は検証・レビュー後の成果を手元に残し、報告された場所と扱いの確認事項を確かめる。
公開を除外しなければ、対話の担当が一時ブランチのpushまで確認なしに進めてマージ用AWIを登録する。
主ブランチへの取り込みと公開は巡回の担当が行うため、巡回が動いていなければ対象リポジトリで`process-wi`を依頼する。

### 自律型

`atk wi process-loop run`でオーケストレーターを常駐させ、依頼したい内容をAWIとして登録すると、調査・計画・実装・レビュー・公開まで自動で処理される（未回答の確認があっても、回答に依存しない作業は続く）。

#### 1. リポジトリを登録して起動する

対象リポジトリを登録し、ホームディレクトリなどから起動する（相対パスや`~`は絶対パスへ解決される。systemdユーザーサービスやtmuxからも起動可。詳細は`atk wi process-loop run --help`）。

```bash
atk config repos add ~/project-a --edit allow --process-loop
atk config repos add ~/project-b --edit allow --process-loop
atk config repos list
atk wi list --configured-repos
atk wi process-loop run
```

#### 2. リポジトリの主な設定オプション

- 編集許可（`--edit`）: 直接編集可は`allow`、AWI投入のみは`awi`、編集不可は`deny`（未登録は編集不可扱いで編集ツールと`git commit`を拒否。登録していないリポジトリへもAWI登録自体は可能）
- 別端末での共有とcloneなし登録: 同じprivate-notesを使う端末では属性を共有し、cloneの場所と巡回有無だけ端末ごとに保存する（[設定の共有](claude-code-settings.md#設定の共有)）。
  登録済みなら`atk config repos set github.com/example/project --path ~/project`で関連付けられる。
  cloneなし対象も`atk config repos add github.com/example/project --edit awi`で登録できる
- 検証OSとブランチ系統: 検証OSの限定は`--platforms windows`（未指定はLinuxとWindows）。
  複数ブランチを扱うリポジトリは系統を登録する（[ブランチの系統](claude-code-wi.md#ブランチの系統)）
- 配列設定の要素操作: `atk config add remote_hosts remote-host`・`atk config remove remote_hosts remote-host`で要素単位に操作できる

#### 3. 稼働中の確認・介入・停止

- 状況確認: 担当不在や未公開変更は`atk status`で確認する（詳細は[process-loop](claude-code-wi.md#process-loop)）。
  `process-loop`の稼働確認と停止は別端末から実行する

```bash
atk wi process-loop status
atk wi process-loop stop
```

- 介入と追加依頼: 巡回への指示は会話で依頼できる。
  作業名を指定する場合は`/agent-toolkit:atk-mode intervene`を使う（[process-loopへの介入と停止](claude-code-wi.md#process-loopへの介入と停止)）。
  新しい依頼はAWIとして登録すれば次の観測で選定に入り、結果は進捗報告で確認できる
- 1回だけの全体処理とアラート確認: 登録全体を1回だけ処理するには`/agent-toolkit:atk-mode process-wi all-repos`を実行する。
  `atk serve`セッション一覧では`process-wi all-repos`、公開担当は`publication`と表示される。
  手動`process-wi`の対象に含めるかは`atk wi add --process-wi-timing`で指定でき、常駐実行では無視される。
  CI失敗（および有効化済みのGitHub Issue・PR）を1回確認してAWI化する場合は`atk wi check-alerts --target-repo <リポジトリの絶対パス>`を使う（取得失敗時は終了コード1）

### まとめ処理型

常駐実行を起動せず、数件のAWIがたまった時点で対象リポジトリの会話から実行する。

- 1セッションで順に処理: `/agent-toolkit:atk-mode process-wi single-lane`
- 並列レーンで処理: `/agent-toolkit:atk-mode process-wi`

### 定期実行型

ログ点検など決まったスキルを一定間隔で実行する場合は、cronなどへ`atk run-skill`を登録する。
モデル選択、利用上限の解除待ち、多重起動防止、時間上限（省略時6時間）、ログ保存と報告用UWIの保存をコマンドが行う（オプションは`atk run-skill --help`）。
報告用UWIには、実行したホスト・作業ディレクトリと、その会話を対話で続ける再開コマンド（Claudeでは`cd <作業ディレクトリ> && opus --resume <セッションID>`、`opus`がなければ`claude --resume`、Codexでは`codex resume <会話ID>`）が載る。

cronは端末と異なる`PATH`で動くため、`atk`・`claude`・`codex`の場所を含める（標準出力を捨てると失敗時だけ標準エラーがメールで届く）。

```bash
PATH=/home/user/.local/bin:/usr/local/bin:/usr/bin:/bin
0 3 */3 * * atk run-skill --target-repo /home/user/repo my-skill >/dev/null
```

- 終了コード: `0`は報告用UWI保存（upstreamがあればpush）まで成功、`1`は報告保存に失敗、`124`は時間上限到達
- ログと保持期間: `atk config get state_dir`配下の`run-skill/`へ保存し、完了済み記録とログは最終更新から30日経過後の次回実行時に回収する（未完了は保持）
- 判断が要る対応の扱い: 破壊的操作などは実施せずUWIとして届き、回答済みの承認は次回の`process-wi`または同じスキルの定期実行で実施される（結果報告への回答は次回の同スキル実行が扱う）

#### 報告の保存に失敗した場合（終了コード1）の再開手順

1. 標準エラーが示すログを開き、「実行識別子」を控える
2. `RUN_ID`を置き換えて`atk run-skill --resume RUN_ID`を実行し、報告同期の成功を確認する（再開時はスキル名・対象・cwd・引数・時間上限を変えない。完了済み実行の再指定では会話は再起動しない）

再開できない場合は、新しい会話でログの所在・実行識別子・スキル名を伝えて復旧を依頼する。
