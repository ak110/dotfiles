---
name: exec-review
user-invocable: false
description: >
  実行レビューを起動・受領する時、レビュー指摘やCI失敗へ対応して記録する時に使う。
---

# 実行レビューの起動から収束まで

このスキルは、実装した側が実行レビューを起動し、返却と現物を照合し、指摘を直して収束させ、受理した結果を統合へ渡す手順を定める。
レビュー担当が照合して返す手順と、指摘やCI失敗を直す担当の手順も、このスキルのreferencesに置く。

実行レビューを起動するのは、process-wiでは実装レーンの担当（single-laneではメイン）、write-planではメインである。
計画の無いCI失敗の修正では、process-wiのCI修正の修正系列でレビューの起動を担う担当が起動する。
複数レーンを取りまとめるメインは、判断要請、既存不良への処置時機、統合の許可、最終結果の受領を担う。
合否を判定するのは実装していないレビュー担当である（原則6）。

各担当が読む資料は次のとおりである。

- レビュー担当として起動されたら、`agent-toolkit:exec-review/references/exec-review.md`の手順で要求と実物を照合して返す。
  期待の決め方、判定行と指摘の記録、返却前の処理がそこにあるため。
- 指摘かCI失敗を直す担当は、着手前に`agent-toolkit:exec-review/references/review-fix.md`を読む。
  採否の記録、履歴の統合、返却の形式がそこにあるため。

## 起動

1. 初回・再レビューとも、実装時の変更範囲の検証、commit時の「最終の変更範囲の検証」、受入シナリオの`検証結果`から、その回の判定に必要な静的検査・対象を絞った試験・観測の証拠をそろえる。
   証拠はverify-changesが定める完成条件証拠の検証記録の原本で確かめる（メイン自身の実装も同じ）。
   `process-wi`で統合候補を受理するための最終検証は、レビューの起動・収束の前提にしない。
   実装側の引き継ぎ記録を参照できず返却に直接記録した場合は、受領した返却の保存ファイル（正式原本があればその原本）を開き、対象HEADの検証結果をレビュー担当が読めることを確かめる。
   その回の`対象HEAD`と`検証結果の返却原本`を起動か追送で渡すため、レビュー担当の引き継ぎ記録を起動側が作成・更新する必要はない。
   検証結果の本文は再掲せず、残工程の担当と再開先、検証済み・未実施・条件変更の別を渡す。
2. 実装を認可した資料から、レビュー基準を`計画`、`WI`、`CI記録`（計画の無いCI失敗の対応）から選ぶ（組み合わせてよい）。
   1回の実行レビューは`cwd`から解決する1つのリポジトリだけを対象とし、リポジトリが異なる基準はレビューを分ける。
   対象WIの`担当モデル.実行レビュー担当`がユーザー由来なら、その値を`model_type`と比較用の入力`担当モデル`へ渡し、WIごとに違えばレビューを分ける。
   指定がある場合は`model_override=user_instruction`を渡す。
3. 単一計画の初回でない起動は、起動方法ごとの次の資料を読んでから入力を決める。
   起動方法ごとに渡す入力と表の引き継ぎ方が違うため。
   - 内部の群は`agent-toolkit:exec-review/references/exec-review-launch-groups.md`を読む。
   - 複数の計画は`agent-toolkit:exec-review/references/exec-review-launch-plans.md`を読む。
   - `CI記録`だけの基準は`agent-toolkit:exec-review/references/exec-review-launch-ci.md`を読む。
   - 担当を交代して起動する時は、レビュー種別を決める前に`agent-toolkit:exec-review/references/exec-review-launch-handover.md`を読む。
     契約を作り直す時は、直前の契約か初回の計画を基準にし、方式見直しで確定した境界が未反映なら管理表の応答から要求と認可を確かめて加える。
