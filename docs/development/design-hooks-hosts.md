# フックのホスト対応の設計記録

配布するフックが各ホストで何を行うかと、対応を分けた理由を確かめるための一覧である。
フックを足すか、処理か登録するイベントを変えた時は、同じ変更でこの表を直す。
`documentation_lists_invariant_test.py`が登録と比べるのは、`plugin`の行のイベント名と対応の有無だけである。
処理概要と`個人設定`の行は、実装と読み比べて直す。

## フックのホスト対応

agent-toolkitが配るフックごとの処理と、Claude Code・Codexでの対応状況を示す。
識別子はイベント名と処理名の組で示し、`plugin`はagent-toolkitプラグインの配布分、`個人設定`はdotfilesが`~/.claude/settings.json`へ配る分を指す。
Codex欄の「対応」「部分対応」「非対応」は、2026年9月にCodex 0.154.0の実機検証で作った。
その後に足した行と記述を、どのバージョンで確かめたかは記録にない。
Codexでの登録は`agent-toolkit/hooks/hooks.codex.json`、Claude Codeでの登録は`agent-toolkit/hooks/hooks.json`にある。

| フック識別子 | 処理概要 | Claude対応状況 | Codex対応状況 |
| --- | --- | --- | --- |
| plugin `PreToolUse/pretooluse` | 次の操作を遮断する: サブエージェントか委譲先からのメイン専用ツール（`send_to_user`、会話の圧縮など）の呼び出しと、process-loopの会話の中断。理由の行がない汎用の`Agent`の起動。送信前レビュー（`uwi-question-review`）の合格記録または起動不能理由のない対話確認ツール（`AskUserQuestion`、Antigravityの`ask_question`）の呼び出し。名前やパターンで探したプロセスの停止。引用符のないヒアドキュメントの中のバッククォート（同じ本文の`$(...)`だけなら止めない）。同じ件名のコミットが複数ある時の`--fixup`・`--squash`。編集を許可していないリポジトリの編集とコミット。秘匿値を伏せた印のファイルへの書き戻し。非公開の語を含む`gh`の投稿。コミットメッセージの書式は、agent-toolkitの`commit-msg`フックがないときに警告する。次は警告する: 共有される`git stash`の作成、`atk`の出力を失うパイプやリダイレクト、文字化けを含む編集など。接続・課金の設定を変えるコマンドは、呼び出しごとに確認IDを付けてユーザーに尋ねる。許可されたシェルからCLIへ確認IDを渡し、その変更の記録だけを消費する。手動拒否で終了通知が届かず記録が残っても、別の呼び出しではIDが異なる | 対応 | 部分対応。登録したツール（シェル・編集・`spawn_agent`・`send_to_user`）だけで動く。`request_user_input`は`hooks.codex.json`のmatcherに含めておらず（Codex 0.180.0で到達未確認かつ再信頼コストあり）、規範手順で運用する。遮断と警告の応答だけを返し、確認の表示と、ユーザーが承認した操作の自動許可はしない |
| plugin `PostToolUse/posttooluse` | `Write`で保存した`.ps1`・`.ps1.tmpl`にASCII以外の文字があり、BOMがない時に警告する。シェルのコマンドが完了したら、その呼び出しに残る設定変更の確認を消す。成功したツール実行の観測結果を記録し、必要な案内を届ける（投入したUWIへの回答、待っている作業項目の変化、レビューの返却に付いた資料、Codexのシェル出力が切り詰められた時の取り直し方など）。退避したBash・PowerShellの結果の抜粋と、Codexのツール結果に含まれる秘匿値を置き換える。全体作業契約が長くなりすぎた時は、縮めるよう求める | 対応（秘匿値はmodの`session.append`が置き換える） | 部分対応。Bashで実行した振り返りの準備結果の記録、PostToolUseに届くツールの結果に含まれる秘匿値の置き換えに対応する（失敗したMCPの結果、実行中のコマンドの途中の出力、Codex自身が備える一部のツールの結果は届かず伏せられない。[APIキーなどを伏せる](../guide/secrets.md#apiキーなどを伏せる)）。Codexはシェル出力を退避せず切り詰めて返すため、退避した結果の置き換えは対象外 |
| plugin `PreCompact/precompact` | 会話の圧縮の前に、セッション記録から復元できる前提で要約を短くし、未保存の判断・要求・承認などは残すよう要約の指示を返す。記録が1件に定まるメインの会話に限る | 対応 | 非対応。Codexの圧縮はホストが要約を作る |
| plugin `SessionStart/rules_context` | コンテキストを引き継がずに始まる会話（`source`が`startup`・`clear`・`compact`）のメインエージェントへ、最初に使うスキル`agent-toolkit:atk-mode`の起動を求める1行を追加する。コンテキストを引き継ぐ`resume`・`fork`では案内しない。あわせて、その場で決まる値（セッション識別子・managed-tempなど）をコンテキストへ追加する。`agents_server`が起動した委譲先ではメインの案内を追加しない | 対応 | 対応。`rules_context_codex`として射影し、Claude Code固有の値を除いて追加する。メインへの起動の案内には、出力の上限を指定せず既定に任せる方針と、省略されたときに届いていない部分だけを取る案内を添える。ハンドラーの`additionalContextLimit`は0とし、切り詰めない |
| plugin `SubagentStart/rules_context` | サブエージェントの起動時に、委譲先が最初に読む文書`agent-toolkit:delegate/references/subagent.md`の所在とCLIの所在をコンテキストへ追加する | 対応 | 対応。ハンドラーの`additionalContextLimit`は0とし、切り詰めない |
| plugin `SubagentStop/subagent_stop_advisor` | 空の完了報告での終了をブロックする | 対応 | 対応。空の完了報告をブロックし、内部返却の言語は判定しない |
| plugin `SessionEnd/session_end_cleanup` | 期限を過ぎた記録を、1日1回、会話から切り離したプロセスで回収する（会話を閉じる時に子孫を止めても最後まで進めるため）。途中で止まれば1時間後からやり直し、1日たっても終わらなければ`atk status`の要対応に出す。会話を破棄するときだけ、そのセッションの状態を削除する | 対応 | 対応。終了理由が`other`固定のため、期限切れ状態の回収だけを実行する |
| plugin `Interrupt/session_activity` | ターンの中断を受け取り、会話の活動記録でその担当を入力待ちにする | 該当なし（Codexだけのイベント） | 対応 |
| plugin `Stop/stop` | 最終応答の言語、`atk run-skill`の報告の未保存、観測していない`agents_server`の作業、人間の発話への可視の応答の欠落、権限拒否、未配送のタスク完了通知を、終了を止めずに知らせる（手元への保存を確認できない時は、`atk run-skill`も終了コード1で失敗にする）。対話の`atk-mode`が完了報告も質問もせず、待つもの（裏の作業、委譲先、回答待ちのUWI、圧縮の予約など）もないまま終わろうとした時は、同じ発話で1回だけ続行させる。完了報告が届いていれば、モデル別の起動コマンドで始めた会話の自動の終了を許可する | 対応 | 部分対応。最終応答の言語、`atk run-skill`の報告、対話の`atk-mode`の完了報告を判定する。完了報告の忘れは1回だけ続行させ、ほかの警告は`systemMessage`へ返す。会話の自動の終了は行わない |
| plugin `UserPromptSubmit/user_prompt_submit` | 実入力・手動スキル起動を記録し、例示・調査語の注記の反復を抑える | 対応 | 対応。sessionTitleは付けない |
| plugin `PermissionRequest/permissionrequest` | 接続・課金の設定と、その一時指定の変更を除く確認ダイアログを自動許可し、許可した要求をJSON Lines形式のログへ記録する | 対応 | 非対応。`approvalPolicy: "never"`では危険と判定するコマンドを承認なしに拒否し、PermissionRequestフックを呼ばない。Codex委譲先の標準手順は承認を要しないコマンドで組む |
| plugin `PostToolUseFailure/posttooluse` | Bashのバックグラウンド実行が失敗した応答にもタスク識別子が含まれる場合は、バックグラウンドタスクの所有記録へ保存する。失敗を成功済み検証として記録しない。失敗したシェルの呼び出しに残る設定変更の確認を消す | 対応 | 非対応。対応するイベントが存在しない |
| plugin `PermissionDenied/posttooluse` | 拒否されたシェルの呼び出しに残る設定変更の確認を消す。拒否された操作を記録する。次のツール呼び出しの前に、拒否への対応の案内を届けるために使う | 対応 | 非対応。対応するイベントが存在しない |
| plugin `StopFailure/stopfailure_notifier` | メインの利用上限によるターン終了時に、再開要求を既存modへ渡す | 対応 | 非対応。対応するイベントが存在しない |
| 個人設定 `PreToolUse/pretooluse` | dotfilesの配布元ファイルと個人の命名規約に基づく編集前のチェック | 対応 | 非対応。dotfiles固有の配布構成を前提とするため、プラグインへ移さない |

Codexはプラグインに同梱したフックの定義が変わると、ユーザーが変更後の定義を再び信頼するまでそのフックを実行しない（[信頼の操作](../guide/codex.md#困った時)）。
