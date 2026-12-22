# 委譲の継続と復旧の扱い

委譲先の文脈を活かしつつ、障害・利用上限・交代時の二重実行と書き込み競合を防ぐ基準を示す。

## 継続と新規起動

- 同じタスクの未完作業・指摘対応・再レビューで`model_type`が一致する間は、同一`session_id`へ`send_message`で差分だけを追送する。
  配送が未確定の追送がある時は`agent-toolkit:delegate/references/wait.md`「追送の配送が未確定の場合」で先に確定させる。
- `model_type`変更・独立性が必要な別観点レビュー・前提崩壊・`context_handoff`・`cwd`消失時は新規起動（または前任終了確認後の`start(handoff_from=前任ID)`）へ切り替える。
- 安全方針拒否を隠して別モデルへ迂回させることはせず、質問や提案のたびに稼働中担当を強制終了しない。
- Codex組み込み委譲やMCP再起動後（`owner_lost`・`turn_unobserved`）では、元担当の終了と書込解放を確かめるまで同じ作業ツリーへ新担当を重ねない（Codexの`start_submit`は同一`request_id`を`start_status`で照会する）。
- **会話を引き継ぐ起動（fork）**: 委譲元の既読文脈の大半を要し、同一モデルで完結し、かつ役割文書・工程別モデル設定・独立コンテキストレビューのいずれにも当たらない作業でのみホスト標準のforkを選べる。

## 後任の起動と子の回収

- 前任へ未達となった`reply_handoff_required`の指示は候補適合を確認して後任へ1回送り、終了済み担当から別作業を引き継ぐ時だけ`new_assignment=true`を付ける。
- `handoff_from`で引き継いだ直属の子は`collect_handoff`、自分が起動した子は`atk agents wait`で回収し、停止担当の成果が既に完了条件を満たしていれば再起動せず引き取る。
  `collect_handoff`が`expired`を返しても前任の未回収の子が残る時は、MCPの`transfer_ownership`に`predecessor_session_id`（前任のID）を渡して引き取り、`atk agents wait`で受け取る。
