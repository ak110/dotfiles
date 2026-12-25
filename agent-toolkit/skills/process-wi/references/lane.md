# レーン担当の手順

割り当てられたWIを、詳細化から実装・検証・`実行レビュー`・取り込みまで1つの会話で終える。
通常の作業はこの手順書だけで進め、ほかの資料は次の条件に当たった時だけ読む。
判断は次の9つの原則に従う（ここに書いた分で足りるので、`agent-basics:quality-principles`は当てはめに迷った時だけ読む）。

1. 目的・要件・選好・認可は顧客が決め、顧客が指定していない手段はエージェントが決める。
2. 品質が先、費用と時間はその内側。
3. 観測したことだけを事実として言う。
4. 回復できない実害を防ぐ。
5. 逸脱は情報である。
6. 作る者と確かめる者を分ける。
7. 始めたものは自分で終わらせる。
8. 読み手が知っていることと次の判断に合わせて書く。
9. 足す前に引く。

| 条件 | 読む資料 |
| --- | --- |
| WIを詳細化するか、`方針確認`の対象かを確かめる | `agent-toolkit:draft-wi/SKILL.md`（「詳細化と方針確認」「方針確認の印」） |
| ユーザー原文のWI（`source`がないか、`human`か`user`） | `agent-toolkit:intake-request/SKILL.md` |
| 複数の計画や、WIにない認可条項をレビューする | `agent-toolkit:exec-review/SKILL.md`「複数の計画やWI外の条項を基準にする時」 |
| 画面・通知を変えた（取り込みの前と、確認用の試作も含めてユーザーに画面を見せる前） | `agent-toolkit:delegate/roles/ui-ux-review.parent.md` |
| 並行して動く処理・通知・画面の読み直しの順序か、その順序に依る試験を変えた（条件は`agent-toolkit:implement/references/pre-check.md`「順序を変える時」） | `agent-toolkit:delegate/roles/order-review.parent.md` |
| 公開インターフェースを新設した（起動の要否は`agent-toolkit:exec-review/SKILL.md`「起動と受領確認」で決める） | `agent-toolkit:delegate/roles/usage-trial.parent.md` |
| ユーザーだけが決める事項が出たか、ユーザーが指定した手段を替えたくなった | `agent-toolkit:confirm-with-user/SKILL.md` |
| 差し戻し・途中成果・処置しないWIがある | `agent-toolkit:process-wi/references/integration.md`「AWI終了区分」 |
| `merge_branch`を持つマージ用AWIを取り込む | `agent-toolkit:process-wi/references/integration.md`「マージ用AWIの処理」 |
| 履歴を書き換える | `agent-toolkit:commit-changes/SKILL.md` |

## 着手と詳細化

1. 計画の前（計画を省く時は実装の前）に、未処置のWIを`atk wi start-processing <WI>...`で引き継ぎ、`atk wi show <WI>`で最新の本文を読む。
   `inbox`のままなら`atk wi list`で待ち（冷却期限、未回答のUWI、別リポジトリの先行）を確かめる。
   待ちがあれば着手せず、割り当てに残して理由を委譲元へ伝える。
2. `方針確認`の対象は、方針の合意まで詳細化・分割・実装に進まない。
   `confirm_plan: true`のWIは内容によらず対象で、印がなくても、エンドユーザーの観測する挙動の変更の範囲をエージェントが具体化したWIは対象になる（除く条件は`agent-toolkit:draft-wi/SKILL.md`「方針確認の印」）。
   未詳細化のWIは現物を調べ、`atk wi edit <WI> --detail --body-file <原稿>`で保存する。
   保存前の`投入前レビュー`（`wi-draft-review`）は、`agent-toolkit:draft-wi/SKILL.md`「直接起草と投入前レビューの選択」に当たる時に通す。
3. 委譲元の返事を待たずに実装へ進む（実装のないWIは「取り込み」へ進む）。

### 複数のWIの一覧を作る時

複数のWIをまとめて追跡するか設計の整理が要る時だけ、処理対象WI一覧（計画）を作る（1件ならWIの本文を基準にし、作らない）。
WIの本文と二重に管理しないよう、中身は次のfrontmatterとH1だけにする。

```md
---
launch_route: <skillまたは起動経路>
target_repo: /absolute/repository/path
related_wis:
  - 20260831-000000-001.md
---

# <計画の主題>
```

