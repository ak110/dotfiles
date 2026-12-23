# 公開担当の起動と受領

```text
起動対象: publication.subagent.md
```

検収済み変更の採番・push・CI待機・公開後操作・延期adoptを担う役割`publication`の起動契約を示す。

## 入力

<!-- input-contract:publication:start -->
<!-- 生成元: skills/delegate/roles/publication.subagent.mdの入力と継続の宣言。手動編集しない。 -->
入力の定義はこの起動契約とagents_serverの`start`の検査が所有する。
役割固有の入力（`extra_params`）はこの契約の入力一覧で完結する。
委譲元のコンテキスト圧迫を防ぐため起動の準備で`<役割名>.subagent.md`の本文は読まず、入力はこの一覧で決め、形式の確認は`start`に任せる。
通常起動では`agents_server.start`に役割文書の`subagent_md_path`と、以下の役割固有の入力をまとめた`extra_params`を渡す。
`mode`は省略する（明示する場合は`mode: task`。役割文書のfrontmatterの`mode:`はサーバーが起動の種類を選ぶ値で、これとは別）。
全体作業契約（`agent-toolkit:work-contract/SKILL.md`）がある場合のみ、その絶対パスを`extra_params`の外の`whole_contract_path`に渡す（省略可能）。

- 必須入力名: `bump種別`、`引き継ぎ記録先`
  - サーバーが用意する入力: `引き継ぎ記録先`（本書が置き場所を指定しない限り省略できる）
- 任意入力名: `公開先`、`配備前の準備`、`プロジェクト固有の公開後の操作`、`延期adopt`、`公開対象のadopt済みAWI`、`回収するレーン`

- 定型の継続指示（`send_message`）:
  - この役割自身への定型の継続指示はない。
  - コンテキストの重複消費を防ぐため再依頼は変更差分だけを`prompt`で送り、初回の入力は再掲しない。

<!-- input-contract:publication:end -->

状態領域`process-loop/publications/`配下の`pending.md`を、定期点検が未完の公開をこの名前で探すため`引き継ぎ記録先`として必ず渡し、主作業ツリーを`cwd`にして1件ずつ直列に起動する。

`延期adopt`には、統合報告の`outcome.deferred`をJSON配列のまま渡す（例: `[{"awi":"<WIファイル名>","commit":"<実装の完全OID>"}]`）。
先に済ませる公開工程がある場合は`引き継ぎ記録先`に順序と対象を記す。
`回収するレーン`は送信後に回収してよい所有登録の絶対パスで渡す。

## 起動

`agents_server`の`start`で`subagent_md_path`に`publication`を指定して起動する。

## 直接実行

メインが直接公開する場合も同じ認可確認・`publish-candidate`または`publish-changes`手順・延期adopt判定を適用し、`agent-toolkit:publish-changes/SKILL.md`「公開状態の4項目」とCI通過を検収する。
公開記録は`agent-toolkit:delegate/roles/publication.subagent.md`「公開記録の完了」に従って改名する。

<!-- return-contract:publication:start -->
<!-- 生成元: skills/delegate/roles/publication.subagent.md「出力」。手動編集しない。 -->
## 公開担当の返却契約

オーケストレーターが今回の先行公開に割り当てたWIを公開し、同じ公開OIDでCIの成否が確定したときだけ、`先行公開の証拠: {"repository":"<リポジトリ識別子>","branch":"<実際のpush先ブランチ>"}` の1行を末尾に加える。
CI成功後の反映中断時も同証拠・`ベースbranchのHEAD`・`CIで検証したcommit`・`CIの結果: CI成功`を残し、dotfilesでは`docs/development/operations-services.md`のホスト別確認結果も`実行した公開工程`へ含める。

成功時は次の固有形式のみを返す。
`延期adopt`のうち観測だけが残る項目は`実行した公開工程`に`- 反映後の観測だけが残るAWI: {"対象":"<登録名>","AWI":["<AWIファイル名>"]}`を独立した1行で添える（系統ありは`<登録名>@<系統>`）。
未反映の操作や再実装が残る項目は除く。

