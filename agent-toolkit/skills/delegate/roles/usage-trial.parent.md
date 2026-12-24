# 使い手の試行の起動と受領

```text
起動対象: usage-trial.subagent.md
```

画面以外の公開インターフェース（CLI・MCP・スキル引数・API）を事前知識のない使い手に試行させ、誤用や説明不足を公開前に見つける契約を示す。

## 起動

`agents_server`の`start`で`subagent_md_path`に`usage-trial`を指定して起動する。

## 入力

<!-- input-contract:usage-trial:start -->
<!-- 生成元: skills/delegate/roles/usage-trial.subagent.mdの入力と継続の宣言。手動編集しない。 -->
- 必須入力名: `目的`、`開始状態`、`引き継ぎ記録先`
  - サーバーが用意する入力: `引き継ぎ記録先`（本書が置き場所を指定しない限り省略できる）

- 定型の継続指示（`send_message`）:
  - この役割自身への定型の継続指示はない。

- `目的`: 使い手が達成したい結果（使うコマンド名や確認項目は含めない）。
- `開始状態`: 試行場所・利用可能な資源・隔離領域・変更禁止範囲。

<!-- input-contract:usage-trial:end -->

コマンド名や正解手順を伏せた達成`目的`と隔離済みの`開始状態`を渡して起動し、見つかった誤用・中断原因を修正した際は学習のない新規担当で再試行する。
「分からない」「不安」という評価を画面の文の追加で直す前に、`agent-basics:ui-ux-standards/SKILL.md`「作成時の判断」の2を当てる。
