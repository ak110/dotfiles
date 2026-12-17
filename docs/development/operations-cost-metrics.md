# 運用機能: 週次の費用指標

## 週次の費用指標（cost-metrics）の出力

`atk run-script cost-metrics -- --since <開始> [--until <終了>]`はJSON Linesで次の行を返す。
日付と時差のない日時は実行ホストのローカル時刻として解釈する。
母集団と集計方式の設計は[design-cost-metrics.md](design-cost-metrics.md)の「手動の週次費用指標」にある。

`cost-metrics-week`は月曜0時から始まる週ごとに次の値を返す。

| 項目 | 定義 |
| --- | --- |
| `adopted_awi_count` | private-notesのGit履歴で期間内に採用状態へ変わったAWI数。初出から採用済みの項目も含む。状態を保つ配置移行・本文編集とUWIを除き、全対象リポジトリを合算して同名ファイルを週内で1件とする |
| `tokens` | 開始時刻が期間内のルートと全委譲先のトークン。全ルートとprocess-wiを分け、それぞれ合計とruntime別に、非キャッシュ入力・キャッシュ作成入力・キャッシュ読取入力・出力の4成分を示す。Codexの`reasoning_output_tokens`は出力に内包される |
| `review.rounds`・`five_or_more_ratio` | private-notesの`wi-processing-lists/`と旧`plans/`の実行レビュー指摘管理表を、保存パスごとに最初の追加commitの週へ割り当てる。最大roundごとの表数と、5以上の表の割合を示す。指摘なしは0。旧trackのimplementation-reviewはexec-reviewとして読み、他のtrackは対象外とする |
| `unsaved_table_count` | Claude Codeの設定ディレクトリ直下の`wi-processing-lists/`と旧`plans/`にある表のうち、対応する保存先区分に同名の表がない件数。集計からは除く |
| `missing_token_records` | 最古の読めた記録より前に始まる週ではtrueとなる。この週の0は使用量0の証拠にならない |

`first_pass` の `stage: ci`（公開CIの初回）は、`--only ci` か `--ci-failure-evidence` を指定したときだけ、GitHub Actionsの実行一覧から数える。
会話の記録でCIを待ったかどうかは数え方に関わらず、誰も待たなかったpushも数える。
対象は `atk config repos` に登録したGitHubのリポジトリで、`gh` で実行一覧と最初の試行を読み取れる権限が要る。
数えるのは `push` イベントで起動したrunだけで、`pull_request`・`schedule`・`workflow_dispatch`・`release` などのrunは数えない。
commit・workflow・ブランチ・起動元リポジトリが同じrunのうち実行番号が最小のrunを初回とし、先行runは期間の開始の7日前から探す。
`--previous-since` で前期と当期を比べるときは、両期の早い方（前期の開始）の7日前から1回だけ照会し、両期に同じ一覧を使う。
単位はpushしたcommitの単位（`push:<リポジトリ>:<ブランチかタグ>:<SHA>:<workflow名>`）とする。
同じSHAでもリポジトリやブランチが異なるrunは同じ単位に数えない。
初回の成否は最初の試行の結論で決める（一覧の値は最新の試行のため、再試行されたrunは試行1を照会する）。
成功・失敗の件数は `observed_count` に数え、取消は `cancelled_count`、未完了は `incomplete_count`、スキップなど他の結論は `not_performed_count` に分ける。
`unresolved_count` は最新の試行が成功していない単位の数である。
取得したrunのうち、照会の失敗・一覧の上限到達・必要な値の欠落で初回か成否を確定できないrunは、`rerun_comparison_missing` に理由を示し、`unknown_count` に数える。
振り返りでCI失敗の原因を分類するときは、この欄が付いたrunを初回失敗の母数に含めない。
実行一覧そのものを取得できなかったリポジトリのrunは、集計行にも `unknown_count` にも現れない。
照会したリポジトリ、先行runを探すために期間の開始から前へ広げた日数（`lookback_days`）、取得できなかったリポジトリと理由は `cost-metrics-coverage` の `ci_runs`（`repositories`・`issues`）に示す。
`--only ci` は進捗を標準エラーへ出し、標準出力の `cost-metrics-ci-period` に各期の初回失敗・初回未確定・セッション記録の取得状況をまとめる。
初回失敗の `run_url` は、同じ期の `cost-metrics-week.first_pass[].units[]` の `ci_failure_evidence` を読むための照合キーである。
2期で照会した一覧の共通欠測は `cost-metrics-ci-comparison-coverage` に出す。
一覧の取得に欠けがあるときは、初回失敗と初回未確定を別々に数える。
要約の各件数は該当単位を観測していなければ `null`、観測していれば照会できた範囲の件数だけを示す。
CIの2期比較には時差付きで `--previous-since` に前期の開始、`--since` に当期の開始を渡す。
`--until` は当期の終了の1マイクロ秒前にし、次の期の開始とちょうど同時のrunを除く。
前期の上限も当期の開始の1マイクロ秒前となる。
照会した範囲は、最も早い期間の開始の`lookback_days`日前から、最も遅い期間の終わりまでである。
集計行がないことや `unknown_count` が0であることを、欠測なしと読まない。
会話の記録でCIを待ったrunには、その記録を出典（`source`）として添え、実行レビューの管理表へ結び付く場合は `review_tables` に示す。
集計行の `workflow` は出典の会話の作業の種類で、出典がないrunは `unknown` の行に入る。
GitHub Actionsのworkflow名は、各単位（`units[]`）の `work` の末尾にある。
`--ci-failure-evidence` と `--only ci` では、初回が失敗したrunに外部から分類材料を取得し、同じ単位の `ci_failure_evidence` に加える。
GitHub Actionsでは初回試行のcommit、失敗jobとstep、取得できるJUnitのnode ID、同じcommitのhook設定を示す。
対象の集約jobは `aggregation_jobs`、取れない材料は `missing` で区別する。
権限が足りず取れない材料は未取得であり、失敗がなかったとは判定しない。
`first_pass` のレビューと最終検証の段階は、記録された初回の合否と母数をそのまま集計する。
設定の宣言値だけでは、実行されたコマンドや試験と、検出した欠陥は特定できない。

