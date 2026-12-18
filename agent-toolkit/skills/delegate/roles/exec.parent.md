# レーン担当の起動と受領

```text
起動対象: exec.subagent.md
```

複数WIを並行処理しつつ各WIの要求と判断の文脈を1つの担当に保って引き継ぎ劣化を防ぐため、役割`exec`を起動して区切り報告を受領する。
レーンの計画から統合までは同じレーン担当が持ち、メインは依存と競合の調停・ユーザー判断・受領と統合許可を担う。

## 入力

<!-- input-contract:exec:start -->
<!-- 生成元: skills/delegate/roles/exec.subagent.mdの入力と継続の宣言。手動編集しない。 -->
入力の定義はこの起動契約とagents_serverの`start`の検査が所有する。
役割固有の入力（`extra_params`）はこの契約の入力一覧で完結する。
委譲元のコンテキスト圧迫を防ぐため起動の準備で`<役割名>.subagent.md`の本文は読まず、入力はこの一覧で決め、形式の確認は`start`に任せる。
通常起動の前に`agent-toolkit:work-contract/SKILL.md`に従う全体作業契約を用意する。
`agents_server.start`に役割文書の`subagent_md_path`と、以下の役割固有の入力をまとめた`extra_params`を渡す。
`mode`は省略する（明示する場合は`mode: task`。役割文書のfrontmatterの`mode:`はサーバーが起動の種類を選ぶ値で、これとは別）。
全体作業契約の絶対パスは`extra_params`の外の`whole_contract_path`に渡す。

- 必須入力名: `担当種別`、`引き継ぎ記録先`、`書込担当一覧`
- 条件付きの必須入力名（`担当種別`が`レーン担当`の時）: `所有登録`、`統合先worktree`、`統合先branch`
- 条件付きの必須入力名（`担当種別`が`実装担当`の時）: `対象WI`、`実装範囲`
- 任意入力名: `選定結果の出力先ファイル`、`レーン識別子`、`所有登録`、`統合先worktree`、`統合先branch`、`固有指示`、`上流投入結果`、`再開位置`、`レビュー指摘管理表`
- 任意入力名: `レビュー参考意見`、`CI記録`、`環境構築`、`先行調査記録`、`対象WI`、`実装範囲`

- 定型の継続指示（`send_message`）:
  - `実装開始`
    - 必須: なし
    - 任意: なし
  - `実装なし`
    - 必須: なし
    - 任意: なし
  - `レビュー指摘の対応をせよ`
    - 必須: `レビュー指摘管理表`
    - 任意: `レビュー参考意見`
  - `統合許可`
    - 必須: なし
    - 任意: なし
  - `統合開始`
    - 必須: `統合区分`、`実行レビュー済みHEAD`、`計画ファイル名一覧`、`AWI終了区分`、`書込担当一覧`
    - 任意: `プロジェクト固有の公開後の操作の順序`、`完成条件証拠`

<!-- input-contract:exec:end -->

レーン資源は`atk lane create`で作り（`agent-toolkit:process-wi/SKILL.md`「レーン分けと配分」）、`start`の`subagent_md_path`に`exec`、`cwd`に対象worktreeを渡す。
`model_type`はレーンがユーザー指定モデルで`実装担当`を起動する場面だけ`model_override: user_instruction`と組で渡す。

- `担当種別`: 通常と統合専任の新規起動は`レーン担当`、モデル指定の個別実装は`実装担当`、公開時のCI失敗修正は`CI修正担当`、thread継続不能時の修正は`レビュー修正担当`とする。
- `対象WI`: `実装担当`へ渡すWIファイル名1件。
- `実装範囲`: `実装担当`へ渡す確定要求・書込範囲・検証・完了条件（画面変更時は使う人の像の所在も）の組。
- `選定結果の出力先ファイル`: 選定YAMLがあるレーンだけ絶対パスを渡し、`--wi`作成レーンでは省く。
- `レーン識別子`: 割り当てた`lane-NN`等の識別子（既存レーンのCI修正は元担当の書込終了後に交代する）。
- `所有登録`: `atk lane create`が返した`record_path`の絶対パス。
- `統合先worktree`: `atk lane create`の`integration_worktree`の絶対パス。
- `統合先branch`: `atk lane create`の`base_branch`名。
- `固有指示`: レーン固有の追加制約や前提がある場面だけ渡す補足文。
- `上流投入結果`: 上流投入が混在するレーンへ渡す投入結果の組。
- `先行調査記録`: 後段レーンへ引き継ぐ先行調査記録の絶対パス（なければ待たず省略）。
- `再開位置`: 中断再開や`レビュー修正担当`起動時に渡す処理対象WI一覧の絶対パス。
- `レビュー指摘管理表`: `レビュー修正担当`の新規起動時に渡す指摘管理表の絶対パス。
- `レビュー参考意見`: 指摘原文と区別した確認事項（`agent-toolkit:exec-review/references/fix.md`）。
- `環境構築`: 作業環境の準備状態（任せるなら`レーン担当が実行`）。
- `書込担当一覧`: 同じworktreeで合意済みの書込担当`session_id`一覧（なければ`なし`）。
- `引き継ぎ記録先`: managed-temp配下の記録ファイル絶対パス（再開・修正・統合新規起動時は`（継続）`を添える）。
- `CI記録`: `CI修正担当`だけに`agent-toolkit:process-wi/SKILL.md`「CI修正」の7項目を渡す（選定・所有登録・統合先等は混同防止のため渡さない）。

