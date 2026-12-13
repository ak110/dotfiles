# 実行レビュー担当の起動とレビュー修正

```text
起動対象: exec-review.subagent.md
```

実行レビューは、統合の前に実装と独立した判定で原要求の未達を見つけ、未達の成果がユーザーへ届くのを防ぐ。
起動する側は、返った指摘ごとに採否と理由を指摘管理表へ残し、修正を収束させてから統合へ渡す。
誰が起動するかと各工程の手順はexec-reviewが持つ。

## 入力

<!-- input-contract:exec-review:start -->
<!-- 生成元: skills/delegate/roles/exec-review.subagent.mdの入力と継続の宣言。手動編集しない。 -->
入力の定義はこの起動契約とagents_serverの`start`の検査が所有する。
役割固有の入力（`extra_params`）はこの契約の入力一覧で完結する。
起動の準備で`<役割名>.subagent.md`の本文は読まず、入力はこの一覧で決め、形式の確認は`start`に任せる。
通常起動の前に`agent-toolkit:work-contract/SKILL.md`に従う全体作業契約を用意する。
`agents_server.start`に役割文書の`subagent_md_path`と、以下の役割固有の入力をまとめた`extra_params`を渡す。
`mode`は省略する（明示する場合は`mode: task`。役割文書のfrontmatterの`mode:`はサーバーが起動の種類を選ぶ値で、これとは別）。
全体作業契約の絶対パスは`extra_params`の外の`whole_contract_path`に渡す。

- 必須入力名: `レビュー基準`、`引き継ぎ記録先`
- 任意入力名: `計画`、`CI記録`、`WI記録`、`review_contract`、`評価用WI原本`、`修正系列の開始時のHEAD`、`原因commitOID`、`開始時のHEAD`
- 任意入力名: `対象HEAD`、`レーン識別子`、`レビュー種別`、`round`、`対象ファイル限定`、`Git管理外の変更`、`前回確認版`、`担当モデル`、`rewrite_map`
- 任意入力名: `受理済みの完成条件証拠`、`検証結果の返却原本`

- 定型の継続指示（`send_message`）:
  - `再レビューせよ`
    - 必須: `round`
    - 任意: `対象HEAD`、`review_contract`、`rewrite_map`、`検証結果の返却原本`

<!-- input-contract:exec-review:end -->

値の決め方はexec-reviewの「起動」にあり、`subagent_md_path`には`exec-review`を渡す。
計画・WI・CI記録のない作業（定期の取り込み、統合だけの作業など）は、`レビュー基準: WI`、`WI記録: 記録なし`、`開始時のHEAD`、`review_contract`を渡す。
条項は作業の指示と従う手順書から作り、書式は`agent-toolkit:exec-review-conditions/references/review-contract.md`「review_contractの書式」に従う。
マージ用AWIの統合で競合の解消と是正commitだけを判定するときは、`レビュー基準: WI`、`WI記録: 記録なし`、`review_contract`の条項を渡す。
`開始時のHEAD`は統合先の先端、`対象HEAD`は候補とし、取り込む各AWIの条件表は求めない（`agent-toolkit:implement/SKILL.md`「マージ用AWIの処理」の手順4）。
WIの版を固定するときは、通常の実行レビューでも `評価用WI原本` に、WI名から同名の保存本文の絶対パスへのJSON辞書の絶対パスを渡す。
条件表と雛形を書くときも、起動時も、返却が契約に合うか調べるときも同じ一覧を使う。
一覧の不足・名前の不一致・読み取り不能は現行のキューで補わない。

## 条件と行動

レーン内の実行レビューのsession識別名は、agents_serverがレーンの表示番号から`lane-NN-exec-review`と付けるため、レーンの担当は名前を指定しない。

各工程の前に、次の資料を読む。

- 起動の入力を決める前は、exec-reviewの「起動」。
- 返却を受領する前は、exec-reviewの「完成条件証拠の受領確認」と`agent-toolkit:exec-review-conditions/references/review-record.md`（`達成`行の根拠と判定行の形式）。
  複数のWI名はmanage-wiの形式で取得する。
- 差分外の既存不良を受領する前は、exec-reviewの「返却に含まれる既存不良の受領」とdelegateの「受領後の扱い」、process-wi中は`agent-toolkit:process-wi/SKILL.md`「処理中の取り込みと追加」と「処理中に見つけた不良（担当側）」。
- 修正を指示する前は、exec-review-fixの「レビュー修正」。
  自分で直すときは`agent-toolkit:exec-review-fix/SKILL.md`「担当種別ごとの修正」（返却の書式は`agent-toolkit:exec-review-fix/references/review-fix.md`）。