`cost-metrics-mcp-tool-call` は、週・ツール・サーバーのバージョンごとに結果別件数と所要の中央値・95パーセンタイルを返す。
`--only mcp` の `cost-metrics-mcp-period` は、指定期間全体のツール・版別の値を返す。
期間内の個々の計測値から所要の統計を求め、計測件数を `latency_count` で示す。
呼び出しが観測されていなければ要約行は出ず、呼び出しがあっても所要の計測値がなければ中央値・p95は `null` になる。
期間の先頭や記録の欠けは `cost-metrics-coverage` で別に確かめる。
MCPは下限を含み上限を含まないため、前期は `--since <前期開始> --until <当期開始>`、当期は `--since <当期開始> --until <当期終了>` を同じ時差付きで渡す。
期をまたいで終了した呼び出しは開始のある期では結果不明となり、終了の期では件数に含まれない。
この境界による未照合を記録の消失とはみなさず、件数や所要の増減を比較できる範囲を示す。
`input_errors` は入力不正の種類別件数（`unknown_tool`・`missing_required`・`type_mismatch`・`other`。種類を記録する前の行は数えない）、`calls_with_ignored_fields` は宣言外の引数をSDKが捨てた呼び出しの件数である。
`start`が入力を拒否した呼び出しは、必須入力の欠落を`missing_required`、`label`の形式違反を`type_mismatch`、それ以外を`other`に数える（この区分より前の版はすべて`other`）ため、版をまたいで比べるときは種類の合計と入力エラー率で比べる。
呼び出しは開始週に数える。
所要は期間内の開始と終了を同じサーバー起動・呼び出しIDで照合できたものだけを、ミリ秒で集計する。
終了だけが残った呼び出しは件数に加えない。
開始だけが残った呼び出しは結果不明とし、記録の欠落数や対象期間より最古の記録が新しい場合は `cost-metrics-coverage` の `mcp_tool_calls` で区別する。
`--only mcp` はMCPの計測行とそのカバレッジだけを返し、セッションや作業項目の記録を開かない。
`--only ci` は公開CIの要約に加え、暦週の `first_pass` のうち公開CIとその失敗の証拠、セッション記録とCI実行一覧のカバレッジを返す。
通常の全体集計にCI失敗の証拠を追加する場合は、従来どおり `--ci-failure-evidence` を使う。
`--batch-observation` は非同期振り返りの起動区間ごとに、期待した工程の実施を確認・対象外・未観測・明確な未達を数える。
出力は専用の1行だけであり、通常の集計も要る場合は `--batch-observation` なしで別に実行する。

