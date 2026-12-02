# Codexセッションの終了の設計記録

[設計記録の索引](design.md)

## Codexのprocess-loopセッションの終了

撤去前の起動目的は初回・再開、manifestの有無によらず、統括セッション自身が担当するprocess-wi all-reposの工程の完遂を示していた。
当時の目的文は、正当な先送りを結果へ記録した終了を完遂に含め、統括の終了後に常駐が行う検収を含まないことを短く併記していた。
この併記は、目的文の字義で達成を判定した`/goal`の評価（2026年11月に統括から撤去）に備えて加えた。
スキル全体の完遂だけを示した目的文では、評価が常駐の検収や先送りした項目まで統括の未達と解釈し、正当な先送りで終える回の終了を繰り返し拒否した（2026年11月6日の観測）。
成功・正当な未完了終了・回復可能な残工程の判断はall-repos「結果と終了」が所有し、目的文へ恒久的な終了細則を再掲しない。
目的文にmanifestや終了手順を連結する案は、反復評価の対象と更新箇所を増やすため採らない。

上限による失敗の後に新turnが無い場合だけ、その所有する子へ終了を要求し、正常終了として次の反復へ進む。
新turnがあれば子を保持する。
撤去前の経緯として、親の`process_loop_session.py`は子の終了後に`lane.cleanup_session`で回収を試み、未統合・dirty・稼働中・確認不能などのレーンの所有登録と成果を保持していた（現在の親は回収も再開の判定もしない）。
現行の統括の中断と再開は[process-loop「中断と再開」](../../agent-toolkit/skills/process-loop/SKILL.md)に従う。
所有登録は選定原本から写したレーンのWI集合と統合状態、rebase後の対応表と検証記録も持つため、managed-tempにある選定原本が失効した後の再開と回収も同じ所有登録から判定する。
再開する工程は選定結果の再開位置、引き継ぎ記録、commit履歴、レビュー指摘管理表から決める。
その後、[中断レーンの再開](../../agent-toolkit/skills/process-wi/references/process-wi-lane-integration.md)と`agent-toolkit:process-wi/references/process-wi-execution.md`「再開」に従って、新しいレーン担当へ計画があれば必要な計画と、既存worktree・branch・現在HEADを渡す。
資源を再利用するときは旧所有主体の終了を確認し、`atk lane create`の`--reuse-record <record_path>`へ所有登録のパスを渡して新しい所有sessionへ移す。
この再開は保存した状態からの復元であり、親は中断した会話履歴を新しい会話へ複製しない。
対応する計画や所有を一意に確定できない場合は、既存の再開手順が続行できない理由を返す。
撤去前は`usage_limited`のgoalの再開確認で無人の子が停止するため、`codex resume`で同じ対話会話を起動する案を採用しなかった。
現行は予約した会話IDを指定して`codex resume`または`claude --resume`で再開する。
共有daemonへの`codex queue`を使う案も、effortを指定する`-c`付きの起動がdaemonの対象外であるため採らない。
最上位TUIの自動再開とは適用範囲を分ける。
