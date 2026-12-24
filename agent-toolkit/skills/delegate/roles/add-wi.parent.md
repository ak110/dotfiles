# WI投入担当の起動と受領

```text
起動対象: add-wi.subagent.md
```

主コンテキストの圧迫を防ぐため、WIの調査・起草・保存をWI投入担当へ委譲する契約を示す。

## 入力

<!-- input-contract:add-wi:start -->
<!-- 生成元: skills/delegate/roles/add-wi.subagent.mdの入力と継続の宣言。手動編集しない。 -->
- 必須入力名: `投入する要求`、`引き継ぎ記録先`
  - サーバーが用意する入力: `引き継ぎ記録先`（本書が置き場所を指定しない限り省略できる）
- 任意入力名: `投入経路`

- 定型の継続指示（`send_message`）:
  - `保存開始`
    - 必須: `要求識別子`
    - 任意: なし

<!-- input-contract:add-wi:end -->

### 渡す入力

- `投入する要求`: managed-temp内のUTF-8ファイル絶対パス（要求ごとに識別子・`投入先:`のリポジトリとAWI/UWI種別・趣旨・`確定した要件`・`委譲元の判断`・`source`・`確定済みの観測`・逐語発話を記載）。
- `投入経路`: 担当自身が`wi-draft-review`から保存まで行う場合は`専念型`、委譲元が原稿を検収してから`保存開始`を送る場合は省略（付随型）とする。

## 起動

`agents_server`の`start`で`subagent_md_path`に`add-wi`を指定して起動する。

## 起動方法

1. `agent-toolkit:draft-wi/SKILL.md`「AWIの粒度と統合」に従い、関連する要求組は同一担当へまとめて`agents_server.start`（`subagent_md_path: "add-wi"`、`cwd`: 投入先worktree）で起動する。
2. 返却された原稿・既存WIの扱い・未決の点・保存したファイル名とpushの反映を確かめ、付随型では検収合格分へ`instruction: 保存開始`を送る。
