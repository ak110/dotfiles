# 実行レビューの完成条件証拠・条件表・固定対象

原要求・完成条件と実物証拠を対応付けて検収し、要件脱落を防ぐ基準を示す（基本フローは`agent-toolkit:exec-review/SKILL.md`）。

## 統合時の完成条件判定と完成条件証拠の作成

### 条件別判定行の形式

- レビュー担当は対象WIの各完成条件・原文要求（契約指定時は各条項）について`達成`・`未達`・`根拠不足`を判定する（書式例は`agent-toolkit:exec-review/references/review-record.md`）。
- 原要求に固定対象の一覧がある場合は、実装後の一覧へすり替えず元の列挙をすべて満たしているか照合する。

### 根拠の書き方

- `達成`行には現物所在（`git show <レビューHEAD>:<パス>`やテスト実行ログ）と観測結果の対を記し、受領側は`レビューHEAD`の一致・未解決指摘0件・全条件`達成`（または正当な受理区分）を現物と突き合わせてから統合へ進む。

## `review_contract`の生成

単一AWIの通常レビューでは`review_contract`の作成は不要であり、AWI本文をそのまま基準にする。
複数計画を束ねる場合、WI外の追加認可条項がある場合、または計画なしCI修正のように基準条項を明示固定したい場合だけ、`agent-toolkit:exec-review/references/review-contract.md`の書式で`review_contract`を作成して渡す。

## 記録する行と要求単位

条件表を使う場合の区分（原文照合`Q1`・主要完成状態`R1`・補足条件`1`等）は`agent-toolkit:exec-review/references/review-contract.md`「記録する行と要求単位」に従う。
