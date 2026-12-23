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
入力の定義はこの起動契約とagents_serverの`start`の検査が所有する。
役割固有の入力（`extra_params`）はこの契約の入力一覧で完結する。
委譲元のコンテキスト圧迫を防ぐため起動の準備で`<役割名>.subagent.md`の本文は読まず、入力はこの一覧で決め、形式の確認は`start`に任せる。
通常起動では`agents_server.start`に役割文書の`subagent_md_path`と、以下の役割固有の入力をまとめた`extra_params`を渡す。
`mode`は省略する（明示する場合は`mode: task`。役割文書のfrontmatterの`mode:`はサーバーが起動の種類を選ぶ値で、これとは別）。
全体作業契約（`agent-toolkit:work-contract/SKILL.md`）がある場合のみ、その絶対パスを`extra_params`の外の`whole_contract_path`に渡す（省略可能）。

- 必須入力名: `目的`、`開始状態`、`引き継ぎ記録先`
  - サーバーが用意する入力: `引き継ぎ記録先`（本書が置き場所を指定しない限り省略できる）

- 定型の継続指示（`send_message`）:
  - この役割自身への定型の継続指示はない。
  - コンテキストの重複消費を防ぐため再依頼は変更差分だけを`prompt`で送り、初回の入力は再掲しない。

- `目的`: 使い手が達成したい結果（使うコマンド名や確認項目は含めない）。
- `開始状態`: 試行場所・利用可能な資源・隔離領域・変更禁止範囲。

<!-- input-contract:usage-trial:end -->

コマンド名や正解手順を伏せた達成`目的`と隔離済みの`開始状態`を渡して起動し、見つかった誤用・中断原因を修正した際は学習のない新規担当で再試行する。

<!-- return-contract:usage-trial:start -->
<!-- 生成元: skills/delegate/roles/usage-trial.subagent.md「出力」。手動編集しない。 -->
## 使い手の試行の返却契約

役割固有の結果は次の形式のみを返し、共通返却契約で求める行は同契約に従って返す（起動時に届いた「返却形式の受け渡し」。届いていない時だけ`agent-toolkit:delegate/references/subagent.md`を読む）。

```text
判定: 到達 | 一部 | 未到達
記録: <観測の原本の絶対パス>
経路: <目的に向けて実際に使った入口と操作の順>
不具合:
- <契約どおりに動かない事象> | 再現: <コマンドと出力の所在>
使い勝手:
- <迷い | 誤用 | 手戻り | 説明の不足> | <起きた場面と、その時に読んだ説明>
```

該当がない欄は`- なし`と書く。
<!-- return-contract:usage-trial:end -->
