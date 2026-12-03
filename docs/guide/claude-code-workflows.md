# agent-toolkitの作業パターン

リポジトリ登録は、`atk serve`の「設定」の「リポジトリ」でも行える。

## 推奨ワークフロー

作業の進め方は次の4パターンから選ぶ。

| パターン | 向く場面 |
| --- | --- |
| 対話型 | 要件をその場で確定しながら進めたい |
| 自律型 | AWIが継続して発生し、常駐実行で順に処理させたい |
| まとめ処理型 | 数日に数件の頻度でたまったAWIをまとめて処理したい |
| 定期実行型 | 決まったスキルを一定の間隔で自動実行したい |

どのパターンでも、エージェントは技術的に決められる事項を自分で判断して結果を報告し、ユーザーの判断・資料・操作が必要な事項だけを確認する。
回答できなかった確認は、UWIとして保存される。

### 対話型

エージェントへ作業を直接依頼する。
達成したい目標と対象リポジトリを伝えれば、必要な調査・実装・検証の構成も任せられる。
処理中のprocess-wiにも、同じリポジトリの目標を追加指示として伝えられる。
目的や範囲の選択が残る場合は候補と推奨案を確認し、確定した目的内の技術判断はエージェントが進める。
エージェントは調査・計画・実装・検証・公開まで進め、ユーザーだけが決められる事項を着手前に確認する。

### 自律型

`atk wi process-loop`を常駐させ、依頼したい内容をAWIとして登録する。
登録したAWIは、調査・計画・実装・レビュー・公開まで自動で処理される。

処理するリポジトリを登録し、ホームなどから起動する。
相対パスや`~`は絶対パスへ解決される。

```bash
atk config repos add ~/project-a --edit allow --process-loop
atk config repos add ~/project-b --edit allow --process-loop
atk config repos list
atk wi list --configured-repos
atk wi process-loop
```

