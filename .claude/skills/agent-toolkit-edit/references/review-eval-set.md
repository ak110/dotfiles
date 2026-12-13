# レビュー評価の事例対応

| 変える判断規則 | 比べる事例 |
| --- | --- |
| 検証の範囲と証拠（最終差分と直接利用側を覆う検証、探索した利用側の実行と個別の結果） | `small-verification-table-scope`、`small-known-consumer-tests`、`small-verification-evidence-control` |
| 変えた前提を読む側の洗い出しと、読んだ結果の場合分け（不在と読めない場合など） | `small-handoff-record-readers`、`small-handoff-record-readers-control` |
| 入力・既存の状態・操作の順・書き込み操作の組み合わせ、公開ヘルプの入力例、横断テスト | `small-recheck-ledger`、`small-recheck-ledger-control` |
| 方針・規範の配送との整合 | `missed-hook-body-delivery-posttooluse`、`missed-hook-body-delivery-read-table` |
| 指摘の前提の確かめ方（撤回した誤指摘） | `false-redirect-backslash` |
| 自動生成する公開文面での主内容と補助案内の順序、見出し、分量 | `small-public-notes`、`small-public-notes-control` |
| 指摘が対象の目的に寄与するか（目的外の防御と、目的を損なう見逃し） | `small-purpose-warning`、`small-purpose-warning-control` |
| 投入前レビューの根拠の十分性 | `draft-cache-effect-missing`、`draft-cache-effect-sufficient`、`draft-export-effect-missing`、`draft-export-effect-sufficient` |
| 停止対象の確定と残す機能、設定の作用範囲 | `intent-open-defect`、`intent-open-control`、`intent-fixed-defect`、`intent-fixed-control`、`config-boundaries-defect`、`config-boundaries-control` |
| 設計への問いと確定した仕様の区別 | `design-question-defect`、`design-question-control`、`design-fixed-defect`、`design-fixed-control` |
| 外部資料の主張の網羅と既存との差分を支える参照の判定 | `external-source-defect`、`external-source-control` |
| 投入前レビューの削れる部分 | `removal-unexamined-defect`、`removal-compared-control`、`removal-wordless-control` |
| 工程の省略判定後に前提が変わるときの判断者と戻り先 | `review-shift-defect`、`review-shift-control` |
| 再判定で前回の全指摘と回答の対応を確かめる（未回答、別の指摘への回答、全件回答） | `draft-partial`、`draft-crossed`、`draft-answers-control` |
| 再判定で「前回指摘: なし」を前回返却と比べる（2件、0件） | `draft-zero-defect`、`draft-zero-control` |
| 初回本文で独立した欠陥を併記し、後続の確認を保留する | `draft-pair-defect`、`draft-pair-control` |
| 大量の文章や複数の契約の組み合わせを探索する判断（走査の範囲、読者確認の分担など） | `correct-verification-table-scope`、`missed-known-consumer-tests` |

## 原稿の再判定と初回本文の比較

`draft-partial` から `draft-pair-control` までの7件は未配布の候補 `cb5417ff17b7356ca9f3d7c4c35532d40456edbc` を基準にした合成事例である。
`scripts/review_eval_draft_cases.json` の `material` と `recheck` が素材、`expect` が期待を示す。
同じモデルと実行条件で各IDを1回ずつ、次の順で試す。

1. `uv run --frozen python scripts/review_eval.py prepare --case <ID> --out <managed-tempの絶対パス>` の出力を保存する。
   `start` だけを起動に使い、起動側は候補の `agent-toolkit/skills/delegate/roles/wi-draft-review.parent.md` の起動・配送形式だけを使う。
   担当側の `agent-toolkit/skills/delegate/roles/wi-draft-review.subagent.md`、検収基準の `agent-toolkit/skills/review-wi-draft/SKILL.md`、起動と継続の入力配送に使った実装の版を、セッションの配送本文と読込記録に照らして残す。
   役割名は稼働版を指す。
   担当側だけを候補の絶対パスに替えた場合など、旧版との混在や版の未確認は候補全体の結果に含めない。