`atk run-script wi-processing-list-create -- --main-source <原稿> --name <名称> --work-dir <対象リポジトリ>`で作る。
`実行レビュー`の収束後に`atk wi-processing-lists commit <一覧の絶対パス>`で保存する。

## 実装

- 誤ると作り直しが大きい判断がある時と、常駐・定期の仕組みを足すか、動く数・場所・主体を変える時と、並行して動く処理・通知・画面の読み直しの順序か、その順序に依る試験を変える時は、先に`agent-toolkit:implement/references/pre-check.md`の`実装前確認`をする。
- 不具合は、WIに`原因分析`があれば、現物と合うことを確かめて直す。
  原因分析がない時、現物と合わない時、直しても同じ失敗が続く時は、`agent-basics:bugfix`を読んで原因を確かめる。
  変更が原因の不具合と、この作業ツリーで直せる、今起きている既存の不具合は同じレーンで直し（既存の分は別のcommit。潜在的なものも、害と費用を比べて直すと決めたら同じ）、ほかは`atk agents notify --body-file <本文>`で委譲元へ伝える。
- コードは、YAGNIとKISSに従って書く。
- 検証はプロジェクトの開発手順のコマンドで行い、対象外のOSでは静的な確認だけにして試験の合否はCIで判定する。
  出力はmanaged-tempへ保存する。
  画面の変更は`127.0.0.1`で配信した実描画とキーボード操作でも確かめる。
  見た目を変える時は、直す前と後の同じ画面を同じデータで撮り、`atk wi attach <WI> <画像>...`で添付して、何が変わったかを`## 処理結果`に1行で書く（報告する担当がユーザーへ見せる）。
- 検証結果は、本書「検証結果の書き方」に従って書く。
- commitは論理単位で作り、`git diff --cached`で担当外の差分がないことを確かめる。
  本文はプロジェクトの規約、なければConventional Commitsで書き（規範の判断を変える改訂は`fix`）、末尾に`WI: <ファイル名>`（WIごとに1行）と`Co-Authored-By:`を置く。
  hookは`--no-verify`で迂回せず、退避に`git stash`を使わない。

### 検証結果の書き方

<!-- exec-review:verification-result:start -->
<!-- 生成元: agent-toolkit/skills/exec-review/SKILL.md「検証結果の書き方」。手動編集しない。 -->
managed-tempに1つのファイルを作り、レビュー担当へ`検証結果のファイル`として渡す。
実行したコマンド・終了コード・対象HEADの完全OID（未commitなら差分の保存先）・ログの絶対パスを書く。
実施していない項目は`未検証`、出力が欠けた項目は`判定不能`と理由を書く。
不具合を直した時は、再発防止策も書く。
<!-- exec-review:verification-result:end -->

## 実行レビュー

先に、レーンの作業ツリーで次を実行し、`WI:`の行の不足など、commitをやり直す誤りがないかを確かめる。
出力のWIごとの扱いが違えば、本書「取り込み」の指定を足す。

```sh
atk lane submit --check-only
```

実装担当と別の担当に、原要求と実物を比べさせる。

```sh
atk agents start --role exec-review -C '<作業ツリー>' \
  --param レビュー基準=WI --param WI記録='<WIのファイル名（複数は「、」区切り）>' \
  --param 開始時のHEAD='<完全OID>' --param 対象HEAD='<完全OID>' \
  --param 検証結果のファイル='<検証結果の絶対パス>'
atk agents wait
```

引き継ぎ記録先とモデルは省く（サーバーが用意し、設定の候補から選ぶ）。
受け取ったら、`レビューHEAD`が対象HEADと一致し、`読者別探索`に結果か省いた理由があることを確かめる。
不具合を直した時は、不具合ごとの`残る経路`の行があることも確かめる。
完成条件とユーザーの要求の全部に判定があり、`達成`でない行には、未解決の指摘か、満たさなくてよい区分（`失効`・`割当外`・`延期`・`公開後`など）と理由があることを確かめる。
`任意の判断材料`の動作確認は、ユーザーに操作も認可も求めず、未確認としてWIの`## 処理結果`に書いて先へ進む（`atk wi edit <WI> --append --body-file <追記>`）。
未解決の指摘がなくなるまで次を繰り返す。

