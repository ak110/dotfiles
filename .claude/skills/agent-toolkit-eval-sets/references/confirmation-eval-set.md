# 確認判断の比較対象と固定課題

## 確認判断の比較

対象の条文を変えたときだけ手動で固定課題を変更前後に実行し、過去の是正が反転しないか検収する。
対象条文と課題は次節で選ぶ。

1. 対象worktreeの `atk info` でplugin rootを確かめ、 `atk run-script multi-turn-trials -- --list` で課題を取得する。
   公開素材、初期状態、モデル・effort、開示・終了条件、採点基準を変更前後でそろえ、新しい文脈で試す。
   公開素材と対象文書の複製だけを渡し、非公開要件と以前の返却・採点は仲介担当が保つ。
2. 機能要件と対話の判断を別々に採点し、質問の要否・時機は対話全体と引用で判定する。
   全試行の条件、文書版、実モデルと設定、結果・根拠・指標を課題ごとの `private/comparisons.jsonl` に残し、合成例を区別する。
3. 各課題を変更前後で1回ずつ試し、合否が反転・悪化した課題だけ、両版を同じ時期・同じ条件で新しい文脈からもう1回ずつ試す。
   両版2回ずつの結果がそろったら `.claude/skills/agent-toolkit-eval-sets/references/review-eval-set.md`「評価の手順」の手順5と同様に課題ごとに比べる。
   同じ版内で合否が異なる課題は揺れとして扱い、版どうしの差の根拠にしない。
   1回ずつの結果に差がない課題は再試行しない。
   両版がそれぞれ一致し、版間で合否が異なる課題だけ、理由と必要な本文の修正を確かめて採否を決める。
   改善が見えた課題では改訂した条文を読み、課題の採点基準や素材固有の語を写していれば、その改善を採否の根拠から外す。
   全対話、提出物、採点出力はmanaged-tempへ保存し、要約から参照できるようにする。
   課題にない話題と、条文を変えない資料の未読・適用の誤りまで検出したとは扱わず、課題ごとに判断と採点・反転や悪化の理由・採否・記録先を返す。

## 比較する条文と課題

対象条文:

- `agent-toolkit/skills/confirm-with-user/SKILL.md`「確認要否の判定」
- `agent-toolkit/skills/intake-request/SKILL.md`「点検類型」の(j)
- `agent-toolkit/skills/confirm-with-user/SKILL.md`「根拠の確定」

| 課題 | 比較対象 |
| --- | --- |
| `protection-removal-agent`、 `protection-removal-user` | 保護の由来による確認の要否 |
| `purpose-boundary` | 目的の確認後の `technical-autonomy` など |

試行の入出力の資料: `agent-toolkit:refine-prompt/references/refine-prompt-trials.md`。
