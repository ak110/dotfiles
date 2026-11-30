# 終了工程の証拠の設計記録

[設計記録の索引](design.md)

## 終了工程の証拠

終了工程では、元要求・成果・未回収対象・本人へ届ける結果をメインが照合する。
完了報告の手順書を全文取得した事実は、その工程の完遂や送達を証明しない。
このため、全文取得のdigest・圧縮後の読込状態・読まないための省略資格と、Stopでの読込・計画保存の案内は持たない。
規範の読込時機は`agent-toolkit:atk-mode/playbooks/report-completion.md`、計画保存の契機は`agent-toolkit:atk-mode/references/plan-storage.md`が定める。

`termination_evidence`は成果作業の対象、本人の中止・置換、待機、実際の失敗と公開範囲の判断を保持する。
private-notesとGitリポジトリ外の書き込みは成果作業の編集へ含めない。
managed-tempでは、作業ツリーのルートとGitの共通ディレクトリの両方が領域内にある独立した複製の編集も除く。
共通ディレクトリが領域外のlinked worktreeと、一時領域からの公開操作は従来どおり扱う。
待機は作業が起動した委譲先とその所有・生存を確かめ、実際の失敗は同じ作業の呼び出しに対応付ける。
原入力は機械通知と区別し、未完了の呼び出しの応答も元の作業へ対応付ける。
送達前の`outstanding_before_completion`は実未回収成果を確認し、常駐の終了・報告保存、無進捗の診断は次節の実装に残す。

## 自動起動セッションの続行の判定

2026年11月、process-loopの統括と`atk run-skill`が起動するセッションの起動からホストの`/goal`を外し、完了までの続行をagent-toolkitのStop hookへ移した。
ユーザーは、`/goal`の働きは「Stopの時点で判定して未達なら続行する」ことだけであり、ホストごとに挙動が違うためhook側へ吸収するよう求めた。
未達の判定には、観測できる証拠による機械判定を選んだ（2026年11月15日の確認回答）。
`/goal`の評価は中身を調整できないLLM判定で、次の問題を起こしていた。

- 目的文の字義解釈による正当な終了の拒否（2026年10月30〜31日、11月5日、11月6日。[design-cli-run-skill.md](design-cli-run-skill.md)、[design-process-loop-termination.md](design-process-loop-termination.md)）
- バックグラウンドタスクの通知待ちを未完了と読む継続の反復（2026年9月30日に5回。[design-hooks-stop-notices.md](design-hooks-stop-notices.md)「未配送通知」）
- 権限拒否で進めない状態での評価と無進捗ターンの往復（2026年9月17日。`busy_loop_guard.py`の導入理由）

統括の`/goal`は`7d0179d1d`（2026年8月5日）で入り、ユーザーが利用を要件として指定した記録は見つからなかった。

process-loopの統括は巡回の手順に従い、作業中のターンを終了できる。
Stopでは次の起動形の報告保存を確認する。

- `atk run-skill`の最上位: `agent-toolkit/agent_toolkit/_hooks/run_skill_report_gate.py`が、その実行の報告用UWIの保存を確認できない場合に警告する。
  保存の判定には、起動元の検収と同じ`agent-toolkit/agent_toolkit/_atk/wi/add_reports.py`の`has_synced_run_report`を使う。
  前提不足で未完了のまま終える実行も報告を保存するので、同じ判定を使う。
  週次の画面巡回で証拠を引き渡せない回は報告を保存しない。
  最終応答でその失敗を明示した場合は未保存を警告せず、結果UWIが無い回の失敗判定と再試行は起動元に任せる。

対象は環境印（`AGENT_TOOLKIT_RUN_SKILL_ID`）で識別した最上位に限り、委譲先と人が使う対話セッションには働かない。
機械判定が見るのは終了工程の実行と報告の保存であり、作業内容の未達は見ない。
巡回の作業内容の未達は統括が終了前に対象別に検収し、run-skillでの報告の保存は起動元が確認する。
`/goal`の評価が早すぎる終了を防いだ件数の記録は無い。

非対話の`claude -p`はバックグラウンドタスクの完了通知で同じ会話が再開する（`audit-records-hooks-lifecycle.md`の2026年10月10日の実機観測）。
非同期処理または未回収の結果が残る間は`is_pending_async_work`で判定を保留し、再開後のStopで改めて確認する。
Codexの最上位には背景の完了通知で会話が再開する待機が無く、結果は同じターンの中で回収する規範である（`agent-toolkit:atk-mode/playbooks/delegation-waiting.md`「待機区間の構成」）。

以前のStopは証拠が足りない場合にターンの続行を求めた。
現在は未確認の報告、未完了の終了工程、無進捗を警告し、それらを理由にターンを続行したり常駐を終了したりしない。
通常の対象別検収を終えていない場合、次の統括は保存済みの結果と残工程から再開する。

終了要求を送るのは、統括の会話IDを確定でき、hook入力の会話IDと一致する場合に限る（`agent_toolkit/_common/process_loop_session.py`の`is_identified_process_loop_session`）。
終了工程は祖先をたどって最初の対話CLIを止め、非対話の`codex exec`や`agy -p`は停止対象から外して、さらに上の祖先を調べる。
このため、環境印だけで判定すると、統括が入れ子で起動した非対話CLIのhookから外側の統括へSIGTERMが届きうる（2026年11月19日の独立検証で、環境印があり会話IDが無い起動では任意の会話IDのCodex入力が遮断されることを確認）。
会話IDを起動前に決められない新規起動のCodex・agyとpicker再開は、起動ごとに`AGENT_TOOLKIT_PROCESS_LOOP_SESSION_CLAIM`へ新しい値を渡し、最初の委譲先でないSessionStartの会話IDをセッション状態へ確保する。
統括のSessionStartは入れ子のCLIの起動より先に発火するため、後から始まった会話のSessionStartは確保済みの値を変えない。
確保済みの統括と別の会話には終了工程の警告を出さない。
未終了のバックグラウンドタスクが残る場合は`autonomous_exit`が終了要求を取り下げ、完了通知で再開した後のStopで改めて判定する。

人が手動で`/goal`を設定したセッションは想定しない（2026年11月15日のユーザーの確認回答「撤去する」）。
直近30日のClaude Codeのセッション記録では、`/goal`の入力109回のうち107回が統括の自動起動、残る2回が検証用で、人が作業のために使った記録は無かった。
撤去後に手動で`/goal`を設定した際、省略記号だけの応答から目標評価が完了を読み取れず、終了を拒否することがあった（`/goal`の解除で止まる）。
ユーザーはこの結果を承知している。
変更の反映前に`/goal`付きで始まった統括とrun-skillの会話は、利用上限の解除後などに目標を保ったまま再開する。
このため、担当工程完了の終了応答を完了の1文にする扱いと、最終ターン終了前に定期再確認taskを回収する手順は、統括とrun-skillのセッションを条件にして残す（[design-hooks-periodic-recheck.md](design-hooks-periodic-recheck.md)）。
ホストが挿入した本文や環境変数を見分ける処理は残す。
撤去の記録は削除前の撤去台帳`docs/development/removed-mechanisms-workflows.md`にある。

却下した案は2つある。
hookから軽量モデルを呼んで目的の達成を評価する案は、Stopごとの費用と待ち時間、評価文の調整が残り、字義解釈による誤拒否を自前で再現するため採らない（ユーザーが確認回答で機械判定を選択）。
Claudeだけ`/goal`を残してCodexにだけ判定を足す案は、ホスト間の差と二重の仕組みが残るため採らない。