他に、ルートごとの推定費用（`cost-metrics-session`）、hook通知の件数（`cost-metrics-hook-notice`）、読めた記録の範囲（`cost-metrics-coverage`）の行を返す。
推定費用（`estimated_usd`）は単価不明や記録不足があるとnullになり、`known_usd`と`unknown_responses`・`unknown_tokens`が算出できた部分と不明の量を示す。
`unknown_models`は単価不明の応答数をモデル名別に示す。
モデル名のない応答のキーは空文字列になる。
hook通知は、ツール結果だけにある遮断も数え、同一呼び出しの重複と通常の標準出力・会話中の引用を除く。
レビューの実績をセッション記録と結び付ける場合、ファイル名だけで複数の保存表が該当する記録は表別の内訳に使わない。
各記録は1回だけ数え、委譲先はルートの開始週へ合算する。
ルート候補は更新時刻が開始より前なら読込前に除き、選んだルートの子孫は更新時刻で除外しない。

## process-wiの工程別の消費（wi-stage-costs）

`atk run-script wi-stage-costs`は、WI 1件の消費を工程・役割・round別に分ける手動の集計コマンドである。
JSONを1つ返し、永続状態を持たない。

- `lane --agents-session-id <レーン担当のID>`は、指定した担当を含むレーンの1回分と、その配下の全担当を集計する。
  読む記録は、指定した担当と同じ所有登録のレーン担当とその配下に限る。
- `period --since <開始> --until <終了> --wi-dir <private-notes>`は、期間内に統合したレーンのすべてを、レーンを起動した主体で3つの方式に分けて集計する。
  スーパーバイザー（`process-loop/supervisor/state.json`の`supervisor_id`）が起動したレーンを`llm-orchestrator`とする。
  常駐スケジューラー（`process-loop/state.json`の`scheduler_id`）が起動したレーンは`scheduler`、それ以外は`previous-orchestrator`とする。
  どちらかの記録がないときは標準エラーと`warnings`に示し、JSONとして読めなければ終了2で止める。

レーンの1回分は、同じ所有登録を受けたレーン担当（交代と起動し直しを含む）のうち、統合までの担当である。
`atk lane integrate`の`phase: finalized`の出力か`atk lane report`の`integrated`の出力が会話に残ったレーンを、統合したレーンとする。
WI 1件あたりの分母は、母集団のレーンが処理したWI（採用と却下、却下の件数は`wis_rejected`）を1件につき1レーンで数えた件数である。
統合の出力の`processed_wis`にあるWIはそのレーンへ、残りは会話がそのWIに触れて処理日時の直後に統合したレーンへ割り当てる。
割り当てられなかった期間内のWIは`processed_wis_unassigned`に残る。

工程はレーン担当の直下の担当の役割で決め、孫以下の担当は直下の担当の工程とroundへ含める。
レーン担当の本体は、`atk lane report`の`plan_ready`より前を`計画`、最初のレビュー（実行・UI/UX）の起動までを`実装・セルフレビュー`、そこから最後の`integration_ready`までを`実行レビュー対応`、その後を`統合`に分ける。
UI/UXレビューの改名（2026-12-10）より前の役割名は、レビューとして数えない。
その期間のレーンは実行レビューの起動を最初のレビューとして区切るため、画面のレビューを先に起動したレーンでは`実装・セルフレビュー`が長く出る。
`atk lane report`を持たない旧方式のレーンは、最初のレビューの起動までを`計画・実装・セルフレビュー`、最後のレビューの終了までを`実行レビュー対応`、その後を`統合`と推定する。
報告もレビューもないレーンは`レーン担当（区切り不明）`になる。
レーンを起動した主体が直接起動したレーン担当以外の担当（公開、WIの登録、回復・検収など）は、期間内の消費と所要・turnを、その役割の工程か`オーケストレーター配下のその他`と、役割別（`roles`）へ数える。
`llm-orchestrator`はスーパーバイザーの歴代のオーケストレーター、`previous-orchestrator`はレーンを起動したルートの会話の期間内の消費・所要・turnを、工程と役割の`オーケストレーター`へ数える。
オーケストレーターの`wakes`は起こされたturnの数で、交代後の最初のturnの消費は、後のturnの中央値を引いた下限と、turn全体の上限で示す。

