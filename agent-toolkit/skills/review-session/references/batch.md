# 自動振り返り（バッチ）の手順

未振り返りセッションをまとめて分析し、必要な対策をAWIに登録して、期間指標と結論を報告用UWIへ記録する手順を定める。

## 起動と集計

```text
atk run-skill --args "batch <追加の着眼点>" agent-toolkit:review-session
```

1. 起動入力の`batch_manifest`に列挙された対象セッションについて`agent-toolkit:review-session/SKILL.md`に従い一次選別と原因分析する。
   `atk run-script session-review-state -- prepare-analysis`の示す分析記録に、対象ごとの状態と結論、横断の集計を埋める。
   結論には、`mandatory_candidates`の扱いを候補IDで書く（続く番号は`c0012〜c0020`のようにまとめてよい）。
   範囲の確定は起動元に任せる。
   分析記録の「改善点と振り返り候補の行」の表は、全行に採否と理由を書く。
   この表には、対象の会話の行と、process-loopが起動した担当の会話のうち受付に入っていない行が載る（後者は行だけが集められ、会話は対象に入らない）。
   対象の会話が0件でも、この表に行があれば評価する。
   同じ事象を言い換えた行は、1行を代表にして残りの理由に代表の行IDを書く。
   `採用`の行は、本書「報告と終了」1でAWIを登録した後に、理由へWI名を書く。
   採否か理由が空の行、WI名のない`採用`の行、結論に扱いのない必須候補が残る間は、`finish`が完了を断り、足りないものを示す。
2. 当期と前期の比較として、`実行レビュー`採否（`atk run-script review-adoption -- --since <開始日時> --until <終了日時>`）を集計する。
   公開CIは`atk run-script cost-metrics -- --only ci --previous-since <前期開始> --since <当期開始> --until <次期開始の1マイクロ秒前>`で集計する。
   MCPは各期に`--only mcp --since <開始> --until <次期開始>`を使う。
   日時は時差付きで渡す。
   終了コードと保存先の出力を確かめ、欠測と0件を分けて比べる。
   合わせて、投入前・計画・読者別・画面・投稿前の各レビューの2回目合格率を集計する。
   コマンドは`atk run-script review-second-round -- --since <開始日時> --until <終了日時> --release-date 2026-11-26 --draft-review --other-reviews`とする。
   出力の`draft_review`と`other_reviews`を読む。
   同じ出力にある実行レビューの率は週次のメタ分析で見るため、ここでは判定も報告もしない。
3. オーケストレーターの会話が対象になくても、毎回「採用したAWIの不備の率」を集計する。

### 採用したAWIの不備の率

採用した後に不備と分かったAWIの割合を、前期と比べる。

1. `atk run-script process-loop-quality -- prepare --manifest <batch_manifest> --since <前期開始> --output <候補JSON>`で候補を取り、ユーザーの指摘、UWIの回答、是正候補のAWIと前回の未確定分を調べる。
   候補の`wi`は出典であり、不備のあったAWIとは限らない。
   `atk wi show`で元の要求と採用の結果を比べ、採用時の不備と確かめたものだけを不備とし、新しい要求は除く。
   確かめられなければ未確定とする。
2. 判定を次のコマンドで保存する。

   ```text
   atk run-script process-loop-quality -- record --prepared <候補JSON> --judgments <判定JSON> --output <保存先>/process-loop-quality.json
   ```

   書式と再判定の仕方は`record --help`にある。
3. 当期と前期それぞれを次のコマンドで集計し、採用したAWI数、不備を確認した数と割合、未確定と欠測の数を並べて報告する。

   ```text
   atk run-script process-loop-quality -- summary --notes <private-notes> --since <開始> --until <次期開始> --include <保存先>/process-loop-quality.json
   ```

   採用0件なら率は対象外とし、`incomplete_rate_partial`が真なら確認済みの下限と明記する。
   算出できなければ、読めなかった記録と試した操作を示す。

## 報告と終了

1. 対策ごとに採否を決め、`agent-toolkit:draft-wi/SKILL.md`「作業中の不具合の登録区分」の基準に当たるものをAWI（`source: session-review`）に登録する。
2. 分析結果、登録したAWIのファイル名、見送った対策と理由を、報告用UWI（`--source run-skill`）へ保存する。
   「改善点と振り返り候補の行」は、採否ごとの件数を書く。
3. そのUWIへ`atk wi attach`で`process-loop-quality.json`を添付する。
4. `atk run-script session-review-state -- finish`を実行して回答を待たずに終了する。
