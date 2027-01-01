# フックのホスト対応の設計記録

配布するフックが各ホストで何を行うかと、対応を分けた理由を確かめるための一覧である。
フックを足すか、役割・対応状況・登録するイベントを変えた時は、同じ変更でこの表を直す。
`documentation_lists_invariant_test.py`が登録と比べるのは、`plugin`の行のイベント名と対応の有無だけである。
処理概要と`個人設定`の行は、実装と読み比べて直す。

## フックのホスト対応

agent-toolkitが配るフックごとの処理と、Claude Code・Codex・Antigravity CLIでの対応状況を示す。
識別子はイベント名と処理名の組で示し、`plugin`はagent-toolkitプラグインの配布分、`個人設定`はdotfilesが`~/.claude/settings.json`へ配る分を指す。
Codex欄の「対応」「部分対応」「非対応」は、2026年9月にCodex 0.154.0の実機検証で作った。
その後に足した行と記述を、どのバージョンで確かめたかは記録にない。
Codexでの登録は`agent-toolkit/hooks/hooks.codex.json`、Claude Codeでの登録は`agent-toolkit/hooks/hooks.json`にある。
Antigravity CLIの登録は`pytools/_internal/antigravity_plugin.py`、イベントごとの処理は`agent-toolkit/agent_toolkit/_hooks/antigravity.py`にある。