レビューの指示（起動時の指示と継続の指示）は、その本文を`user`の発言に含むturnへ順に対応付ける。
turnで最初に見つかった指示がそのturnを始めた指示で、同じturnで後に見つかった指示は追送（`steered`）である。
起動時の指示と`round`を持つ指示が始めたturnをレビューの起動（`starts`）とする。
`round:`の行を持たない指示も、依頼の語（再レビュー、レビュー第N回、round Nとして・round Nの依頼など）を持つか、訂正・追記の語を持たずに新しい`対象HEAD`を渡せば起動とし、本文の回数をroundにする（`rounds_from_text`）。
回数を本文から読めない起動は直前のroundの次とし、`rounds_inferred`に数える。
それ以外の指示が始めたturnと指示のないturnは直前のroundへ含める。
トークンはCodexの`task_started`とClaude Codeの`promptId`の変わり目で区切ったturnに分ける。
同じ担当が一度読んだ資料（ファイルの読取と`cat`・`sed -n`などの表示の対象のパス）を、範囲や書き方を変えても再び読んだ件数と結果のバイト数を、読み直しの指標（`rereads`）として工程ごとに示す。
担当をまたぐ読み直し（交代の後任、レビュー担当とその子）は含まないため、回数は読み直しの下限である。
バイト数は既読の資料を1つでも含む呼び出しの出力全体を数えるため、複合コマンドでは未読の資料の分も含む。
Codexは`exec_command`の呼び出しと、`exec`のセルの中の`tools.exec_command({cmd: ...})`の両方を読む。

`period`の出力だけが持つ`api_cost`の`orchestrator_wakes`は、スーパーバイザーの歴代のオーケストレーターの応答を、turnを始めた契機ごとに分けた値である。
契機ごとにturn数（`turns`）・応答数（`responses`）・API換算額（`known_usd`）・1応答が読んだ文脈の平均（`mean_context_tokens`）・トークンの内訳（`tokens`）を、額の大きい順に示す。
会話の最初のturnは`起動した最初のturn`（交代の立ち上げ）に数える。
ほかのturnは、始めた伝言が運んだ項目により、`ユーザーの伝言・回答`、`担当の通知`、`担当の終了だけ`、`監査役の伝言だけ`、`リリースの締切だけ`、`定期の仕事だけ`、`引き継ぎの受領だけ`の順で先に当たる種類に数える。
引き継ぎの行は他の契機の伝言に添えられるため、最後に当てる。
急がない知らせ（正常な終了、`【重要】`の印がない監査役の伝言、定期の仕事）は最長10分まとめて渡すため、1通に複数の契機が並ぶ。
報告済みの内容だけの終了（「新しい事項は無い」と付く項目）は他の契機に添えられるため、ほかに契機となる項目がない伝言だけを`担当の終了だけ`に数える。
伝言のない監査の結果も契機に数えない。
`その他`は、上のどれにも当たらない伝言（再開の確認など）と、スーパーバイザーの伝言でない発言で始まったturnである。
`known_usd_by_role`の`オーケストレーター`には、レーンを直接起動した他の会話（手動のprocess-wiのメインなど）の額も入る。
その会話が期間内になければ、契機ごとの額の合計と一致する。

`api_cost`の`methods`は、費用と採用を進め方で分けた値である。
レーン担当とその配下の費用は`exec`、割り当てたWIがマージ用（`merge_branch`を持つ）の分は`merge`へ入れ、両方を持つレーンは件数の割合で分ける。
`lane-run`の費用は、工程の会話と、コマンドを動かした`shell`の担当の費用である。
マージ用の取り込みを動かした`shell`の担当の費用は、記録の所有登録のパスで見分けて`merge`へ入れる。
どのレーンの配下でもない担当とオーケストレーターの費用は、作業項目に付かない役割（`other`）へ入れ、全採用で割る。
4つの費用の合計は役割別の合計と一致する。
採用は、マージ用のWI（`lane-run`で取り込んだ分を含む）を`merge`、残りのうち`lane-run`が`integrated`で終えたWIを`lane-run`、それ以外を`exec`に数える。
`lane-run`が止まって`exec`の担当が引き継いだWIは`exec`の採用で、止まるまでの費用は`lane-run`に残る。
レーンを1つに決められない採用も`exec`に入るため、`exec`の1件あたりの額は低めに出る。
`weekly_forecast_usd`は、マージ用を除く1件あたりの額と`other`の1件あたりの額の和に週の処理量の目標を掛けた値で、目標の全件を普通の項目とみなす。

