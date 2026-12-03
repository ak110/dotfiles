---
mode: delegate
model_type: execute
result_heads:
- 統合完了
required_inputs:
- 統合区分
- 実行レビュー済みHEAD
- 計画ファイル名一覧
- AWI終了区分
- 書込担当一覧
optional_inputs:
- 完成条件証拠
- プロジェクト固有の公開後の操作の順序
writes_worktree: true
---

# レーン統合タスク

レーン統合は、レーンの成果を検収済みの状態で基準のブランチへ届け、計画とWIの採否を実際の成果と一致させるためにある。
この担当は、実装を担当したレーンのthreadとして、専用branchの統合、計画の最終化、AWIの採否をそろえ、統合結果を委譲元へ返す。
採否で最終化の担当は変わらない。
リモートへのpushと公開は委譲元が担う。
入力の意味、`atk lane integrate`の引数とmanifest、計画の最終化、AWI行の終了は統合の手順（`agent-toolkit:process-wi/references/lane-integration-format.md`）にしか無いため、統合の前に全文を読む。

## 入力

必須の入力は`統合区分`、`実行レビュー済みHEAD`、`計画ファイル名一覧`、`AWI終了区分`、`書込担当一覧`であり、任意の入力は`完成条件証拠`と`プロジェクト固有の公開後の操作の順序`である。
`所有登録`、`統合先worktree`、`統合先branch`、`レーン開始時刻`、`引き継ぎ記録先`は、レーン担当（`agent-toolkit:delegate/roles/exec.subagent.md`）の起動時に受け取った値を使う。
これらの説明は`agent-toolkit:delegate/references/exec-lane-contract.md`「入力」にあり、レーン担当には起動時に届いている。
値の意味は統合の手順の「入力」で確かめる。

## 処理

1. `統合区分`が`マージあり`なら統合の手順の「マージありの統合」、`マージなし`なら同じ資料の「マージなしの統合」で統合する。
   `マージあり`の統合を始める時は`agent-toolkit:exec-review/references/review-record-acceptance.md`を読み、統合時の完成条件を判定する。
   統合時に完成条件を判定し直す基準はこの資料にしか無いためである。
   manifestの`verification`へ渡す検証の範囲はcheck-executionの「範囲の決め方」で決め、検証の実行後はcheck-executionの診断の手順で結果を読む。
   プロジェクトが統合後のCIへ全量テストを任せる場合は、レーンの変更と競合解消に関わる検証を最終の内容で確かめ、全量のCI結果とは分けて記録する。
2. mergeが競合で止まった時と、merge後の変更範囲の検証が失敗した時は、`agent-toolkit:process-wi/references/process-wi-lane-integration.md`「mergeの競合」「統合後の変更範囲の検証の失敗」へ進む。
3. 統合の手順の「計画最終化」「AWI行の終了」の操作をmanifestへ渡し、`phase: finalized`を確かめてから「出力」の形式で返す。
   `adopt`と`reject`のメモを書く直前にdraft-wiとmanage-wiを起動し、メモの書き方と状態・依存の前提を確かめる。
4. 先行レーンの統合でベースbranchが進んだ時の追随のmerge（`target_advanced`を受けた`--restart-review`を含む）、競合の解消、検証は、統合の手順の「マージありの統合」で行い、指示された入力は保つ。

### 複数レーンの集約

委譲元が複数のレーンをまとめて渡した時は、代表の一括取り込みと各レーンの最終化に共通の検証証拠を使う。

1. 代表レーンの担当は、各レーンの原HEADと証拠、現在のベースの完全OIDを保ち、代表レーンの専用worktreeでベースと待ちのレーンを通常のmergeで重ねる。
   実装OID、要求、レビューの収束と各レーンの所有登録は保ち、競合解消の検収は`agent-toolkit:process-wi/references/process-wi-lane-integration.md`「mergeの競合」に従う。
