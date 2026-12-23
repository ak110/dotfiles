# 実行レビュー担当の起動とレビュー修正

```text
起動対象: exec-review.subagent.md
```

統合・公開前に実装者と別コンテキストで原要求の充足と過剰追加の有無を検収する役割`exec-review`の起動契約を示す（全体手順は`agent-toolkit:exec-review/SKILL.md`）。

## 起動

`agents_server`の`start`で`subagent_md_path`に`exec-review`を指定して起動する。

## 入力

<!-- input-contract:exec-review:start -->
<!-- 生成元: skills/delegate/roles/exec-review.subagent.mdの入力と継続の宣言。手動編集しない。 -->
入力の定義はこの起動契約とagents_serverの`start`の検査が所有する。
役割固有の入力（`extra_params`）はこの契約の入力一覧で完結する。
委譲元のコンテキスト圧迫を防ぐため起動の準備で`<役割名>.subagent.md`の本文は読まず、入力はこの一覧で決め、形式の確認は`start`に任せる。
通常起動では`agents_server.start`に役割文書の`subagent_md_path`と、以下の役割固有の入力をまとめた`extra_params`を渡す。
`mode`は省略する（明示する場合は`mode: task`。役割文書のfrontmatterの`mode:`はサーバーが起動の種類を選ぶ値で、これとは別）。
全体作業契約（`agent-toolkit:work-contract/SKILL.md`）がある場合のみ、その絶対パスを`extra_params`の外の`whole_contract_path`に渡す（省略可能）。

- 必須入力名: `レビュー基準`、`引き継ぎ記録先`
  - サーバーが用意する入力: `引き継ぎ記録先`（本書が置き場所を指定しない限り省略できる）
- 任意入力名: `計画`、`CI記録`、`WI記録`、`review_contract`、`評価用WI原本`、`修正系列の開始時のHEAD`、`原因commitOID`、`開始時のHEAD`
- 任意入力名: `対象HEAD`、`レーン識別子`、`レビュー種別`、`round`、`対象ファイル限定`、`Git管理外の変更`、`前回確認版`、`担当モデル`、`rewrite_map`
- 任意入力名: `受理済みの完成条件証拠`、`検証結果の返却原本`

- 定型の継続指示（`send_message`）:
  - `再レビューせよ`
    - 必須: `round`
    - 任意: `対象HEAD`、`review_contract`、`rewrite_map`、`検証結果の返却原本`

<!-- input-contract:exec-review:end -->

単一AWIレビューでは`レビュー基準: WI`・`WI記録`・`開始時のHEAD`・`対象HEAD`だけで起動でき、`計画`や`review_contract`は省略できる（WIなし差分は`WI記録: 記録なし`と`review_contract`を渡す）。

## 受領時に確かめること

- `レビューHEAD`が依頼した対象HEADと一致する。
- `読者別探索`に、変えた文書の確認結果か省いた理由がある。
- 直した不具合ごとに`残る経路:`の行がある。
- 完成条件とユーザーの要求が全部判定され、`達成`でない行には、未解決の指摘か、満たさなくてよい区分と理由がある。
- 根拠は、判定を左右する行を現物と突き合わせる。
