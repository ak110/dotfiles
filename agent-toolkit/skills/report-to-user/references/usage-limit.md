# 利用上限と一時的なAPIエラーの自動再開

## Claude Codeで再開する条件

Claude Codeのメインエージェントでは、agent-toolkitの`hooks/usage_limit_resume.ts`（Function hooks module）が、利用上限に当たったときに同じ会話への再開プロンプトを予約し、解除予定時刻の後に投入する。
Remote Controlの接続によらず対象で、`agents_server`の委譲先と、`agentId`を持つサブエージェントのターンは対象外である。
別のターンが始まると予約は取り消される。
`atk run-skill`の会話では予約しない。

サーバー側の一時的なAPIエラー（`server_error`）も1分、5分、15分の間隔で3回まで同じ会話へ再開し、それでも失敗すれば停止を画面に表示する。
中止されたターン、認証エラー、課金エラー、原因不明は対象外である。
予約はセッション内のタイマーであり、モジュールの再読み込みやCLIの終了で失われる。
