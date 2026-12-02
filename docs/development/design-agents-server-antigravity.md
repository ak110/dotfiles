# Antigravity CLI backendの設計記録

[設計記録の索引](design.md)から参照する、Antigravity CLI backendの記録である。

`agents_server`はengineとしてAntigravity CLI（`agy`）を持つ。

委譲起動は改変しない`agy`を`-p`のheadlessで起動し、認証方式（個人ログインかGemini APIキー）は`agy`自身の設定に任せる。
agents_serverは認証を上書きする引数を渡さず、資格情報も読まない。
委譲時のagyはユーザーが端末で直接起動した場合と同じ認証で動くため、従量課金に同意したかの判定はagents_serverの責務に含めない。
[追加規約](https://antigravity.google/terms)の6条（2026年12月1日確認）は、改変しないharnessを別のharnessからtoolやsubagentとして呼ぶことと、CLIのheadless利用を許可する。
同条が禁止するのは、発行された資格情報（OAuthトークンなど）を公式runtimeの外で使うこと、runtimeの改変・迂回、生のモデルproxyとしての転用、権利の共有・転売で、この委譲はいずれにも当たらない。
同日の[公式FAQ](https://antigravity.google/docs/faq)は個人プランで`agy -p`を第三者エージェントで包む使い方を非対応と書いたままだが、契約である規約本文を優先する。
規約の条件が再び変わった場合は、`antigravity.py`の起動前の判定、対応するテスト、利用ガイドを一緒に更新する。

2026年12月2日のユーザー指示で、`write_model`に加えて`execute`・`review`・`review_fast`・`chores`・`chores_fast`の5工程の既定値と全エンジン順へ`agy`を加えた。
`agy`は5時間枠で週次枠を持たないため、まず`agy`の5時間枠を使い切る配置（`codex-balanced`）を新しい初期値とする。
`cli_model`と`orchestrate_model`は引き続きClaudeとCodexの2エンジン順のまま扱い、`agy`は加えない。
委譲先が失敗で終了した場合は、共通の`cli_turn.py`から継承する`unavailable_reason`が標準エラー出力か失敗の本文を除外理由として返し、記録した除外理由は全てそのengineを除外する根拠になる。

Antigravityのexploreも通常の候補選択と開始・再開処理を使う。
読取責務は他backendと同じ共通プロンプトへ置き、実際の可用性失敗だけを候補切替へ使う。

委譲先には`--dangerously-skip-permissions`を付ける。
ファイルの読み書きや検証コマンドの実行までを任せる用途であり、Antigravity CLIの非対話モードは対話確認を持たず、
agent-toolkitのhookによる遮断もAntigravity CLIへ及ばないためである。
この判断はユーザーが確定した（当初の執筆用途に加え、2026年12月2日のユーザー指示で上記5工程の常用委譲先へ広げた）。
Antigravity CLIの権限を見直す作業は、この記録を根拠として扱う。

## 5工程の起動試行結果（2026年12月2日、`euryale`）

`AntigravityManager.start`で実際の`agy`プロセスを5工程すべてで起動し、全件が最初の応答で`状態: completed`かつ`status=completed`・`error=None`で完了することを確かめた。
事前の`agy models`で`gemini-4-neon-medium`・`gemini-4-hydrogen-medium`の利用可を確認済みである。

| 工程 | 候補 | `launch_kind` | 試行タスク | 結果 |
| --- | --- | --- | --- | --- |
| `execute` | `agy:gemini-4-neon/medium` | `delegate` | `README.md`の1行目確認（`exec`相当） | `completed`（16.2s） |
| `review` | `agy:gemini-4-neon/medium` | `delegate` | `codex_reserve.py`の`threshold`確認（`exec-review`相当） | `completed`（26.1s） |
| `review_fast` | `agy:gemini-4-hydrogen/medium` | `delegate` | `claude_quota_guard.py`の`THRESHOLD_PERCENT`確認 | `completed`（12.3s） |
| `chores` | `agy:gemini-4-neon/medium` | `delegate` | `config_settings.py`の`claude_worker_quota_guard`確認 | `completed`（22.2s） |
| `chores_fast` | `agy:gemini-4-hydrogen/medium` | `explore` | `AGENTS.md`の1行目確認 | `completed`（13.0s） |

導入のステップ（`pytools/_internal/setup_agy_cli.py`）は取得・導入の失敗を警告に留め、失敗を持たない`PostApplyOutcome`を返す。
公式インストーラーはバイナリ本体を`*.run.app`のエンドポイントから取得するため、バイナリの取得先ホストを遮断するネットワークでは導入できない。
他のステップと同じく例外で終えると、取得先ホストへ接続できない環境では`update-dotfiles`が毎回終了コード1になり、他のステップの失敗が埋もれる。
この判断もユーザーが確定した。
導入のステップを見直す作業は、この記録を根拠として扱う。
更新はAntigravity CLI自身が実行中に自動で行うため、導入ステップはランチャーが無い場合だけインストーラーを実行する。

statuslineは`claude-statusline`の`agy-statusline`モードが担う。
Antigravity CLIが渡すJSONはClaude CodeのstatusLine入力と項目が完全には重ならないため、
受け取れる項目だけを同じ区切りと日本語ラベルへ射影する。
配布アセットを1個に保つため、モードを増やす形で既存のバイナリへ同居させる。
