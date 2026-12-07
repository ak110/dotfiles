# レーンの統合

レーン担当とオーケストレーターが、検収済みの成果だけを統合先へ届け、計画とWIの採否を実際の成果と一致させるために、統合の前後で確かめる事実を示す。

## 原則

- Git統合、全計画の保存、WIの採否、選定の統合状態の更新は、所有登録から`atk lane integrate`で行う。
  複数レーンのオーケストレーターは規模によらず統合をレーン担当へ指示し、自分でmergeや`atk wi adopt`をしない（2026年12月1日のユーザー回答）。
  元のレーン担当が終了していれば、統合だけの担当を別に起動しない。
  `agent-toolkit:delegate/references/delegation-recovery.md`の交代でレーンの所有と作業場を引き継いだ後任に、同じレビュー済みの入力から`atk lane integrate`で統合させる。
- 同じ統合先で直列にするのは、統合先HEADの照合とfast-forwardだけとする。
  独立なレーンは他の最終化を待たずに許可する。
- レーン担当の相の区切り（`plan_ready`・`integration_ready`・`integrated`・`blocked`）は`atk lane report`の報告で受け取る。
  最終応答の`報告:`の行が指す報告の欄で判定する（`agent-toolkit:delegate/roles/exec.subagent.md`「レーンの相の報告」）。
- `integrated`を報告したレーンへは、メインの新しい指示なく変更を足さない。

## 統合の許可（オーケストレーター）

`integration_ready`の報告を受けたら、次が全て成り立つ時に同じthreadへ`統合許可`を送る。
欠ければ不足を担当へ返し、条件に依らない配分と統合は続ける。

- 選定の`段階`と`先行レーン`の依存を満たす（先行レーンの`integrated`を受領済み）。
- 返却の結論が原要求と証拠の原本に合う（短い試行や比率だけで受理しない）。
- プロジェクトが準備時の検証を定める場合、その記録が統合入力HEADと現在の統合先の組で成功している。
- 追随と競合の解消で要求を保てる。
- 報告の`uwi_drafts`のうち未保存の原稿をUWIとして保存し、ファイル名をレーン担当へ返した。

統合待ちは処理の妨げを解消するWIを先にし、他は古い順に5件までまとめ、そろうのを待たない。
検証の失敗で原因と特定されたレーンだけを修正へ戻す。

## 統合の前（レーン担当）

次が成り立てば`atk lane integrate`を実行してよい。

- 統合入力HEADが、収束したラウンドの`レビューHEAD`（収束後に再レビューを省いた修正があれば修正後のHEAD）で、作業ツリーの現在のHEADと一致し、作業ツリーがcleanである。
- `マージあり`では、完成条件証拠がレビュー単位ごとの最後の受理済み返却で採用予定のAWIを重複も漏れもなく覆い、各AWIがexec-reviewの統合時の完成条件判定を満たす。
  画面差分があれば、usability-reviewの判定と修正後の描画の証拠がある。
  画面以外の公開インターフェースの新設・変更があれば、usage-trialの要否の判定と、試行した場合は指摘ごとの採否と再試行の記録がある。
- 採否と延期が確定し、`adopt`するWIの対応commitが統合先に残る（充足済みは、件名やメモでなく、以後の履歴に撤回が無いか完成条件の試験の成功で確かめる）。
  中断時の一時commitが含まれない。
- 不具合単位を持つAWIは、`agent-toolkit:verify-changes/references/defect-units.md`の手順3で照合した結果を採用メモで`## 処理結果`に残し、満たさなければ`adopt`しない（実行レビューを起動しない経路を含む）。
- 回答済みUWIを元AWIへ反映した場合、そのUWIが終了済みである（終わるまで統合も`adopt`もしない）。
- 今回処置するWI本文の更新版を`wi_revisions`へ渡した（取得不能や不一致なら、差のWIだけ取り直して再計画・再レビューの要否を決める）。
- 検証のargvが、変更箇所と直接の利用側、プロジェクト固有の必須検証と受理を含む。
  内容の変更後は古い成功を使わない。
