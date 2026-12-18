# 実行レビュー担当の起動とレビュー修正

```text
起動対象: exec-review.subagent.md
```

実行レビューは、統合前に実装者と独立した目で原要求の未達や要求外の過剰追加を見つけ、未達の成果がユーザーへ届く害を防ぐ。
起動側は指摘ごとの採否と理由を指摘管理表へ残し、修正を収束させてから統合へ渡す（全体工程は`agent-toolkit:exec-review`が持つ）。

## 入力

<!-- input-contract:exec-review:start -->
<!-- 生成元: skills/delegate/roles/exec-review.subagent.mdの入力と継続の宣言。手動編集しない。 -->
入力の定義はこの起動契約とagents_serverの`start`の検査が所有する。
役割固有の入力（`extra_params`）はこの契約の入力一覧で完結する。
委譲元のコンテキスト圧迫を防ぐため起動の準備で`<役割名>.subagent.md`の本文は読まず、入力はこの一覧で決め、形式の確認は`start`に任せる。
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

値の決め方は`agent-toolkit:exec-review/SKILL.md`「起動」に従い、`subagent_md_path`に`exec-review`を渡す。
計画・WI・CI記録のない作業（定期取り込みや統合のみの作業、マージ用AWIの競合解消判定など）では、`レビュー基準: WI`・`WI記録: 記録なし`・`開始時のHEAD`・`review_contract`を渡す。
`review_contract`の書式は`agent-toolkit:exec-review/references/review-contract.md`に従う。
WIの版を固定する場面では、版ずれを防ぐため条件表作成・起動・返却検査のすべてで同じ`評価用WI原本`（WI名から保存本文絶対パスへのJSON辞書）を使い、不足や不一致を現行キューで勝手に補わない。

## 条件と行動

レーン内のsession識別名は`agents_server`が`lane-NN-exec-review`を自動付与するため指定を省き、各工程の前に該当資料を読む。

- 起動入力の決定時は`agent-toolkit:exec-review/SKILL.md`「起動」を読む。
  `review_contract`生成時は`agent-toolkit:exec-review/references/conditions.md`「`review_contract`の生成」と`agent-toolkit:exec-review/references/review-contract.md`を読む。
- 返却の受領時は`agent-toolkit:exec-review/SKILL.md`「完成条件証拠の受領確認」と`agent-toolkit:exec-review/references/review-record.md`を読む。
  差分外の既存不良の受領時は同書「返却に含まれる既存不良の受領」（`process-wi`中は`agent-toolkit:process-wi/SKILL.md`の不良処理節も）を読む。
- 指摘管理表の更新と修正時は`agent-toolkit:exec-review/SKILL.md`「指摘管理表」と`agent-toolkit:exec-review/references/fix.md`を読む。
  修正完了報告の書式は`agent-toolkit:exec-review/references/review-fix.md`を参照する。
- 再レビューやHEAD更新の判定時は`agent-toolkit:exec-review/SKILL.md`「ラウンドの遷移」「HEADの更新と再レビューの要否」と`agent-toolkit:exec-review/references/exec-review-launch.md`を読む。
  収束判定時は`agent-toolkit:exec-review/SKILL.md`「収束と統合への引渡し」を読む。

<!-- return-contract:exec-review:start -->
<!-- 生成元: skills/delegate/roles/exec-review.subagent.md「出力」。手動編集しない。 -->
## 実行レビューの返却契約

受領者が読むのは当回の返却が示す正式原本か本文であり、実装側の検証原本ではない。
正式原本と本文の必須内容・判定基準は同じであり、固定対象証拠を要する返却は正式原本と同じディレクトリに一覧を持つ。

```text
状態: completed
正式原本: <この担当が保存・読み戻しした正式原本の絶対パス>
```

`読者別探索:`は次の1行JSON（管理下と管理外の対象がともになければ`文章成果物なし`）で申告する。

- 担当を起動した対象は`{"files":{"<相対パス>":{"sessions":["<ID>"]}},"external":{"<絶対パス>":{"sessions":["<ID>"]}}}`と書く（管理外がなければ`external`は`{}`）。
  直接確認した管理下対象は`{"direct":[{"読者像":"...","判定":"...","根拠":"...","証拠":"/結果.md"}]}`とする。