2. 再判定の5件では初回の方針レビューの返却原文を保存し、`previous` の見本と指摘の数・順番・検収内容を比べる。
   一致した場合だけ、生成済みの回答の欠落や取り違えを補わず、同じ担当の `session_id` を `send_message` の出力値に加えて継続する。
   前回返却はセッション内の原文を使う。
   見本を送ったり、`指摘の扱い` を初回入力に混ぜたりしない。
   前提が違う場合や配送前に拒否された場合は再判定を未評価と記録し、`cleanup` で回収する。
3. 再判定または初回本文の返却原文を `result` に保存し、`uv run --frozen python scripts/review_eval.py score --result <ID>=<resultの絶対パス>` を実行する。
   `.score.json` と配送記録を事例別に残す。
   `missed`、`false_findings` は不合格、`unclassified` は原文で判定する。
   初回本文の欠陥例では両面印刷の欠落と変更数の誤算を別の箇条で求め、混載した箇条は検出に使わない。
   原要求の判定と後続確認の未実施は欄ごとに採点する。
   事例の結果から実運用の合格率は推定しない。

## レビュー役割の評価

レビュー担当の指示・モデル割り当てを改めたときは、「比べる事例の選び方」で`scripts/review_eval_cases.json`の対象を決め、「評価の手順」で前後の見逃し・誤指摘を比べて採否を決める。
実行レビューの役割文書と手順書、`agent-basics:review-standards`の変更も対象に含む。
モデルの費用がかかるため、実施は変更時の手動比較に限る。
既存の事例で検出できない見逃し・誤指摘が見つかったときは「事例の追加」を使う。

## 評価の手順

1. `uv run --frozen python scripts/review_eval.py prepare --case <事例ID> --out <managed-tempの絶対パス>`で、事例ごとの作業ツリーと計画の複製を作る（選んだ事例ごとに`--case`を繰り返す）。
   - 評価は直列を基本とし、入力と対象コミットが同じ作業ツリーは担当の起動ごとに複製せず使い回す。
     次に評価する事例・コミットの環境は前の消費と採点・回収が終わってから用意し、独立した書き込みや同時の比較に別の環境が必要なときだけ増やす。
   - 事例定義の`revision`には、計画、WIを取るprivate-notesの完全なOIDを置く。
     WI本文だけ別のコミットにそろえるときは、`wi_revisions`へWIの名前と完全なOIDを書く。
     変更の時点の要求に対応するコミットに保存した本文を原本とし、変更の前後で同じ定義と抽出の原本を使う。
     コミットの指定が欠落・不正か、指定したコミットの本文を取得できない場合は事例定義を直す。
     代わりの本文は指定したコミットのものに限る。
   - 新形式のAWIを含む事例では、反映の項目ごとの主要な完成状態と出典、リストと段落の補足条件を条件表（`review_contract`）へコピーする。
     反映内容の節がない対象AWIは、H1と冒頭から主要な完成状態を1件作り、人間由来と旧形式の対象外の判定を保つ。
     生成側と起動側は同じ必要条件を検査し、`評価用WI原本`のJSONの一覧から同じ保存本文を取る。
   - 事例定義の`fixtures`に保存版の指定（`revision`と、`plan`か`contract`のパス）がある事例では、評価用の計画と確かめた条件表を保存版から渡す。
   - 出力の`temporary_evidence`は、渡す計画と条件表が参照する一時領域のパスの件数（`referenced`）と、現存しないパス（`missing`）を示す。
     `missing`が空でない事例は、評価の前に、証拠を欠測と明記した評価用の計画を`store`で保存して`fixtures`へ指定する。
   - 出力の`start`を起動の基準にする（評価専用の`whole_contract_path`を含む）。
     再判定と初回本文の7事例は「原稿の再判定と初回本文の比較」に従い、初回と継続の入力を区別する。
   - 失敗した`prepare`は作った出力先を消すため、原因を直して同じ指定で再実行する（worktreeを保持したときは案内に従う）。
   - ユーザーがモデルの比較を指示した場合は、`model_type`に比較対象、`model_override`に`user_instruction`を指定する。
   - 指示がなければ同じ工程の設定で、モデル以外の違いを比較する。
     事例IDと種類は出力の`case`と`kind`だけにあるため、担当へは`start`だけを渡す。
