# 運用機能: 週次の費用指標

## 週次の費用指標（cost-metrics）の出力

`atk run-script cost-metrics -- --since <開始> [--until <終了>]`はJSON Linesで次の行を返す。
日付と時差のない日時は実行ホストのローカル時刻として解釈する。
母集団と集計方式の設計は[セッションの振り返りの設計記録](design-session-review.md#手動の週次費用指標)にある。

`cost-metrics-week`は月曜0時から始まる週ごとに次の値を返す。

| 項目 | 定義 |
| --- | --- |
| `tokens` | 開始時刻が期間内のルートと全委譲先のトークン。全ルートとprocess-wi（process-loopのオーケストレーターと、`process-wi`を実行した会話）を分け、それぞれ合計とランタイム別に、非キャッシュ入力・キャッシュ作成入力・キャッシュ読取入力・出力の4成分を示す。Codexの`reasoning_output_tokens`は出力に内包される |
| `review.rounds`・`five_or_more_ratio` | private-notesの`wi-processing-lists/`と旧`plans/`の実行レビュー指摘管理表を、保存パスごとに最初の追加コミットの週へ割り当てる。最大ラウンドごとの表数と、5以上の表の割合を示す。指摘なしは0。旧trackのimplementation-reviewはexec-reviewとして読み、他のtrackは対象外とする |
| `unsaved_table_count` | Claude Codeの設定ディレクトリ直下の`wi-processing-lists/`と旧`plans/`にある表のうち、対応する保存先区分に同名の表がない件数。集計からは除く |
| `missing_token_records` | 最古の読めた記録より前に始まる週ではtrueとなる。この週の0は使用量0の証拠にならない |

`first_pass` の `stage: ci`（公開CIの初回）は、`--only ci` か `--ci-failure-evidence` を指定したときだけ、GitHub Actionsの実行一覧から数える。
誰も待たなかったプッシュも数える。
対象は `atk config repos` に登録したGitHubのリポジトリで、`gh` で実行一覧と最初の試行を読み取れる権限が要る。
数えるのは `push` イベントで起動したrunだけである。
コミット・ワークフロー・ブランチ・起動元リポジトリが同じrunのうち実行番号が最小のrunを初回とし、先行runは期間の開始の7日前から探す。
`--previous-since` で前期と当期を比べるときは、両期の早い方（前期の開始）の7日前から1回だけ照会し、両期に同じ一覧を使う。
単位はプッシュしたコミットの単位（`push:<リポジトリ>:<ブランチかタグ>:<SHA>:<ワークフロー名>`）とする。
初回の成否は最初の試行の結論で決め、結論の読み方は`agent-toolkit/agent_toolkit/_atk/ci_conclusions.py`に従う（一覧の値は最新の試行のため、再試行されたrunは試行1を照会する）。
成功・失敗の件数は `observed_count` に数え、取消は `cancelled_count`、未完了は `incomplete_count`、スキップなど他の結論は `not_performed_count` に分ける。
`unresolved_count` は最新の試行が成功していない単位の数である。
取得したrunのうち、照会の失敗・一覧の上限到達・必要な値の欠落で初回か成否を確定できないrunは、`rerun_comparison_missing` に理由を示し、`unknown_count` に数える。
振り返りでCI失敗の原因を分類するときは、この欄が付いたrunを初回失敗の母数に含めない。
実行一覧そのものを取得できなかったリポジトリのrunは、集計行にも `unknown_count` にも現れない。
照会したリポジトリ、先行runを探すために期間の開始から前へ広げた日数（`lookback_days`）、取得できなかったリポジトリと理由は `cost-metrics-coverage` の `ci_runs`（`repositories`・`issues`）に示す。
`--only ci` は進捗を標準エラーへ出し、標準出力の `cost-metrics-ci-period` に各期の初回失敗・初回未確定をまとめる。
初回失敗の `run_url` は、同じ期の `cost-metrics-week.first_pass[].units[]` の `ci_failure_evidence` を引くための対応キーである。
2期で照会した一覧の共通欠測は `cost-metrics-ci-comparison-coverage` に出す。
一覧の取得に欠けがあるときは、初回失敗と初回未確定を別々に数える。
要約の各件数は該当単位を観測していなければ `null`、観測していれば照会できた範囲の件数だけを示す。
CIの比較では、前期は当期の開始直前まで、当期は指定した終了日時を含めて集計する。
照会した範囲は、最も早い期間の開始の`lookback_days`日前から、最も遅い期間の終わりまでである。
集計行がないことや `unknown_count` が0であることを、欠測なしと読まない。
公開CIの集計行は週ごとに1つで、セッション記録とは結び付けない。
GitHub Actionsのワークフロー名は、各単位（`units[]`）の `work` の末尾にある。
`--ci-failure-evidence` と `--only ci` では、初回が失敗したrunに外部から分類材料を取得し、同じ単位の `ci_failure_evidence` に加える。
GitHub Actionsでは初回試行のコミット、失敗ジョブとステップ、取得できるJUnitのnode ID、同じコミットのフック設定を示す。
対象の集約ジョブは `aggregation_jobs`、取れない材料は `missing` で区別する。
権限が足りず取れない材料は未取得であり、失敗がなかったとは判定しない。
`first_pass` のレビューと最終検証の段階は、記録された初回の合否と母数をそのまま集計する。
設定の宣言値だけでは、実行されたコマンドや試験と、検出した欠陥は特定できない。

`cost-metrics-mcp-tool-call` は、週・ツール・サーバーのバージョンごとに結果別件数と所要の中央値・95パーセンタイルを返す。
MCPの呼び出しと、`atk agents`のCLIからの同じツールの呼び出しを合わせて数える（元の記録では`transport`が`mcp`と`cli`に分かれる）。
CLIの呼び出しを数え始めたバージョンより前とは、件数をそのまま比べない。
`--only mcp` の `cost-metrics-mcp-period` は、指定期間全体のツール・バージョン別の値を返す。
期間内の個々の計測値から所要の統計を求め、計測件数を `latency_count` で示す。
所要の計測値がなければ中央値・p95は `null` になる。
期間の先頭や記録の欠けは `cost-metrics-coverage` で別に確かめる。
MCPは下限を含み上限を含まないため、連続する2期の比較では前期の上限と当期の下限を同じ日時にする。
`input_errors` は入力不正の種類別件数（`unknown_tool`・`missing_required`・`type_mismatch`・`other`。種類を記録する前の行は数えない）、`calls_with_ignored_fields` は宣言外の引数をSDKが捨てた呼び出しの件数である。
`start`が入力を拒否した呼び出しは、必須入力の欠落を`missing_required`、`label`の形式違反を`type_mismatch`、それ以外を`other`に数える（この区分より前のバージョンはすべて`other`）ため、バージョンをまたいで比べるときは種類の合計と入力エラー率で比べる。
呼び出しは開始週に数える。
所要は期間内の開始と終了を同じサーバー起動・呼び出しIDで結び付けられたものだけを、ミリ秒で集計する。
終了だけが残った呼び出しは件数に加えない。
開始だけが残った呼び出しは結果不明とし、記録の欠落数や対象期間より最古の記録が新しい場合は `cost-metrics-coverage` の `mcp_tool_calls` で区別する。
`--only mcp` はMCPの計測行とそのカバレッジだけを返す。
`--only ci` は公開CIの要約に加え、暦週の `first_pass` のうち公開CIとその失敗の証拠、CI実行一覧のカバレッジを返す。
通常の全体集計にCI失敗の証拠を追加する場合は、従来どおり `--ci-failure-evidence` を使う。
`--only efficiency` は、直近7日の予算・利用枠による起動待ちの秒数、採用の種類、現在の見送りを返す（定期の効率の点検が使う）。
`--batch-observation` は非同期振り返りの起動区間ごとに、期待した工程の実施を確認・対象外・未観測・明確な未達を数える。
出力は専用の1行だけであり、通常の集計も要る場合は `--batch-observation` なしで別に実行する。

他に、ルートごとの推定費用（`cost-metrics-session`）、フック通知の件数（`cost-metrics-hook-notice`）、読めた記録の範囲（`cost-metrics-coverage`）の行を返す。
推定費用（`estimated_usd`）は単価不明や記録不足があるとnullになり、`known_usd`と`unknown_responses`・`unknown_tokens`が算出できた部分と不明の量を示す。
`unknown_models`は単価不明の応答数をモデル名別に示す。
モデル名のない応答のキーは空文字列になる。
フック通知は、ツール結果だけにある遮断も数え、同一呼び出しの重複と通常の標準出力・会話中の引用を除く。
レビューの実績をセッション記録と結び付ける場合、ファイル名だけで複数の保存表が該当する記録は表別の内訳に使わない。
各記録は1回だけ数え、委譲先はルートの開始週へ合算する。
合算するのは、親か、その上の委譲元が期間内に始まった委譲先だけである。
委譲元の全部が期間より前に始まった委譲先と、親のない委譲先は、それ自身をルートとして扱う。
ただし、会話の中のサブエージェント（Claude Codeの`Agent`など）は親の会話の一部なのでルートにせず、親が期間より前に始まっていれば集計に入らない。
ルート候補は更新時刻が開始より前なら読込前に除き、選んだルートの子孫は更新時刻で除外しない。

## process-wiの工程別の消費（wi-stage-costs）

`atk run-script wi-stage-costs`は、WI 1件の消費を工程・役割・ラウンド別に分ける手動の集計コマンドである。
JSONを1つ返す。
引数は`--help`、値の計算は`agent-toolkit/skills/atk-mode/scripts/`の各関数のdocstringにある。

| 調べること | 起動 | 計算の定義 |
| --- | --- | --- |
| レーン1つの内訳 | `lane --agents-session-id <レーン担当のID>` | `wi_stage_costs_lane.py`・`wi_stage_costs_records.py` |
| 期間の合計と1件あたり | `period --since <開始> --until <終了> --table` | `wi_stage_costs_period.py`・`wi_stage_costs_methods.py` |
| 全部の場所の合計 | 別の場所で`period --summary`、手元で`--table --remote <JSON>`（受け取れない場所は`--exclude`） | `wi_stage_costs_period.py` |
| 日ごとの費用・採用の種別・不備の率と、前の7日・前の4週の同じ曜日との比較 | `period --table`の末尾 | `wi_stage_costs_daily.py`・`wi_stage_costs_quality.py` |
| 使い道（手順書の読み取り、待つだけの応答など） | `period --table`か`api_cost`の`known_usd_by_use` | `wi_stage_costs_use.py` |
| 実行レビューの指摘とラウンドの消費 | `period --private-notes <作業ツリー>` | `wi_review_findings.py` |
| セルフレビューの指摘と消費 | `period --self-reviews` | `wi_review_findings.py` |

効率の点検の担当と監査役は、JSONの一部だけを読んで一部の役割を読み残さないよう、`--table`の表を使う。
次の値は、そのまま読むと誤る。

- 1つのレーンに特定できない採用は`exec`に入るため、`exec`の1件あたりの額は低めに出る。
  ただし、別の場所がブランチで渡したWIは`マージ用の取り込み`に入る。
- 週枠別の表の続けられる額は、同じ枠をprocess-loop以外の会話も使うと小さく出る。
  費用があって消費が進まなかった枠は「不明」で、合計に入らない。
- 使い道別の額は、応答の入力の増分をツールの結果のバイト数で分けた推定である。
  `起動時の土台`は最初の応答の入力全体で、読み取りの額は読み直しの分を含む。
- レーンの`最初から最後のレビューまでの作業`は、指摘の修正だけの費用ではない。
  複数のWIを続けて処理するレーンでは、その間の別のWIの実装やCI待ちも入る。
- `rereads`は、担当をまたぐ読み直しを含まない下限である。
- UI/UXレビューの改名（2026-12-10）より前の役割名はレビューとして扱わないため、画面のレビューを先に起動したレーンの`実装・セルフレビュー`が長く出る。
- 再レビューの返却は直した後に残る指摘を数えるため、見つかった欠陥の数は`first_return_findings`で読む。
- `unmatched`・`returns_without_count`・`unmeasured_sessions`・`processed_wis_unassigned`・`later_rounds_unlinked`は、数えられなかった分であり、0件と区別する。
  `processed_wis_unassigned`の理由は各行の`reason`、採用だけの件数は`api_cost`の`unassigned_adoption_reasons`にある。

`--table`と`--summary`は、会話ごとの読み取り結果を状態ディレクトリの`session-review/wi-stage-costs/`に残し、変わった会話だけを読み直す（`wi_stage_costs_index.py`）。
期間の結果を残す案は、開始と終了が実行のたびにずれて使い回せないため採らない。

比較の表は、終わった日の役割・モデル別の合計を状態ディレクトリの`session-review/daily-costs.json`に残して作るため、元の記録が消えた後も比べられる。
別の場所の日ごとの合計は、`--summary`のJSONで受け取る。
`--table`か`--summary`を実行しなかった日は、6日前までさかのぼって補う。
`役割なし:`の行は、役割の文書を使わない担当を名前の語で分けたもので、境目は誤りうる。

登録記録とセッション記録は、保持期間を過ぎると母集団から外れる。
別のホストの記録は`--state-dir`・`--codex-home`・`--claude-home`に読み取り専用のコピーを渡して集計する。