`lane-run`の工程は`agents_server`の登録を持たないため、`<state_dir>/lane-runs/*/record.json`の会話IDから会話の記録を読む。
1つの会話が実装と直しのように複数の工程を持つため、応答の時刻で`lane-run-<工程>`の役割へ分ける。
`lane_runs`は記録ごとの費用で、`recorded_usd`（期間内に始めた工程の`cost_usd`の合計）は照合にだけ使う。
`modes`と`lanes`はレーン担当の工程の集計で、`lane-run`の工程とそのWIを含まない。

`--table`を付けると、JSONの代わりに、週枠別、進め方別（`methods`）、役割別（`known_usd_by_role`）、使い道別（`known_usd_by_use`）、契機別（`orchestrator_wakes`）の費用の表だけを額の大きい順に出す。
週枠別の表の「続けられる1件あたりドル」は、期間の費用を週枠の消費の割合で割って枠の大きさを求め、週の処理量の目標（`wi_stage_costs_period.py`の`WEEKLY_TARGET`）で割った値である。
同じ枠をprocess-loop以外の会話も使うと、枠を実際より小さく見積もる。
費用があって消費が進まなかった枠は「不明」と示し、費用のない枠（使い切った枠など）は行を出さない。
どちらも「合計」の続けられる額に入らない。
表の採用の件数は、レーンを1つに決められない採用（`unassigned_adoptions`。代表へまとめた分や、オーケストレーターが直接採否を決めた分）も含む。
効率の点検と監査役は、JSONの一部だけを読んで役割を見落とさないよう、この表を使う。

`known_usd_by_use`は、役割別と同じ応答の費用を使い道とエンジンで分けた値で、エンジンごとの合計は役割別の費用のエンジンごとの合計と一致する。
エンジンは会話の記録を書いた実行系で、Antigravityで動かしたClaudeのモデルは`agy`に入る。
分け方は`wi_stage_costs_use.py`にあり、次の推定を使う。

- 応答の入力の増分を、前の応答の出力と、その後に加わったツールの結果と発言へ割り当てる。
  複数の結果は本文のバイト数で分ける。
  残った内容は後の応答でも同じ区分に入るため、読み取りの額は読み直しの分を含む。
- 最初の応答の入力は、全て`起動時の土台`とする。
- `手順書の読み取り`は、スキル、その参照資料、役割、規範、`AGENTS.md`・`CLAUDE.md`の本文である。
  コードや`docs/`の読み取りは`その他のツールの結果`に入る。
- `待つだけの応答`は、全てのツール呼び出しが待ちか状態の照会の応答で、入力と出力の全額を入れ、他の区分へ入れない。
  待った結果の本文を後の応答が読み直した分は、`その他のツールの結果`に入る。
- `分けられなかった分`は、1つの結果に複数の区分の本文が入ったもの、起動後の発言、圧縮の要約、記録に本文のない入力である。

`review_reruns`はレビューの起動を、レーン・役割・種類と系統・`対象HEAD`・評価前提の組で比べる。
各起動の消費は、その起動から次の起動までの同じ担当のturnの合計である。
同じ組の2回目以降を、同じ会話の継続（`repeated_same_owner`）と別の会話からの起動（`repeated_after_rotation`）に分ける。
同じ`対象HEAD`で種類や評価前提が異なる起動は`required_same_head`に入る。
`対象HEAD`がない起動と継続で`対象HEAD`を省いた起動は`unmatched`に入り、0件と区別する。

`period`に`--private-notes <private-notesの作業ツリー>`を渡すと、実行レビューの管理表（`*.exec-review.tsv`）の指摘の区分を、レーンのroundの消費へ結ぶ。

- 対象はprivate-notesのGit履歴で最初に追加された時刻が、期間の開始の2日前から終了までの表である。
  処理対象WI一覧と同名の表は同名の一覧（`<stem>.md`）のfrontmatterの`related_wis`から、直接実装の表（`wi-<短縮OID>-<先頭WIのstem>.exec-review.tsv`）は名前の先頭WIから、表が扱うWIを得る。
