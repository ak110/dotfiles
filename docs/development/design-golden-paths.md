# 主要な流れの一覧とCIでの固定の設計記録

[設計記録の索引](design.md)

ユーザーが常に動くことを期待するdotfilesの重要な流れを一覧（`scripts/golden_paths.json`）にまとめ、その流れを壊す変更がCIで失敗するようにした判断を記録する。
手順は`agent-basics:lock-golden-paths`に従う。
載せる流れ、持ち主のglob、試験の指定は一覧が正である。

## 置かないチェックと機械で確かめない決まり

- 抑制コメントやスキップの追加そのものを遮断するチェックは置かない。
  迂回防止は`agent-basics:design-standards/SKILL.md`「進行を止める判定の条件」のとおり認可・安全・データ保全・公開契約の保護に限る。
  流れの試験が実行されたかの確認（`scripts/golden_paths.py`がスキップを、`golden_paths_invariant_test.py`が指定の不在を失敗にする）は、試験が働いたことの確認として置いた。
- 一覧に載せる流れの選択（ユーザーへの影響と継続費用で選ぶ）は判断であり、機械のチェックにしない。
  載せる・外すときは本書「載せた流れと外した流れ」を更新する。
- process-loopのオーケストレーター（LLM）の判断（選定、並行数、公開の時機、/interveneで伝える内容）は試験の対象にしない。
  コードはオーケストレーターの判断を置き換えない（[判断とコードの分担](design-process-loop.md#判断とコードの分担)）。
  流れの試験は、スーパーバイザー・CLI・レーン・WIの所有などコードの契約に置く。
- 変更に当たる流れの試験だけを選ぶ仕組みは、CIに置かない。
  作業ブランチのCIには影響する試験を選ぶ仕組みがあったが、バージョンや設定の変更でほぼ毎回全件に戻っていたため、2026年12月25日に撤去した（`20261225-104618-652.md`）。
  レーンの候補では、変更内容によって画面試験などを省く（[CIの設計](design-release.md)）。

## 載せる流れと守りへの反映

2026年12月6日に、process-loop周りの過去1か月の修正294件を数えて決めた（集計は`f83316817b`の本書）。

- スーパーバイザーは状態遷移しか試験がなかったため、公開コマンドからスーパーバイザーの実際のループを通す試験を置いた（外部のagents_serverと`atk agents wait`の子だけを偽物にする）。
- 記録の片付けは起こしの点検ごとに動き、未配達の項目が指す本文を消すと届けられなくなるため、`process-loop-orchestration`の持ち主へ加えた。
- オーケストレーターが読むスキルは作り直しのたびに書き直され（修正25件）、指示するコマンドと実装の食い違いを捕まえる守りがなかったため、`process-loop-orchestrator-instructions`でサブコマンドとオプションの実在を確かめる。
- レーンの取り込みと回収は修正が最も多いため、公開コマンドから通す既存の試験を結び付けた。

## 偽物に替えた処理を壊す確認

2026年12月24日に、`process-loop-lanes`を除く10の流れで、本物の処理を2か所以上ずつ（うち1か所は、試験が偽物に替えている処理か、そこへ渡す引数）壊し、流れの試験が落ちるかを確かめた。
最初は、壊した24か所のうち15か所で流れの試験が落ちず、うち6か所は広い範囲の試験でも落ちなかった。
変更の後は、`run_after_post-apply.sh.tmpl`が渡す引数の1か所を除き、流れの試験が落ちる。
壊した所と落ちた試験の対応は`20261224-142713-084.md`の`## 処理結果`にある。

- process-loopは、オーケストレーターの起動から、担当の終了の案内、伝言、停止までを、モデルのCLIを替え、伝言と状態の確認の間隔を短くした実プロセスで通す試験を1本置いた（`process_loop_real_test.py`）。
  偽の担当・待機・記録を使う速い試験は、状態の組み合わせを確かめるために残した。
  伝言を担当のDBの1行で扱う変更（`a0d06bdaf4`）と合わせた後は、照会先のオーケストレーターを取り違えてもこの試験は落ちない。
  これは`runner_operations_test.py`の`test_supervisor_reads_the_ended_orchestrator_then_wakes_it`が見つけるので、減らさずに流れへ結び付けた。
  確認の間隔を短くしたので、担当の正常な終了だけですぐに起こす不具合もこの試験では落ちない（`supervisor_batching_test.py`が見つける）。
- 画面の記録の読み取りは、SSHの代わりに手元のプロセスで動かした実際の常駐ヘルパーを通す。
- 別環境への移送は、実際のGitのリポジトリと送り先を使う。
- `update-dotfiles`がchezmoiへ渡す引数は、本物のchezmoiに`--help`を付けて解釈させる。
  CIで更新を確かめるスクリプト（`scripts/check_update_dotfiles_upgrade.py`）は旧バージョンの更新スクリプトを動かすので、`init`の引数を壊したバージョンでもCI全体が成功した（run 51533261705）。
- `run_after_post-apply.sh.tmpl`が渡す引数は、その更新の確認が守る。
  壊したバージョンでは`test-linux`が失敗した（run 51533424835）。

### レーンの作り替え後の確認（2026年12月28日）

`process-loop-lanes`では、作成と回収の試験は取り込み済みの記録を、提出はレビューの返却を、公開前の確認は追跡ブランチを用意する。
列はGitに渡す送信先を手元のリポジトリに替え、検証に小さなコマンドを使う。
公開とブランチの削除では手元の送信先を対象のリポジトリと認識させ、プッシュの引数か作業場所を試験から確かめる。
リリースの取り込みは実際のGitを通し、検証の時間制限の試験はファイルの選定と起動を置き換える。

次の変更を1つずつ加え、一覧の試験の失敗と、戻した後の合格を確かめた。
後半の2件は担当の起動を変えた後の`agents-delegation`の再確認である。

| 壊した処理 | 落ちた試験と観測 |
| --- | --- |
| `lane_merge_queue.py`で送信先を替えるGit呼び出しに候補の代わりに基点を渡す | `test_batch_lands_together_and_adopts_every_wi`が2本とも統合先に入っていないと報告した |
| `lane_publish.py`で検証記録の確認を省く | 一覧へ加えた`test_publication_requires_passed_verification_of_the_candidate`で不合格や別の候補など5通りの送信が通った |
| `runner_wait.py`で受け取った結果を消費済みにしない | `test_start_followup_wait_and_stop`が前の結果も受け取った |
| `steward.py`で担当のプロセスに別のIDを渡す | `test_real_steward_and_runner_answer_a_request`が応答を待って時間切れになった |

`test_partial_and_returned_wis_are_recorded_and_published[merge]`は、途中成果と差し戻しの記録が指す先端の確認を`test_mixed_treatments_are_integrated_twice_and_published`に移して削った。
レーンの変更が既に統合先に入っている場合は取り込みを省くので、その場合の試験を残した。

## 形式検証の判定

- wi-transfer: 当てない（逐次の一覧・表示・削除で、削除の同期の競合はwi-add-syncの検証が扱う）
- process-loop-supervisor: 当てない（`run.lock`でスーパーバイザーは1つで、起動し直しも状態をファイルだけに持つ。流れの試験で届く）
- process-loop-orchestration: 当てる（書き手は1つだが、外部の操作の失敗・待ち・停止要求の組み合わせが多く、12月9日と10日の異常終了と止まり続けは個別の試験が届かない組で起きた）
- process-loop-orchestrator-instructions・process-loop-screen・hook-delivery・update-dotfiles: 当てない（並行する更新や状態遷移を持たないか、逐次の処理である）
- tool-result-redaction・serve-passkey・wi-mail: 当てない（一覧の取得失敗、ログイン状態による許可と拒否、返信の反映と日次通知の重複を結合試験で直接確かめる）
- dialogue-completion-exit: 当てない（1つの会話の中の逐次の処理で、終了の途中に入力が届く順序は`session_exit.test.ts`が1つずつ確かめる）
- process-loop-selection・wi-add-sync: 当てる（所有とWIの同期の競合）
- agents-delegation: 当てる（委譲の受領、担当のプロセスの終わりと依頼の競合）
- process-loop-lanes: 当てる（並行する取り込みと回収で作業を失う害が大きく、修正が最も集中し、試験は順序の一部しか届かない）。
  `.claude/skills/lane-allocation-interleavings`が総当たり試験を持つ

## 載せた流れと外した流れ

- 会話への秘匿値の混入と未認証の操作を防ぐため、ツール結果の置換とパスキー認証を載せた。
  返事や完了記録を失うと処理を再開できないため、メール返信・日次通知を載せ、WIの同期に自動退避と復元を含めた。

- ユーザーが別環境へWIを移すbatで使う`atk wi list --pull`・`show --all --skip-pull`・`rm --all --skip-pull`を、ユーザーの要望で流れ`wi-transfer`として載せた（2026年12月7日）。
- 対話の完了報告から自動の終了までを、流れ`dialogue-completion-exit`として載せた（2026年12月25日）。
  終了の手順とチェックが別の改稿で欠け、報告も終了もされなくなったためである。
  画面側のフックの試験（`claude plugin test`）はCIで動かないため、流れの試験は、表示の後の要求、Stopの承認、終了の実行を実際のコードのままNodeとPythonで通す。
- オーケストレーターが質問で止まらないことは、`e7e39665e`で質問できる状態へ戻した意図的な変更であり、載せない。
- update-dotfilesのランチャーからchezmoi・post-applyまでを1本で通す確認は、pytestではなくCIのステップ（`scripts/check_update_dotfiles_upgrade.py`）が持つため、流れの試験は公開コマンドごとの試験にした。
- process-loop画面の実描画の試験（`browser`の印）は通常のpytestで動かないため、流れの試験はAPIの試験にした。
- オーケストレーターの判断は上記の理由で載せない。
- 本物のClaude・Codex・agyで委譲を動かす試験（`make test-agents-live`）は2026年12月24日に撤去した。
  確かめていた流れ（背景実行の完了後の再開、`explore`の読取とコマンド実行、同じセッションの継続、孫を待つ再開）は日々の委譲が同じ処理を通り、動かなくなれば利用中に分かる。
  手で動かすだけの試験は動かされず、2026年11月30日から失敗したまま気付かれなかった。
  状態の保存先を隔離すると残高不足と利用枠の観測が見えず、Claudeの接続がAPIクレジットになる問題もあった。
  Codexの利用上限後の終わり方だけは、偽のCodexでは本物との食い違いを見つけられないため、擬似APIを使う`codex_usage_limit_integration_test.py`として残した。
  CIのCodexは拒否を観測したバージョンより古く、Windowsにしかないため、接続と利用上限の処理を変えた担当が手元で動かす（`.claude/skills/develop-dotfiles/references/verification.md`「変更範囲の検証の値」）。
