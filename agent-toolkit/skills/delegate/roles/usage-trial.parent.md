# 使い手の試行の起動と受領

```text
起動対象: usage-trial.subagent.md
```

使い手の試行は、画面以外の公開インターフェース（CLI・MCPツール・スキル起動入力・公開API）を事前知識のない使い手に実際に使わせ、想定外の誤用やつまずきを公開前に見つける。

## 起動

1. 公開インターフェースの新設や使い方（引数・入出力・エラー・説明文）の変更時に起動する（細かな文言修正のみや`ui-ux-review`が扱う画面変更は対象外）。
2. 使い手の種類・独立した使い方・対象エージェント種別（Claude CodeとCodexの双方が使うCLI・MCPはそれぞれの候補モデル`model_type`で別起動）ごとに担当を分ける。
3. `agents_server`の`start`へ、`subagent_md_path`に`usage-trial`（未反映の改訂版ロールを試すときは作業ツリー内の対象ロール文書ファイルの絶対パス）、`extra_params`に次節の値を渡す。
   想定への誘導を防ぐため`目的`にはコマンド名や確認項目を書かず、共有状態を変えうる試行は隔離した状態領域を`開始状態`に用意する。

## 入力

<!-- input-contract:usage-trial:start -->
<!-- 生成元: skills/delegate/roles/usage-trial.subagent.mdの入力と継続の宣言。手動編集しない。 -->
入力の定義はこの起動契約とagents_serverの`start`の検査が所有する。
役割固有の入力（`extra_params`）はこの契約の入力一覧で完結する。
委譲元のコンテキスト圧迫を防ぐため起動の準備で`<役割名>.subagent.md`の本文は読まず、入力はこの一覧で決め、形式の確認は`start`に任せる。
通常起動の前に`agent-toolkit:work-contract/SKILL.md`に従う全体作業契約を用意する。
`agents_server.start`に役割文書の`subagent_md_path`と、以下の役割固有の入力をまとめた`extra_params`を渡す。
`mode`は省略する（明示する場合は`mode: task`。役割文書のfrontmatterの`mode:`はサーバーが起動の種類を選ぶ値で、これとは別）。
全体作業契約の絶対パスは`extra_params`の外の`whole_contract_path`に渡す。

- 必須入力名: `目的`、`開始状態`、`引き継ぎ記録先`

- 定型の継続指示（`send_message`）:
  - この役割自身への定型の継続指示はない。
  - コンテキストの重複消費を防ぐため再依頼は変更差分だけを`prompt`で送り、初回の入力は再掲しない。

- `目的`: 使い手が達成したいこと。
  試行の誘導による見落としを防ぐため、確かめる項目・期待する使い方・使うべきコマンドやツールの名前は含めず達成目的だけを渡す。
- `開始状態`: 試行を始める場所と、使い手が最初から持つもの（作業ディレクトリ、起動済みのサービス、使ってよい認証情報、隔離した状態領域など）と、変えてはいけない範囲。
- `引き継ぎ記録先`: managed-temp配下に作る記録ファイルの絶対パス。

<!-- input-contract:usage-trial:end -->

<!-- return-contract:usage-trial:start -->
<!-- 生成元: skills/delegate/roles/usage-trial.subagent.md「出力」。手動編集しない。 -->
## 使い手の試行の返却契約

役割固有の結果は次の形式のみを返し、共通返却契約で求める行は同契約に従って返す（`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」）。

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

## 受領

1. `不具合`は再現手順または現物確認で原因を確かめる（確認不能なら候補記録にとどめる）。
   `使い勝手`と合わせて`agent-basics:reviewee-standards/SKILL.md`「修正要否の立証」で誤用・中断・手戻りを生む項目だけを採用し、修正と回帰試験（`agent-basics:testing-standards/references/test-scope.md`「差分検証と受入シナリオ探索」）へつなぐ。
2. 修正後は学習済みの前回担当へ追送すると初見の検証にならないため、同じ`目的`と`開始状態`で新しい担当を起動し直して解消を確かめる。