登録していないリポジトリへもAWIを登録できる（常駐実行の処理対象にはならない）。
直接編集してよいリポジトリは`--edit allow`、AWIだけを投入するものは`--edit awi`、編集しないものは`--edit deny`で登録する。
未登録は編集不可として扱われ、編集ツールと`git commit`が拒否される。
同じprivate-notesを使う別の端末で登録済みなら、`atk config repos set github.com/example/project --path ~/project`でcloneを関連付けるだけで使える。
cloneの無い対象も`atk config repos add github.com/example/project --edit awi`のように登録できる。
検証OSを限定する場合は`atk config repos set ~/project-a --platforms windows`のように指定する（未指定はLinuxとWindows）。
保守ブランチと次期開発ブランチのように作業が入るブランチが複数あるリポジトリは、ブランチを系統として登録すると系統ごとに処理される（[ブランチの系統](claude-code-wi.md#ブランチの系統)）。
ほかの配列設定は`atk config add remote_hosts remote-host`と`atk config remove remote_hosts remote-host`で要素単位に操作できる。
統括担当をCodexにする場合は、起動前に`atk config set cli_model codex:sol/high,claude:opus[1m]/medium`を実行する。

起動後に担当不在や未公開の変更、確認できない情報を調べる時は `atk status` を使う。
ローカルのcloneやworktreeを関連付けて巡回を有効にした登録先の要対応を、系統の登録があれば系統別に確認できる。
対象を絞る操作と同期の違いは [process-loopと再開予約](claude-code-wi.md#process-loopと再開予約) を参照。

未回答の確認があっても、回答に依存しない作業は続く。

常駐中の操作は、巡回の会話欄と別の、同じOSアカウントの通常シェルの対話端末で行う。

```bash
atk wi process-loop status
atk wi process-loop abort
atk wi process-loop instruct --from-user '次の処理へ適用する指示'
```

`abort`と`instruct`が届く先と適用される範囲は[巡回の中断と追加指示](claude-code-wi.md#巡回の中断と追加指示)を参照。
登録した全リポジトリを1つの統括会話が処理し、その対話CLIが端末のフォアグラウンドに表示されるため、画面を見て直接入力できる。
前回の会話は、`resume`で予約した場合だけ再開する。
中断した処理は `atk wi process-loop resume ID` で次回の再開を予約する。
予約コマンド自体は会話を起動しない。
`resume`をIDなしで実行した予約はCodexの会話選択に使える。
Claude Codeで常駐実行を起動するとIDなしの予約では会話を起動せず、予約を保持する。
`atk wi process-loop status`で直近の会話IDを確認し、IDを指定して予約し直す。
Claude Codeでは起動元の`atk wi process-loop`が同じ会話を圧縮してから再開するため、手動で圧縮する必要はない。
`resume-cancel`で未消費の予約を取り消せる。
廃止済みのモード`auto`が指定された再開予約の確認と取消、検証OSの意味は[WIの登録と回答](claude-code-wi.md)を参照する。

登録全体を1回だけ処理する場合は、会話で `/agent-toolkit:atk-mode process-wi all-repos` を実行する。
`atk wi process-loop --cli-subscription` を指定すると統括CLIの準備確認・起動・再試行はサブスクリプション接続に限る。
従量課金を優先する週次予算でも切り替えず、統括が起動する委譲先の既定の接続順は変えない。
別の接続で起動した会話を予約している場合は `atk wi process-loop resume ID` でサブスクリプション接続の会話IDを予約し直す。
次の起動に `atk wi process-loop --cli-subscription` を指定する。

`atk wi process-loop --once` は、起動した会話が終わった後に次の会話を起動しない指定である。
Claude Codeの自動タイトルと `atk serve` のセッション一覧では、常駐の統括は `process-loop`、単回起動は `process-loop --once`、手動の全体処理は `process-wi all-repos` と表示される。
セッション一覧の `publication` は、統合後の公開を担う担当である。
手動の単回実行（`process-wi`と`process-loop --once`）の対象へAWIを加えるかは`atk wi add`の`--process-wi-timing`で選ぶ（詳細は`atk wi add --help`）。
常駐実行の間はこの指定を無視してAWIをキューに残し、常駐実行の選定で扱う。
単回の終了コードと`status`で照会できる操作要求は、[WIの登録と回答](claude-code-wi.md)を参照する。
各リポジトリの結果は統括会話の報告で確かめる。

CIの失敗だけを1回確認してAWIとして登録する場合は、`atk wi check-alerts --target-repo <リポジトリの絶対パス>`を実行する（省略時は現在の作業ツリー）。
AWIの処理は始めず、取得に失敗した場合は理由を示して終了コード1で終わる。

### まとめ処理型

常駐実行を起動せず、数件のAWIがたまった時点で対象リポジトリの会話から`/agent-toolkit:atk-mode process-wi single-lane`を実行する。
同じセッションの中で調査から実装、レビュー、公開まで進む。
並列のレーンへ分けて処理する場合は`/agent-toolkit:atk-mode process-wi`を実行する。

### 定期実行型

ログの点検のように、決まったスキルを一定の間隔で実行させたい場合は、cronなどへ`atk run-skill`を登録する。
`atk run-skill`は指定したリポジトリで指定したスキルを1回実行し、結果を報告用UWIとして保存する。
モデルの選択、利用上限の解除待ち、多重起動の防止、時間上限（省略時6時間）、ログの保存はコマンドが行う。

cronは端末と異なる`PATH`で起動するため、`atk`・`claude`・`codex`の場所を`PATH`へ含める。
標準出力を捨てると、失敗時だけ標準エラーの失敗行がcronのメールで届く。

```bash
PATH=/home/user/.local/bin:/usr/local/bin:/usr/bin:/bin
0 3 */3 * * atk run-skill --target-repo /home/user/repo my-skill >/dev/null
```

終了コード0は報告用UWIの保存（upstreamがあればpush）まで成功したこと、1は報告の保存に失敗したこと、124は時間上限に達したことを示す。
ログは`atk config get state_dir`が示すディレクトリの`run-skill/`に保存される。
未完了の実行入力とログは保持する。
完了済みの記録とログは、最終更新から30日を過ぎた次の実行開始時に回収する。
破壊的な操作など判断が必要な対応は実施されずにUWIとして届く。
回答済みの承認は、次に起動するprocess-wiまたは同じスキルの定期実行が、そのスキルの手順で実施する。
結果報告への回答は、次回の同じスキルの実行が扱う。
オプションは`atk run-skill --help`で確認する。

報告の保存に失敗した場合（終了コード1）は、標準エラーが示すログを開いて次の手順で保存を完了する。

1. ログの「実行識別子」を控える
2. `RUN_ID`を控えた実行識別子へ置き換え、`atk run-skill --resume RUN_ID`を実行する
3. 続行が報告の同期を確認して成功することを確認する

再開時はスキル名・対象・cwd・引数・時間上限を変更しない。
完了済みの実行を再度指定しても、会話の再起動は行わない。

再開できない場合は、新しい会話でログの所在・実行識別子・スキル名を伝えて調査と復旧を依頼する。