- 実装が無ければ`--no-merge`で統合先を保ったまま、計画とWIだけを最終化する。

## 統合の後（オーケストレーターの検収）

`integrated`の報告を受けたら、次を原本で確かめてから受理する（所有登録の`finalized`と統合先branchが`integrated_head`を含むことは`atk lane report`が検査済み）。
成り立たなければ観測値を同じthreadへ返す。

- 報告が指示した入力と矛盾しない。
- `integrated_head`が所有登録の統合HEADと一致する。
- `outcome.plans`が`計画ファイル名一覧`と順序まで一致し、作業先から消え、private-notesに保存された。
- `outcome.adopted`・`outcome.rejected`のWIがその状態にあり、`終了しない`と延期の項目は元の状態のままである。
- `outcome.deferred`のcommitが統合先branchに含まれる。
- `outcome.agent_docs`が`atk run-script agent-doc-changes`の結果と一致し、`outcome.agent_docs_total`が前回受理分との和集合である（空というだけで省略しない）。

受理したら、次を行ってから確定する。

- 今回の報告ファイルの絶対パスを受領記録に保ち、次の再統合で使う。
- 変更された文書のうち、残る工程で読むものを統合先から読み直す。
- 担当を再開しないなら、`atk agents wait`で結果を回収してからagents_serverの`stop`で破棄する（`stop`は未回収の結果も捨てる）。
- レーンの回収は、公開単位の検収と共有資源の条件を満たした区切りで行う。

## 回復で成り立たせること

- mergeの競合: 両側の要求を保って解消したmerge commitがあり、既存の実装OIDが保たれ、解消をレビュー指摘管理表へ記録して影響する利用側を検証した。
  所有する要求の範囲を超える判断だけを委譲元へ返す。
- merge後の検証の失敗: 統合先との組合せだけで起きた失敗なら、契約の送信側・受信側を是正したcommitが是正後のHEADで検証を通り、その証拠を`続行できない理由`で返した。
  レビュー済みHEADで再現する失敗はbugfixで扱う。
  オーケストレーターは是正差分と再検証の終了コードを確かめてから再開を指示する。
- 中断・計画保存の途中停止: 同じmanifestとレビュー対象HEADで再開でき、成功済みの操作を繰り返さない。
  保存の成否を判定できない計画は書き直さず、保存先と証拠を確かめる。

## 受領（オーケストレーター）

- 計画準備: 返却が覆うAWIが割り当てと追加分の和に一致し、採用する手段が禁止条件に反しない時に`実装開始`か`実装なし`を返す。
- エスカレーションはexec-reviewの事由別の扱いで分け、要る回答だけを同じthreadへ返す。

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
`integrated_head`は統合後の統合先branchの先端とする。
`outcome`は、保存した計画ファイル名（入力と同じ順序で重複なし。計画なしで進行中のレーンは空）、adopt・rejectしたWI、adoptを延期したAWIと実装commit（実装差分が無ければ空文字列）、エージェント向け文書とする。
`outcome.agent_docs`は、統合先worktreeで`atk run-script agent-doc-changes -- <統合前HEAD> <統合後のHEAD>`を単独実行して終了コード0で得たJSON配列とする（`マージなし`は空配列）。
統合前HEADは所有登録の`.integration.new_base`（mergeしなかった場合は`.integration.verified_base`）とする。
`outcome.agent_docs_total`は、今回分と前回までの累積（初回は空）の重複の無い和集合とし、再統合と交代では前回受理済みの報告から取り、取れなければ委譲元へ求める。

報告を保存したら、次の2行だけを最終応答として返す。

```text
統合完了
報告: <atk lane reportが返した報告ファイルの絶対パス>
```

`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。
<!-- return-contract:lane-integration:end -->
