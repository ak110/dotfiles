# 利用上限と一時的なAPIエラーの自動再開

## Claude Codeで再開する条件

Claude Codeのメインエージェントでは、agent-toolkitの`hooks/usage_limit_resume.ts`（Function hooks module。[mods API](https://code.claude.com/docs/en/plugins/mods/api)）が、利用上限に当たった時に同じ会話への再開プロンプトを予約し、解除予定時刻の後に投入する。
Remote Controlの接続中と非接続時のどちらも対象であり、`agents_server`の委譲先と、`agentId`を持つサブエージェントのターンは対象外である。
別のターンが始まると予約は取り消される。
`atk run-skill`の会話では予約しない。

`StopFailure`の`error`が`server_error`の場合も、同じ会話への再開を予約する。
連続する自動再開の待ち時間は1分、5分、15分とし、3回再開しても失敗した場合は停止を画面に表示する。
サーバー側の一時的なAPIエラー以外でメインターンが終わると、連続回数をリセットする。
利用上限の予約と重なった場合は利用上限を優先し、解除後に一度だけ投入する。
中止されたターンからは予約しない。
認証エラー、課金エラー、原因不明などは自動再開の対象外である。
予約はセッション内のタイマーであり、モジュールの再読み込みやCLIの終了で失われる。

## 組織向け設定

組織の管理設定で`classic.`のFunction hooksイベントが省略される環境でも、利用上限（`rate_limit`）とサーバー側の一時的なAPIエラー（`server_error`）は記録される。
`StopFailure`のコマンドhookが記録を残し、`turn.complete`が読み取って再開を予約する。
