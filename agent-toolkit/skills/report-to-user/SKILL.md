---
name: report-to-user
user-invocable: false
description: >
  進捗・逸脱・改善点をユーザーへ伝える時、完了報告を書く時、ターンを終える・待機する・中止する時、
  利用上限の予告を受けた時に使う。
---

# 作業完了報告とセッションの完了処理

メインが反映・資源回収・公開の到達点を実物で確かめ、現行要求に対する実際の結果と残判断を正確に届けてセッションを安全に終える基準を示す（原則3・7）。

## 資料を読む時機

- 途中経過の書式と30分進捗点検（`source="progress-self-check"`）は`agent-toolkit:report-to-user/references/progress.md`を読む。
  通知仕様は`agent-toolkit:report-to-user/references/progress-reporting.md`を参照する。
- 利用上限の猶予通知・継続と交代の比較・終了判断記録・停止回避策共有・判断根拠引き継ぎは`agent-toolkit:report-to-user/references/transition.md`を読む。
  判断JSONは`agent-toolkit:report-to-user/references/termination-evidence.md`、自動再開対象は`agent-toolkit:report-to-user/references/usage-limit.md`を参照する。
- 完了到達水準・常時稼働サーバー反映・検証記録引き渡し・報告用UWIの書式と保存は`agent-toolkit:report-to-user/references/evidence-and-uwi.md`を読む。
  書式見本は`agent-toolkit:report-to-user/references/report-formats.md`、振り返り報告は`agent-toolkit:review-session/references/report.md`を参照する。

## 適用の判定

実装・計画・WI投入等の成果物を確定したメインの完了時（交代後の引き継ぎおよび常駐オーケストレーターを含む）に適用する。
成果物確定を伴わない単発調査回答・確認質問・途中/待機報告・委譲先返却には適用せず、反映や終了操作ができない環境では確認済み証拠と未実施操作コマンドを区別して渡す。

## 工程

未回収資源の放置や未検収での完了誤認を防ぐため、入力が揃った手順から進める（中断再開時は最初の未完了工程から続ける）。

1. **常時稼働サーバーへの反映**: 開発機常駐サーバーがある対象では`agent-toolkit:report-to-user/references/evidence-and-uwi.md`「常時稼働サーバーへの反映」を実施する。
2. **作業用資源の回収**: `agent-toolkit:run-commands`に従い自分と委譲先の作業領域・worktree・プロセスを回収する。
   `process-wi`登録済みレーンや他セッション使用中資源は保護して理由を記録し、通常終了時は`atk agents-exit-session`に任せ、未push commit等の要否は担当が判定して削除可否をユーザー判断へ転嫁しない。
3. **継続方針の保存**: 未保存の確定要件・採用済み継続方針を規範へ保存またはAWI投入する（「目的との一致と方針の保持」）。
4. **合意範囲の公開**: 協調モードで公開範囲がcommit先へ及ぶ場合は`agent-toolkit:publish-changes`で公開を終える。
5. **要求確認と協調モード本文確定**: `agent-toolkit:work-contract/SKILL.md`「工程境界での要求と成果の確認」で原要求と成果・検証証拠（是正時は`agent-basics:bugfix/references/prevention-and-ci.md`の根拠）を見比べる。
   続けて「完了報告前の次の一手と改善点の回収」を済ませ、「作業完了報告のフォーマット」で本文を組む。
6. **自律モードの報告用UWI保存**: 自律モードでは`agent-toolkit:report-to-user/references/evidence-and-uwi.md`に従い1実行1件の報告用UWIを保存・検収する。
   `atk run-skill`では`accepted_scopes`先頭の`--source run-skill --scope "<スキル名とモード>"`と`run_skill_run_id`を保持し、起動元指定リポジトリへ保存する。
7. **送達とセッション終了**: 協調モードは確定本文、自律モードは報告用UWIファイル名を`agent-toolkit:confirm-with-user`の手段で1回送達する。
   - Claude Codeで後続ツール呼出がある場合は`send_to_user`（`kind: "completion"`）で表示成功を確認する。
     協調モードの`add-awi-by-user`・`implement`・`process-user-comments`でユーザー待ちがなければ別ツール呼出で`atk agents-exit-session --after-completion`を実行する。
     未処理是正停止時は処置後に本文再送なしで終了だけ再実行する。
   - 完了報告がターンの最終テキスト応答になる場合だけ末尾に`以上で、このセッションの作業は全て終わった。`を置く。
     待機・中止・技術的不成立は「終了方法の分岐」で記録し、送達後に新問題が判明した場合は処置・再検証して判断や操作を変える訂正だけを届ける。

## 利用上限の猶予通知を受けたときの続行と再開

上限通知を理由に範囲を勝手に縮小したり未検証成果を急いで公開したりする実害を防ぐため、本来の工程と検証を保って進める。
打ち切り時は再開位置を残し、解除後は現物確認のうえ最初の未完了工程から再開する（詳細は`agent-toolkit:report-to-user/references/transition.md`「利用上限の猶予通知を受けたときの続行と再開」）。

## 継続・交代・待機の判定

二重書込と作業消失を防ぐため、予告なしの自己申告交代は行わない。
信頼できる上限予告で交代が有利な`agents_server`委譲先だけ前任終了と書込解放を確認して`handoff_from`で交代する（状況別表は`agent-toolkit:report-to-user/references/transition.md`「継続・交代・待機の判定」）。

## 終了方法の分岐

完成以外の終了（中止`cancel`・置換`replace`・開始`start`・再開`resume`・待機`wait`・失敗`call_id`の`blocked`）は、`atk run-script termination-evidence -- --decision-file <絶対パス>`で根拠を記録する。
詳細は`agent-toolkit:report-to-user/references/transition.md`「終了方法の分岐」を参照する。