```text
公開完了
全体検証: <全体検証をCIの結果で判定した場合は「CI判定」。CIが実行しない集合を確定できない場合、CI定義なし、CI実行対象外で、publish-changes「検証とCI」手順2が定める範囲をローカルで検証し成功した場合は「ローカル成功」>
CIで検証したcommit: <CI対象commitの7文字以上の一意な短縮OID。CI定義なし・CI実行対象外なら不在・非生成を確かめたcommitの短縮OID>
公開先: <照合済みの実リポジトリ識別子と宛先の完全ref>
ベースbranchのHEAD: <今回pushした公開単位の完全OID。後続の統合で進んだHEADとは区別する>
CIの結果: <CI成功|CI定義なし|CI実行対象外。後二者は共通判定の不在・非生成の証拠とローカル検証の成功を確認した場合だけ返す>
ベースbranchの状態: <`agent-toolkit:publish-changes/SKILL.md`「公開状態の4項目」が成立した場合は「公開済み」。それ以外は項目名>
版数: <更新後のバージョンまたは「bump不要」>
レビューコメントの確認: <公開先の規範が求める場合のみ。確認した公開先（repository・ref）と今回pushした完全OID、コメントの所在、重大度ごとの件数、未処置の指摘の有無、うちプロジェクトの規範がマージを止める区分の未処置件数。確認できなかった場合は未確認と理由>
実行した公開工程: <実行した工程と対象。`全体検証`が「ローカル成功」なら実行した検証のコマンドと選んだ範囲の根拠、終了コードおよび警告の有無、「CI判定」ならpush前に実行したCIが実行しないチェックと全体走査のチェックのコマンド、終了コードおよび警告の有無と、その集合を求めた根拠（プロジェクト規範の定めまたはpublish-changesの「検証とCI」手順2が定める4つの比較（CIの実行設定、有効なチェック、参照設定、実行環境）の結果）を必ず挙げる。`CIの結果`が`CI定義なし`なら、`agent-toolkit:publish-changes/SKILL.md`「公開先に対応するCI定義の判定」で使ったforge・repository・commitと不在の取得・コマンド・終了状態・結果も挙げる。プロジェクトの手順書がpush前に個別の結果を求めるチェックは、それぞれの実行結果か、同じtreeでそのチェック自身が成功した記録の所在を示す。それ以外に同じtreeで実行済みのため省いたチェックは実行済みの結果の所在を、publish-changes「検証とCI」手順3の比較で省いたチェックと待ちを選んだ工程はその根拠を挙げる。無い場合は「なし」>
延期後にadoptしたAWI: <実際にadoptしたAWIファイル名のJSON文字列配列。反映後の新プロセスでしか観測できない条件が残る項目と、観測が完成条件を満たさなかった項目を含めない。無い場合は[]>
```

未修正のCI失敗放置を防ぐためCI失敗が確定し委譲元の修正手配が要るときは次の形式のみを返し、失敗したcommitの公開を完了扱いにしない。

```text
続行できない区分: owner_input
続行できない理由: CIの失敗が確定し、委譲元による修正手配が必要
CIの結果: CI修正待ち
CIで検証したcommit: <失敗したCIの対象commitの完全OID（元の待機が固定した公開先のref・SHAのrun）>
公開先: <照合済みの実リポジトリ識別子と宛先の完全ref>
ベースbranchのHEAD: <今回pushしたcommitの完全OID>
失敗job: <失敗した検査名>
診断: <失敗の内容と分かっている原因>
CI記録: <既存のCI記録の所在>
残る工程: <残る監視と延期adoptの対象>
再開位置: agent-toolkit:process-wi/SKILL.md「CI修正」
```

起動時に届いた「返却形式の受け渡し」に従う（届いていない時だけ`agent-toolkit:delegate/references/subagent.md`を読む）。
`CI実行対象外`は`wait_ci.py`終了8の出力とローカル検証成功を記し、CI照会不能や前提不足は`agent-toolkit:publish-changes/SKILL.md`「公開工程の続行不能の受渡し」で返す。
<!-- return-contract:publication:end -->
