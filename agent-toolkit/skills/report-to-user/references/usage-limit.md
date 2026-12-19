# 利用上限と一時的なAPIエラーの自動再開

## Claude Codeで再開する条件

Claude Codeのメインでは`hooks/usage_limit_resume.ts`が利用上限到達時に解除予定時刻後の再開プロンプトを予約し、一時的な`server_error`も1分・5分・15分間隔で3回まで自動再開する。
`agents_server`委譲先・サブエージェント・`atk run-skill`・認証/課金エラー・ユーザー中止は対象外であり、別ターンの開始やCLI終了で予約は解除される。
