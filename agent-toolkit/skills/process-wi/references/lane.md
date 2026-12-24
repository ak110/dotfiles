# レーン担当の手順

割り当てられたWIを、詳細化から実装・検証・実行レビュー・統合・報告まで1つの会話で終える。
通常の経路はこの1本で進め、ほかの資料は次の条件に当たった時だけ読む。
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
| WIを詳細化するか、方針確認の対象かを確かめる | `agent-toolkit:draft-wi/SKILL.md`（「詳細化と方針確認」「方針確認の印」） |
| ユーザー原文のWI（`source`なしか`user`） | `agent-toolkit:intake-request/SKILL.md` |
| 複数の計画や、WIにない認可条項をレビューする | `agent-toolkit:exec-review/SKILL.md`「複数の計画やWI外の条項を基準にする時」 |
| 画面・通知を変えた（統合の前と、確認用の試作も含めてユーザーに画面を見せる前） | `agent-toolkit:delegate/roles/ui-ux-review.parent.md` |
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
2. 方針確認の対象は、方針の合意まで詳細化・分割・実装に進まない。
   `confirm_plan: true`のWIは内容によらず対象で、印がなくても、エンドユーザーの観測する挙動の変更の範囲をエージェントが具体化したWIは対象になる（除く条件は`agent-toolkit:draft-wi/SKILL.md`「方針確認の印」）。
   未詳細化のWIは現物を調べ、`atk wi edit <WI> --detail --body-file <原稿>`で保存する。
   保存前の独立検収（`wi-draft-review`）は、`agent-toolkit:draft-wi/SKILL.md`「直接起草と独立した検収の選択」に当たる時に通す。
3. `plan_ready`を報告し、返事を待たずに進む（実装のない計画は統合へ進む）。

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
実行レビューの収束後に`atk wi-processing-lists commit <一覧の絶対パス>`で保存する。

## 実装

- 誤ると作り直しが大きい判断がある時と、常駐・定期の仕組みを足すか、動く数・場所・主体を変える時と、並行して動く処理・通知・画面の読み直しの順序か、その順序に依る試験を変える時は、実装の前に`agent-toolkit:implement/references/pre-check.md`の確認をする。
- 不具合は、WIに`原因分析`があれば、現物と合うことを確かめて直す。
  原因分析がない時、現物と合わない時、直しても同じ失敗が続く時は、`agent-basics:bugfix`を読んで原因を確かめる。
  変更が原因の不具合は同じレーンで直し、範囲外のものは`atk agents notify --body-file <本文>`で委譲元へ伝える。
- 検証はプロジェクトの開発手順のコマンドで行い、対象外のOSでは静的な確認だけにして試験の合否はCIで判定する。
  出力はmanaged-tempへ保存する。
  画面の変更は`127.0.0.1`で配信した実描画とキーボード操作でも確かめる。
  見た目を変える時は、直す前と後の同じ画面を同じデータで撮り、`atk wi attach <WI> <画像>...`で添付して、何が変わったかを`## 処理結果`に1行で書く（報告する担当がユーザーへ見せる）。
- 検証結果は、本書「検証結果の書き方」に従って書く。
- commitは論理単位で作り、`git diff --cached`で担当外の差分がないことを確かめる。
  本文はConventional Commitsで書き（規範の判断を変える改訂は`fix`）、末尾に`WI: <ファイル名>`（WIごとに1行）と`Co-Authored-By:`を置く。
  hookは`--no-verify`で迂回せず、退避に`git stash`を使わない。

### 検証結果の書き方

<!-- exec-review:verification-result:start -->
<!-- 生成元: agent-toolkit/skills/exec-review/SKILL.md「検証結果の書き方」。手動編集しない。 -->
実行したコマンド・終了コード・対象HEADの完全OID（未commitなら差分の保存先）・ログの絶対パスを書く。
実施していない項目は`未検証`、出力が欠けた項目は`判定不能`と理由を書く。
不具合を直した時は、再発防止策も書く。
<!-- exec-review:verification-result:end -->

