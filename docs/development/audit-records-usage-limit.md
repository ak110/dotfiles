# 監査記録: 利用上限と再開

[監査記録の索引](audit-records.md)に収録対象と記録の書式を示す。

## agent-toolkit/skills/report-to-user/SKILL.md：利用上限の猶予通知を受けたときの続行と再開：2026年10月14日

- 観測日: 2026年10月14日（起草時の観測報告に基づく記録）
- 観測したバージョン: Claude Code 2.1.299
- 再検証手段: [Interactive mode](https://code.claude.com/docs/en/interactive-mode#wait-for-a-usage-limit-to-reset)でRemote Controlと`-p`の対象範囲を確認する。
  手元に保存したRemote Control接続のメイン記録を、下記の公開操作で照会する。
  通知冒頭、解除予定時刻と解除後の新turnの有無を対応付ける。
  起草時の報告は猶予通知後にユーザーの発話で再開した経過を持つ。
  元のsession記録はリポジトリ外の私有記録であり、同梱していない。
  自然発生する上限の実機再現は今回の文書同期の対象外とした

`<対象session ID>`を対象のClaude session IDに置き換えて、猶予通知の記録位置を取得する。
IDは対象の会話で実行するシェルの`CLAUDE_CODE_SESSION_ID`から確認できる。
そのsessionのtranscriptを保存しているOSアカウントで次のコマンドを実行する。

```sh
atk run-script session-review-evidence -- --claude-session-id '<対象session ID>' --fixed-string 'Usage limit reached; a short grace allowance remains'
```

`<record>:<line>`を返却された`record`と`line`の組に置き換えて、同じsession IDで全文を取得する。
拒否と解除後のturnの時系列は、照会オプションを付けずに同じsessionを取得して確認する。

```sh
atk run-script session-review-evidence -- --claude-session-id '<対象session ID>' --detail '<record>:<line>'
atk run-script session-review-evidence -- --claude-session-id '<対象session ID>'
```

元のtranscriptの絶対パスが分かる場合は、`--claude-session-id`の指定を`--transcript '<transcriptの絶対パス>'`へ置き換えられる。
引数の定義と記録が見つからない場合の診断は`atk run-script session-review-evidence -- --help`で確認する。

## agent-toolkit/skills/report-to-user/SKILL.md：継続・交代・待機の判定：2026年12月6日

- 観測日: 2026年12月6日。
- 観測したバージョン: agents_server（agent-toolkit 2.347.0.11892と2.347.0.11896）、codex-cli 0.174.0、委譲先は`chores_fast`で起動された`codex`の`gpt-6-luna`（effort `low`）。
- 端点の定義: 停止は委譲元が前任の終了（`kill`の応答の`interrupted`か`atk agents wait`の終了行）を確かめた時点とする。
  受領は、後任が進捗ファイルを読んで次の操作を決めた直後に自分で`date +%s.%N > receipt.txt`を実行した時刻とする。
  委譲元の時刻は各操作の前後に`date +%s.%N`で記録した。
- 計測1（kill）: Linuxホスト（circe）1台の上で、`mode=delegate`の前任に進捗ファイルへの1行と`sleep 600`を渡し、`sleep`の実行中に`kill`を送った。
  `kill`の要求から`interrupted`の確認まで約5.3秒だった。
  続く`start(handoff_from=前任ID)`から後任の完了の回収までの約21.9秒は受領の時点を分けて観測しておらず、判定表の値には使わない。
- 計測2（受領）: 同じホストで同じ依頼の前任を起動したところ、前任は進捗ファイルを書かずに記録したと返して終了した（軽量モデルの誤った申告）。
  そこで委譲元が進捗ファイルに`step1 done`を書き、終了の確認の時刻を記録してから直ちに`start(handoff_from=前任ID)`を発行した。
  後任の受領は終了の確認から約15.3秒、`start`の応答は約17.1秒、完了の回収は約19.9秒だった。
  受領までには、委譲元による`start`の発行、後任の起動、1行の進捗ファイルからの復元が含まれ、残工程の実施と完了の回収は含まない。
- 判定表への反映: 交代の所要は、終了の確認から受領までの約15秒に、実行中の前任を`kill`で止める約5秒と、大きな原本の追加の読込分を足して見積もる。
  受領までの値は小さな原本からの復元を含むため、復元の時間を重ねて足さない。
- 再検証手段: 上の端点で同じ手順を行い、後任への依頼に「次の操作を決めた直後に`date +%s.%N > receipt.txt`を実行する」を含め、委譲元の時刻と比べる。
  前任への依頼文と時刻の記録は`/home/eco/.cache/agent-toolkit/managed-temp/session-c58e4db0ca66586e/handoff-measure2-47138/`に置いた（一時領域のため後日は残らない）。
  Claudeの委譲先と、引き継ぎ記録や会話の全文が大きい場合は計測していない。
- 監督の判定: `agent-toolkit/agent_toolkit/_atk/loop/supervisor.py`の`step`は、統括の状態が`running`・`pending`・`starting`・照会不能なら後任を起動しない。
  `completed`以外は停止とみなして交代し、`FAILURE_WINDOW_SECONDS`（3600秒）内に`FAILURE_LIMIT`（3回）止まると、`FAILURE_PAUSE_SECONDS`（1800秒）起動を休んでから再び試す（2026-12-07までは監督を止めていた）。
  Claudeの5時間上限の解除待ちの間もsessionの状態は`running`のままである。
  根拠は`agent-toolkit/agent_toolkit/_agents_server/claude_retry_flow_test.py`の`session.status == "running" and session.usage_limit_resume_at is not None`の確認である。
