# 監査記録: agents_server

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。

## agent-toolkit/agent_toolkit/_agents_server/claude.py：結果の保留とturn状態の報告：2026年10月4日

2026年10月4日、Claude Code 2.1.289とClaude Agent SDK 0.2.163で、turn状態の報告を受け取れることを確かめた。
`ClaudeAgentOptions(env={"CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS": "1"})`を与えたsessionでは、`ClaudeSDKClient.receive_messages()`へ`SystemMessage`が届く。
その`subtype`は`session_state_changed`、`data["state"]`は`running`・`idle`・`requires_action`のいずれかである。
この変数がない場合、SDKは`CLAUDE_CODE_SDK_READS_SESSION_STATE=1`を設定して報告を呼び出し側から除く。
haikuの委譲先に`sleep 2`をバックグラウンド実行させて直ちにturnを終えさせ、Stop hookの待機時間を変えて到着順を比べた。
待機0秒では次の順に届いた。
`ResultMessage`、`idle`、`task_notification`、`running`、再開turnの`ResultMessage`（`origin.kind`が`task-notification`）、`idle`である。
待機5秒では`task_notification`（Stop hookの実行中）、`ResultMessage`、再開turnの`ResultMessage`、`idle`の順に届き、最初の結果の後に`idle`は届かなかった。
どちらも再開turnが実行された。
CLIのスキーマ記述は`idle`を、保留した結果の送出とバックグラウンドエージェントの待機の後に発行するturnの終了の信号と説明する。
同じバージョンの組み合わせで上記の環境変数を与えた委譲先へバックグラウンド実行の`sleep 2`と即時のturn終了を指示して再検証する。
Stop hookに0秒と5秒の待機を入れた2条件で、`receive_messages()`の全メッセージの種別、`subtype`、`state`、`origin`を到着順に保存して比べる。

## agent-toolkit/agent_toolkit/_agents_server/claude.py：CLIプロセスの終了とバックグラウンドタスクの通知：2026年11月19日

2026年11月19日、Claude Code 2.1.327とClaude Agent SDK 0.2.182で、バックグラウンドタスクの終了が`ClaudeSDKClient.receive_messages()`へ届く形を確かめた。
haikuの会話に`sleep 901`と`sleep 902`をバックグラウンド実行させ、前者だけを同じturnで停止させて返答させた後、`disconnect()`でCLIを終了し、同じ会話IDを`resume`に指定した新しいクライアントで1turnを実行した。
同じturnで止めたタスクには`TaskUpdatedMessage`（`status`は`killed`）と`TaskNotificationMessage`（`status`は`stopped`）が続けて届いた。
`disconnect()`の時点で稼働していたタスクについては、受信列は何も届けずに終端し、`sleep`のプロセスは残らなかった。
会話記録には、CLIの終了時刻の`queue-operation`（`enqueue`）として`<status>killed</status>`を持つ`<task-notification>`が残った。
新しいクライアントでは、そのタスクの`TaskNotificationMessage`（`status`は`stopped`）が`SystemMessage`（`init`）より前に届いた。
`summary`は前の会話の終了までに完了しなかった旨である。
続いて、`origin.kind`が`task-notification`で本文が空の`ResultMessage`、2つ目の`init`、依頼したturnの`ResultMessage`の順に届いた。
再検証は同じバージョンの組み合わせで同じ手順を実行し、`receive_messages()`の全メッセージの種別、`task_id`、`status`を到着順に保存して、会話記録の`queue-operation`と比べる。

## agent-toolkit/agent_toolkit/_agents_server/conversation_inputs.py：実行中のturnが読んだ追送の記録：2026年12月24日

2026年12月24日、circeの担当のDB（`agents-runner/state.db`）で`steered`と答えたClaude（Claude Code 2.1.357まで）の担当への追送86件を、会話の記録と照らした。
86件の全部が、`attachment.type`が`queued_command`の行として入り、その後にモデルの応答の行があった。
`"type":"user"`の行として入ったものはなかった。
turnの終わりに読まれずに残った追送の記録の形は、実例がなく確かめていない。
再検証は、同じDBの`steered`の依頼について、番号の印（`atk m<番号>`）を持つ行の種別と、その後の`"type":"assistant"`の行の有無を集計する。