1. 原要求の未達と通常の利用での実害を採用し、根拠のない追加の要求は理由を残して不採用にする。
   採否は、修正の前に本書「採否と応答の記録」に従って記録する。
2. 直して検証し、commitする。
   push前の自分のcommitだけは`git commit --amend`でまとめてよい。
   直した不具合と同じ困りごとが別の手順や処理に残る指摘は、`agent-toolkit:exec-review/references/fix.md`「残る経路の指摘への対応」に従う。
3. 応答を記録する。
   返却の`再レビュー:`が「要」なら、示された範囲の`再レビュー`を同じ担当に頼む。
   「不要」なら頼まず、直して検証した時点でその指摘を解消とし、直した後の先端を`atk lane submit`の`--reviewed-head`へ渡す。
   直しが返却の示した前提を変えた時は、変えた前提を同じ担当に伝えて要否を尋ねる。

```sh
atk review-table respond <表> --row-id=<N> --decision=採用
atk review-table respond <表> --row-id=<N> --response-file=<応答のファイル>
atk review-table respond <表> --row-id=<N> --no-response-reason-file=<不採用・移管の理由のファイル>
atk agents send-message '<レビュー担当>' --instruction 再レビューせよ --param round='<今回の回数>' --param 対象HEAD='<完全OID>'
```

統合先を取り込んだだけなら`再レビュー`しない。

### 採否と応答の記録

<!-- references:review-response:start -->
<!-- 生成元: agent-toolkit/skills/exec-review/references/fix.md「採否と応答の記録」。手動編集しない。 -->
`atk review-table show <表> --round <N>`の`row-id`ごとに、修正の前に採否を記録する。
採否は`--decision=<採用|不採用|移管>`で指定し、理由を残す時は`--decision-file`のファイルに書く。
採用した指摘の応答には、直した範囲、修正後の短縮OID、検証のコマンドと結果を書く。
不採用・移管の理由は`--no-response-reason-file`のファイルに、根拠の所在と一緒に書き、移管では移管先のWIのファイル名も書く。
レビュー担当の前提の誤りを理由に不採用とする時は、同じファイルに`判断主体: レビュー担当`の行を足す（集計で、指摘の誤りとほかの見送りを分けるため）。
同じ論点の指摘が2回出たら、部分的な修正を重ねずに方式を見直し、その結論と理由を書く。
<!-- references:review-response:end -->

## 取り込み

計画を作ったレーンは、先に`atk wi-processing-lists commit <計画の絶対パス>`で計画とレビュー指摘管理表を保存する（`atk lane submit`は計画を保存しない）。
保存した後に計画か表を変える時は、`atk wi-processing-lists checkout <private-notesに保存された計画の絶対パス>`で取り直して直し、もう一度`commit`する。
計画を作ったディレクトリ（`~/.claude/plans`など）に変更済みの計画か表が残っていれば、取り直す前にそのディレクトリの外へ移し、要る差分だけを写す。

公開後にしか確かめられない完成条件が残るWIがあれば、`agent-toolkit:process-wi/references/integration.md`「公開後の確認」で確認を分ける。

レーンの作業ツリーで次を実行すると、割当のWIごとの扱いの決定から仕上がりの引き渡しまでが進む（数分から30分かかるため、バックグラウンドで実行する）。

```sh
atk lane submit
```

どちらの形になるかは、コマンドがリポジトリの設定から決める。

- 枝で渡す: マージキューを使うリポジトリか、公開担当の場所が別にあるリポジトリの時は、枝をpushし、検証かCIの成功を確かめて、WIをマージ用AWIにして`inbox`へ戻す。
  統合先へは、マージキュー担当か公開担当が後で取り込む。
  `--result <ファイル>`で、実装・検証・`実行レビュー`の結果を渡す（WIの本文に入る）。
  省くと、取り込む担当に渡るのは件名・先端・CIの結果だけになり、検証とレビューの記録が足りないとして待たされることがある。
- その場で取り込む: ほかのリポジトリでは、統合先へ取り込み、WIの採否まで終える。
  統合先のpushは行わない。
  `atk lane submit --check-only`の`project_verification`に検証が出て、今の先端で合格した記録がなければ、`--run-verification`を足す（足さずに統合先も進んでいなければ、その検証を通さずに取り込む）。
- GitLabのマージトレインなど、プロジェクトの手順書が自前の取り込みを定めていれば、`--push`を付ける。
  枝で渡す形になり、取り込みは、マージ用AWIを受け取る側が手順書に従って行うので、レーン担当は同じように終える。

