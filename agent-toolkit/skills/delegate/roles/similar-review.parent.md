# 類似見直し担当の起動と受領

```text
起動対象: similar-review.subagent.md
```

不具合の起点1件だけでなく同原因・同仕組みの箇所を網羅走査するため、起点場所を伏せた`判定規則`・`母集団`・`判定基準`を渡して独立走査させる契約を示す。

## 起動

`agents_server`の`start`で`subagent_md_path`に`similar-review`を指定して起動する。

## 入力

<!-- input-contract:similar-review:start -->
<!-- 生成元: skills/delegate/roles/similar-review.subagent.mdの入力と継続の宣言。手動編集しない。 -->
入力の定義はこの起動契約とagents_serverの`start`の検査が所有する。
役割固有の入力（`extra_params`）はこの契約の入力一覧で完結する。
委譲元のコンテキスト圧迫を防ぐため起動の準備で`<役割名>.subagent.md`の本文は読まず、入力はこの一覧で決め、形式の確認は`start`に任せる。

- 必須入力名: `判定規則`、`母集団`、`判定基準`

- 定型の継続指示（`send_message`）:
  - この役割自身への定型の継続指示はない。
  - コンテキストの重複消費を防ぐため再依頼は変更差分だけを`prompt`で送り、初回の入力は再掲しない。

<!-- input-contract:similar-review:end -->

返却された検索式・件数・分類結果を検収し、起点自体が検出されていることを確かめて`類似見直し:`記録へ反映する。

<!-- return-contract:similar-review:start -->
<!-- 生成元: skills/delegate/roles/similar-review.subagent.md「出力」。手動編集しない。 -->
## 類似見直し担当の返却契約

次の形式のみを返す。
起動時に届いた「返却形式の受け渡し」に従う（届いていない時だけ`agent-toolkit:delegate/references/subagent.md`を読む）。

```text
状態: completed
検索記録: <各段の母集団・式・件数と単位、個別判定、再取得に使う保存出力の絶対パス>
分類結果: <該当・保留・非該当の候補数と各所在・根拠の参照先>
調査の限界: <未取得範囲、期間外、未確認事項。なければ「なし」>
```

補助的な広域走査で見つかった記録を取得できない場合は、許された所在確認を尽くし、取得済みの検索・分類結果と未取得範囲を`調査の限界`へ記して正常結果を返す（未取得範囲の不在・網羅性・期間外は未確認として扱う）。
指定された起点記録、要求・認可の確定、採否・原因の確定に不可欠な原記録が欠ける場合は、共通返却契約の続行できない区分と理由に必要な入力と再開条件を記し、取得済みの結果も返す。
<!-- return-contract:similar-review:end -->