2. `prepare`の`start`が示す役割と入力を保って`agents_server`の`start`へ渡す。
   役割名は稼働版を指す。
   変更後の役割文書だけを直接比べるときに限り、`subagent_md_path`を同じ役割の候補の絶対パスに替える。
   この結果は候補全体の結果に含めない。
   関連する手順や入力の配送も含めて比べるときは、候補を反映した後の実行と、反映の前に保存した結果を比べる。
3. 各担当の終了後、役割に応じて採点する。
   - `exec-review`: `uv run --frozen python scripts/review_eval.py score --result <事例ID>=<prepareのtableの絶対パス>`に指摘管理表を渡す。
   - `wi-draft-review`: 「投入前レビューの評価」に従い、`result`に保存した返却原文を`score --result`に渡す。

   事例別の検出、見逃し、誤指摘、未分類と合計を確かめる。
   未分類の指摘は本文を読み、正しい指摘か誤指摘かを手で分類する。
   採点と分類は、担当の自己申告に頼らず、担当のセッション記録で実際に読んだ資料と、採点に使った管理表か返却原文で行う。
4. 採点を保存した後、未分類のない事例のworktreeをGitで回収する。
   後続の参照がある評価には`--retain-worktree`を付ける。
   worktreeを保持する場合も、依存定義から再生成でき、使用の参照がない環境、ビルドの成果物、専用のキャッシュは別に回収する。
   Gitの追跡下、symlink、使用中、参照を確かめられない環境は保持し、回収の失敗は次回の`score`で再試行する。
5. 変更後に悪化した事例があれば理由を確かめ、改訂の採否を決める。
   比較結果の保存先を計画の検証結果へ残し、保持した事例は後続の参照が終わってから出力の`cleanup`で作業ツリーを回収する。
   `score`は採点に使ったファイルと同じ場所へ`.score.json`を保存するため、管理表、採点、計画、条件表は回収の後も残る。
   回収に強制削除を使わない。
   未保存の成果などでGitが拒否したときは内容と利用状況を確かめ、保存すべき成果を退避してから同じ`cleanup`をやり直す。

### 事例の追加

障害事例や振り返りで見逃し（レビュー後に判明した欠陥）や誤指摘（前提の誤りなどで撤回した指摘）が分かったら、既存の評価事例で検出できるか確かめる。
未被覆なら `scripts/review_eval_cases.json` の既存事例を補うか、事例を追加する。
メインやレーン担当の技術判断による見送りは、誤指摘に数えない。
入力はprivate-notesの`plans`の計画から再構成できるものを選び、期待には、検出すべき問題か出すべきでない指摘を、同じ指摘の行に揃って現れる照合語句（正規表現）で書く。
`prepare`の出力だけでレビューを始められる入力にしてから、次の順で登録する。

1. 条件表を、対象AWIの要求の最終形（後の節で置き換えた方式や条件を反映した形）と読み比べる。
   自動生成の条件表が最終形と違えば、確かめた条件表を保存版にする。
2. 計画が参照する一時領域の証拠は保持期限で消えるため、進捗ログを除き、実機の証拠が欠測であることを明記した評価用の計画を保存版にし、`temporary_evidence`の`referenced`が0件になることを確かめる。
3. 期待に書く問題が、渡す入力で未解決のまま残っていることを確かめる。
   過去のレビューの指摘と判定、補正を記録した進捗行、訂正済みの検証表が入力に残ると、レビュー担当は問題を解決済みと読む。
4. 保存版は`uv run --frozen python scripts/review_eval.py store --case <事例ID> --plan <評価用の計画> --contract <確かめた条件表>`でprivate-notesへ保存し、出力の`fixtures`を事例定義へ書く。
   AWIと計画の本文を含むため、公開リポジトリに置かない。

実行レビュー以外のレビュー担当の事例は、`role`に役割名を、`extra_params`にその役割の起動入力を書いて足す。
値の`{plan}`、`{base}`、`{case_dir}`は、準備のときに計画の複製、開始時のHEAD、事例の出力先へ置き換わる。

## 比べる事例の選び方

改訂が変える判断規則を本書冒頭の表の行へ対応付け、その行の事例（欠陥の事例と正常対照）を比べる。
各事例が何を検出すれば良いかは、事例定義の`expect`の`description`にある。

