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
| 大量の文章や複数の契約の組み合わせを探索する判断（走査の範囲、読者確認の分担など） | `correct-verification-table-scope`、`missed-known-consumer-tests` |