## agent-toolkit/agent_toolkit/_agents_server/codex.py：コンパクション計測通知：2026年9月10日

2026年9月10日、Codex CLI 0.153.4の`codex app-server generate-json-schema --out <管理対象一時領域の絶対パス>`が終了コード0で生成したJSON Schemaを検証した。
`v2/ItemStartedNotification.json`は`item`・`startedAtMs`・`threadId`・`turnId`を必須とし、`startedAtMs`をitem lifecycle開始時のUnix時刻（ミリ秒）と定める。
`v2/ItemCompletedNotification.json`は`completedAtMs`・`item`・`threadId`・`turnId`を必須とし、`completedAtMs`をitem lifecycle完了時のUnix時刻（ミリ秒）と定める。
`ThreadItem`は`id`と`type`を必須とし、`type`が`contextCompaction`である`ContextCompactionThreadItem`を変種に持つ。
再検証は同じコマンドで再検証するバージョンのJSON Schemaを生成する。
続いて、2つの通知の必須項目と時刻の説明、`ContextCompactionThreadItem`の必須項目を確認する。

## agent-toolkit/agent_toolkit/_agents_server/codex.py：孫sessionの待機表明と自動再開：2026年10月1日

2026年10月1日、codex-cli 0.159.3とClaude Code 2.1.286を同じホストで使い、`agents_server_live_test.py::test_live_grandchild_wait_resumes_same_session`を実行した。
委譲先は`agents_server`の起動ツールで`sleep 5`を実行する孫sessionを起動し、回収前に`待機中: <孫のsession_id>`を出力してターンを終える指示を受けた。
Codexの委譲先（`codex:sol/medium`）とClaudeの委譲先（`claude:sonnet[1m]/medium`）のいずれも、待機表明の結果は呼び出し元へ配送されず、孫の終了後に同じsessionが手動の指示なしに再開した。
再開したターンは`atk agents wait`で孫の結果を回収し、呼び出し元は`AUTO_RESUME_COMPLETED`と`turn_seq`2の完了結果を受け取った。
2件とも成功し、所要時間は141秒だった。
この試験は2026年12月24日に撤去した（理由は[主要な流れの設計記録](design-golden-paths.md#載せた流れと外した流れ)）。
再検証は、実際の委譲先へ同じ指示を渡し、待機表明が配送されずに同じsessionの`turn_seq`が2へ進むことを確かめる。

## agent-toolkit/agent_toolkit/_agents_server/codex_resume_state.py：会話状態の生成先：2026年10月23日

Codex担当がCLI 0.164.0の同日rolloutで、先頭`session_meta.model_provider`、providerを持たない`turn_context`、`response_item`のreasoning内`encrypted_content`を観測した。
対象はリポジトリ外のセッション記録である。
値を再掲せず、フィールドの所在と型を確認した。
再確認時は観測対象のバージョンでの実会話で生成したrolloutの`session_meta`と不透明状態を持つ応答のキーを読み、接続先選択と生成先の記録を分けて見比べる。
元障害の別ホストの原記録を再現したという証拠には用いない。

## agent-toolkit/agent_toolkit/_agents_server/codex_connections.py：接続先の変更の拒否：2026年12月24日

codex-cli 0.179.0と0.180.0の`codex app-server`へ、loopbackの擬似APIを指す2つのproviderを設定し、1つ目で1turnを終えたthreadを2つ目で続けた。
`thread/resume`へ別の`modelProvider`を渡すと、どちらの版も`Cannot change this thread's model provider from <元> to <先> on resume.`（code -32600）で拒否した。
`thread/fork`は別の`modelProvider`を受理し、新しいthread IDの最初の要求に元の入力と応答を含めた。
拒否が始まった版は確かめていない。
再検証は`codex_usage_limit_integration_test.py`を実行する。

## agent-toolkit/agent_toolkit/_agents_server/launch_prompts.py：委譲先のベース指示：2026年10月23日

codex-cli 0.163.0の`codex app-server generate-json-schema --out <保存先>`でschemaを生成した。
生成された`v2/ThreadStartParams.json`と`v2/ThreadResumeParams.json`は、どちらも`baseInstructions`と`developerInstructions`を受理する。
ベース指示の差替えと既存のdeveloper指示の配送を併用できる。
外部モデルに回答させて確かめた結果は含まない。
再検証はCodexのバージョンを`codex --version`で確認し、同じ公開コマンドが生成する両schemaで行う。

## agent-toolkit/agent_toolkit/_agents_server/launch_prompts.py：読む範囲を限定する文：2026年12月22日

2026年12月22日、Claude Code 2.1.355の`claude-opus-5-6`（`medium`）で、済んだ`reader-fit-review`と`wi-draft-review`を3件ずつ、当時の入力とリポジトリに戻した。
`FOCUSED_READING_NOTICE`の文を付けた時と付けない時を1回ずつ動かした。
コストの合計は6.94ドルから5.45ドルへ22%下がり、6件とも下がった。
採用された指摘16個のうち挙げられなかったのは、どちらも4個だった（両方が挙げなかったもの1個、片方だけが挙げなかったもの3個ずつ）。
採用の条件は、動かす前に、合計が10%以上下がること、4件以上で下がること、挙げられない指摘の数が増えないことと決めた。
試行では文を依頼の一番上へそのまま置いた。
製品では配布元の案内の要素の中の先頭へ置いており、この位置での効果は比べていない。
判定に使わなかった先行の6件では、合計が20%下がり、挙げられなかった指摘は11個のうち付けない時5個、付けた時3個だった。
`process-loop-audit`・`add-wi`・`uwi-question-review`では比べていない。
起動時の共通の指示とhookは外して比べた。
文の出所は<https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-opus-5-6>の「Keep research focused」である。
再検証では、採否の記録が残る別のレビューを使い、採用された指摘と判定式を先に決めてから、同じ入力で文の有無だけを変えて比べる。
詳しい手順と各回の値はWI `20261222-211010-200.md`にある。

## agent-toolkit/agent_toolkit/_agents_server/state.py：session初期化の待機上限：2026年9月11日

2026年9月11日、`~/.claude/projects`配下の記録（Claude Code 2.1.239から2.1.268）で、`agents_server`のstart系ツールの呼び出し489件を集計した。
このうち233件は起動された子sessionの記録と対応付けられた。
各件について、呼び出しのtool_useの時刻から子sessionの記録の先頭エントリの時刻までの差を求めた。
中位値は1.34秒、90%点は7.12秒、99%点は36.76秒であり、232件が47.65秒以内に収まった。
残る1件は604.22秒であった。
同じ489件のうち7件は、tool_useから応答までの経過が1800.4秒から1800.5秒であり、ホストがMCPツール呼び出しを打ち切った回であった。
ホスト側の上限は、Claude Codeが`CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT`が未設定の場合に1800秒を課し、
Codexが<https://learn.chatgpt.com/docs/extend/mcp?surface=cli>の`tool_timeout_sec`が未設定の場合に60秒を課す。
再検証は同じ記録へ同じ集計を適用し、tool_useの時刻と子sessionの記録の先頭エントリの時刻の差の分布と、応答の打ち切りに達した件数を対比する。
上限値はこの分布に加えて、ホストがMCPツール呼び出しを背景タスクへ移す閾値を制約に持つ。
2026年9月、Claude Codeで`agents_server`の`wait`が発行から120秒で背景タスクへ移り、完了すると結果本文がそのタスクの通知として届くことを確認した。
背景移行の閾値の再検証は`wait`を発行し、背景移行の通知を受領した後に完了通知の到達を確認する。