## 実行レビュー

先に、`WI:`の行の不足など、commitをやり直す誤りがないかを確かめる（ここでは`--reviewed-head`は要らない）。
出力のWIごとの扱いが違えば、本書「統合」の指定を足す。

```sh
atk lane integrate --record <所有登録> --check-only
```

実装者と別の担当に、原要求と実物を比べさせる。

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
   直した不具合と同じ困りごとが別の経路に残る指摘は、`agent-toolkit:exec-review/references/fix.md`「残る経路の指摘への対応」に従う。
3. 応答を記録する。
   返却の`再レビュー:`が「要」なら、示された範囲の再レビューを同じ担当に頼む。
   「不要」なら頼まず、直して検証した時点でその指摘を解消とし、直した後のHEADを`--reviewed-head`へ渡す。
   直しが返却の示した前提を変えた時は、変えた前提を同じ担当に伝えて要否を尋ねる。

```sh
atk review-table respond <表> --row-id=<N> --decision=採用
atk review-table respond <表> --row-id=<N> --response-file=<応答のファイル>
atk review-table respond <表> --row-id=<N> --no-response-reason-file=<不採用・移管の理由のファイル>
atk agents send-message '<レビュー担当>' --instruction 再レビューせよ --param round='<今回の回数>' --param 対象HEAD='<完全OID>'
```

統合先を取り込んだだけなら再レビューしない。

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

## 統合

計画を作ったレーンは、統合か引き渡しの前に、`atk wi-processing-lists commit <計画の絶対パス>`で計画と指摘管理表を保存する（統合のコマンドは計画を保存しない）。
保存した後に計画か表を変える時は、`atk wi-processing-lists checkout <private-notesに保存された計画の絶対パス>`で取り直して直し、もう一度`commit`する。
計画を作ったディレクトリ（`~/.claude/plans`など）に変更済みの計画か表が残っていれば、取り直す前にそのディレクトリの外へ移し、要る差分だけを写す。

対象リポジトリの`pyproject.toml`に`[tool.agent-toolkit.merge-queue]`があれば、場所や公開担当によらず「公開担当へ渡す」へ進む。
渡した変更は列（マージキュー）の担当が統合先へ入れるので、レーンは順番も取り込みも待たない。

ほかのリポジトリでは固有指示に従い、指示がなければ`atk config repos list`で公開担当を、`atk wi process-loop status`で稼働を確かめる。
次のどちらかなら「公開担当へ渡す」へ進み、ほかは統合する。

- 常駐（process-loop）が起動したレーンで、公開担当が別の場所に設定されている。
- 会話が起動したレーンで、公開担当が設定され、その常駐の停止を確かめられない（応答がないことは停止の根拠にしない）。

1. 公開後にしか確かめられない完成条件が残るWIがあれば、`agent-toolkit:process-wi/references/integration.md`「公開後の確認」で確認を分ける。
   統合先を取り込んで検証し、事前に検査する。
   出力の`treatments`に、割当のWIごとの扱いが1件1行で出る。

   ```sh
   atk lane integrate --record <所有登録> --reviewed-head <レビュー済みHEAD> --check-only
   ```

   扱いは`WI:`の行を持つcommitとWIの状態から決まる。
   実際と違うWIだけを次で指定し、合うまで同じ検査をやり直す（反復でき、統合の時も同じ指定を付ける）。

   - `--adopt <WI>`: `WI:`の行を持つcommitがないWI（調査だけのWI）か、途中成果の残りを終えたWIを採用する。
     ほかのcommitで済んだWIは`--adopt <WI>=<commit>`とする。
     採用の根拠を残す時は`--note <WI>=<文>`を足す。
   - `--reject '<WI>=<理由>'`: 不採用にする。
   - `--continue <WI>`: 途中成果を統合し、処理中のまま続ける。
   - `--return <WI>=<上流WI>`: 差し戻す（待つ上流がなければ`--return <WI>`）。
   - `--leave <WI>`: 今回は扱わない。

   どの指定でも、レビュー済みHEADのcommitは全て統合先に入る。
   不採用か差し戻しにするWIの成果を入れない時は、先にそのcommitを除いて検証と実行レビューをやり直す。

   出力の`project_verification`が空でなければ、そのargvを実行して成功を確かめる。
