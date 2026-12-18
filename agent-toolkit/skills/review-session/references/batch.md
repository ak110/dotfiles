# 複数セッションの非同期振り返り（batch）

守る結果: 非活動の待ちセッションをまとめて横断分析し、共通原因の対策AWIと報告用UWIを重複・欠落なく保存して完了を記録する。

対象ごとの分析基準は`agent-toolkit:review-session/SKILL.md`に従い、本資料はbatchの起動・横断集計・保存・完了記録を定める。

## 起動

環境変数`AGENT_TOOLKIT_SESSION_REVIEW_BATCH`がない手動呼び出しでは、次の公開コマンドで別セッションとして起動する（追加着眼点がない場合は`--args batch`とし、進行中実行があればそちらへ委ねる）。

```sh
atk run-skill --args "batch <追加の着眼点>" agent-toolkit:review-session
```

- 自動起動は前回開始から6時間以上経過かつ同一OSアカウントで`add-awi-by-user`会話が開いていないときに限り評価され、手動起動は間隔制限・自動起動無効設定・失敗AWI抑止の対象外としてアカウント排他だけを保つ。
  batch自身の記録のみが非活動の場合は見送り、通常セッション混在時にまとめて分析する。

## 分析と保存

manifest・着眼点・実行識別子はSessionStart起動入力から取り、再開時は同一manifestの未完了分だけを続ける。

1. `batch_analysis`の分析記録を読み（再開時は作業契約「確定した判断」の既存記録から状態・結論・集計を引き継ぎ、今回使う分析記録の絶対パスを作業契約へ書く）、開始時刻と報告先を控える。
   手順2の横断集計は通読結果に依存しないため、並行手段があれば最初の通読前にリダイレクトなしで起動して`起動済み`へ実行識別子を記録し、終了未確認時は再起動せず引き継ぎ、失敗時は原因解消・再取得または理由付きの`確定: 結果なし`とする。
   `review-second-round`は索引再構築を含むため40分以上、Claude Codeバックグラウンドでは`timeout=2700000`を確保。
2. 未完了の対象ごとに`agent-toolkit:review-session/SKILL.md`工程2〜4を進め、`conversation_path`（および`reference_document`）を通読して対象行へ結論と状態を書いてから次対象へ進む。
   - ユーザー終了要求のメイン会話では未完了要求を原本で確認し、明示取り下げ・既存WI掲載・後任引継ぎ済みを除く残存要求を差分所在付きで回収する。
   - `partial_analysis`対象は読める全行を分析し、`unconfirmed_scope`と`recovered_record_lines`から欠測ID・物理行・件数を明記して完了とする。
   - `process-loop`の品質は`agent-toolkit:review-session/references/process-loop-quality.md`で判定を保存して期間比較する。
   - 横断集計はmanifestの`started_at`を終端、7日前同刻を開始として実行し、完了行を`確定`にする。
   - `atk run-script review-adoption -- --since <開始日時> --until <終了日時>`で実行レビュー採否を集計する。
     不採用率の高いモデル・levelや反復理由、`unknown_model_reasons`（`不明`割合増加時は新規1件の記録探索と是正）を分析する。
     `transferred`は除く。
   - `atk run-script review-second-round -- --since <開始日時> --until <終了日時> --release-date 2026-11-26 --draft-review --other-reviews`で種類別の2回目合格率を集計する。
     2026-12-10改名をまたぐUI/UXは前期間比較を省き、現行計画はオーケストレーター会話と`atk lane report`で照合し、実行レビューは累計50件到達回から95%基準と比べる。
     他種類で95%未満や低下があれば残存・修正起因・初回見落としを分けて対策を検討する。
   - 公開CI初回失敗は`atk run-script cost-metrics -- --previous-since <前期の開始> --since <当期の開始> --until <当期の上限> --only ci`を1回実行する。
     `agent-toolkit:query-session-records/SKILL.md`「初回品質とレビューの指標」で分類して設定改善要否を判定する。
     過去分類を流用せず、`rerun_comparison_missing_count`除外と一覧欠測の区別を守る。
   - MCPは`atk run-script cost-metrics -- --since <下限> --until <上限> --only mcp`を前期・当期に1回ずつ実行する。
     両期決着後に件数・中央値・p95・入力不正・失敗・`quota_exhausted`を比較する。
     欠測や未計測を0件・0msと扱わない。
   - 独立準備したレーンの起動元確認には`session-review-evidence`へ`--claude-session-id`か`--codex-thread-id`を渡す。
     起動元からのレーン取得には`session-review-prepare --agents-session-id`を使う。
3. 登録対象の対策・調査と回収要求を、中継浪費を防ぐためメイン自身が`agent-toolkit:draft-wi/SKILL.md`と役割文書`wi-draft-review`の独立投入前レビューを経て`source: session-review`で直接起草する。
   全対象完了と横断整理の後に予告して保存する。
   未確定方式は採用済みと書かず問いと到達点を示す。
   所要時間目標と超過分析は`agent-toolkit:review-session/references/cost.md`のbatch定義に従う。
4. 対象一覧・登録AWI・見送り・費用確認・部分分析の欠測・batch全体で1回の「振り返り自体の改善」を対応付けて報告本文を確定する。
5. `agent-toolkit:report-to-user/SKILL.md`と`agent-toolkit:review-session/references/report.md`に従う。
   書式は`agent-toolkit:review-session/references/report-formats-retrospective.md`を使う。
   `source: run-skill`・`scope: "agent-toolkit:review-session batch"`・手順1の`--target-repo`で報告用UWI 1件へ保存する。
   同期検収後に`atk run-script session-review-state -- finish`を実行し、回答を待たず終了を要求する。
   同一実行は同UWIを更新し、品質集計準備時は判定結果も`atk wi attach`で添付。
   保存未確認や失敗時は誤完了を防ぐため`finish`を実行せず原因と未完了対象を返し、状態管理仕様は`agent-toolkit:review-session/references/batch-state.md`に従う。
