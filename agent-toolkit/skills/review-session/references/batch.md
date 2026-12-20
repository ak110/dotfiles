# 自動振り返り（batch）の手順

未振り返りセッションをまとめて分析し、期間指標と改善提案を報告UWIへ記録する手順を定める。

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
3. 巡回品質の対象がある場合は`atk run-script process-loop-quality`（`prepare`と`record`）で判定結果をまとめ、報告UWIへ`atk wi attach`で添付する。

## 報告と終了

- 分析結果と起票候補を報告用UWI（`--source run-skill --scope "agent-toolkit:review-session batch"`）へ保存し、`atk run-script session-review-state -- finish`を実行して回答を待たずに終了する。
