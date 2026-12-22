# Copilotレビュー指摘の事後監査

マージ済みまたは公開対象のPRに付いたGitHub Copilot等の自動レビュー指摘とDependabot警告を回収し、対応要否を判定する手順を定める。

`atk review-audit pending --repo <owner/repo>`の結果（同じ契機の取得分は再利用）で3件数がすべて0なら監査を省く。
機能無効・権限不足は未取得として報告する。
1件以上か取得・解釈失敗なら下記の契約で選定と並行して起動し、公開候補に影響し得る監査は公開前に処置を確定する。
返却の却下結果はAPI成功・番号一致・`state=dismissed`を照合し、要修正は同じ実行で直すかAWIへつなぐ。

不要なアラートを今後も他プロジェクトでも閉じるよう指示したユーザーの監査対象では、その既存認可を使う。

## 監査担当の起動契約

```text
起動対象: copilot-review-audit.subagent.md
```

### 入力

<!-- input-contract:copilot-review-audit:start -->
<!-- 生成元: skills/delegate/roles/copilot-review-audit.subagent.mdの入力と継続の宣言。手動編集しない。 -->
入力の定義はこの起動契約とagents_serverの`start`の検査が所有する。
役割固有の入力（`extra_params`）はこの契約の入力一覧で完結する。
委譲元のコンテキスト圧迫を防ぐため起動の準備で`<役割名>.subagent.md`の本文は読まず、入力はこの一覧で決め、形式の確認は`start`に任せる。
通常起動では`agents_server.start`に役割文書の`subagent_md_path`と、以下の役割固有の入力をまとめた`extra_params`を渡す。
`mode`は省略する（明示する場合は`mode: task`。役割文書のfrontmatterの`mode:`はサーバーが起動の種類を選ぶ値で、これとは別）。
全体作業契約（`agent-toolkit:work-contract/SKILL.md`）がある場合のみ、その絶対パスを`extra_params`の外の`whole_contract_path`に渡す（省略可能）。

- 必須入力名: `pending取得結果`、`引き継ぎ記録先`

- 定型の継続指示（`send_message`）:
  - この役割自身への定型の継続指示はない。
  - コンテキストの重複消費を防ぐため再依頼は変更差分だけを`prompt`で送り、初回の入力は再掲しない。

<!-- input-contract:copilot-review-audit:end -->

- `pending取得結果`: 事前取得した未判定指摘JSONの絶対パス、または`なし`。
- `引き継ぎ記録先`: managed-temp配下の記録ファイル絶対パス。

<!-- return-contract:copilot-review-audit:start -->
<!-- 生成元: skills/delegate/roles/copilot-review-audit.subagent.md「出力」。手動編集しない。 -->
### 監査担当の返却契約

監査が完了した場合は次の形式のみを返す。

```text
状態: completed
指摘の分類: <全Pull RequestのCopilot由来のreview本文と、未解決threadを持つPull RequestのCopilot由来のinline commentごとの所在、分類および処置>
要修正の指摘: <要修正と分類した指摘の所在と対処案。無い場合は「なし」>
GitHubへの書き込み: <返信、threadの解決およびコメント投稿の結果と、非0で終了した書き込み。無い場合は「なし」>
記録したreview本文: <`atk review-audit mark`で記録したreview本文のdatabaseId。無い場合は「なし」>
取得対象外のPull Request: <inline commentの取得対象へ入らなかったPull Request番号。無い場合は「なし」>
代替取得で除いた判定済み: <GraphQLで代替取得した場合に、判定済みとして除いたdatabaseIdの一覧と件数。代替取得しなかった場合は「なし」>
Dependabotアラートの判定: <番号、default_branch、確認SHA、manifest/package、解決済みのバージョン・修正済みのバージョン、判定区分、処置。API終了コードと応答number/state、未処置の理由と次回再取得を含む。無い場合は「なし」>
要修正のDependabotアラート: <番号、マニフェスト、パッケージ、修正済みのバージョンと対処案。無い場合は「なし」>
記録したDependabotアラート: <確認SHA付きmarkが成功した番号と確認SHA。却下失敗・未判定は含めない。無い場合は「なし」>
Dependabotアラートの取得状態: <取得できた場合は「取得済み」。機能無効または権限不足で取得できなかった場合はその状態と理由>
```

起動時に届いた「返却形式の受け渡し」に従う（届いていない時だけ`agent-toolkit:delegate/references/subagent.md`を読む）。
取得不能の理由には、失敗したコマンド、終了コードと取得できなかった範囲を記す。
<!-- return-contract:copilot-review-audit:end -->
