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

## agent-toolkit/skills/host-claude-code/SKILL.md：稼働状態の観測と継続依頼：2026年10月9日

2026年10月9日、Claude Code 2.1.295で、メインが`Agent`を使って背景の委譲先1件を起動した。
委譲先の作業は`sleep 5; echo`を4回実行するだけとした。
稼働中の`output_file`へ`stat`と`stat -L`を対にして6秒間隔で3回実行した。
リンク自体はサイズ153バイト・更新時刻10:49:55.606955323で固定だった。
リンク先は通常ファイルで、サイズ231295、334100、337929バイト、更新時刻10:49:58、10:50:05、10:50:13へ進んだ。
再検証ではClaude Codeのバージョンを記録し、同じ背景作業を`Agent`で起動する。
起動結果の`output_file`へ`stat -c '%s %y %F'`と`stat -L -c '%s %y %F'`を同じ間隔で対にして実行し、リンク自体とリンク先の値を比較する。
補助観測の更新は終了判定へ代用しない。

## agent-toolkit/skills/host-claude-code/SKILL.md：バックグラウンドタスクの起動形（Claude Code）：2026年9月2日

2026年9月2日に別のセッションが起動した背景ジョブの実行識別子を`TaskOutput`へ渡すと、`No task found with ID`で拒否された。
一方、そのジョブの出力ファイルには絶対パスで到達でき、全出力と`[exited with code 0]`が残っていた。
再検証は同じ形でバックグラウンド実行し、終了済みセッションが残した出力ファイルを絶対パスで読めることと、同じ実行識別子を`TaskOutput`が解決できないことを対にして確認する。

## agent-toolkit/skills/host-claude-code/SKILL.md：バックグラウンドタスクの起動形（Claude Code）：2026年9月4日

2026年9月4日、Claude Code 2.1.260で、終了コード7で終わる`run_in_background=true`のBashについて、起動結果が返した出力ファイルは出力の全量と`[exited with code 7]`を保持した。
再検証は同じ形で終了コード7のBashを背景実行し、出力ファイルの全量と終了表示を確かめる。

## agent-toolkit/skills/delegate/references/wait.md：完了通知を待ってターンを終える場合：2026年10月10日

Claude Code公式資料「Keep Claude working toward a goal」の「Background work defers evaluation」（<https://code.claude.com/docs/en/goal>、2026年10月10日取得）を読んだ。
背景のエージェントやシェルが稼働している間は評価を保留し、進捗を確認する通知と、完了結果による新しいターンを区別する仕様である。
Goalを実機で起動した観測ではない。

2026年10月9日、Claude Code 2.1.295のセッション（記録はリポジトリ外）で、Goal check-inの後に未完了の`atk agents wait`出力を`cat`で読み、同じ出力の2回目の読み取りがblockされて終了コード2となった。
同じ応答で発行した`agents_server`の`list`は遮断の後に活動情報を返したが、遮断後に新しく照会した因果にはしない。

再検証は同じ公式節を取得する。
Goalの自然発生を待たず、進捗の照会を終了時の結果へ代用しない。

## agent-toolkit/skills/host-codex/SKILL.md：agents_serverの二層待機：2026年11月2日

- 観測日: 2026年11月2日。
- 確認した環境: Codex CLI 0.166.0。
  公開execのcell/command識別子は同一turnのwait/write_stdinで回収する。
  App Serverの圧縮・使用量通知とCLIのproxyは公開されているが、最上位の待機はturnを閉じるClaudeの背景waitと異なる。
- 再検証: 公開execで待機コマンドを起動し、返る実行識別子と同一turnでの終了回収を確認する。
  `codex --version`、`codex app-server --help`、`codex queue --help`と対象バージョンで生成したスキーマで圧縮入力・使用量通知を確認し、最上位クライアントがターン間バックグラウンド待機を提供する場合はその所有者と状態遷移を再判定する。
  既存のユーザー会話へ検証用の圧縮を送らない。

## agent-toolkit/skills/delegate/references/wait.md：待機区間の構成：2026年11月2日

- 観測日: 2026年11月2日。
- 確認した環境: 非対話Claude Codeの背景無効化時に、Bashフォアグラウンド上限600000ミリ秒と背景引数の不在を観測した起票元の記録。
  そのClaude Codeのバージョンは記録から特定しておらず、外側の再測定は未実施である。
- 再検証: 同条件のClaude Codeで公開Bashの引数定義を取得し、背景無効時のフォアグラウンド上限と背景引数の有無を確認する。
  CLI期限、MCP期限の維持、警告と受理できる回収操作の対応は次のテストで確かめる（実時間で540秒を待つ試験とは区別する）。

```sh
uv run --frozen pytest -v -p no:cacheprovider \
  agent-toolkit/agent_toolkit/_agents_server/agents_wait_foreground_test.py \
  agent-toolkit/agent_toolkit/_hooks/pretooluse/shell_wait_guidance_test.py \
  agent-toolkit/agent_toolkit/_common/wait_foreground_test.py
```
