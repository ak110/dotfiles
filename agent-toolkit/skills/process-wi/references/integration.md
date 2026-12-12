# レーンの統合の入出力契約

統合の許可・前・後・回復・受領の手順は `agent-toolkit:process-wi/SKILL.md`「レーンの統合」にあり、本書は起動と返却の契約だけを持つ。

公開操作の引数・manifest・診断の仕様は `atk lane integrate --help`、 `atk wi-processing-lists --help`、 `atk lane delete --help` と入力検査のエラーにある。

同じレーンの次の部分統合では、前回保存した計画を同じ保存コマンドで指定しても、保存の記録で計画と付属記録の一致を確かめられれば再保存しない。
前回済ませたWIの採否も、同じ操作で現在の状態と一致するときは繰り返さない。
再利用では理由を含む元の処理結果を保ち、新しいメモは保存しない。
採用に関連付けるcommitを変更する入力は同じ操作に含まない。
内容が異なるか前回の保存を確認できない場合はGit統合前に止まる。
診断に従って差の原因を確認し、同じ保存済み計画を使う場合は `commands: []` と `saved` に保存先の絶対パスを指定する。
次の統合へ残すWIは `wis` に並べたまま、今回の `processed_wis` から外す（`atk lane integrate --help` の「処置済みWI」）。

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

統合の結果は`atk lane report --record <所有登録> --file <報告のJSON>`の`integrated`で報告する（形は`--schema`で確かめる）。
`integrated_head`は統合後の統合先branchの先端、`head`は`--reviewed-head`の承認HEADではなく報告時点のレーンのbranchの先端とする。
`outcome`は、保存した計画ファイル名（入力と同じ順序で重複なし。計画なしで進行中のレーンは空）、adopt・rejectしたWI、adoptを延期したAWIと実装commit（実装差分がなければ空文字列）、エージェント向け文書とする。
`outcome.agent_docs`は、統合先worktreeで`atk run-script agent-doc-changes -- <統合前HEAD> <統合後のHEAD>`を単独実行して終了コード0で得たJSON配列とする。
`マージなし`と集約の代表以外のレーンは空配列とする（合成候補の文書は代表の報告が含む）。
統合前HEADは所有登録の`.integration.new_base`（手動統合で所有登録にない場合は手動統合直前の統合先HEAD）とする。
`outcome.agent_docs_total`は、今回分と前回までの累積（初回は空）の重複のない和集合とし、再統合と交代では前回受理済みの報告から取り、取れなければ委譲元へ求める。

報告を保存したら、最終応答には次の形式だけを返す。

```text
統合完了
報告: <atk lane reportが返した報告ファイルの絶対パス>
```

`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。
<!-- return-contract:lane-integration:end -->