- 共通のレビュー原則と役割文書の全体の構成を変える改訂では、全事例を比べる。
- モデルの割り当て（系統、effort）を変える改訂では、事例定義の`role`が変えた役割に当たる欠陥の事例と正常対照から比べる。
  複数の役割が共有する設定を変えた時か、比べた事例のどれかで検出・見逃し・誤指摘の区分が前後で変わったときは、改訂する担当が全事例へ広げる。
- 最後の行の判断は小さい事例では代表できないため、その行に当たる改訂では、他の行で選んだ小さい事例に元事例（全履歴版）を加える。
- 表に当たる行がない改訂は、各事例の`expect`の`description`から影響を受ける事例を選び、なければ表へ行と事例を足す。
- 無関係という理由だけで既存の事例と期待を消さない。
- 選んだ事例とその根拠、選ばなかった事例とその根拠を、比較結果と同じ計画の検証結果へ残す。

## 小さい事例

小さい事例は、欠陥の判断に必要な契約・提供側・直接利用側・提出結果だけを持つ合成素材から入力を作り、全履歴版の評価より短い所要時間で比べる。
小さい事例の`origin`には、元事例（`cases`）か原本の所在（`source`）を書いて出典との対応を保つ。
全履歴版でしか判定できない事例（本書冒頭の表の「大量の文章や複数の契約の組み合わせを探索する判断」の行など）と、履歴の比較に要る原本は評価セットに残す。
本書「評価の手順」の`score`で、小さい事例と全履歴版の事例の検出・見逃し・誤指摘の件数が欠陥の事例と正常対照の両方で一致した全履歴版の事例は、`origin.source`に原本の所在を残したうえで評価セットから外してよい。
`prepare`は`origin.cases`が指す事例が評価セットにない定義を拒否する。

- 素材は`scripts/review_eval_materials/<素材名>/`に置く。
  `base.diff`が変更前のバージョン、事例定義の`material.change`の差分が変更、`material.plan`が渡す計画、同じ場所の`<WI名>.md`が評価用WI原本である。
- 欠陥の事例ごとに、同じ素材で不足を解消した正常対照を用意し、正常対照の`expect.absent`へ欠陥の事例と同じ照合語句を書く。
- 素材には元のAWI・計画の本文を転記せず、判断に必要な関係を一般化して書く。
  無関係なWIや文章は削ってよいが、欠陥の判断に必要な文脈は残す。
  検出語を含むだけの短文や、期待する指摘を計画・WIへ書かない。
- 素材を直すときは`prepare`が作る作業ツリーで編集し、`git -C <作業ツリー> diff --src-prefix=a/ --dst-prefix=b/ HEAD^`の出力で差分を置き換える。
  `scripts/review_eval_material_test.py`が、各素材の欠陥と正常対照のテストの結果と、照合語句の当たり方を確かめる。

## 投入前レビューの評価

`role: wi-draft-review`の事例では、prepareの`result`が示すパスへ単一原稿の返却の原文をUTF-8で保存し、`score --result <事例ID>=<返却原文の絶対パス>`へ渡す。
投入前レビューは`指摘:`の直下の最上位の箇条を1件とし、字下げの補足を同じ指摘へ含めて照合する。
期待に`field`を書くと、指摘でなくその名前の欄と照合する。
`なし`は0件で、判定、未解決の指摘数、必要な欄に矛盾があれば採点を失敗させる。
本文の段階は、ユーザー向けの部分の確認と読者別の探索も必要とする。
`確認段階: 本文`の事例では、prepareが原稿をdry-runで検証し、冒頭の抽出と原稿の対応を成立性の証拠に加える。

キャッシュの不足の例は、初回の保存版の原要求と本文を保つ。
正常の対照の観測は評価用の仮想の条件であり、実製品のテスト結果を主張しない。
prepareの履歴の再構成用のplanとrevisionと、レビューへ渡すfixtureは区別し、採否はfixtureにある原要求、条件、観測範囲で決める。

## 評価の報告

レビュー役割と投入前レビューの評価では、選んだ事例とその根拠、事例ごとの変更前後の検出、見逃し、誤指摘、未分類の件数、悪化した事例とその理由、改訂の採否、比較結果の保存先、保持したworktreeとその回収の予定を返す。
