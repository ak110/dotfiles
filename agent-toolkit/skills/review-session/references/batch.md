# 自動振り返り（batch）の手順

未振り返りセッションをまとめて分析し、必要な対策をAWIに登録して、期間指標と結論を報告UWIへ記録する手順を定める。

## 起動と集計

```text
atk run-skill --args "batch <追加の着眼点>" agent-toolkit:review-session
```

1. 起動入力の`batch_manifest`に列挙された対象セッションについて`agent-toolkit:review-session/SKILL.md`に従い一次選別と原因分析する。
   `atk run-script session-review-state -- prepare-analysis`の示す分析記録に、対象ごとの状態と結論、横断の集計を埋める。
   範囲の確定は起動元に任せる。
2. 当期と前期の比較として、実行レビュー採否（`atk run-script review-adoption -- --since <開始日時> --until <終了日時>`）を集計する。
   公開CIは`atk run-script cost-metrics -- --only ci --previous-since <前期開始> --since <当期開始> --until <次期開始の1マイクロ秒前>`で集計する。
   MCPは各期に`--only mcp --since <開始> --until <次期開始>`を使う。
   日時は時差付きで渡す。
   終了コードと保存先の出力を確かめ、欠測と0件を分けて比べる。
   合わせて2回目合格率（`atk run-script review-second-round -- --since <開始日時> --until <終了日時> --release-date 2026-11-26 --draft-review --other-reviews`）を集計する。
3. オーケストレーターの会話が対象になくても、毎回次の手順で巡回品質を集計する。

### 採用したAWIの不備の率

1. `atk run-script process-loop-quality -- prepare --manifest <batch_manifest> --since <前期開始> --output <候補JSON>`を実行する。
   ユーザーの指摘、UWIの回答、是正候補のAWI（`corrective-awi`）と前回の未確定分を調べる。
   候補の`wi`は出典であり、不備のあったAWIとは限らない。
   `atk wi show`で元の要求と採用結果を比べ、採用時の不備と確かめたものだけを`incomplete-wi`とし、判定の`wi`に元のAWIのファイル名を書く。
   新しい要求は除き、確かめられなければ未確定とする。
2. `atk run-script process-loop-quality -- record --prepared <候補JSON> --judgments <判定JSON> --output <保存先>/process-loop-quality.json`で保存する。
   判定JSONには観測区間と資料ごとの確認範囲・欠測（`observations`）、各候補のIDを根拠にした判定（`decisions`）を記す。
   候補IDは`evidence`に入れる。
   前回の未確定分（`pending`）を再判定するときは、判定の`id`を変えずに`at`を新しい判定時刻にする。
   書式は`agent_toolkit/_common/review_quality.py`の`Observation`と`Decision`を参照する。
   採用件数は自動で数えるので`adopted`は入力しない。
3. 当期と前期それぞれに次を実行し、通常の採用AWI数、不備を確認したAWI数とその割合を並べて報告する。
   同じAWIへの複数の指摘は1件とし、後から判明した不備も採用した期間に数える。

   ```text
   atk run-script process-loop-quality -- summary --notes <private-notes> --since <開始> --until <次期開始> --include <保存先>/process-loop-quality.json
   ```

   採用0件なら率は対象外とする。
   `incomplete_rate_partial`が真なら確認済みの下限と明記する。
   後日の観測も含めた未確定数（`incomplete_rate_unknown`）と欠測（`incomplete_rate_gaps`）を添える。
   算出できなければ、読めなかった記録と試した操作を示す。

## 報告と終了

1. 対策ごとに採否を決め、`agent-toolkit:draft-wi/SKILL.md`「作業中の不具合の登録区分」の基準に当たるものをAWI（`source: session-review`）に登録する。
2. 分析結果、登録したAWIのファイル名、見送った対策と理由を、報告用UWI（`--source run-skill`）へ保存する。
3. そのUWIへ`atk wi attach`で`process-loop-quality.json`を添付する。
4. `atk run-script session-review-state -- finish`を実行して回答を待たずに終了する。
