# 重要経路の一覧とCIでの固定の設計記録

[設計記録の索引](design.md)

dotfilesの重要な利用経路を一覧（`scripts/golden_paths.json`）にまとめ、経路を壊す変更がCIで失敗するようにした判断を記録する。
手順は`agent-basics:lock-golden-paths`に従う。
経路の一覧、持ち主のglob、試験の指定は一覧が正であり、本書へ写さない。

## 置かない検査と機械で確かめない決まり

- 抑制コメントやskipの追加そのものを遮断する検査は置かない。
  迂回防止は`agent-basics:design-standards/SKILL.md`「進行を止める判定の条件」のとおり認可・安全・データ保全・公開契約の保護に限る。
  経路の試験が実行されたかの確認（skip・収集0件・指定の不在を失敗にする）は、検査が働いたことの確認として置いた。
- 一覧に載せる経路の選択（ユーザーへの影響と継続費用で選ぶ）は判断であり、検査にしない。
  載せる・外すときは本書「載せた流れと外した流れ」を更新する。
- process-loopのオーケストレーター（LLM）の判断（選定、並行数、公開の時機、/interveneで伝える内容）は試験の対象にしない。
  コードはオーケストレーターの判断を置き換えない（[判断とコードの分担](design-process-loop.md#判断とコードの分担)）。
  経路の試験は、スーパーバイザー・CLI・レーン・WIの所有などコードの契約に置く。
- 触れない変更で速いままであることは、所要ではなく、重要経路の試験が0件で選ばれないことで判定する（lock-golden-pathsの終了の判定）。
  2026年12月6日のCIの比較（触れない変更のrun 47668303512と一覧の変更のrun 47668303909のpytestのstepの所要）では、経路の試験69件は選定の全体（約4500件）に比べて小さく、共有ランナーでの実行ごとの所要の差がそれを上回り、所要では区別できなかった。
  選定で選ばれた経路の試験の失敗がCIの結果に伝わる連鎖は1つのrunでは観測しておらず、選定・試験の失敗・CIの結果を別のrunと手元の試験で確かめた（`f83316817b`の本書「CIでの配線の確認」）。

## 経路と守りへの反映

2026年12月6日に、process-loop周りの過去1か月の修正294件を数えて決めた（集計は`f83316817b`の本書）。

- スーパーバイザーは状態遷移しか試験がなかったため、公開コマンドからスーパーバイザーの実際のループを通す試験を置いた（外部のagents_serverと`atk agents wait`の子だけを偽物にする）。
- 記録の片付けは起こしの点検ごとに動き、未配達の項目が指す本文を消すと配送が壊れるため、`process-loop-orchestration`の持ち主へ加えた。
- オーケストレーターが読むスキルは作り直しのたびに書き直され（修正25件）、指示するコマンドと実装の食い違いを捕まえる守りがなかったため、`process-loop-orchestrator-instructions`でサブコマンドとオプションの実在を確かめる。
- レーンの統合と回収は修正が最も多いため、公開入口から通す既存の試験を結び付けた。

## 形式検証の判定

- wi-transfer: 当てない（逐次の一覧・表示・削除で、削除の同期の競合はwi-add-syncの検証が扱う）
- process-loop-supervisor: 当てない（`run.lock`でスーパーバイザーは1つで、起動し直しも状態をファイルだけに持つ。経路の試験で届く）
- process-loop-orchestration: 当てる（書き手は1つだが、外部の操作の失敗・待ち・停止要求の組み合わせが多く、12月9日と10日の異常終了と止まり続けは個別の試験が届かない組で起きた）
- process-loop-orchestrator-instructions・process-loop-screen・hook-delivery・update-dotfiles: 当てない（並行する更新や状態遷移を持たないか、逐次の処理である）
- process-loop-selection・wi-add-sync: 当てる（リースとWIの同期の競合）
- agents-delegation: 当てる（委譲の受領、担当のプロセスの終わりと依頼の競合）
- process-loop-lanes: 当てる（並行する統合と回収で作業を失う害が大きく、修正が最も集中し、試験は順序の一部しか届かない）。
  `.claude/skills/lane-allocation-interleavings`が網羅検査を持つ

## 載せた流れと外した流れ

- ユーザーが別環境へWIを移すbatで使う`atk wi list --pull`・`show --all --skip-pull`・`rm --all --skip-pull`を、ユーザーの要望で経路`wi-transfer`として載せた（2026年12月7日）。
- オーケストレーターが質問で止まらないことは、`e7e39665e`で質問できる状態へ戻した意図的な変更であり、載せない。
- update-dotfilesのランチャーからchezmoi・post-applyまでを1本で通す確認は、pytestではなくCIのstep（`scripts/check_update_dotfiles_upgrade.py`）が持つため、経路の試験は公開入口ごとの試験にした。
- process-loop画面の実描画の試験（`browser`の印）は通常のpytestで動かないため、経路の試験はAPIの試験にした。
- オーケストレーターの判断は上記の理由で載せない。
- 本物のClaude・Codex・agyで委譲を動かす試験（`make test-agents-live`）は2026年12月24日に撤去した。
  確かめていた流れ（背景実行の完了後の再開、`explore`の読取とコマンド実行、同じsessionの継続、孫を待つ再開）は日々の委譲が同じ部品で通り、動かなくなれば利用中に分かる。
  手で動かすだけの試験は動かされず、2026年11月30日から失敗したまま気付かれなかった。
  状態の保存先を隔離すると残高不足と利用枠の観測が見えず、Claudeの接続がAPIクレジットになる問題もあった。
  Codexの利用上限後の終わり方だけは、偽のCodexでは本物との食い違いを見つけられないため、擬似APIを使う`codex_usage_limit_integration_test.py`として残した。
  CIのCodexは拒否を観測した版より古く、Windowsにしかないため、接続と利用上限の処理を変えた担当が手元で動かす（`.claude/skills/develop-dotfiles/references/verification.md`「変更範囲の検証の値」）。