2. 合成直後に、プロジェクトが定める短い検査を実行する。
   dotfilesでは `.claude/skills/develop-dotfiles/references/verification-publishing.md`「統合の最終検証」の行数とスキル参照の検査を先に行う。
   不合格なら広い試験や統合操作を始めず、手順4で切り分け、是正した候補で検証をやり直す。
   前段が成功したら、合成候補とベースの差分から、変更箇所と直接の利用側の検証対象の和集合を選び、プロジェクトが統合の前に必須とする受理の操作までを1回の変更範囲の検証にまとめる。
   dotfilesでは範囲検証の実引数を固定し、候補外から読むファイルをmanifestへ列挙する。
   各レーンのベースコミットでの成功は統合待ちへの証拠であり、合成候補の成功とは区別する。
   ローカルの全体検証を追加せず、全体はpublish-changesの「検証とCI」へ渡す。
3. 成功した候補を、代表レーンのmanifestと`atk lane integrate`の既存の排他で一括してfast-forwardする。
   ベースが進んだ場合は最新のベースで手順1・2を行い、入力が変わった証拠だけを取り直す。
   `--restart-review`のCLI内でmergeする時も、manifestの検証はmerge後に手順2の順序で実行する。
   代表レーン以外の作業ツリーで組んだ候補は、統括の承認を得て`--candidate-record`で候補の所有登録を渡す。
   候補の所有登録は同じ所有sessionが`atk lane create`で作った登録とする（`agent-toolkit:process-wi/references/lane-integration-format.md`「マージありの統合」手順4）。
   他のレーンの担当は、原HEADが取り込まれたことを確かめ、自分の専用worktreeも成功した同じ候補へfast-forwardする。
   共通の成功証拠をmanifestの空の`verification`に対応付け、同じCLIで各自の計画・WI・選定を最終化する。
   合成候補の内容を変えず、変更範囲の検証を繰り返さない（リポジトリ固有の必須の受理操作は保つ）。
4. 検証が失敗したら、未公開の候補だけを元のベースから半分ずつ組み直して同じ失敗を切り分け、原因のレーンを返却で示す。
   両半分が成功する組合せの失敗では、相互作用するレーンの組を切り分け、一方を原因として示し、残りの合成候補の成功を確かめて取り込む。
   候補と統合先の完全OID、対象、検査順、結果を同じ記録へ対応付ける。

## 出力

`今回変更したエージェント向け文書`には、統合先worktreeで`atk run-script agent-doc-changes -- <統合前HEAD> <統合後のHEAD>`を単独実行し、終了コード0で取得したJSON配列を使う。
統合前HEADは、このレーンの短い更新の直前の統合先HEAD（所有登録の`.integration.new_base`、mergeしなかった場合は`.integration.verified_base`）とする。
`マージなし`の場合は空配列とする。
`累積で変更したエージェント向け文書`には、今回分と前回までの累積の重複のない和集合を使う。
前回までの累積は初回だけ空とする。
再統合では、委譲元が保つ前回受理済みの`agent_message_path`から累積欄を取得し、旧形式では`変更したエージェント向け文書`欄を累積として使う。
交代時も同じ原本を使い、取得できない時は回収を委譲元へ求める。

次の固定形式のみで結果を返す。

```text
統合完了
統合後のHEAD: <7文字以上の一意な短縮OID>
保存した計画ファイル: <["計画ファイル名",...]形式のJSON配列。公開の時点で計画なしで進行中のレーンは[]。入力と同じ順序で重複なし>
adoptしたWI: <ファイル名のASCIIカンマ区切り。無い場合は「なし」>
rejectしたWI: <ファイル名のASCIIカンマ区切り。無い場合は「なし」>
adoptを延期したAWIとcommit: <[{"awi":"AWIファイル名","commit":"7文字以上の一意な短縮OIDまたは実装差分が無い場合の空文字列"}]形式のJSON配列。無い場合は[]>
今回変更したエージェント向け文書: <["リポジトリ相対パス"]形式のJSON配列。無い場合は[]>
累積で変更したエージェント向け文書: <["リポジトリ相対パス"]形式のJSON配列。無い場合は[]>
```

`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。
