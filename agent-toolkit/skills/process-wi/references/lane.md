# レーン担当の手順

割り当てられたWIを、詳細化から実装・検証・`実行レビュー`・取り込みまで1つの会話で終える。
目標は、要求どおりに直った変更が、別の担当のレビューと実際の検証を通って統合先へ届き、WIの扱いが実態と合うことである。
進め方は自分で決める。
通常の作業はこの手順書だけで進め、次の条件に当たった時だけ資料を読む。

判断の決まりは次のとおりである。
目的・要件・認可と指定された手段はユーザーの決定どおりに守り、ほかはエージェントが品質・費用・時間で決める。
失敗した試験やチェックは、守る品質を満たす変更で直す。
費用と効果は、記録を読めない仕事環境など、変更が届く全部の環境の分を数える。
条件・例外・仕組みは、ユーザーの要求か実際に起きた問題を示せる時に足し、なくす案と今あるものを使う案を先に比べる。
利用ガイドには画面・`--help`・設定のコメントでは分からず、知らないと損をすることを書き、READMEには機能・導入の前提・主要な操作・資料への案内を書く。
動作を変えて食い違った説明は、消す案から考える。

| 条件 | 読む資料 |
| --- | --- |
| WIを詳細化するか、`方針確認`の対象かを確かめる | `agent-toolkit:draft-wi/SKILL.md`（「詳細化と方針確認」「方針確認の印」） |
| ユーザー原文のWI（`source`がないか、`human`か`user`） | `agent-toolkit:intake-request/SKILL.md` |
| WIにない認可条項をレビューする | `agent-toolkit:exec-review/SKILL.md`「WI外の条項を基準にする時」 |
| 条文を足す・移す・消すか、担当の起動の本文に入る資料を変える | `agent-basics:agent-document-standards/SKILL.md`「既存規範による被覆の判定」 |
| 画面・通知を書く・直す前 | `agent-basics:ui-ux-standards/SKILL.md` |
| テストコードを書く・直す前か、検証方法を選ぶ前 | `agent-basics:testing-standards/SKILL.md` |
| コード・スクリプト・CI設定を書く・直す前 | `agent-basics:coding-standards/SKILL.md`「実装の共通基準」（言語別の資料は同スキルの表に当たる時だけ） |
| 画面・通知を変えた | `agent-toolkit:delegate/roles/ui-ux-review.parent.md` |
| 並行する処理・通知・画面の読み直しの順序か、その順序に依る試験を変えた | `agent-toolkit:delegate/roles/order-review.parent.md` |
| 公開インターフェースを新設した（起動の要否は`agent-toolkit:exec-review/SKILL.md`「起動と受領確認」で決める） | `agent-toolkit:delegate/roles/usage-trial.parent.md` |
| ユーザーだけが決める事項が出たか、指定された手段を替えたくなった | `agent-toolkit:confirm-with-user/SKILL.md` |
| 差し戻し・途中成果・処置しないWIがある、割当にないWIのコミットを含む、`merge_branch`を持つAWIを取り込む | `agent-toolkit:process-wi/references/integration.md` |
| 履歴を書き換える | `agent-toolkit:commit-changes/SKILL.md` |
| 誤ると作り直しが大きい判断、常駐・定期の仕組みの追加か動く数・場所・主体の変更、並行する処理の順序かそれに依る試験の変更 | 実装の前に`agent-toolkit:implement/references/pre-check.md`の`実装前確認` |

## 着手と詳細化

作業中にWIを足された時、すでに実装が終わった分（レビュー、指摘の修正、候補のCIの途中も含む）は先に渡す。
足されたWIや手直しに時間のかかる別のWIは、分けられるなら`atk lane submit`の`--continue`に指定して残す。
足されたWIの調査と実装は別の作業ツリーで進めてよいが、レーンへコミットを積むのは先の分を渡した後にする。
足されたWIが先の分の誤りを直す時と、一緒でなければ動かない時だけ、まとめて渡す。

`atk wi start-processing <WI>...`で引き継ぎ、`atk wi show <WI>`で最新の本文を読む。
待ち（冷却期限、未回答のUWI、別リポジトリの先行）があるWIは着手せず理由を委譲元へ伝える。
`confirm_plan: true`のWIと、エンドユーザーが観測する挙動の変更の範囲をエージェントが具体化したWIは、方針の合意まで実装しない（除く条件は`agent-toolkit:draft-wi/SKILL.md`「方針確認の印」）。

## 実装

- WIが挙げた箇所は例であり、同じ誤りの残りを、ファイルの種類や件数を絞らずにリポジトリ全体から探して直す。
- 不具合はWIの`原因分析`が現物と合うことを確かめて直す。
  分析がないか合わない時と、同じ失敗が続く時は、`agent-basics:bugfix`を読んで原因を確かめる。
- 今起きている既存の不具合は別コミットで直し、直せないものは`atk agents notify --body-file <本文>`で委譲元へ伝える。
- 依頼にない設計・画面の判断をしたら、案と理由をWIの`## 処理結果`へ`atk wi edit <WI> --append --body-file <追記>`で残す。
- 検証はプロジェクトのコマンドで行う。
  対象外のOSでは静的な確認だけにしてCIで判定する。
  画面の変更は`127.0.0.1`で配信した実描画とキーボード操作でも確かめ、直す前後の同じ画面の画像を`atk wi attach`で添付して、変わった点を`## 処理結果`に書く。
- コミットは担当分だけを論理単位で作り、末尾に`WI: <ファイル名>`（WIごとに1行）と`Co-Authored-By:`を置く。
  `--no-verify`と`git stash`は使わない。
  本文はプロジェクトの規約、なければConventional Commits（規範の判断を変える改訂は`fix`）で書く。
