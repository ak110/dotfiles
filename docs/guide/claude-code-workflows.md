# agent-toolkitの作業パターン

agent-toolkitでは、作業の頻度や進め方に合わせて5つのワークフローから選ぶ。
どのパターンでも、技術的に決められる事項はエージェントが判断して報告し、ユーザーの判断・資料・操作が必要な事項だけを確認する（回答できなかった確認はUWIとして保存される）。
初めてリポジトリを登録するときは「[1. リポジトリを登録して起動する](#1-リポジトリを登録して起動する)」を参照する。
登録内容や検証OSを確認するときは、WIガイドの「[処理対象と検証OS](claude-code-wi.md#処理対象と検証os)」を参照する。

## 推奨ワークフロー

| パターン | 向く場面 | 主な始め方 |
| --- | --- | --- |
| 対話型 | 要件をその場で確定しながら進めたい | 会話で直接依頼 |
| 自律型 | AWIが継続して発生し、常駐実行で順に処理させたい | `atk wi process-loop run` |
| 単回実行型 | 常駐させずに、今あるAWIと途中で届いたAWIを片付くまで処理させたい | `/agent-toolkit:process-loop` |
| まとめ処理型 | 数日に数件たまったAWIをまとめて処理したい | `/agent-toolkit:atk-mode process-wi` |
| 定期実行型 | 決まったスキルを一定間隔で自動実行したい | `atk run-skill`（cronなど） |

### 対話型

会話では困っていることや、いつまでにどんな結果が必要かを伝えればよい。
エージェントがユーザーの目的・要件・選好・認可を守り、費用と成果を比べて、指定のない手段と時機を選ぶ。

| 依頼の例 | エージェントの対応 |
| --- | --- |
| 一覧を日付順に並べたい | 通常の改善要望はAWIとして登録する |
| 一覧を開けず、今の集計を続けられない | このセッションで必要な修正を認可の範囲で実装し、検証する |
| 処理中の分も含め、今から公開を見合わせたい | 手元の対応と通常の登録だけでは間に合わなければ、process-loopに伝えて到達を確かめる |
| process-loopの進み具合を知りたい | 伝言を送らずに状況を調べる |

使う環境・場所・ツールなどの手段を指定すると、そのとおりに使われる。
指定では目的に届かないと分かった時は、替える前に確認が届く。
「〜はどうか」のような提案は、ほかの案と比べて採否が決まる。
「起票だけ」「照会だけ」「公開しない」などの制限や、コマンドで指定した作業の範囲は守られる。
`/agent-toolkit:atk-mode add-awi-by-user`は起票だけを行い、途中で「修正して」と頼むと、実装せずに起票の原稿を直す。

今すぐ結果が必要な場合は、対象リポジトリも伝える。
公開を除外した場合は検証・レビュー後の成果を手元に残し、報告された場所と扱いの確認事項を確かめる。
公開の認可があれば、対話の担当が一時ブランチのpushまで確認なしに進めてマージ用AWIを登録する。
主ブランチへの取り込みと公開はprocess-loopが行うため、process-loopが動いていなければ対象リポジトリで`process-wi`を依頼する。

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
- 別端末での共有とcloneなし登録: 同じprivate-notesを使う端末では属性を共有し、cloneの場所と、process-loopの対象にするかどうかは端末ごとに保存する（[設定の共有](claude-code-settings.md#設定の共有)）。
  登録済みなら`atk config repos set github.com/example/project --path ~/project`で関連付けられる。
  cloneなし対象も`atk config repos add github.com/example/project --edit awi`で登録できる
- 検証OSとブランチ系統: 検証OSの限定は`--platforms windows`（未指定はLinuxとWindows）。
  複数ブランチを扱うリポジトリは系統を登録する（[ブランチの系統](claude-code-wi.md#ブランチの系統)）
- 配列設定の要素操作: `atk config add remote_hosts remote-host`・`atk config remove remote_hosts remote-host`で要素単位に操作できる

#### 3. 稼働中の確認・介入・停止

- 状況確認: 担当不在や未公開変更は`atk status`で確認する（詳細は[process-loop](claude-code-wi.md#process-loop)）。
  `process-loop`の稼働の確認と停止は、`run`を動かしている端末とは別の端末を開いて次を実行する

```bash
atk wi process-loop status
atk wi process-loop stop
```

- 介入と追加依頼: process-loopへの指示は会話で依頼できる。
  作業名を指定する場合は`/agent-toolkit:atk-mode intervene`を使う（[process-loopへの介入と停止](claude-code-wi.md#process-loopへの介入と停止)）。
  新しい依頼はAWIとして登録すれば次の観測で選定に入り、結果は進捗報告で確認できる
- 1回だけの全体処理とアラート確認: 登録全体を1回だけ処理するには`/agent-toolkit:atk-mode process-wi all-repos`を実行する。
  `atk serve`セッション一覧では`process-wi all-repos`、公開担当は`publication`と表示される。
  手動`process-wi`の対象に含めるかは`atk wi add --process-wi-timing`で指定でき、常駐実行では無視される。
  CI失敗（および有効化済みのGitHub Issue・PR）を1回確認してAWI化する場合は`atk wi check-alerts --target-repo <リポジトリの絶対パス>`を使う（取得失敗時は終了コード1）

### 単回実行型

サービスや`atk`のコマンドを起動せず、対象リポジトリのセッションで`/agent-toolkit:process-loop`を実行する（Codexでは`$agent-toolkit:process-loop`）。
そのセッションが、選定・実装・レビュー・公開・リリースまで自律型に近い形で進める。
[公開担当](claude-code-wi.md#複数の場所で同時に動かす)が設定済みで、その常駐の停止を確認できない時は、公開担当の場所で動かしていても取り込まず、変更を渡して終える。

- 対象: セッションを開いたリポジトリ。
  系統を登録していれば、作業ツリーが追跡する系統だけを選ぶ。
  `/agent-toolkit:process-loop all-repos`なら、その端末で`process_loop`を有効にした全リポジトリの全系統を選ぶ（登録の方法は[自律型](#1-リポジトリを登録して起動する)と同じ）
- 終わる時: 途中で届いたAWIと回答済みのUWIも含めて着手できるものがなくなり、始めた実装と公開（公開しない場所では担当への引き渡し）が済むと、報告してセッションを終える。
  回答待ち・冷却期限・先行項目待ちの項目と、別のセッションや端末が処理中の項目は残る
- 自律型との違い: セッションが途中で終わっても自動で再起動しない。
  別のセッションへの交代、利用枠が切れた時の別のモデル系統への切り替え、監査役もない。
  着手中のAWIは、セッションの終了が確かめられた時に未着手へ戻る

### まとめ処理型

常駐実行を起動せず、数件のAWIがたまった時点で対象リポジトリのセッションから実行する。
公開担当が稼働中か稼働を確かめられない時は、単回実行型と同じくマージ用AWIの取り込みと公開を担当に任せる。

- 1セッションで順に処理: `/agent-toolkit:atk-mode process-wi single-lane`
- 並列レーンで処理: `/agent-toolkit:atk-mode process-wi`

### 定期実行型

ログ点検など決まったスキルを一定間隔で実行する場合は、cronなどへ`atk run-skill`を登録する。
モデル選択、利用上限の解除待ち、多重起動防止、時間上限（省略時6時間）、ログ保存と、報告用UWIが保存されたかの確認をコマンドが行う（報告用UWIはセッションが書く。オプションは`atk run-skill --help`）。
報告用UWIには、実行したホスト・作業ディレクトリと、そのセッションを対話で続ける再開コマンドが載る。
再開コマンドは`cd <作業ディレクトリ> &&`に続けて、次の形になる。

- Claude: `opus --resume <セッションID>`（`opus`がなければ`claude --resume <セッションID>`）
- Codex: `codex resume <セッションID>`
- Antigravity: `agy --conversation <セッションID>`

cronは端末と異なる`PATH`で動くため、`atk`・`claude`・`codex`の場所を含める（標準出力を捨てると失敗時だけ標準エラーがメールで届く）。

```bash
PATH=/home/user/.local/bin:/usr/local/bin:/usr/bin:/bin
0 3 */3 * * atk run-skill --target-repo /home/user/repo my-skill >/dev/null
```

- 終了コード: `0`は、報告用UWIを手元に保存したことまで確かめた正常終了である（別ホストへの送信は確かめない）。
  保存を確認できない時は`1`になる。
  ほかの値とログの保持期間は`atk run-skill --help`にある
- 判断が要る対応の扱い: 破壊的操作などは実施せずUWIとして届き、回答済みの承認は次回の`process-wi`または同じスキルの定期実行で実施される（結果報告への回答は次回の同スキル実行が扱う）

#### 報告用UWIの保存を確認できなかった場合の再開手順

標準エラーに「報告用UWIのローカル保存を確認できない」と出た時に使う。

1. 標準エラーが示すログを開き、「実行識別子」を控える
2. `RUN_ID`を置き換えて`atk run-skill --resume RUN_ID`を実行し、終了コード0で終わることを確認する（再開時はスキル名・対象・cwd・引数・時間上限を変えない。完了済み実行の再指定ではセッションは再起動しない）

再開できない場合は、新しいセッションでログの所在・実行識別子・スキル名を伝えて復旧を依頼する。
