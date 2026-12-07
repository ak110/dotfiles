# 自動コードレビュー監査

オーケストレーターと監査担当は、Copilotの指摘とDependabotのアラートを選定と並行して判定し、実害のあるものだけを是正へ回す。
起動時の状態だけを対象とし、新しいレビューを要求・待機しない。
監査担当はCopilotの取得・判定・GitHubへの記録を役割文書`copilot-review-audit`で行い、Dependabotは本書の判定に従う。

## オーケストレーターの手順

1. WI選定の前に、GitHub上の対象リポジトリで`atk review-audit pending`を実行する。
   3つの件数が全て0なら監査担当を起動せず、件数を省略の根拠として完了報告へ渡す。
   1件以上か、失敗・解釈不能なら監査担当を起動し、選定・レーン起動は監査の終了を待たない。
   公開工程の開始時に、公開単位と監査対象を対応付け、公開候補の判定に影響し得るか未判定の監査だけ完了を待つ。
   無関係と根拠付きで判定した監査は公開から切り離し、起動元が別に回収する。
   選定とレーンの作業は、監査で止めると監査が無い時より遅れるだけのため待たせない。
   同じ契機（process-loopの同じturnなど）で同じリポジトリの`pending`を取得済みなら、その保存先を使って取り直さない。
2. 監査担当は「監査担当の起動」の契約で起動する。
   `pending取得結果`はpendingの保存先の絶対パスで、失敗・解釈不能なら`なし`を渡す。
3. 返却を受けたら、却下はAPI成功・番号一致・`state=dismissed`を確かめた番号だけを処置済みとし、未markの番号は次の監査で取り直す。
   要修正の項目は、同じセッションで直すかAWIへ記録するかを確定する。
   機能無効・権限不足で取得できなかった状態は完了報告へ渡す。

## 監査担当の起動

```text
起動対象: copilot-review-audit.subagent.md
```

<!-- input-contract:copilot-review-audit:start -->
<!-- 生成元: skills/delegate/roles/copilot-review-audit.subagent.mdの入力と継続の宣言。手動編集しない。 -->
入力の定義はこの起動契約とagents_serverの`start`の検査が所有する。
役割固有の入力（`extra_params`）はこの契約の入力一覧で完結する。
起動の準備で`<役割名>.subagent.md`の本文は読まず、入力はこの一覧で決め、形式の確認は`start`に任せる。
通常起動の前に`agent-toolkit:work-contract/SKILL.md`に従う全体作業契約を用意する。
`agents_server.start`に役割文書の`subagent_md_path`と、以下の役割固有の入力をまとめた`extra_params`を渡す。
`mode`は省略する（明示する場合は`mode: task`。役割文書のfrontmatterの`mode:`はサーバーが起動の種類を選ぶ値で、これとは別）。
全体作業契約の絶対パスは`extra_params`の外の`whole_contract_path`に渡す。

- 必須入力名: `pending取得結果`、`引き継ぎ記録先`

- 定型の継続指示（`send_message`）:
  - この役割自身への定型の継続指示はない。
  - 再依頼は`prompt`で送り、初回の入力を再掲しない。

<!-- input-contract:copilot-review-audit:end -->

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

`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。
取得不能の理由には、失敗したコマンド、終了コードと取得できなかった範囲を記す。
<!-- return-contract:copilot-review-audit:end -->

## 監査担当のDependabot判定

Copilotの監査を終えた同じ実行で、`default_branch`の確認SHAを1つ固定し、取得・比較・却下・markの全てに使う。
`pending取得結果`が`なし`なら`atk review-audit pending`を自ら実行し、失敗なら未観測として返す。
機能無効・権限不足・取得成功の0件を区別する。

| 区分 | 条件 | 処置 |
| --- | --- | --- |
| 誤検知 | 確認SHAに`manifest_path`が無い（404だけを不在とする） | 却下 |
| 是正済み | 確認SHAのロックファイルで解決済みのバージョンが修正済み以上 | 却下 |
| 反映待ち | 確認SHAは未修正で、ベースブランチだけ修正済み | openのまま記録 |
| 要修正 | 脆弱なバージョンが残る、修正版が無い、比較できない | openのまま記録し報告 |

- 比較はそのエコシステムの規則（semver、PEP 440など）で行い、依存の指定範囲だけで修正済みとしない。
- 却下（`atk review-audit pending --help`）のコメントは280文字以内でmanifest・package・確認SHA・両バージョン（不在ならその旨）を書き、キュー項目の識別子は書かない。
  投稿前にreview-external-writesで点検する。
- 却下の認可はユーザーの指示（「要らないのは閉じちゃって」「今後も＆他プロジェクトも同様の対応をするようにしといてね」）による。
  反映待ち・要修正はopenのまま保ち、誤って却下したら`state=open`へ戻す。
- 処置を確かめた却下と、判定を終えた反映待ち・要修正だけを確認SHA付きで`atk review-audit mark`する。
  却下の失敗と未判定はmarkせず、理由と再取得の条件を返す。
