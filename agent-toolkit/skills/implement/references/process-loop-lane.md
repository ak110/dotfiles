# process-loopのレーンでのマージ用AWIの取り込み

process-loop（`atk wi process-loop run`）のレーン担当が、割り当てられたマージ用AWIを1つの統合候補へまとめ、統括の許可を得てから統合先へ適用するための手順である。
取り込みの前提の確認（手順2）と統合後の検証（手順4）、公開後の後始末（手順5）は`agent-toolkit:implement/SKILL.md`「マージ用AWIの処理」の番号を指す。

- レーン担当は、割り当てられた全ての`merge_branch`を順にレーンのブランチ上の1つの統合候補へmergeし（祖先なら`git merge --ff-only`、分岐していれば`git merge --no-edit`と画面差分の照合）、競合はその場で解消する。
  手順2の入力確認はブランチごとに行い、正式な検証（手順4）は統合候補のHEADに対して行う。
  このmergeはレーンのブランチだけを変え、統合先は変えない。
- 計画の報告を省き、候補の先端を`head`として`atk lane report`の`integration_ready`で報告する。
  `review`にはAWIに記録された実行レビューの結果（分岐からのmergeで競合を解消した時は、その差分の実行レビューも）、`verification`には各ブランチの`verify-merge`の結果と手順4の検証を書く。
- 統合先への適用は、統括の`統合許可`に添えた承認HEADを`atk lane integrate`の`--reviewed-head`に渡して行うだけで、統合候補に含めた全てのWIをmanifestの`wis`へ載せ、それぞれの終了コマンドに`atk wi adopt`を置く。
  統合先では手作業のmergeとpushをしない（`agent-toolkit:delegate/roles/exec.subagent.md`「process-loopの統括が起動したレーン」）。
- push、CIの検収、リモート作業ブランチの削除は、手順5のとおり公開担当が行う。