扱いは`WI:`の行を持つcommitとWIの状態から決まる。
実際と違うWIだけを次で指定する（反復できる。先に確かめる時は`--check-only`を足す）。

- `--adopt <WI>`: `WI:`の行を持つcommitがないWI（調査だけのWI）か、途中成果の残りを終えたWIを採用する。
  ほかのcommitで済んだWIは`--adopt <WI>=<commit>`とする。
  採用の根拠を残す時は`--note <WI>=<文>`を足す。
- `--reject '<WI>=<理由>'`: 不採用にする。
- `--continue <WI>`: 途中成果を取り込み、処理中のまま同じレーンで残りを続ける。
  枝で渡す時は、`WI:`の行を持つcommitがまだないWIだけに使え、ほかのWIを先に渡して続ける時に付ける（付けないと`inbox`へ戻り、別の場所が先に着手しうる）。
- `--return <WI>=<上流WI>`: 差し戻す（待つ上流がなければ`--return <WI>`）。
- `--leave <WI>`: `WI:`の行を持つcommitがないWIを、今回は扱わない（枝で渡す時は`inbox`へ戻るので、このレーンで続けないWIに使う）。

指定を変えても、先端までのcommitは全て渡る。
途中のWIでも、`WI:`の行を持つcommitがあれば、指定しない限り終えたものとして扱われる。
成果を入れないWIがあれば、先にそのcommitを除いて、検証と`実行レビュー`をやり直す。
枝で渡す時は、commitの残るWIに`--reject`・`--return`・`--leave`を付けると止まるため、途中のWIは残りを終えるか、commitを除く。

止まった時は、何が変わったかと次の操作が出力に出る。
判断が要るのは次の時である。

- `実行レビュー`の後に変更が変わっている: 変えた分の`実行レビュー`を受ける（別々にレビューを受けた変更の合流は、自動のmergeなら止まらない）。
  返却の`再レビュー:`が「不要」の直しだけなら、検証した先端を`--reviewed-head`へ渡す。
- 回答済みのUWIを閉じる: 出力に出た投稿を読み、示された形の`--answer-dispositions`に、反映先か保存対象外の理由を書いて足す。
- 統合先を取り込んだ先端を検証していない: 検証して、示された形で再実行する。
  `--run-verification`を足せば、コマンドが検証も行う。
- 競合した: レーンの作業ツリーで解いて検証し、解いた先端を`--reviewed-head`へ渡して再実行する。
- ほかの担当が作業ツリーで稼働している: 渡すことに合意した担当を`--writer-session <session_id>`で1件ずつ足す。
- pushの拒否とCIの失敗: 自分で直し、変えた分の`実行レビュー`を受けて再実行する。

## 終わり方

`--continue`を付けたWIがあれば、終えずに同じレーンで残りを実装し、レビューの後にもう一度`atk lane submit`を実行する。
残りの実装の区切りごとと、次を渡す前に、渡したWIを`atk wi show <WI>`で読んで前の枝の結果を確かめ、続きを次のように渡す。

- 統合先に入った（`adopted`）: 統合先を取り込んでから渡す（入るまでは断られる）。
- 列から戻された（`inbox`で、本文に`## 列から戻した変更`がある）: 先に`atk wi start-processing <戻されたWI>`で着手し直し、直してから続きと一緒に渡す。
  戻されて1時間たつと別の場所が着手でき、その枝の上に積んだ続きも渡せなくなる。

`--continue`を付けたWIがなければ、`phase`が`integrated`なら`取り込み完了`、`submitted`なら`取り込み待ち`を1行目に書き、2行目に`報告: <出力のreport>`を書いて終える。

ユーザーだけが決める事項は、`agent-toolkit:confirm-with-user/SKILL.md`に従って自分でUWIを保存し、そのWIだけを依存で待たせて残りを進める。
自分で直せない失敗と、割り当て全体に関わり自分で決められない事項がある時は、依存しない作業を進めてから、共通の`続行できない区分`と理由の2行で終える（返事が届けば同じ会話で続ける）。
作業を進めるのに要るユーザーの操作待ち（動作確認は除く）は`external_wait`とし、`ユーザー操作依頼: <対象ホスト・操作・解除の確認方法・再開位置>`を理由に書く。
