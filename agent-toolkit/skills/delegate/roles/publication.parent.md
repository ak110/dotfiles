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

## 受領時に確かめること

- `公開先`・`ベースbranchのHEAD`・`CIの結果`が、依頼した公開の範囲と一致する。
  `CI定義なし`・`CI実行対象外`では、手元の検証の成功が記録にある。
- `残る作業`・`先行公開の証拠:`・`反映後の観測だけが残るAWI:`の対象に、次の担当か契機がある。
- `CI修正待ち`なら、`agent-toolkit:publish-changes/SKILL.md`「CI修正」に従って修正を手配する。
- `ユーザー操作依頼:`があれば、そのturnにユーザーへ通知する。