対象リポジトリへのpushは委譲元が持ち、WI採否が未公開で残る害を防ぐためprivate-notesでの`atk wi-processing-lists commit`と`atk wi`保存・公開はレーン担当が行う（継続指示は同じthreadへ`send_message`で送る）。

## 読込表

- 返却受領と統合指示の前は、`agent-toolkit:process-wi/SKILL.md`「レーンの統合」と`agent-toolkit:process-wi/references/integration.md`を読む。
- 再レビュー不要の局所修正を受領する前は、`agent-toolkit:exec-review/references/conditions.md`「統合時の完成条件判定」を読む。

<!-- return-contract:exec:start -->
<!-- 生成元: skills/delegate/roles/exec.subagent.md「出力」。手動編集しない。 -->
## レーン担当の返却契約

`実装担当`と`CI修正担当`は、すべてのcommitと変更範囲の検証を終えたら次の形式だけを返す。
`レビュー修正担当`は、`所有登録`の有無によらず`agent-toolkit:exec-review/references/fix.md`「修正の完了報告」の形式だけを返す。
`レーン担当`は、相の区切りを`agent-toolkit:delegate/roles/exec.subagent.md`「レーンの相の報告」で報告し、次の形式は自分の実行レビューの入力に使う。
共通の返却契約は`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。

```text
実装完了
検証結果: <実行した検証の原本の所在と、条件ごとの判定に必要で原本にない補足。原本を渡せない場合は結果をここに書く。WIへ直接寄せられた質問の回答下書きの絶対パス>
画面差分: <あり（変更した画面資産・通知の文面の生成元の相対パスの列挙）|なし>
同種の既存画面: <画面・部品、状態を出す操作、再利用・相違と理由 | なし（検索語と範囲）>
```

`同種の既存画面:`は画面差分や画面仕様変更がある場面で必須とし（既存仕様変更は全呼び出し元への適用有無、通知変更は既存通知との比較を含め、非該当なら省略可）、終了結果では担当モデル・起動候補・物理記録から観測した`engine`・`model`・`effort`と未確認値を区別する。
<!-- return-contract:exec:end -->

## 条件と行動

返却や相の報告（`atk lane report`の`phase`）に応じ、`agent-toolkit:process-wi/SKILL.md`で検収して継続指示を送る。
統合起動は`agent-toolkit:process-wi/references/integration.md`、レビュー修正は`agent-toolkit:exec-review/references/fix.md`に従う。

| 返却か場面 | 検収に使う資料 | 送る継続の指示 |
| --- | --- | --- |
| 相報告の`plan_ready` | 「計画準備とエスカレーションの受領（オーケストレーター）」 | `merge: true`は`実装開始`か`実装なし`、`false`は統合指示 |
| `CI修正担当`の`実装完了` | 「CI修正」 | なし（必要なレビュー後に統合権限者へ渡す） |
| `レビュー修正担当`の完了報告 | `agent-toolkit:exec-review/references/fix.md`「レビュー修正」 | なし（再レビューまたはCI確認へ戻る） |
| `実装担当`の`実装完了` | 「3. 実装」（実効モデル・推論深さ・変更・検証を確認） | なし（レーンが実行レビューへ進む） |
| WIへ直接寄せられた質問の回答下書き | UWI往復は`agent-toolkit:draft-wi/references/draft-uwi.md`、AWIコメントは`agent-toolkit:confirm-with-user` | なし（保存したUWI名を返す） |
| `続行できない理由`・確認事項・`blocked` | 「計画準備とエスカレーションの受領（オーケストレーター）」「受領（オーケストレーター）」 | 必要な回答のみ |
| 相報告の`integration_ready` | 「統合の許可（オーケストレーター）」 | `統合許可` |
| 統合指示時・相報告の`integrated` | `agent-toolkit:process-wi/references/integration.md`「統合の起動」・「統合の後（オーケストレーターの検収）」 | `統合開始` |

採否確定前の結果共有は自由文の`send_message`で行い、採否がそろって修正を依頼する場面でだけ`レビュー指摘の対応をせよ`を送る。