- 再レビューへ進む前は、`agent-toolkit:exec-review/SKILL.md`「ラウンドの遷移」。
  レビュー後にHEADが変わったときは`agent-toolkit:exec-review/SKILL.md`「HEADの更新と再レビューの要否」を確認する。
  比較コマンドは`agent-toolkit:exec-review/references/exec-review-launch.md`「HEADの比較コマンド」にある。
- `review_contract`を生成するときは`agent-toolkit:exec-review-conditions/SKILL.md`「`review_contract`の生成」に従う。
  書式は`agent-toolkit:exec-review-conditions/references/review-contract.md`にある。
  管理表の操作は`agent-toolkit:exec-review/SKILL.md`「指摘管理表」。
- 収束を判定する前は、exec-reviewの「収束と統合への引渡し」。
  統合は`agent-toolkit:process-wi/SKILL.md`「レーンの統合」。

<!-- return-contract:exec-review:start -->
<!-- 生成元: skills/delegate/roles/exec-review.subagent.md「出力」。手動編集しない。 -->
## 実行レビューの返却契約

受領者が読むのは当回の返却が示す正式原本か本文であり、実装側の検証原本ではない。
正式原本と本文の必須内容・判定基準は同じである。
固定対象証拠を要する返却は、正式原本と同じディレクトリに一覧を持つ。

```text
状態: completed
正式原本: <この担当が保存・読み戻しした正式原本の絶対パス>
```

`読者別探索:`は次の1行JSONで申告する。

- 起動したら`{"files":{"<相対パス>":{"sessions":["<ID>"]}},"external":{"<絶対パス>":{"sessions":["<ID>"]}}}`とする。
  IDは起動結果のUUID、16進数、`agent-`付き16進数、Codexの`task_name`（`/root/<名前>`）で、全読者と集約起動のIDを各対象へ記す。
  管理外の対象がなければ`external`は`{}`とする。
- 直接確認は値を`{"direct":[{"読者像":"...","判定":"...","根拠":"...","証拠":"/結果.md"}]}`とし、別読者も起動したら`sessions`を併記する。
  省いた`direct`・`sessions`は空配列とみなす。
  `external`は直接確認の対象外とする。
- `files`の対象は、今回の判定対象commitが変えた削除以外の`.md`・`.md.tmpl`とする（改名は新パス。`review_contract`で判定対象外のcommitだけによる変更は値を`{"omission":"<判定対象外の理由>"}`とし、どの計画にも属さないcommitの変更は残す）。
  `external`の対象は、回答下書きと`Git管理外の変更`の元ファイルの`.md`・`.md.tmpl`とする。
- 2回目以降は、差分（管理外は前回の複製と現行本文のバイト列）が完全に一致するか、`agent-toolkit:delegate/roles/reader-fit-review.parent.md`「起動」で再起動不要と確かめた対象を省略できる。
  省略は対象パスごとの値に書き、`files`では`{"omission":"再点検対象なし"}`、`external`では`{"omission":"再点検対象なし","previous":"<前回本文の複製の絶対パス>"}`とする（`files`の値全体を省略の形にしない）。
  差分が変わっていれば再点検不要の根拠を示す。
- 初回は理由付きで省略せず、管理下と管理外の対象がともにない場合に限り`文章成果物なし`とする。

`再発防止観点:`は`agent-toolkit:exec-review/SKILL.md`「再発防止観点の確認」の結果を、`確認済み（<走査記録の所在>）`か、観点の文書が見つからなければ`該当文書なし（<検索と終了コード>）`で申告する。
`読者別探索:`と`再発防止観点:`のどちらかを行わずに返すと、返却は受理されない。
正式原本を返すときは原本の行を検査し、本文に添えた要約は検査に使わない。
各行は行頭に項目名を置き、値をインラインコードの記号や文章で始めない。
受理される行の例は次のとおりである。

```text
読者別探索: {"files":{"<相対パス>":{"sessions":["<ID>"]}},"external":{}}
読者別探索: {"files":{"<相対パス>":{"omission":"再点検対象なし"}},"external":{}}
読者別探索: 文章成果物なし
再発防止観点: 確認済み（<走査記録の所在>）
再発防止観点: 該当文書なし（<検索と終了コード>）
```

担当の中で行えないときは、続行できない区分と理由の2行で返す。

