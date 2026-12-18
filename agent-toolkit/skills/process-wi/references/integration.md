# レーンの統合の入出力契約

統合の許可・前・後・回復・受領の手順は `agent-toolkit:process-wi/SKILL.md`「レーンの統合」にあり、本書は起動と返却の契約だけを持つ。

公開操作の引数・manifest・診断の仕様は `atk lane integrate --help`、 `atk wi-processing-lists --help`、 `atk lane delete --help` と入力検査のエラーにある。

同じレーンの次の部分統合では、前回保存した計画を同じ保存コマンドで指定しても、保存の記録で計画と付属記録の一致を確かめられれば再保存しない。
前回済ませたWIの採否も、同じ操作で現在の状態と一致するときは繰り返さない。
内容が異なるか前回の保存を確認できない場合はGit統合前に止まる。
停止した場合は、診断に出たファイルと保存済み原本との差を確認する。
診断が取得済みと示す場合は、その取得先の計画本体と付属記録を保存時の原本と照合し、採用する差分を残す。
取得記録のない作業コピーの場合は、残っている計画本体と付属記録を別の場所に退避する。
`atk wi-processing-lists checkout <保存先の絶対パス>`で計画を取得し直し、退避した内容と照合して採用する差分だけを取得先に適用する。
`atk wi-processing-lists commit <取得した計画本体の絶対パス>`で保存し、保存先の本体と付属記録を確認する。
確認した保存版を使う場合は `commands: []` と `saved` に保存先の絶対パスを指定する。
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

### AWI終了区分

統合の指示の`AWI終了区分`に指定する値と、レーン担当がmanifestの対象WIの行へ置くコマンドの対応は次のとおりとする。

- `終了しない`: `commands: []`で状態を変えず、`processed_wis`に入れない。
- `延期adopt`: `commands: []`で`processed_wis`に入れない。
  統合の前に保存する再開記録は`agent-toolkit:process-wi/SKILL.md`「反映後の観測と効果記録」の延期adoptの項に従う。
- `上流待ちで差し戻す`: オーケストレーターが添えた上流のファイル名を使い、`commands`に`atk wi set-dependencies <WI> --add <上流のファイル名>`と`atk wi return-to-inbox <WI>`を置き、`processed_wis`に入れる。
  指定書式は`<元WI>: 上流待ちで差し戻す（<上流WI>）`とする（`agent-toolkit:process-wi-selection/SKILL.md`「レーン分けと配分」）。
- `成果を送らずに戻す`: `commands`の最後を`atk wi return-to-inbox <WI>`（`--recheck`・`--cooldown-until`付きを含む）または`atk wi hold <WI>`とし、`processed_wis`に入れる。
  今回の成果のcommitは統合範囲から外す。
  以前の統合で入った未公開のcommitが残っていれば、最終化が途中成果の統合記録をWIの本文へ書き、公開前の照合がそのcommitの公開を受け付ける（`上流待ちで差し戻す`も同じ）。
- `途中成果を送って処理を続ける`: 実装の工程が残り`processing`のまま処理を続けるWIのtrailer付きcommitを含めるときは、manifestの該当WIの行に`commands: []`と`"partial_continue": true`を置き、`processed_wis`に入れない。
  最終化が、統合した承認HEADを`## 途中成果の統合記録`としてWIの本文へ追記し、公開前の照合がその記録で受け付ける。
  統合のたびに宣言する。
- 値を指定しない項目: 実行レビューの結果に従い、`atk wi adopt`か`atk wi reject`を置いて`processed_wis`に入れる。

<!-- return-contract:lane-integration:start -->
<!-- 生成元: skills/delegate/roles/lane-integration.subagent.md「出力」。手動編集しない。 -->
### 統合の返却契約

統合の結果は`atk lane report --record <所有登録> --file <報告のJSON>`の`integrated`で報告する（形は`--schema`で確かめる）。
`integrated_head`は統合後の統合先branchの先端、`head`は`--reviewed-head`の承認HEADではなく報告時点のレーンのbranchの先端とする。
`outcome`は、保存した計画ファイル名（入力と同じ順序で重複なし。計画なしで進行中のレーンは空）、adopt・rejectしたWI、adoptを延期したAWIと実装commit（実装差分がなければ空文字列）、エージェント向け文書とする。
`outcome.agent_docs`は、統合先worktreeで`atk run-script agent-doc-changes -- <統合前HEAD> <統合後のHEAD>`を単独実行して終了コード0で得たJSON配列とする。
`マージなし`と集約の代表以外のレーンは空配列とする（合成候補の文書は代表の報告が含む）。
統合前HEADは所有登録の`.integration.new_base`（手動統合で所有登録にない場合は手動統合直前の統合先HEAD）とする。
`outcome.agent_docs_total`は省略できる（省略時は`atk lane report`が同じレーンの既存の`integrated`報告の`agent_docs_total`と今回分の重複のない和集合を自動補完して保存する。明示する場合は今回分をすべて含む和集合とする）。

報告を保存したら、最終応答には次の形式だけを返す。

```text
統合完了
報告: <atk lane reportが返した報告ファイルの絶対パス>
```

`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。
<!-- return-contract:lane-integration:end -->
