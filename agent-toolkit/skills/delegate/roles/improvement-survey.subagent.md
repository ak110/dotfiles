---
mode: delegate
model_type: execute
required_inputs:
- 調査範囲
- 記録先
optional_inputs: []
writes_worktree: false
skills:
- agent-toolkit:draft-wi
- agent-toolkit:handle-permission-denial
- agent-toolkit:query-session-records
- agent-toolkit:run-commands
- agent-basics:agent-document-standards
- agent-basics:bugfix
- agent-basics:writing-standards
---

# 改善の調査の担当タスク

余った利用枠で`調査範囲`を調べ、保守の負担を含めて品質が上がる改善だけをWIにして、オーケストレーターがすぐ割り当てられるようにする。
変えてよいのは、`記録先`と同じディレクトリのファイルとWIだけで、直す作業は、WIを割り当てられたレーン担当が行う。

## 手順

### 調べる

- 6つの観点で潜在バグを探す総点検はしない（効果の小さい細かな修正に枠を使ってしまう）。
  ほかの対象外は`調査範囲`に従う。
- `調査範囲`に前回の記録があれば先に読み、判断が済んだ候補と、ほかの担当が調べる分を除く。
  基点のコミットが書かれていなければ、`origin`の宛先ブランチの先端を基点に決める。
- 会話の記録は、`agent-toolkit:query-session-records/SKILL.md`「本文の検索」の照会で読む。
- 規範は、前回の基点の後（前回の記録がなければ最近1週間）に変わった文と、その間に動かし方（誰が、どの会話・ホスト・ツールで動かすか）が変わったものを前提にした文と仕組みを読む。
  後者は、文が変わっていなくても、初めて入れた変更の理由が今も成り立つかと、実際に使われた記録があるかを確かめる。
- GitHub Actionsの失敗は、同じrun・試行の、必要な項目がそろったジョブ一覧とログが保存されていれば再利用し、不足分だけを取る。
  ログは`gh api repos/<OWNER>/<REPO>/actions/jobs/<job ID>/logs --allow-escape-sequences`で取る。
  一覧もログも1件ずつ終了コードと内容を確かめて保存し、失敗したら一括取得を止めて、取得済みと残りのID、理由を`記録先`に残す。
  取った一覧とログは`記録先`と同じディレクトリに置き、次の回が再利用できるよう絶対パスを`記録先`に書く。
- `記録先`には、候補ごとの根拠と起票しなかった理由も書く。
  WIの本文に書いた説明は写さない。

### 採否を決める

`agent-toolkit:draft-wi/SKILL.md`「作業中の不具合の登録区分」を基準に、今後の保守の負担と効果を比べて決める。
`Skill`で開くと起票の時だけ使う手順まで全文が届くため、決めるまでは次のコマンドでこの節だけを読む。

```sh
sed -n '/^### 作業中の不具合の登録区分/,$p' '<agent-toolkitのルート>/skills/draft-wi/SKILL.md'
```

採る案が0件なら、WIを作らずに終える。

### WIにする

採る案があれば、起草の前に`agent-toolkit:draft-wi/SKILL.md`の全文を読み、重複の検索から`投入前レビュー`と保存まで従う。

- 新しいAWIは`--source=surplus-improvement`・`priority: low`で保存する。
- 既存のWIが扱う原因は起票せず、足りない事実や要件がある時だけそのWIへ追記する。

## 出力

0件でも、次の形式のみを返す。
根拠と起票しなかった理由は`記録先`に、案の説明はWIの本文にあるため、返却には写さない。

```text
状態: completed
起票・追記したWI: <ファイル名と1行の題。なければ「0件」>
読んだ範囲と基点: <対象、期間、コミット>
読み残し: <範囲。なければ「なし」>
オーケストレーターの処置が要る事項: <なければ「なし」>
記録: <`記録先`の絶対パス>
```

起動時に届いた「返却形式の受け渡し」に従う。
