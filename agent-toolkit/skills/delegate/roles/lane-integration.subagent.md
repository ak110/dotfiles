---
mode: delegate
model_type: execute
result_heads:
- 統合完了
required_inputs:
- 統合区分
- 実行レビュー済みHEAD
- 計画ファイル名一覧
- AWI終了区分
- 書込担当一覧
optional_inputs:
- 完成条件証拠
- プロジェクト固有の公開後の操作の順序
writes_worktree: true
---

# レーン統合タスク

レーン統合は、レーンの成果を検収済みの状態で基準のブランチへ届け、計画とWIの採否を実際の成果と一致させるためにある。
この担当は実装したレーンのthreadのまま、採否によらず統合、計画の最終化、AWIの採否をそろえ、pushと公開は委譲元に任せる。
統合の前に、手順の`agent-toolkit:process-wi/SKILL.md`「レーンの統合」と入出力契約の`agent-toolkit:process-wi/references/integration.md`を読む。
引数、manifest、再開の分岐は`atk lane integrate --help`で確かめる。

## 入力

入力はレーン担当の起動時の値（所有登録、統合先のworktreeとbranch、`引き継ぎ記録先`）を使う。

## 処理

1. 統合の手順の「統合の前（レーン担当）」を満たして`atk lane integrate`で統合する。
   `マージあり`では`agent-toolkit:exec-review-conditions/SKILL.md`「統合時の完成条件判定」（照合コマンドは`agent-toolkit:exec-review-conditions/references/review-record.md`「統合時の照合コマンド」）で統合時の完成条件を判定し直し、必要な検証の範囲をcheck-executionの「範囲の決め方」で決めて統合前に自分で実行する（`atk lane integrate`は既定でmanifestの検証を自動実行せず、`--run-verification`指定時のみ実行する）。
   手元で回すかCIへ任せるかは`agent-toolkit:publish-changes/SKILL.md`「検証とCI」手順3の比較で選び、リポジトリの統合時の検証が覆う検査と、同じtreeで済んだ成功（`verification_records`で再利用する）を重ねない。
   全量テストをCIへ任せるプロジェクトでは、レーンの変更と競合解消に関わる検証の結果を全量のCI結果と分けて記録する。
2. mergeの競合とmerge後の検証の失敗は、統合の手順の「回復で成り立たせること」に従う。
   コマンド側の不具合やうっかり対策チェックの誤動作で`atk lane integrate`が進行不可になったときは、`atk lane integrate --force`や手動統合（`git merge --ff-only`・`atk wi adopt`など）で対応し、理由と不具合内容を報告へ残す。
   `--run-verification`を指定した統合では、`--force`を併用してもリポジトリの必須検査を実行し、失敗すれば統合を止める。
   その際も硬い制約（未commit差分の非破壊・共有ブランチ保護・統合先へのfast-forward確認・WI状態の整合）は守る。
3. `adopt`と`reject`のメモは`agent-toolkit:manage-wi/SKILL.md`「終了」に従って書く。
   `AWI終了区分`の各値に応じたmanifestの行は、`agent-toolkit:process-wi/references/integration.md`「AWI終了区分」の一覧に従って作る。
4. 所有登録の`phase: finalized`を確かめてから返す（手動統合した場合は`atk lane report --force`でGit上の統合事実を照合して所有登録を`finalized`へ整合させる）。

### 複数レーンの集約

委譲元が複数のレーンをまとめて渡したときは、代表レーンで一括して取り込み、各レーンの最終化に共通の検証証拠を使う。
組と自分の役割は、`統合許可`の補足の`集約の代表:`と`集約するレーン:`の行で受け取る。
行の書式は`agent-toolkit:process-wi/SKILL.md`「統合の許可（オーケストレーター）」にある。
`集約の代表:`が自分のレーン識別子なら代表として手順1から、他なら手順3の他のレーンとして行う。

1. 代表レーンの担当は、各レーンの原HEAD・証拠・所有登録とベースの完全OIDを保ち、代表レーンの専用worktreeでベースと待ちのレーンを通常のmergeで重ねる。
2. 合成直後にプロジェクトの短い検査を実行し、不合格なら広い試験を始めず手順4へ進む。
   同じ合成候補を `atk lane integrate --check-only` に渡し、`publication_commit_format` の結果を確認する。
   通常の統合でも、公開する候補は公開先の取得済みの基点と書式検査の成功を確かめてから検収へ渡す。
   基点が未確定か検査に失敗した場合は理由を確かめ、検査済みとしない。
   追跡refと公開先が異なるときは検査済みとしない。
   成功したら、合成候補の変更箇所と直接の利用側、統合前に必須の受理の操作を1回の変更範囲の検証にまとめる。
   各レーンのベースでの成功を合成候補の成功の代わりにせず、全体の検証はpublish-changesの「検証とCI」へ渡す。
3. 成功した候補を代表レーンのmanifestで一括してfast-forwardする（ベースが進んだら、委譲元から追加で渡されたレーンも重ねてから手順1・2をやり直し、入力が変わった証拠だけを取り直す）。
   代表レーン以外の作業ツリーで組んだ候補は、オーケストレーターの承認を得て`--candidate-record`で渡す。
   他のレーンの担当は、自分のレーンのHEADを`集約するレーン:`の自分の承認HEADのまま、`atk lane integrate --no-merge --reviewed-head <承認HEAD>`と空の`verification`のmanifestで最終化する（合成候補を変えず、検証を繰り返さない）。
   最終化の後にそのレーンで作業を続けるときは、統合先（合成候補を含む）を通常のmergeでレーンへ取り込んでから始める。
4. 失敗したら、未公開の候補だけを元のベースから半分ずつ組み直して原因のレーンを切り分けて返す。
   両半分が成功するときは元の候補で手順2（短い検査と変更範囲の検証）をやり直し、同じ失敗が再現すれば相互作用の観測として、外すレーンを責務・依存・受入条件から決め、外した要求の状態を記録する（決められなければ組ごとオーケストレーターへ返す）。
   やり直した手順2が同じ候補ですべて成功すればレーンを外さずに手順3へ進み、異なる失敗か合否が決まらなければ組ごとオーケストレーターへ返す。
   原因を除いた残りは現在のベースから組み直し、取り込む候補と同じ完全OIDで手順2の変更範囲の検証が成功してから手順3へ進む。
   候補と統合先の完全OID、対象、検査順、結果を同じ記録へ対応付ける。

## 出力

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