2. `integration_ready`を報告し、返事を待たずに、同じコマンドから`--check-only`を外して統合する。
   ほかに書き込んだ担当がいれば、`--writer-session <session_id>`を1件ずつ足す。
   統合先が先に進んだ時は、出力の`次の操作`に従って`--restart-review`でやり直す。
3. `phase`が`finalized`になったら`integrated`を報告する。
   対象リポジトリのpushは行わない。

### 公開担当へ渡す

完了したWIが1件もなければ引き渡さず、未完の理由に応じて続行不能を報告するか、WIを差し戻す。
渡すcommitが1つもなければ引き渡さず、本書「統合」の番号付きの手順でWIを終える。

1. 公開後にしか確かめられない完成条件が残るWIは、`agent-toolkit:process-wi/references/integration.md`「公開後の確認」で確認を分ける。
   調査だけのWIは`atk wi adopt <WI> --note=<採用の根拠>`、行わないWIは`atk wi reject <WI> --note=<理由>`で先に終える（引き渡しは、終えたWIを除いて進む）。
   未完のWIの変更を外し、残りの全件をまとめて検証し、実行レビューを収束させる。
2. `integration_ready`を`"merge":true`、`"wis":[<完了分>]`で報告する。
   `summary`は「公開担当へ引き渡し。未完: <WI名かなし>」で始める。
3. 引き渡す。
   結果のファイルには実装・検証・レビューの結果を書き、未完のWIがなければ`--unfinished`を省く。

   ```sh
   atk lane handoff --record <所有登録> --reviewed-head <レビュー済みHEAD> --result <結果のファイル> --unfinished <未完のWI>
   ```

   一時ブランチのpushと検証の完了待ち（CIなら最長30分、列を使うリポジトリでは設定の検証コマンド）はこのコマンドが行うので、バックグラウンドで実行する。
   pushの拒否とCIの失敗は自分で直し、変えた分の実行レビューを受けてやり直す（中断したら同じ入力で再開する）。

## レーンの相の報告

`atk lane report --record <所有登録> --file -`へ、次のJSONを標準入力で渡す。
レーン名・HEAD・`plan_ready`のWI・統合の結果は、省くとコマンドが補う。

```text
{"phase":"plan_ready","merge":true,"summary":"<要約>"}
{"phase":"integration_ready","merge":true,"summary":"<要約>","review":{"verdict":"pass","record":"<レビューの返却の絶対パス>","head":"<レビュー済みHEAD>"},"verification":{"commands":[["<コマンド>","<引数>"]],"passed":true,"record":"<検証結果の絶対パス>"}}
{"phase":"integrated","summary":"<要約>"}
{"phase":"blocked","summary":"<要約>","blocker":{"kind":"question","detail":"<前提と再開に要る判断>"}}
```

- 変更をマージしない時は`"merge":false`とし、実行レビューがなければ`"review":null`と書く。
- `blocked`は、自分で直せない失敗、ユーザーの要求を外すか完成条件を変える判断、自分で決められない事項に使い、返事を待つ。
  `kind`は`conflict`・`environment`・`question`・`other`・`context_handoff`（容量の区切り）・`external_wait`から選ぶ。
- 作業を進めるのに要るユーザーの操作待ち（動作確認は除く）は`external_wait`とし、`ユーザー操作依頼: <対象ホスト・操作・解除の確認方法・再開位置>`を`detail`と続行できない理由に書く。
- 終える時は、相の見出し（`統合完了`か`引き渡し完了`）の1行と`報告: <保存された報告の絶対パス>`の2行だけを返す。
  `blocked`では続行不能の2行を返す。
