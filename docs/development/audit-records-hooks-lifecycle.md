# 監査記録: フックの起動と終了

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。

## agent-toolkit/agent_toolkit/_hooks/stop.py：未配送通知を次ターンへ返す：2026年10月10日

Claude Code 2.1.296の非対話CLIで、goalなし・ありの専用セッションを1件ずつ起動した。
対象は基準コミット `fb5cbb72380af87aa26c302816b0c87efdb17004`に変更を加えた作業ツリーで、配布するStopの起動コマンドを一時settingsへ登録した。
各セッションはBashで固定文字列を1回だけ背景出力し、Read前に待機を表明した。
両方でStopは終了0の`continue: false`を返した後、同じセッションがtask-notificationによる次ターンで再開した。
Readは背景の出力ファイルの全量と`[exited with code 0]`を取得し、最終結果は`terminal_reason: completed`だった。
goalありでは実際の`Goal set`、待機時の未充足評価、結果受領後の正常終了を保存した。
追加のgoal観測では`--debug-file`を指定した。
同じ条件の評価は待機時に`ok: false`、通知からの再開後に`ok: true`となり、その後にセッションのStop評価フックが除去された。
バックグラウンドコマンドの再発行と追加のユーザー入力はなかった。

再検証は`claude --version`と`--help`を確認し、専用セッションで同じBash・Readの順序を指示する。
起動には次の公開引数を使う。

```sh
claude -p --session-id <専用UUID> --setting-sources '' --strict-mcp-config \
  --settings <Stop登録JSON> --tools Bash,Read --allowedTools 'Bash(printf *)' Read \
  --output-format stream-json --include-hook-events --verbose <指示本文>
```

goalありは公開された`/goal`を先頭に置き、設定・評価・同一セッションの再開を併せて確認する。
Stopの応答だけやホストのtask_notificationだけを、モデルによる結果受領の代用にしない。
本実機観測はblockなしのBash結果に限る。
上流改善後に同条件で警告による継続が通知配送を妨げなくなったことを確認して、回避の撤去を判断する。

## agent-toolkit/agent_toolkit/_hooks/user_prompt_submit.py：UserPromptSubmitの出所欄：2026年9月17日

2026年9月17日に確認した。
Claude Code 2.1.274の実行ファイルは、UserPromptSubmitの入力スキーマへ`source`を宣言し、値を`user`、`sdk`、`system`、`loop_wakeup`、`schedule_wakeup`、`poll_event`の6種とする。
同スキーマの説明は`schedule_wakeup`を`scheduled-task fire (CronCreate/routine)`と定める。
`system`は`other machine-injected turns (peer/channel messages, task notifications, auto-continuation)`と定める。
説明の末尾へは`Payloads may omit it while the field rolls out.`と記す。
一方、同じ実行ファイルでUserPromptSubmitの入力を組み立てる2箇所は、いずれも`prompt`の直後に`...!1`を持つ。
この部分では代入が畳み込まれている。
同じ実行ファイルのSessionStartの入力組み立てには`source:n`があるため、UserPromptSubmitの`prompt`直後にある`...!1`は出所欄の欠落を示すと判定した。
2.1.272と2.1.273も同じ形である。
確認の範囲は、観測した3つのバージョンが出所欄を配送しないこととする。
この観測により、出所欄だけを判定入力とする案は観測したバージョンでは成立しないため、機械注入ターンの判定を4系統で構成した。
再検証は対象バージョンの実行ファイルから`hook_event_name:"UserPromptSubmit"`の前後の文字列を取得する。
`prompt`直後に`source`の代入が現れるか、`hook_event_name:"SessionStart"`の同じ箇所と対にして確認する。

2026年12月27日に、予約の実行の見分け方を確認した。
Claude Code 2.1.358で`CronCreate`の1回だけの予約を動かすと、`UserPromptSubmit`の入力に`source`はなく、`prompt`は予約した文と同じだった。
フックが読んだ会話の記録の末尾は前のターンの`turn_duration`で、画面に出る「Running scheduled task」の行（`scheduled_task_fire`）はまだなかった。
circeに残る記録では、予約の実行で始まったターン93件の全部で、同じ会話の先にある`CronCreate`か`ScheduleWakeup`の`prompt`が本文と一致した。
このため、機械注入ターンの判定へ、予約の呼び出しとの一致を5つ目の系統として足した。
別の会話で予約した文が書き出しの目印なしで届く場合は、この方法では見分けられない（観測はない）。

## agent-toolkit/hooks/hooks.json：SessionEndの非同期化：2026年9月24日

Claude Code 2.1.281を`--plugin-dir`で作業ツリーのプラグインから起動すると、デバッグログは`SessionEnd:other`を非同期フックとして登録し、予算を`600000ms`と記録した。
フックの完了状態は0で、標準エラーは空、デバッグログに`Hook cancelled`は現れなかった。
`hooks.json`のSessionEnd登録と同じコマンド・`async: true`だけを一時設定へ写し、`--setting-sources ''`と`--settings`で指定した`claude -p`でも同じ結果だった。
結果JSONは`terminal_reason: completed`、`result: OK`で、CLIは終了コード0だった。
この検収はSessionEnd単独構成の正常終了を示す。

全プラグイン構成では、最初の試行で終了コード143（経過11.60秒と16.45秒）になった。
原因は検証元から継承した`AGENT_TOOLKIT_PROCESS_LOOP_SESSION=1`と`DOTFILES_AUTONOMOUS_EXIT_REQUIRED=1`である。
再現試行の`strace`はagent-toolkitのStopフックの子プロセスからCLI本体への`SIGTERM`送信を記録し、デバッグログにも無進捗判定と常駐ループへの中断要求があった。
SessionEndフック自体は完了状態0だった。
常駐ループ用の環境変数を外し、全プラグイン構成で`claude -p`を起動した。
`--session-id`と`--debug-file`、`--output-format json`を指定し、標準入力を`/dev/null`へ接続した。
外側に時間制限は設けなかった。
7秒で終了コード0となり、結果JSONは`terminal_reason: completed`、`result: OK`、`is_error: false`を返した。
7秒はCLI全体の所要であり、非同期フックの実行時間はデバッグログから分離できない。
標準エラーは空で、デバッグログは予算`600000ms`と完了状態0を記録し、`Hook cancelled`はなかった。

再検証では`claude -p`へ同じSessionEnd設定、専用の`--session-id`、`--debug-file`を指定し、CLIの終了コードと結果JSON、標準エラー、デバッグログの登録・完了状態・予算・`Hook cancelled`の有無を確認する。
常駐ループ用の環境変数を検証用CLIへ継承させない。
セッション単位の領域の終了後の不在は、フックの完了の観測に使わない。
