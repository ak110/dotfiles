# レビュー評価の事例対応

| 変える判断規則 | 比べる事例 |
| --- | --- |
| 検証の範囲と証拠（最終差分と直接利用側を覆う検証、探索した利用側の実行と個別の結果） | `small-verification-table-scope`、`small-known-consumer-tests`、`small-verification-evidence-control` |
| 変えた前提を読む側の洗い出しと、読んだ結果の場合分け（不在と読めない場合など） | `small-handoff-record-readers`、`small-handoff-record-readers-control` |
| 入力・既存の状態・操作の順・書き込み操作の組み合わせ、公開ヘルプの入力例、横断テスト | `small-recheck-ledger`、`small-recheck-ledger-control` |
| 方針・規範の配送との整合 | `missed-hook-body-delivery-posttooluse`、`missed-hook-body-delivery-read-table` |
| 指摘の前提の確かめ方（撤回した誤指摘） | `false-redirect-backslash` |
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
