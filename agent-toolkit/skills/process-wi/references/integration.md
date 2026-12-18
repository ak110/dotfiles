# レーンの統合の入出力契約

守る結果: レーン統合の起動入力とAWI終了区分・返却形式を単一契約に揃え、部分統合時の重複保存や状態不整合を防ぐ。

統合の許可・前・後・回復・受領の手順は`agent-toolkit:process-wi/SKILL.md`「レーンの統合」にある。
公開操作の仕様は`atk lane integrate --help`、`atk wi-processing-lists --help`、`atk lane delete --help`に従う。

同一レーンの後続部分統合では、保存記録で一致を確認できる計画と既に状態一致済みのWI採否は重複実行されない。
内容不一致や前回保存未確認なら壊れた状態で統合が進む害を防ぐためGit統合前に停止する。
停止時は診断ファイルと保存済み原本の差を確認し、取得済みなら取得先で採用差分を残す。
取得記録のない作業コピーは別場所へ退避し、`atk wi-processing-lists checkout <保存先絶対パス>`で取り直して採用差分を反映し`atk wi-processing-lists commit <取得した計画本体の絶対パス>`で保存する。
確認した保存版を使う場合は`commands: []`と`saved`に保存先絶対パスを指定する。
次回統合へ残すWIは`wis`に並べたまま今回の`processed_wis`から外す。

## 統合の起動

```text
起動対象: lane-integration.subagent.md
```

<!-- input-contract:lane-integration:start -->
<!-- 生成元: skills/delegate/roles/lane-integration.subagent.mdの入力と継続の宣言。手動編集しない。 -->
この担当は`start`で起動せず、起動中の`exec`の担当の同じthreadへ`send_message`の`instruction: 統合開始`で入力を送る。
入力の定義はこの契約と`exec`の役割文書の継続`統合開始`の宣言が所有し、形式の確認は`send_message`に任せる。
委譲元のコンテキスト圧迫を防ぐため起動の準備で`<役割名>.subagent.md`の本文は読まず、以下の入力だけを`extra_params`に渡す。
同じthreadを続けられない時は`agent-toolkit:delegate/roles/exec.parent.md`「入力」で`exec`の担当を新しく起動する。

- 必須入力名: `統合区分`、`実行レビュー済みHEAD`、`計画ファイル名一覧`、`AWI終了区分`、`書込担当一覧`
- 任意入力名: `完成条件証拠`、`プロジェクト固有の公開後の操作の順序`

- 定型の継続指示（`send_message`）:
  - この役割自身への定型の継続指示はない。

<!-- input-contract:lane-integration:end -->

### AWI終了区分

`AWI終了区分`の指定値とmanifestの該当WI行の対応は次のとおりとする。

- `終了しない`: `commands: []`で状態を変えず、`processed_wis`へ入れない。
- `延期adopt`: `commands: []`で`processed_wis`へ入れず、統合前の再開記録は`agent-toolkit:process-wi/references/observation.md`「反映後の観測と効果記録」に従う。
- `上流待ちで差し戻す`: `commands`に`atk wi set-dependencies <WI> --add <上流ファイル名>`と`atk wi return-to-inbox <WI>`を置いて`processed_wis`へ入れる。
  指定書式は`<元WI>: 上流待ちで差し戻す・<上流WI>`、`agent-toolkit:process-wi/references/selection.md`「レーン分けと配分」参照。
- `成果を送らずに戻す`: `commands`の最後を`atk wi return-to-inbox <WI>`または`atk wi hold <WI>`として`processed_wis`へ入れ、未採用差分が混ざる害を防ぐため今回のcommitは統合範囲から外す。
  `--recheck`・`--cooldown-until`付き可。
  過去の未公開統合commitが残る場合は最終化が途中成果の統合記録を追記する。
- `途中成果を送って処理を続ける`: `processing`継続のtrailer付きcommitを含めるときは、統合ごとに`commands: []`と`"partial_continue": true`を置いて`processed_wis`へ入れない。
  最終化が承認HEADを`## 途中成果の統合記録`へ追記する。
- 値を指定しない項目: 実行レビュー結果に従い`atk wi adopt`または`atk wi reject`を置いて`processed_wis`へ入れる。

<!-- return-contract:lane-integration:start -->
<!-- 生成元: skills/delegate/roles/lane-integration.subagent.md「出力」。手動編集しない。 -->
### 統合の返却契約

統合の結果は`atk lane report --record <所有登録> --file <報告のJSON>`の`integrated`（`--schema`準拠、`integrated_head`は統合先先端、`head`はレーン先端）で保存する。
`outcome.agent_docs`には代表・単一マージありのみ統合先worktreeでの`atk run-script agent-doc-changes -- <統合前HEAD> <統合後のHEAD>`のJSON配列を入れ、最終応答には次の形式だけを返す。

```text
統合完了
報告: <atk lane reportが返した報告ファイルの絶対パス>
```

`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。
<!-- return-contract:lane-integration:end -->