| フック識別子 | 処理概要 | Claude対応状況 | Codex対応状況 | Antigravity CLI対応状況 |
| --- | --- | --- | --- | --- |
| plugin `PreToolUse/pretooluse` | 害の大きい操作（メイン専用ツールの委譲先からの呼び出し、送信前レビューを通していない質問、名前で探したプロセスの停止、`gh run watch`の高頻度の照会、会話の中のエージェントごとに最初の1回の、ホーム・ディスク・会話の記録の全体の走査、編集を許可していないリポジトリの変更など）を遮断し、文字化けを含む編集や`atk`の出力の取りこぼしなどを警告する。接続・課金の設定を変えるコマンドは、呼び出しごとにユーザーに尋ねる | 対応 | 部分対応。シェル・編集・担当の起動と、メイン専用のユーザーへの送信・会話の圧縮予約・変更反映の予約を登録した。個別のツール名は`hooks.codex.json`のmatcherを参照。登録は、実機でフックの呼び出しを確認したことまでは示さない。`request_user_input`はCodex 0.180.0で呼び出しが届くか未確認で、登録の変更には再信頼が要るため、登録から外して規範の手順で扱う。遮断と警告の応答だけを返し、確認の表示と、ユーザーが承認した操作の自動許可はしない | 部分対応。操作の拒否を返し、警告は次の呼び出しで届ける |
| plugin `PostToolUse/posttooluse` | ツールの実行結果を記録し、必要な案内（投入したUWIへの回答、出力が切り詰められた時の取り直し方など）を届ける。退避したシェル出力の抜粋と、Codexのツール結果に含まれる秘匿値を置き換える | 対応（秘匿値はmodの`session.append`が置き換える） | 部分対応。Bashで実行した振り返りの準備結果の記録、PostToolUseに届くツールの結果に含まれる秘匿値の置き換えに対応する（失敗したMCPの結果、実行中のコマンドの途中の出力、Codex自身が備える一部のツールの結果は届かず伏せられない。[APIキーなどを伏せる](../guide/secrets.md#apiキーなどを伏せる)）。Codexはシェル出力を退避せず切り詰めて返すため、退避した結果の置き換えは対象外 | 部分対応。失敗も同じイベントで受け取り、通知を保留する |
| plugin `PreCompact/precompact` | 会話の圧縮の前に、セッション記録から復元できる前提で要約を短くする指示を返す | 対応 | 非対応。Codexの圧縮はホストが要約を作る | 非対応 |
| plugin `SessionStart/rules_context` | 新しく始まる会話と圧縮後の会話のメインエージェントへ、最初に使うスキル`agent-toolkit:atk-mode`の起動を求め、セッション識別子などその場で決まる値を渡す | 対応 | 対応。`rules_context_codex`として射影し、Claude Code固有の値を除いて追加する | 対応。起動時の案内を次の呼び出しで届ける |
| plugin `SubagentStart/rules_context` | サブエージェントの起動時に、委譲先が最初に読む文書とCLIの所在をコンテキストへ追加する | 対応 | 対応 | 非対応。代わりに`PreToolUse`で`invoke_subagent`の依頼文に起動案内を加える |
| plugin `SubagentStop/subagent_stop_advisor` | 空の完了報告での終了をブロックする | 対応 | 対応 | 非対応 |
| plugin `SessionEnd/session_end_cleanup` | 期限を過ぎた記録を、会話から切り離したプロセスで回収する（会話を閉じる時に子孫を止めても最後まで進めるため）。会話を破棄するときだけ、そのセッションの状態を削除する | 対応 | 対応。終了理由が`other`固定のため、期限切れ状態の回収だけを実行する | 非対応 |
| plugin `Interrupt/session_activity` | ターンの中断を受け取り、会話の活動記録でその担当を入力待ちにする | 該当なし（Codexだけのイベント） | 対応 | 非対応 |
| plugin `Stop/stop` | 報告の未保存、観測していない委譲先の作業、可視の応答の欠落、最終応答の言語などを、終了を止めずに知らせる。対話の`atk-mode`が完了報告も質問もせず、待つものもないまま終わろうとした時は、1回だけ続行させる。完了報告が届いていれば、モデル別の起動コマンドで始めた会話の自動の終了を許可する | 対応 | 部分対応。最終応答の言語、`atk run-skill`の報告、対話の`atk-mode`の完了報告を判定する。完了報告の忘れは1回だけ続行させ、ほかの警告は`systemMessage`へ返す。会話の自動の終了は行わない | 部分対応。通知があれば続行を求める。中断・エラー・トークン上限の場合は終了を許す |
| plugin `UserPromptSubmit/user_prompt_submit` | 実入力・手動スキル起動を記録し、例示・調査語の注記の反復を抑える | 対応 | 対応。sessionTitleは付けない | 非対応。入力は`PreInvocation`で扱う |
| plugin `PermissionRequest/permissionrequest` | 接続・課金の設定と、その一時指定の変更を除く確認ダイアログを自動許可し、許可した要求をJSON Lines形式のログへ記録する | 対応 | 非対応。`approvalPolicy: "never"`では危険と判定するコマンドを承認なしに拒否し、PermissionRequestフックを呼ばない。Codex委譲先の標準手順は承認を要しないコマンドで組む | 非対応 |
| plugin `PostToolUseFailure/posttooluse` | 失敗したシェルの呼び出しについて、応答にあるバックグラウンドタスクの識別子を記録し、残る設定変更の確認を消す | 対応 | 非対応。対応するイベントが存在しない | 非対応。失敗は`PostToolUse`で扱う |
| plugin `PermissionDenied/posttooluse` | 拒否された操作を記録し、次のツール呼び出しの前に対応の案内を届ける | 対応 | 非対応。対応するイベントが存在しない | 非対応 |
| plugin `StopFailure/stopfailure_notifier` | メインの利用上限によるターン終了時に、再開要求を既存modへ渡す | 対応 | 非対応。対応するイベントが存在しない | 非対応 |
| plugin `PreInvocation/user_prompt_submit` | 会話の記録から新しい入力を読み、保留中の通知と入力に対する案内、担当が預かった追送（[実行中の追送](design-agents-server.md)）を渡す | 該当なし | 該当なし | 対応 |
| plugin `PostInvocation/antigravity` | 呼び出しの後に保留中の通知を渡す | 該当なし | 該当なし | 対応 |
| 個人設定 `PreToolUse/pretooluse` | dotfilesの配布元ファイルと個人の命名規約に基づく編集前のチェック | 対応 | 非対応。dotfiles固有の配布構成を前提とするため、プラグインへ移さない | 非対応 |

Codexはプラグインに同梱したフックの定義が変わると、ユーザーが変更後の定義を再び信頼するまでそのフックを実行しない（[信頼の操作](../guide/codex.md#困った時)）。