- 表のWIを`wis`に持つレーンが1つなら、そのレーンへ結ぶ（`linked.wi`）。
  複数なら、表を保存した時刻（Git履歴で最初に追加した時刻）が稼働期間に入るレーンが1つのときに結ぶ。
  稼働期間は、レーンの起動から最後の統合の1時間後までである。
- WIで1つに決まらなければ、表のファイル名を会話に含み、保存した時刻が稼働期間に入るレーン（WIで候補が複数ならその中）が1つのときに結ぶ（`linked.mention`）。
  前例として他のレーンの表を読んだ会話を除くため、稼働期間の外のレーンには結ばない。
  同名の表が複数ある名前は会話では結ばない。
  1つの表が複数のWIを持っても、結ぶ先はレーンの1回分である。
  1つのレーンが複数の表を持つときは、同じround番号の指摘を合算する。
- `exec_review_tables`は期間内に追加した表について、結んだ件数と、結べなかった件数を理由（`複数のレーンに該当`、`会話にあるレーンの稼働期間外`、`WIのレーンが母集団に無い`、`WIを読めずレーンの会話にも無い`）と命名（`plan`・`direct`）別に示す。
  直接実装の表（implement）と期間内に統合しなかったレーンの表は、母集団のレーンがないため結べない。
- 指摘は`exec-review`の行のうち、担当の記録・実装時の判断の行と取り下げた行を除いて数える。
  round 1の指摘は`初回の指摘`、round 2以降は`区分:`の値（読めなければ`区分なし`）とする。
- round k（2以上）は、round k-1の指摘を直した後の再レビューとして生じたとみなす。
  round kの消費（実行レビューの担当とその配下のturn）をround k-1の指摘の区分へ件数の比で配り、round k-1に指摘がなければ`前roundの指摘なし`へ入れる。
  レーン担当の修正の消費（`実行レビュー対応`）はroundに分かれないため、この配分に含めない。
- 方式ごとの`exec_review_findings`は区分ごとに、指摘数（`findings`）、生んだround数（`generated_rounds`）、配った消費を示す。
  配った消費が表を結べたレーンのround 2以降の消費に占める割合は`share_of_later_rounds`、キャッシュ読取を除いた割合は`share_of_later_rounds_non_cache`である。
  表を結べなかったレーンのround 2以降は`later_rounds_unlinked`に、表にだけあり消費のないroundの数は`table_rounds_without_cost`に分ける。
  レーンごとの結んだ表と、roundごとの区分の件数は`lanes`の`exec_review_tables`と`exec_review_findings_by_round`にある。

`period`に`--self-reviews`を渡すと、母集団のレーン担当の配下（孫以下を含む）のセルフレビューの担当（工程が`セルフレビュー`の役割）を、役割ごとに方式別の`self_reviews`へまとめる。

- 返却はセッション記録の`wait`の受領から`review-second-round`と同じ処理で読み、索引を`<state_dir>/session-review/draft-review-index/`に置く。
  記録のルートは`--record-root`（反復可）で変えられ、既定はClaude Codeの`projects/`とCodexの記録である。
- 指摘数は各返却の`未解決の指摘数`である。
  担当ごとの最初の返却の値の合計を`first_return_findings`、全返却の合計を`all_return_findings`、最初の返却が0件の担当の数を`first_return_zero`とする。
  再レビューの返却は直した後に残る指摘を数えるため、新しく見つかった欠陥の数は`first_return_findings`で読む。
- `未解決の指摘数`を持たない返却（`similar-review`など）は`returns_without_count`に数え、0件と区別する。
- 消費は担当のセッションの全turnで、`input_tokens_with_cache`は新規入力・キャッシュ作成・キャッシュ読取の合計（読み込みの量）である。
  返却を記録から読めない担当もあるため、指摘数を読めた担当の数を`sessions_with_count`、その消費（キャッシュ読取を除く）を`counted_non_cache_tokens`に分ける。
  `non_cache_tokens_per_first_finding`は`counted_non_cache_tokens`を`first_return_findings`で割った値である。

登録記録は解放後も`handoff_info`に起動時の内容を保つが、保持期間を過ぎた記録とセッション記録は母集団から外れる。
記録の見つからない担当は`unmeasured_sessions`に残る。
別のホストの記録は`--state-dir`・`--codex-home`・`--claude-home`に読み取り専用のコピーを渡して集計する。
