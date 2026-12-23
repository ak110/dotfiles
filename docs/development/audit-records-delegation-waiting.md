# 監査記録: 委譲の待機と結果回収

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。

## agent-toolkit/agent_toolkit/_agents_server/claude_turns.py：未確認の操作がある結果：2026年12月21日

- 観測日と環境: 2026年12月21日、Linux、Claude Code 2.1.353、Claude Agent SDK経由、権限モードは`auto`。
- 実例: オーケストレーターが`状態: completed`の返却を書いた1秒後に`failed`になった。
  agents_serverの登録簿に残った`terminal_error`の`message`は、次の1行だけだった。

```text
Auto mode could not check some actions Claude tried, so they did not run: Bash. To run them, try again or use another permission mode. [auto_mode_unchecked]
```

- 本体の説明文: 内蔵文字列に`Why is_error is true although result has the final assistant text: some actions did not run because auto mode could not check them.`がある。
  返却は`result`に残るため、登録簿の1行は`errors`から来たと推測した。
- 偽のAPIでの観測: ツール呼び出しの後に最終の返却を返すローカルのAPIへ、隔離した設定で接続した。
  判定を返さない応答では操作が実行されず、結果は`subtype=success`・`terminal_reason=completed`で、`result`に返却の本文、`permission_denials`に未実行の呼び出しが入った。
  最終の応答を400で失敗させると、`terminal_reason=api_error`・`api_error_status=400`で、`result`は`API Error: …`だった。
- 未確認: `is_error`が真で`errors`にこの1行が入る結果の全体と、出し直して実行できた呼び出しだけの時も`is_error`が真になるか。
  上の偽のAPIでは`is_error`が偽で、実際のAPIへつないだ会話で、使い捨てのリポジトリへの`git push`を4回試しても、未確認の判定は起きなかった。
  そのため判定は、`errors`の全項目がこの印で終わり、返却があり、APIのエラーがない場合に限った。
- 再検証: 同じ1行を持つ`failed`か、`error`の`type`が`auto_mode_unchecked`の`completed`を`atk agents show`で探し、返却の有無と状態の対応を確かめる。

## agent-toolkit/skills/host-claude-code/SKILL.md：バックグラウンドタスク完了通知と実プロセスの終了順：2026年9月21日

2026-09-21に、Claude Codeの背景ジョブ完了通知が届いた後も、同じ`atk agents wait`の実プロセスが稼働している事例を観測した。
通知後の`ps -eo pid,etimes,args`で、同じ待機の3プロセスが経過時間155秒で残っていた。
同じ背景タスクは、警告1行だけを持つ1回目の`completed`通知の後、呼び出し元がターンを終えてから、結果本文を伴う2回目の`completed`通知を送った。
再検証は背景タスクの通知と`ps -eo pid,etimes,args`の結果を比較し、同じ待機プロセスの生存と後続の`atk agents wait`の終了コードを確認する。
