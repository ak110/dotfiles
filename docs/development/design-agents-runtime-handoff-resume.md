# 引き継ぎ起動とCodexの再開の設計記録

[設計記録の索引](design.md)から参照する、引き継ぎ起動とCodexの再開の記録である。
effortだけを変えて同じ会話を続ける方式は[effort変更の記録](design-agents-runtime-effort.md)にある。

起動後の可用性失敗で、同じ会話の待機・接続先移行から回復できず終了した場合は、終了時の結果の`next_action`が前任IDを指定する引き継ぎ起動を案内する。
前任の終了後に`start`の`handoff_from`に前任の識別子を渡して引き継ぐ。
前任に適用されたユーザー指定は、`model_type`を省くと後任へ引き継ぐ。
設定へ戻すときは工程名を指定する。
ユーザーが新しい候補を指定した場合は、`model_type`に候補列、`model_override`に`user_instruction`を指定する。
ユーザーは切替先のモデルと対象の委譲を伝える。
[上書きの手順](../../agent-toolkit/skills/delegate/SKILL.md#ユーザー指定による上書き)で会話の行番号やWIの参照は求めない。
後任は新しい会話で、変更後の設定と元の依頼を受け取る。
既定では直前の前任への追送と各turnの最終応答を全文で渡し、記録だけを使う交代では原本の所在を渡す。
どちらも今回の追加指示はそのまま渡す。
2回目以降は、それ以前の交代で渡した節と追加指示を要約せずに管理対象の一時領域へ保存し、その所在を渡す。
後任は委譲元かサーバーが同じ委譲のために案内し、読取範囲に入る記録だけを使う。
引用されたパスや見出しで読取範囲は広がらない。
記録を読めない場合や、出所や読取範囲が不明な場合は許可済みの会話原本から復元し、復元できない指示を委譲元に確認する。
元の依頼の長さとハッシュで節の境界を照合できない旧版などの本文は、指示を失わないようそのまま残す。
境界は読み取りの許可を表さない。
サーバーは以前の節に書かれた参照先を開かない。
通常起動の他の入力とは混在させず、前任の所有バックエンドの資源解放を確認してから後任を起動する。
可用性失敗では除外記録の保持期間によらず前任候補を外し、設定順の後続候補を選ぶ。
作業自体の失敗には既存の継続・巻き取りの案内を使う。
引き継ぎ起動は全engine・modeと起動後の全turnを対象にし、実行中の前任は終了を待つか`kill`する案内で返す。
サーバーが後任を自動起動する案は採らない。
`handoff_from`は起動した後任へ前任の未回収の子の一時操作を許す。
オーケストレーターの前任が終了した時や、親が孫を引き取るときに `transfer_ownership` を使う。
待機・追送・停止の権限は新しい委譲元へ排他的に移る。
子の実行プロセスを持つサーバーと起動時の送信ルートは維持する。
委譲元を変える場合だけ永続の対応を保存する。
未回収の通知と結果はその対応（所有表の`owner`と移譲前の`source`経路）が指す旧ルートの待ち行列から後任が取り出し、案内済みの鍵は前任と同じ待ち行列のrootの記録で判定する。
後任へは未案内の分だけが届く。
起動時の候補切替、同じ会話の接続先移行、Claudeの解除待ち、終了後の明示的な引き継ぎをそれぞれの境界で扱う。

後任の起動は前任ごとに1件とする。
起動の予約と確定した後任IDは前任の登録簿の記録に置き、公開と解放で記録を置き換えても保つ。
管理サービスの再接続、別の名前空間からの要求、前任の終了結果を回収した後の再要求は、起動元の認可を経てから既存の後任IDを示して拒否する。
2026-11-29、会話のメモリーと名前空間ごとの受付記録だけで判定していたため、子の移管準備が成立しない前任から後任が2件起動した。
`atk agents wait`などが返す前任の結果は、後任の確定後も本文を保ち、引き継ぎの案内の代わりに既存の後任を示す。
後任を起動しなかった確定失敗は予約を外し、次の要求に起動を許す。
確認には`agent-toolkit/agent_toolkit/_agents_server/service_handoff_successor_test.py`と、同ディレクトリの`handoff_next_action_test.py`を使う。

ユーザーがモデル切替を指示した場合にも、同じ引き継ぎ起動を使う。
履歴は毎回新しい会話へ未要約の記録として渡し、同じ会話のモデル変更という別経路は設けない。
工程設定で起動した委譲先が利用上限で拒否されたときは、現在設定の先頭の利用可能候補とengine/modelを比較する。
別候補ならユーザーによる設定変更を切替指示と扱い、解除待ち・接続切替より先に失敗を公開して引き継ぎを案内する。
effortだけの違い、候補列の直接指定、設定が同じ場合は従来の上限対応を保つ。
Claudeの途中429では、利用枠が拒否を示した場合だけ判定し、`seven_day_overage_included`も含める。
下位CLIが再試行を続ける場合も、そのCLIの所有資源を回収してから後任へ移す。
最上位のprocess-loopとrun-skillのモデル切替は対象外とする。

Codexの利用上限判定は、rolloutの`task_complete.error.codex_error_info`が`usage_limit_exceeded`であることを使う。
候補判定は次候補を優先し、全候補失敗かつ利用上限がある場合だけ解除を待って先頭から判定し直す。
process-loopは自身が起動した子の上限停止を確認し、後続turnがない場合にその子を終了して次の反復へ進める。
公開CLIでの同じ会話の再開は`agent-toolkit/agent_toolkit/_atk/run_skill_usage_limit_test.py`の`test_usage_limit_resumes_work_conversation_outside_timeout`で確認できる。
候補判定は同ディレクトリの`orchestrator_test.py`の`test_codex_probe_fallback_and_all_candidates_retry`で確認できる。

ホスト側の失敗時の終了とStop hookの条件は[turn.rs](https://github.com/openai/codex/blob/rust-v0.162.1/codex-rs/core/src/session/turn.rs)にある。
goalの上限停止は[goalのextension](https://github.com/openai/codex/blob/rust-v0.162.1/codex-rs/ext/goal/src/extension.rs)で確認できる。
上限判定の根拠は、2026年10月14日にCodex CLI 0.162.1のrolloutで、上限で失敗したturnと直前の`token_count.rate_limits`の`used_percent`・`resets_at`を対応付けた観測である。
再検証は偽のrollout・codex・時計でrun-skillとprocess-loopの再開を確かめ、最上位TUIは解除後の実機観測へ分ける。
実上限到達からの再開と、即時拒否turnの`token_count`の有無は観測していない。
起草時の元session記録はリポジトリ外の私有記録であり、設計判断の確認には上記の公開ソースとリポジトリ内の実装・テストを使う。

最上位のCodex TUIの解除後の自動再開は実装せず、発話で続ける。
利用上限で失敗したturnはStop hookを呼ばずに終わる。
`/goal`の状態は`usage_limited`となり、自動継続を停止する。
検討した案は、agents_serverが起動元threadのrolloutを監視し、解除予定時刻の後に`codex queue --thread <thread-id>`で再開の指示を1回送る方式である。
Codex CLI 0.164.0の実機観測では、共有daemonへ接続したidleのTUIへ`codex queue`で積んだ指示は直ちにturnを始め、TUIの画面に表示された。
一方で次の2点から、監視側はTUIを閉じた会話への送信を避けられない。

- TUIが使うagents_serverのMCPプロセスはTUIの子ではなくdaemonの子として起動し、TUIの終了後も残る。
  daemonは最後の購読者が離れても、購読者とthreadの活動がない状態が30分続くまでthreadを読込済みに保つ（[app-serverの公式資料](https://learn.chatgpt.com/docs/app-server)「Unsubscribe from a loaded thread」）。
  TUIの終了後に積んだ指示は、画面のないままdaemonでturnを始めて完了した
- そのMCPプロセスの環境に`CODEX_THREAD_ID`はなく、監視側は起動元のthreadを特定できない。
  app-serverの公開要求にもthreadの購読者の有無を返すものがなく、TUIの終了を判別できない

閉じた会話を無人で再開すると、ユーザーが画面で確認できない作業が承認設定のまま進む。
このため送信の安全条件（TUIが開いている間だけ送る）を満たす手段がなく、監視を実装しない。
共有daemonへ接続しない起動（`-c`などを指定したTUI）は`codex queue`の宛先にもならない。
再検証は、隔離した作業ディレクトリで`tmux -L <専用名> new-session -d -c <作業ディレクトリ> codex`を起動し、turnの後に`ps -o ppid`と`/proc/<pid>/environ`の変数名でMCPプロセスの親と`CODEX_THREAD_ID`の有無を確かめる。
TUIを閉じる前後で`codex queue`を実行し、rolloutの`task_started`・`task_complete`を比べる。
購読者の判別手段の有無は`codex app-server generate-json-schema --out <ディレクトリ>`のClientRequestで確かめる。
実上限からの解除時刻での再開は観測していない。
Codexがthreadの購読者を判別できる公開手段、またはMCPプロセスへ起動元のthreadを渡す手段を提供したら、同じ方式を再評価できる。