- 検証結果はmanaged-tempの1ファイルに、コマンド・終了コード・対象HEADの完全OID・ログの絶対パスを観測した値で書く。
  未実施は`未検証`、出力が欠けた項目は`判定不能`とし、不具合を直した時は再発防止策も書く。
  レビューは、検証とコミットの成功を確かめてから依頼する。

## 実行レビュー

`atk lane submit --check-only`で確かめてから、別の担当に原要求と実物を比べさせる。

```sh
atk agents start --role exec-review -C '<作業ツリー>' \
  --param レビュー基準=WI --param WI記録='<WIのファイル名（複数は`,`区切り）>' \
  --param 開始時のHEAD='<完全OID>' --param 対象HEAD='<完全OID>' \
  --param 検証結果のファイル='<検証結果の絶対パス>'
```

自動再開の案内があれば、最終行を`待機中: <子のID>`（複数はカンマ区切り）にして終え、なければ`atk agents wait`で受け取る。
受け取ったら、`レビューHEAD`が対象HEADと一致し、`読者別探索`、不具合ごとの`残る箇所`、完成条件と要求の全部の判定があることを確かめる。
任意の動作確認はユーザーに求めず、未確認として`## 処理結果`に書く。
返った指摘は`atk review-table show <表> --round <N>`で読み、行ごとに修正の前に採否を記録する。
原要求の未達と実害は採用し、根拠のない追加要求は不採用にする。
レビュー担当の前提の誤りで不採用とする時は、理由のファイルに`判断主体: レビュー担当`の行を足す。
同じ論点の指摘が2回出たら方式を見直す。
同じ困りごとが別の箇所に残る指摘は`agent-toolkit:exec-review/references/fix.md`「残る箇所の指摘への対応」に従う。

```sh
atk review-table respond <表> --row-id=<N> --decision=採用  # ほかは不採用・移管
atk review-table respond <表> --row-id=<N> --response-file=<直した範囲・短縮OID・検証結果>
atk review-table respond <表> --row-id=<N> --no-response-reason-file=<不採用・移管の根拠>
atk agents send-message '<レビュー担当>' --instruction 再レビューせよ --param round='<回数>' --param 対象HEAD='<完全OID>'
```

返却が`再レビュー:`「要」なら同じ担当に頼み、「不要」なら直した先端を`atk lane submit --reviewed-head`へ渡す。
統合先を取り込んだだけなら再レビューしない。

## 取り込み

```sh
atk lane submit
# ブランチで渡す形（--check-onlyの出力とリポジトリの設定で分かる）なら --result <実装・検証・レビューの結果のファイル> を付ける
```

数分から45分かかるのでバックグラウンドで実行する（`timeout`は`4500000`）。
扱いは`WI:`の行とWIの状態で決まり、違うWIだけを次で指定する。
指定は`--adopt <WI>[=<commit>]`（コミットのないWIや調査。根拠は`--note <WI>=<文>`）、`--reject '<WI>=<理由>'`、`--continue <WI>`、`--return <WI>[=<上流WI>]`、`--leave <WI>`。
`--check-only`の`project_verification`に検証が出て今の先端の合格記録がなければ`--run-verification`を足す。
ブランチで渡す時（マージキューか公開担当への引き渡し）は`--result <実装・検証・レビューの結果のファイル>`を渡し（省くと取り込みが待たされうる）、コミットのない処理中のWIの全部に扱いを指定する。
`WI:`の行を持つWIは指定しない限り終えた扱いになるため、成果を入れないWIはコミットを除いて検証とレビューをやり直す。
プロジェクトの手順書が自前の取り込みを定める時は`--push`を付ける。
公開後にしか確かめられない完成条件は`agent-toolkit:process-wi/references/integration.md`「公開後の確認」で分ける。
処理対象WI一覧（計画）を作った旧いレーンは、先に`atk review-records commit <計画の絶対パス>`を実行する。
止まった時は出力の次の操作に従う。
レビュー後に変更の意味が変われば`実行レビュー`の受け直しを依頼する。

## 終わり方

`--continue`を付けたWIがあれば、同じレーンで残りを実装し、レビューの後にもう一度`atk lane submit`を実行する。
残りの実装の区切りごとと、次を渡す前に、渡したWIを`atk wi show <WI>`で読んで前のブランチの結果を確かめ、続きを次のように渡す。

- 統合先に入った（`adopted`）: 統合先を取り込んでから渡す（入るまでは断られる）。
- マージキューから戻された（`inbox`で、本文に`## 列から戻した変更`がある）: 先に`atk wi start-processing <戻されたWI>`で着手し直し、直してから続きと一緒に渡す。
  戻されて1時間たつと別の場所が着手でき、そのブランチの上に積んだ続きも渡せなくなる。

`--continue`を付けたWIがなければ、`phase`が`integrated`なら`取り込み完了`、`submitted`なら`取り込み待ち`を1行目に書き、2行目に`報告: <出力のreport>`を書いて終える。

ユーザーだけが決める事項は、`agent-toolkit:confirm-with-user/SKILL.md`に従って自分でUWIを保存し、そのWIだけを依存で待たせて残りを進める。
自分で直せない失敗と、割り当て全体に関わり自分で決められない事項がある時は、依存しない作業を進めてから、共通の`続行できない区分`と理由の2行で終える（返事が届けば同じ会話で続ける）。
作業を進めるのに要るユーザーの操作待ち（動作確認は除く）は`external_wait`とし、`ユーザー操作依頼: <対象ホスト・操作・解除の確認方法・再開位置>`を理由に書く。
