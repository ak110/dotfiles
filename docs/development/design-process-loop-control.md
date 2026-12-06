# 中断要求と起動形の比較の設計記録

[設計記録の索引](design.md)

## process-loopの停止

`atk wi process-loop stop`は、スーパーバイザー（`atk wi process-loop run`）にオーケストレーターのturnの区切りで止まるよう求める。
担当とWIのリースは残り、次の`run`のオーケストレーターが読み直して続ける。
レーンの打ち切りなど処理の途中の変更は、`/intervene`から`atk wi process-loop tell`でオーケストレーターに頼む。
設計は[LLMのオーケストレーターへの作り直し](design-process-loop-llm-orchestrator.md)にある。

## 起動形の比較

run-skill、agents_serverの委譲、対話中のメインについて、起動・turn終了・再開の違いを実装から抜き出した比較である。
実行時の引数は各コマンドの`--help`が正本である。

| 起動形・engine | 起動と最初の入力 | turn終了とプロセスの扱い | 再開・外部制御 |
| --- | --- | --- | --- |
| run-skill・claude | 非対話の`claude -p --model … --effort …`。初回入力は目的文 | 報告用UWIの保存を確かめられない場合はStop hookが警告する。バックグラウンドタスクの完了待ちのturn終了は許し、完了通知で再開する。最終応答でCLIが終わり、起動元が報告の保存を検収する | 利用上限の解除後は`claude -p --resume`で自動再開。明示再開は`atk run-skill --resume <RUN_ID>` |
| run-skill・codex | 非対話の`codex exec --model … -c model_reasoning_effort=… --json <目的文>` | 同上 | 利用上限の解除後は`codex exec resume`で自動再開。明示再開はRUN_ID |
| run-skill・agy | 非対話の`agy -p <目的文> --model … --effort … --output-format stream-json` | 同上（変換層経由） | 明示再開は`--conversation`。利用上限の自動再開はCLI出力から上限を検出できた場合だけ |
| agents_server通常委譲 | claudeはClaude Agent SDK、codexはApp Serverの`turn/start`、agyは`agy acp`へ、prompt・`model`・`effort`を渡す | turnの結果を管理して公開する。対話端末の入力待ちとは別の管理 | `send_message`は実行中turnへ配送し、終了済みなら同じ会話を再開する。Antigravityは先行turnを中断して新たなturnを開始し、OpenCodeは実行中の配送を拒否する。`kill`はturnへの中断要求 |
| ユーザーが直接操作する対話中のメイン | ユーザーが起動引数と入力を選ぶ。起動用のランチャーは適用されない | turn終了後は入力を待つ。run-skill向けのStop hookの続行判定は働かない | ユーザーの入力とホストの再開操作。Claude Codeの`/restart`・`/update`は同じPID・会話IDで再起動し、modが自身のバックグラウンドwaitを停止した場合だけ自動で続行する |