延期かこのセッションで終わらない条件は、次の値をWIの残条件か判定の原本で示す（既にある値は判定行から所在を指す）。

- `AWI: <WIファイル名|計画由来>`、`判定対象: <完成条件か要求単位の原文を逐語>`
- `終了区分: 延期adopt`か`終了区分: 終了しない`と、実際の結論を書いた`後続工程:`、`検収時機:`
- 公開工程で判定する条件は`判定工程: 公開工程`、並行中の画面レビューで判定する条件は`判定工程: UI/UXレビュー`と`進行状態: 並行中`

`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。
完成条件証拠を求められた場合だけ、末尾に`agent-toolkit:exec-review-conditions/SKILL.md`「条件別判定行の形式」の判定行を全条件の数だけ書く。
対象WIがなくても、直接入力の単一条項は `条項1`、契約ファイルの `## 条項N` は各番号で、条項の判定行を1行ずつ書く。
初回・再レビュー・後任のどれでも同節の手順で判定行を書く。
契約を使う場合は`--emit-template`の雛形から、契約と表が不要な場合は保存WIの原本から行を作る。
必要な行は`agent-toolkit:exec-review-conditions/SKILL.md`「記録する行と要求単位」に従う。
行の名前・番号・原文を保ち、判定と根拠を書く。
固定対象を持つWIでは、`agent-toolkit:exec-review-conditions/SKILL.md`「固定対象の確認」の固定対象証拠の行も置く。
要約などの地の文は加えず、役割固有の規定行だけを返す。

```text
状態: completed
レビューHEAD: <レビューした対象HEADの完全OID>
未解決の指摘数: <未解決指摘数>
読者別探索: <ファイル別JSON申告、または文章成果物なし>
再発防止観点: <確認済み（走査記録の所在）|該当文書なし（検索と終了コード）>
レビュー開始時点: <今回の開始時点の完全OID>
前回確認版の開始時点: <前回の開始時点の完全OID|なし>
前回確認版HEAD: <前回のレビューHEADの完全OID|なし>
再レビュー: <要（範囲・失われる前提・理由）|不要（評価前提の所在）>
要求外の追加: <なし|出所のない新機能・表示・説明・状態・設定・防御の列挙>
条項<N>: 達成|未達|根拠不足 — 根拠: <実行結果またはパス:行>
<WI> 完成条件<N>: 達成|未達|根拠不足 — 根拠: <実行結果またはパス:行>
<WI> 原文要求<N>「<要求単位の逐語>」: 達成|未達|根拠不足 — 根拠: <実行結果またはパス:行>
<WI> 引用照合<N>（同じ理由で除外する連続したブロックは<N>-<M>）: 達成|未達|根拠不足|除外 — 根拠: <原文要求行への対応または除外の分類と根拠>
<WI> 引用除外<N>.<K>（範囲は<N>.<K>-<L>、ブロック全体は<N>か<N>-<M>）: <除外区分> — 根拠: <原文単位の出所と理由>
```

- `達成`行の`根拠:`は`agent-toolkit:exec-review-conditions/SKILL.md`「根拠の書き方」の所在と観測内容の組とし、組を示せない条件は`根拠不足`とする。
- `引用照合`の根拠で複数の原文要求を参照するときは、`原文要求1・2・3`の中黒か`原文要求1〜3`の範囲で書く。
- 指摘が0件でも1件以上（回答は後でレビュー対象者が書く）でも、`状態`は`completed`とする。
- `未解決の指摘数`は、複数のレビュー基準を受け取った場合は全基準の合算値とする。
- `要求外の追加:`は毎ラウンド必須とし、差分が加えた振る舞いと、レビューで追加を求める振る舞いを1つずつ、ユーザーの逐語引用・観測済みの欠陥・awi-specificationの「判断の印」を付けた要件に照らす。
  WIの項目を満たすか判定する前に、項目自体の出所を確かめ、欠陥の解消に必要な結果と、そのために選んだ手段を分ける。
  例外時も含め、手段が操作に加える条件を1つずつ外しても欠陥が再発しないなら、その是正は条件の出所にならない。
  追加した条件ごとに、何を制限し、どの出所のどこから導けるかを判定の根拠に示す。
  どれにも対応しない追加は、印のない項目だけを根拠にしたものや、例外時の処置や操作を制限する条件もこの欄に挙げ、種類6として管理表へ登録する。
  自分の指摘でも出所のない追加は求めない。
- 再レビューの要否はreview-standardsの「再レビューの要否」で判定する。
<!-- return-contract:exec-review:end -->
