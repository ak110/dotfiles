# レーンの統合の入出力契約

統合の許可・前・後・回復・受領の手順は `agent-toolkit:process-wi/SKILL.md`「レーンの統合」にあり、本書は起動と返却の契約だけを持つ。

公開操作の引数・manifest・診断の仕様は `atk lane integrate --help`、 `atk wi-processing-lists --help`、 `atk lane delete --help` と入力検査のエラーにある。

## 統合の起動

```text
起動対象: lane-integration.subagent.md
```

<!-- input-contract:lane-integration:start -->
<!-- 生成元: skills/delegate/roles/lane-integration.subagent.mdの入力と継続の宣言。手動編集しない。 -->
この担当は`start`で起動せず、起動中の`exec`の担当の同じthreadへ`send_message`の`instruction: 統合開始`で入力を送る。
入力の定義はこの契約と`exec`の役割文書の継続`統合開始`の宣言が所有し、形式の確認は`send_message`に任せる。
起動の準備で`<役割名>.subagent.md`の本文は読まず、以下の入力だけを`extra_params`に渡す。
同じthreadを続けられない時は`agent-toolkit:delegate/roles/exec.parent.md`「入力」で`exec`の担当を新しく起動する。

- 必須入力名: `統合区分`、`実行レビュー済みHEAD`、`計画ファイル名一覧`、`AWI終了区分`、`書込担当一覧`
- 任意入力名: `完成条件証拠`、`プロジェクト固有の公開後の操作の順序`

- 定型の継続指示（`send_message`）:
  - この役割自身への定型の継続指示はない。

<!-- input-contract:lane-integration:end -->

<!-- return-contract:lane-integration:start -->
<!-- 生成元: skills/delegate/roles/lane-integration.subagent.md「出力」。手動編集しない。 -->
### 統合の返却契約

`今回変更したエージェント向け文書`は、統合先worktreeで`atk run-script agent-doc-changes -- <統合前HEAD> <統合後のHEAD>`を単独実行して終了コード0で得たJSON配列とする（`マージなし`は空配列）。
統合前HEADは所有登録の`.integration.new_base`（mergeしなかった場合は`.integration.verified_base`）とする。
`累積で変更したエージェント向け文書`は、今回分と前回までの累積（初回は空）の重複の無い和集合とする。
再統合と交代では前回受理済みの`agent_message_path`から累積欄を取り（旧形式は`変更したエージェント向け文書`欄）、取れなければ委譲元へ求める。

次の固定形式のみで結果を返す。

```text
統合完了
統合後のHEAD: <7文字以上の一意な短縮OID>
保存した計画ファイル: <["計画ファイル名",...]形式のJSON配列。公開の時点で計画なしで進行中のレーンは[]。入力と同じ順序で重複なし>
adoptしたWI: <ファイル名のASCIIカンマ区切り。無い場合は「なし」>
rejectしたWI: <ファイル名のASCIIカンマ区切り。無い場合は「なし」>
adoptを延期したAWIとcommit: <[{"awi":"AWIファイル名","commit":"7文字以上の一意な短縮OIDまたは実装差分が無い場合の空文字列"}]形式のJSON配列。無い場合は[]>
今回変更したエージェント向け文書: <["リポジトリ相対パス"]形式のJSON配列。無い場合は[]>
累積で変更したエージェント向け文書: <["リポジトリ相対パス"]形式のJSON配列。無い場合は[]>
```

`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。
<!-- return-contract:lane-integration:end -->