4. 入力を次の表で決める。
   入力名と説明の所在は、役割の本文を開かずに`atk run-script delegation-prompt`の`kind: inputs`で得る。
   呼び出し方は`agent-toolkit:delegate/references/delegation-launch.md`「`<役割名>.parent.md`を持つ委譲の起動」にある。

   | 入力 | 値 |
   | --- | --- |
   | `レビュー基準` | 手順2の基準名だけ。資料は基準ごとの入力へ渡す |
   | `計画` | 処理対象WI一覧の絶対パス |
   | `WI記録` | 対象WIの名前だけ。要求・完成条件・由来・採否も渡すなら、記録内に`対象WI: <WI名の一覧>`の行を1行置き、参考・除外などの記述はその行の外に置く |
   | `開始時のHEAD` | 専用branchなら起動の直前に`git merge-base <専用branch> <ベースbranch>`で解決した分岐元（計画の有無によらない）。それ以外で`計画`を含まずに`WI`を渡す時（`CI記録`との併用を含む）は作業開始時のHEAD |
   | `対象HEAD` | 起動の直前に対象worktreeで`git rev-parse HEAD`を実行して得た完全OID |
   | `引き継ぎ記録先` | delegate の委譲文の作り方で決める |
   | `検証結果の返却原本` | 初回・引き継ぎ再レビューとも、手順1で確かめた実在する絶対パス1件か複数件のJSON配列。引き継ぎ記録から検証結果を読める場合は省く |
   | `review_contract` | 複数の計画、計画外の条項、新形式AWIのどれかがあれば`agent-toolkit:exec-review/references/review-contract.md`「`review_contract`の生成」で作り、初回から渡す |
   | `レーン識別子` | 特定のレーンの作業なら渡す。session識別名はagents_serverが`lane-NN-exec-review`と付けるため指定しない（`agent-toolkit:delegate/roles/exec-review.parent.md`「条件と行動」） |
   | `受理済みの完成条件証拠` | 引き継ぎ記録にある受理済みの返却ファイルのうち後続の担当が読めるものの絶対パス。無ければ`なし` |
   | `レビュー種別`、`round` | 種別は初回レビューなら省ける。既存の表を引き継ぐ初回を含め、本書「ラウンド番号の保持先」で決めた値を`round: <ラウンド番号>`で渡す |
   | `Git管理外の変更` | 引き継ぎ記録にある変更前後の複製の全ての対。無ければ省く |

   リポジトリ、対象HEADからの変更ファイル、検証結果、指摘管理表はレビュー担当が解決する。
5. 基準、開始時点、指摘管理表、`review_contract`が同じリポジトリに属し、渡すパスが実在することを確かめる。
   不足時は起動せず引き継ぎ記録と原本で補い、不具合なら診断を保持して `agent-basics:bugfix` で認可内の是正後に再検証する。
   補えない入力・影響・試行だけを委譲元へ返す。
6. `agents_server`の`start`を、`cwd`に対象worktreeの絶対パス、`subagent_md_path`に`exec-review`、`extra_params`に手順4の入力を渡して呼ぶ。
   手順2の指定がある場合は`model_type`と`model_override`を`extra_params`の外に置く。
   通知を変えた差分では、検証記録の最終の配送本文の保存先と入力・ホスト・生成元とそのリビジョンを渡し、レビュー担当が全文を開けることを確かめる（ソースのリテラルや合格の総数で代用しない）。
7. 画面表示の変更があれば、実装の返却の`同種の既存画面`を渡し、役割`usability-review`でユーザビリティレビュー担当も並行して起動する。
   文章成果物の読者別探索は、役割`reader-fit-review`の委譲元向け役割文書にある直接確認の条件、起動単位、入力に従う。
8. 起動の後もレーンは同じ作業ツリーで別の修正を続けてよい（検証の場所はレビュー担当が決める）。
   渡すWIと、計画の`related_wis`を合わせて対象WI集合と呼び、これが空でないかユーザーの発話に由来する要求がある時は返却に条件別判定行が出る。

## 完成条件証拠の受領確認

`agent-toolkit:exec-review/references/review-launcher-receipt.md`「完成条件証拠の受領確認」に従う。

## 返却に含まれる既存不良の受領

`agent-toolkit:exec-review/references/review-launcher-receipt.md`「返却に含まれる既存不良の受領」に従う。

## レビュー修正

修正と、その採否、方針、検収は対象worktreeの書き込み所有者が持つ（手順は`agent-toolkit:exec-review/references/review-fix.md`）。

1. 修正依頼・着手の前に、書き込み所有者が`agent-toolkit:exec-review/references/review-record-response.md`の修正前の採否を記録する。
   採否から再レビューの要否までは`agent-basics:review-standards/references/reviewee.md`冒頭の順で判断し、正しい指摘を同じ修正で扱う。
   再レビューでは本書「反復原因の判定」も行う。
   同じWI・変更範囲の統合入力で2回目以降のレビューが不合格になったら、本書「エスカレーションの事由別の扱い」の該当行に従って一度統括へ返す。
   回答を受けてからその指摘の修正へ進む。
   起動側が書き込み所有者（レーン担当、single-laneのメイン）なら、`atk review-table validate <表の絶対パス> --for-repair`で確かめてから自分で直す。
2. 書き込み所有者が別のthreadなら、必要に応じて比較と暫定の採否を`レビュー参考意見`で渡す。
   所有者は元の要求、計画、契約と比べて管理表に採否を記録する。
   未記録なら、先に採否を記録するよう伝え、修正は依頼しない。
   起動側は比較に影響しない探索や再現を追加しない。
   合成した構成だけの結果は通常運用の結果と区別する。
   採否を記録した表を渡して、そのthreadへ`send_message`の`instruction: レビュー指摘の対応をせよ`を送り、roundは表から解決させる。
   記録が足りずに配送されなかったら、示された表の該当行を補って再発行する。
   `extra_params`には全ての計画の`レビュー指摘管理表`と、指摘があれば`レビュー参考意見`を、役割`exec`の委譲元向け役割文書の「入力」の形で渡す。
