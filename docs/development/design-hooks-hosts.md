# フックのホスト対応の設計記録

配布するフックが各ホストで何を行うかと、対応を分けた理由を確かめるための一覧である。
フックを足すか、処理か登録するイベントを変えた時は、同じ変更でこの表を直す。
`documentation_lists_invariant_test.py`が登録と照合するのは、`plugin`の行のイベント名と対応の有無だけである。
処理概要と`個人設定`の行は、実装と読み比べて直す。

## フックのホスト対応

agent-toolkitが配るフックごとの処理と、Claude Code・Codexでの対応状況を示す。
識別子はイベント名と処理名の組で示し、`plugin`はagent-toolkitプラグインの配布分、`個人設定`はdotfilesが`~/.claude/settings.json`へ配る分を指す。
Codex欄の「対応」「部分対応」「非対応」は、2026年9月にCodex 0.154.0の実機検証で作った。
その後に足した行と記述を、どの版で確かめたかは記録にない。
Codexでの登録は`agent-toolkit/hooks/hooks.codex.json`、Claude Codeでの登録は`agent-toolkit/hooks/hooks.json`にある。

| フック識別子 | 処理概要 | Claude対応状況 | Codex対応状況 |
| --- | --- | --- | --- |
| plugin `PreToolUse/pretooluse` | サブエージェントからのprocess-loopの会話の中断、heredocの検査で直接検出したバッククォート置換、pattern killを遮断する。`$(...)` としてだけ検出した置換はheredocの検査では警告し、他の保護は別に評価する。秘匿値を伏せた印をファイルへ書き戻す操作を遮断する。commitの書式、定型委譲の入力不足は警告する。起動ツール自体の入力検査は別に行う。資料不足は初回だけ案内し、再書込を許可する | 対応 | 部分対応。共通の保護と資料選択を使う。PowerShell改行・AskUserQuestionなどホスト固有入力の判定は除く |
| plugin `PostToolUse/posttooluse` | 成功したツール実行の観測結果を記録し、投入したUWIへの回答の通知、退避したBash・PowerShell結果の抜粋の置き換え、Codexのツール結果に含まれる秘匿値の置き換えを行う | 対応（秘匿値はmodの`session.append`が置き換える） | 部分対応。Bashで実行した振り返りの準備結果の記録、PostToolUseに届くツールの結果に含まれる秘匿値の置き換えに対応する（失敗したMCPの結果、実行中のコマンドの途中の出力、Codex自身が備える一部のツールの結果は届かず伏せられない。[APIキーなどを伏せる](../guide/secrets.md#apiキーなどを伏せる)）。Codexはシェル出力を退避せず切り詰めて返すため、退避した結果の置き換えは対象外 |
| plugin `PreCompact/precompact` | 会話の圧縮の前に、セッション記録から復元できる前提で要約を短くし、未保存の判断・要求・承認などは残すよう要約の指示を返す。記録が1件に定まるメインの会話に限る | 対応 | 非対応。Codexの圧縮はホストが要約を作る |
| plugin `SessionStart/rules_context` | コンテキストを引き継がずに始まる会話（`source`が`startup`・`clear`・`compact`）のメインエージェントへ、入口のスキル`agent-toolkit:atk-mode`の起動を求める1行を追加する。コンテキストを引き継ぐ`resume`・`fork`では案内しない。あわせて、その場で決まる値（セッション識別子・managed-tempなど）をコンテキストへ追加する。`agents_server`が起動した委譲先ではメインの案内を追加しない | 対応 | 対応。`rules_context_codex`として射影し、Claude Code固有の値を除いて追加する。メインの入口の案内には、出力の上限を指定せず既定に任せる方針と、省略されたときに届いていない部分だけを取る案内を添える。handlerの`additionalContextLimit`は0とし、切り詰めない |
| plugin `SubagentStart/rules_context` | サブエージェントの起動時に、委譲先の入口文書`agent-toolkit:delegate/references/subagent.md`の所在とCLIの所在をコンテキストへ追加する | 対応 | 対応。handlerの`additionalContextLimit`は0とし、切り詰めない |
| plugin `SubagentStop/subagent_stop_advisor` | 空の完了報告での終了をブロックする | 対応 | 対応。空の完了報告をブロックし、内部返却の言語は判定しない |
| plugin `SessionEnd/session_end_cleanup` | 期限を過ぎたセッション状態を回収する。会話を破棄するときだけ、そのセッションの状態を削除する | 対応 | 対応。終了理由が`other`固定のため、期限切れ状態の回収だけを実行する |
| plugin `Interrupt/session_activity` | ターンの中断を受け取り、会話の活動記録でその担当を入力待ちにする | 該当なし（Codexだけのイベント） | 対応 |
| plugin `Stop/stop` | 最終応答の言語、`atk run-skill`の報告の未保存、観測していない`agents_server`の作業、人間の発話への可視の応答の欠落、権限拒否、未配送のタスク完了通知を、終了を止めずに知らせる（手元への保存を確認できない時は、`atk run-skill`も終了コード1で失敗にする）。対話の`atk-mode`が完了報告も質問もせず、待つもの（裏の作業、委譲先、回答待ちのUWI、圧縮の予約など）もないまま終わろうとした時は、同じ発話で1回だけ続行させる。完了報告が届いていれば、モデル別の起動コマンドで始めた会話の自動の終了を許可する | 対応 | 部分対応。最終応答の言語、`atk run-skill`の報告、対話の`atk-mode`の完了報告を判定する。`atk run-skill`の報告の未保存と、完了報告の忘れは続行させ、ほかの警告は`systemMessage`へ返す。会話の自動の終了は行わない |
| plugin `UserPromptSubmit/user_prompt_submit` | 実入力・手動スキル起動を記録し、例示・調査語の注記の反復を抑える | 対応 | 対応。sessionTitleは付けない |
| plugin `PermissionRequest/permissionrequest` | 接続・課金の設定と、その一時指定の変更を除く確認ダイアログを自動許可し、許可した要求をJSON Lines形式のログへ記録する | 対応 | 非対応。`approvalPolicy: "never"`では危険と判定するコマンドを承認なしに拒否し、PermissionRequest hookを呼ばない。Codex委譲先の標準手順は承認を要しないコマンドで組む |
| plugin `PostToolUseFailure/posttooluse` | Bashのバックグラウンド実行が失敗した応答にもタスク識別子が含まれる場合は、バックグラウンドタスクの所有記録へ保存する。失敗を成功済み検証として記録しない | 対応 | 非対応。対応するイベントが存在しない |
| plugin `PermissionDenied/posttooluse` | 許可拒否時に状態を変更せず終了する | 対応 | 非対応。対応するイベントが存在しない |
| plugin `StopFailure/stopfailure_notifier` | メインの利用上限によるターン終了時に、再開要求を既存modへ渡す | 対応 | 非対応。対応するイベントが存在しない |
| 個人設定 `PreToolUse/pretooluse` | dotfilesの配布元ファイルと個人の命名規約に基づく編集前のチェック | 対応 | 非対応。dotfiles固有の配布構成を前提とするため、プラグインへ移さない |

Codexはプラグインに同梱したフックの定義が変わると、ユーザーが変更後の定義を再び信頼するまでそのフックを実行しない（[信頼の操作](../guide/codex.md#困った時)）。