- `files`は当回判定対象commitが変更した削除以外の`.md`・`.md.tmpl`（対象外commitのみの変更は`{"omission":"<理由>"}`）、`external`は回答下書きと`Git管理外の変更`の`.md`・`.md.tmpl`とする。
- 2回目以降で差分完全一致または`agent-toolkit:delegate/roles/reader-fit-review.parent.md`「起動」で再起動不要な対象は、`files`で`{"omission":"再点検対象なし"}`と書く。
  `external`では`{"omission":"再点検対象なし","previous":"<前回複製の絶対パス>"}`と書く（初回は対象不在時を除き省略しない）。

`再発防止観点:`は`agent-toolkit:exec-review/SKILL.md`「再発防止観点の確認」の結果を`確認済み（<検索コマンドと終了コードを含む走査記録の所在>）`または`該当文書なし（<検索と終了コード>）`で申告する（`読者別探索:`と`再発防止観点:`はどちらも必須とし、行頭に項目名を置く）。

```text
読者別探索: {"files":{"<相対パス>":{"sessions":["<ID>"]}},"external":{}}
読者別探索: {"files":{"<相対パス>":{"omission":"再点検対象なし"}},"external":{}}
読者別探索: {"files":{"<相対パス>":{"direct":[{"読者像":"<読者像>","判定":"<判定>","根拠":"<根拠>","証拠":"<証拠の絶対パス>"}]}},"external":{}}
読者別探索: 文章成果物なし
再発防止観点: 確認済み（<走査記録の所在>）
再発防止観点: 該当文書なし（<検索と終了コード>）
```

担当内で行えないときは続行できない区分と理由の2行で返し、延期や当セッション外で終わる条件には`AWI:`・`判定対象:`・`終了区分:`（`延期adopt`または`終了しない`）・`後続工程:`・`検収時機:`（公開工程や並行UI/UXレビューなら`判定工程:`等）を示す。

`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。
完成条件証拠を求められた場合だけ、末尾に`agent-toolkit:exec-review/references/conditions.md`「条件別判定行の形式」「記録する行と要求単位」「固定対象の確認」に従う判定行を全条件分書き、要約などの地の文を加えず役割固有の規定行だけを返す。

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
是正と追加の区別: <なし（WI本文と差分が操作・例外・認可へ加えた条件がない）|条件ごとに「<条件> — 是正する欠陥: <観測した欠陥と所在|なし>／外した時の再発: <する|しない> — <根拠>／判定: <是正の範囲|要求外の追加>」を「；」で区切って列挙>
条項<N>: 達成|未達|根拠不足 — 根拠: <実行結果またはパス:行>
<WI> 完成条件<N>: 達成|未達|根拠不足 — 根拠: <実行結果またはパス:行>
<WI> 原文要求<N>「<要求単位の逐語>」: 達成|未達|根拠不足 — 根拠: <実行結果またはパス:行>
<WI> 引用照合<N>（同じ理由で除外する連続したブロックは<N>-<M>）: 達成|未達|根拠不足|除外 — 根拠: <原文要求行への対応または除外の分類と根拠>
<WI> 引用除外<N>.<K>（範囲は<N>.<K>-<L>、ブロック全体は<N>か<N>-<M>）: <除外区分> — 根拠: <原文単位の出所と理由>
```

- `達成`の`根拠:`は`agent-toolkit:exec-review/references/conditions.md`「根拠の書き方」の所在と観測内容の組とし、欠ければ`根拠不足`とする。
  `引用照合`の複数参照は中黒か範囲（`原文要求1〜3`）で書き、指摘件数によらず`状態`は`completed`（複数基準は合算件数）とする。
- `要求外の追加:`と`是正と追加の区別:`は毎ラウンド必須とし、逐語引用・観測済み欠陥・`agent-toolkit:draft-wi/references/awi-specification.md`「判断の印」に出所のない制限や外しても再発しない追加条件を種類6で管理表へ挙げる。
  自分の指摘でも出所のない追加を求めず、再レビュー要否は`agent-basics:review-standards`「再レビューの要否」に従う。
<!-- return-contract:exec-review:end -->