3. 同じthreadを続けられなければ、delegateの継続と新規起動の判断に従って前担当の終了を確かめる。
   採否が未記録なら起動側が手順2に従って管理表に記録する。
   `レビュー修正担当`を起動する時は、`再開位置`に`~/.claude/plans`の計画の絶対パスを指定し、手順2の形で管理表と参考意見を渡す。
4. 修正の返却（`対応完了`、`対応完了（再レビュー不要）`）の`検証結果`・`画面差分`・`同種の既存画面`は、`agent-toolkit:delegate/roles/exec.parent.md`「条件と行動」で検収し、不足・不一致は出し直させる。
   全指摘について`agent-toolkit:exec-review/references/review-launcher-receipt.md`「応答済みの判定」で未応答0件と、修正後のHEADで採用した修正に必要な検証を確かめる。
   返却の種類、指摘数、修正commitの有無で再レビューの要否を決めない。
5. レビュー担当が「要」とした範囲だけ、同じthreadへ`send_message`の`instruction: 再レビューせよ`を送る。
   - `extra_params`はexec-reviewの委譲元向け入力契約に従い、本書「ラウンド番号の保持先」の`round`と、送信直前に固定した`対象HEAD`など変わった任意入力だけを渡す。
   - 計画・CI記録の既存の表は、配送時にも直前の対象行に未応答がないことを確認する。
   - 方式の見直しで守る挙動と許容する挙動を決めた時は、起動側が管理表の応答を要求と認可に照らして確かめ、`review_contract`へ反映する。
   - 開始時からの累積差分に別の計画の認可commitがあれば、判定対象外commitを最新のOIDへ更新する。
   - 契約を更新する時は`agent-toolkit:exec-review/references/review-contract.md`「`review_contract`の生成」に従い、初回の条項を保つ。
     初回が計画だけの時も契約を作り、更新を反映した契約ファイルを`review_contract: <絶対パス>`で渡す。
   - 手順「起動」の1で返却を原本とした場合は、今回の`対象HEAD`に対応する`検証結果の返却原本`を`extra_params`に渡す。
     引き継ぎ記録から読める場合は省く。
   - 前回の後に履歴を書き換えたら、`atk run-script history-compare`が保存した対応表のJSONの絶対パスを`extra_params`の`rewrite_map`に渡す。
   - `画面差分: あり`で未起動のレビューには、修正返却の`同種の既存画面`を渡して初回を依頼する。
     既に判定を受けた範囲は、その担当が必要と明示した時だけ再レビューする。
6. レビュー担当が「不要」とした範囲は、review-standardsのレビューイーの手順「方式見直しと再レビュー」に従い、評価の前提を修正後も保つか確かめる。
   前提が保たれる場合は、修正後の検証が示す条件の証拠を受領側が検収する。
   不足があれば修正担当へ補完を求める。
7. 再レビューを省くと確かめたら、統合入力HEADを判定行の`レビューHEAD`と別に確定する（amendかautosquashでOIDが変わるため）。
   新しい画面資産が加わっていれば、修正返却の`同種の既存画面`を渡し、同じHEADでユーザビリティレビューを依頼する。
   未応答0件と管理表の修正前後の短縮OIDの対応を確かめ、`git rev-parse --short=7`で解決した専用branchのHEADが修正後の短縮OIDと一致することを確かめる。
   その値を、process-wiの統合の指示と受領で使う統合入力HEADとする。
   受領確認は最後に実際にレビューした`レビューHEAD`で行い、判定行の対象を修正後のHEADへ付け替えない。

## ラウンド番号の保持先

起動側は、レビュー基準やレビュー種別によらず、既存の指摘管理表に対して `atk review-table show <表の絶対パス> --format=summary` を実行し、同じtrackの `next_round` を渡す。
`next_round` は指摘の行と有効な判定を含む `current_round` の次の番号で、表が無いか空なら1とする。
返却を受理する前に終わった同じラウンドを続ける場合だけ、元の起動か追送に記録した `round` をそのまま渡す。
番号は起動か追送の時点で一度だけ決め、指摘や判定を登録した後も決め直さずに記録した値を使う。
各ラウンドの契約ファイルも保ち、現在の契約へ更新した後も、前回の契約を前回の開始時点とHEADとともに保つ。

## 反復原因の判定

`agent-toolkit:exec-review/references/review-launcher-receipt.md`「反復原因の判定」に従う。

## 収束と統合への引渡し

`agent-toolkit:exec-review/references/review-launcher-receipt.md`「収束と統合への引渡し」に従う。

## エスカレーションの事由別の扱い

`agent-toolkit:exec-review/references/review-launcher-receipt.md`「エスカレーションの事由別の扱い」に従う。

## 技術判断で外せる完成条件

`agent-toolkit:exec-review/references/review-launcher-receipt.md`「技術判断で外せる完成条件」に従う。