## 作業中の改善点の報告

品質・結果・ユーザー判断・費用に寄与する改善点を選び、`agent-toolkit:atk-mode`の先送り条件に当たらず編集認可がある対象は同じ会話で処置・検収して不要なAWI乱立を防ぐ。
`process-wi`・`process-loop`のメインと配下担当の発見だけは即時通知後に`atk run-script improvement-intake`（`capture`・`list`・`decide`・`record-event`、秘匿値と会話全文は除外）で受付IDと処置結果・正式WIを対応付ける。
その他のメインの本題外発見は`review-session batch`へ委ねる。

## 完了報告前の次の一手と改善点の回収

報告で作業を止めないよう認可内の次の一手は報告前に実施・再検証し、後続分はAWI化、ユーザー判断・操作は質問かUWIへ記録する。
途中報告で`予定`とした改善点は`済 <WI名>`または`不要`へ確定して作業記録を更新する。

### 振り返り候補

完了・中止・置換・技術的不成立の報告末尾（自律モードは報告用UWIではなく最終応答）に、該当時だけ`agent-toolkit:review-session/references/reflection-candidates.md`「振り返り候補」の書式で残す。

## 逸脱の報告

初回チェック・レビュー指摘（`agent-basics:bugfix`参照）を除く逸脱は、報告前に`agent-basics:bugfix`の7つの問いと`agent-basics:bugfix/references/prevention-and-ci.md`の既存対策確認を適用する。
既存の作業記録かWIへ1回残し、調査結果と実施処置・残影響を分けて報告する。

## 目的との一致と方針の保持

`agent-toolkit:work-contract`で原要求との一致を確かめる。
継続方針候補は`agent-toolkit:interpret-user-input/references/resolve-user-input.md`「方針の候補の取り込み」で抽出する。
保存先は`agent-toolkit:draft-wi/references/awi-specification.md`「継続的な方針の保存」で決める。

## 割り込み・継続と確認への振り分け

割り込みは`agent-toolkit:interpret-user-input/references/resolve-user-input.md`「割り込み・訂正・中止」で扱い、API一時エラー後の継続合図では要件や認可を変えず既存状態から再開する。
委譲先返却の確認要否は`agent-toolkit:confirm-with-user`で技術判断を自ら確定してから判定する。

## ユーザー向け発話ルール

冒頭に主題・結果・問い・現在判断を置いて未達や根拠を省かず、「ユーザー確認」（判断依頼）と「ユーザーへの報告」（確定事実の伝達）・「ユーザーからの報告」を区別する。
再提示時は前回差分を明示し、稼働確認には各主体の稼働状態・最終応答時刻・未応答有無を先頭で示し、逐語引用・コード断片以外は地の文で書く。

## 進捗報告

途中報告の全体書式と`済`・`修正`区分は`agent-toolkit:report-to-user/references/progress.md`「進捗報告」に従い、すべての報告で`予定`と`不要`は次の書式と区分に従う。

- `予定 <区分> <再開条件>`: 登録の前提待ち。
  区分は`判断待ち`・`認可待ち`・`入力待ち`・`書込競合`。
- `不要 <区分> <理由>`: 独立した再発防止策の登録なし。
  `処置済み`は同じ作業で処置を終えた改善点に使い、処置のcommitかWI名を添える。
  他の区分と条件は`agent-basics:bugfix/references/prevention-and-ci.md`「再発防止を採用しない場合」に従い、`被覆`には既存WI名を添える。
  理由には、作り込み側の候補・見逃し側の候補・防げる損失と継続費用の比較結論の3項目を必ず書く。

## 進捗点検

30分進捗点検通知を受けたときの3手順（目的再確認・時計観測と成果比較・進め方見直し）と記録基準は、`agent-toolkit:report-to-user/references/progress.md`「進捗点検」を読んで適用する。

## 作業完了報告のフォーマット

`## 作業完了報告`の下へ1回で集約し、冒頭で依頼目的への結論と未達範囲が一読で分かる文を置く。
該当欄だけ（`### 成果`・`### 検証結果`・`### 判断・外部待ち`・`### 自ら確定した判断`・`### 投入したWI`・`### 振り返り候補`）を見本（`agent-toolkit:report-to-user/references/report-formats.md`）に沿って並べる。
`### 投入したWI`は報告直前に`atk wi show <ファイル名>... --summary-only --target-repo=<絶対パス> --skip-pull`で未終了項目のH1と別リポジトリ時の`(target_repo=...)`を確かめる。
`### 自ら確定した判断`は承認待ちではなく異論が出やすい重要技術判断（範囲決定・未修正文書不一致・外部結果を変える解釈等）の事後開示とする。

## 検証結果と実行記録

検証済み・未検証・判定不能の3値と実際の`run_id`・終了コード・保存出力や手動観測の読者到達可能な所在を対応付けて記す（詳細は`agent-toolkit:report-to-user/references/evidence-and-uwi.md`「検証結果と実行記録」）。

## 報告用UWIのフォーマット

`--question-type=post-approval`かつ`# 報告: <作業の名前>の結果（<実行日>、<対象リポジトリ名>）`で保存し、結論先行の冒頭と`<項目名>:`段落で構成する。
詳細は`agent-toolkit:report-to-user/references/evidence-and-uwi.md`「報告用UWIのフォーマット」を参照する。

## 報告用UWIの確認と保存

原要求との一致確認・冒頭と全文の自己完結確認・`atk wi add`/`atk wi edit`またはスレッド返信での保存検収は、`agent-toolkit:report-to-user/references/evidence-and-uwi.md`「報告用UWIの確認と保存」に従う。
