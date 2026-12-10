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

`first_pass` の `stage: ci` で初回失敗だった単位には、記録が示した `run_url` が付く。
[公開時のbaseline](../../agent-toolkit/skills/publish-changes/SKILL.md#baselineの作成)は、push前に同じリポジトリ・宛先ref・コミットで見つかったrunのID一覧である。
同じ会話の記録で、その一覧が空のbaselineを書き、同じbaselineを指定したCI待機で正式結果を得た場合だけ初回に数える。
コミットはbaselineを書いた呼び出しの`--sha`か40桁の`--source-ref`から取り、宛先refは`refs/heads/`付きへそろえる。
baselineのコミットを特定できない待機（待機の`--sha`だけで補わない）、待機の`--sha`がbaselineと異なる待機、`--follow-cancelled`の待機、別の会話が書いたbaselineの待機は初回に数えない。
実行レビューの記録から作業の計画、対象リポジトリ、宛先ref、レビュー済みコミットが一致すると特定できる場合は、単位をその管理表（`table:<管理表>:<job>`）とする。
特定できない場合は、pushしたコミットの単位（`push:<リポジトリ>:<宛先ref>:<SHA>:<job>`）とする。
process-loopではレーンが審査するのはレーンブランチのHEADで、公開担当がpushするのは統合後のSHAのため、多くはコミットの単位になる。
同じSHAでもリポジトリや宛先refが異なるrunは同じ単位に数えない。
初回か不明な正式runは `ci_observations` に、観測した週のURL・合否・出典を示す。
初回成功や失敗の件数には含めない。
会話の開始が期間より前でも、対象期間の観測は含める。
`--ci-failure-evidence` を指定する場合だけ、外部から分類材料を取得し、同じ単位の `ci_failure_evidence` に加える。
取得には対象のGitHub Actionsの実行URLと、その実行・ログ・成果物・リポジトリの内容を `gh` で読み取れる権限が要る。
URLがない場合や権限が足りない場合は材料の未取得であり、失敗がなかったとは判定しない。
GitHub Actionsでは初回試行のcommit、失敗jobとstep、取得できるJUnitのnode ID、同じcommitのhook設定を示す。
後の試行と同じ初回実行の重複記録は `excluded` とし、原因の分類に含めない。
収集した成功・失敗の実行のうち、同じcommitとworkflowで、イベント・起動元リポジトリ・ブランチが同じ後続のpushを除外する。
PRからの起動は、これらに加えて同じPR番号の場合に除外する。
対象の集約jobは `aggregation_jobs`、取れない材料は `missing` で区別する。
手動起動や起動条件を特定できない実行は、再実行か判断できないことを `rerun_comparison_missing` で示す。
先行実行の情報が欠け、起動条件の一致を判定できない場合も同じ欄に示す。
振り返りでCI失敗の原因を分類するときは、この欄が付いた実行を確定した初回失敗の母数に含めない。
通常の `first_pass` は記録された初回の合否と母数をそのまま集計する。
設定の宣言値だけでは、実行されたコマンドや試験と、検出した欠陥は特定できない。

`cost-metrics-mcp-tool-call` は、週・ツール・サーバーのバージョンごとに結果別件数と所要の中央値・95パーセンタイルを返す。
`input_errors` は入力不正の種類別件数（`unknown_tool`・`missing_required`・`type_mismatch`・`other`。種類を記録する前の行は数えない）、`calls_with_ignored_fields` は宣言外の引数をSDKが捨てた呼び出しの件数である。
`start`が入力を拒否した呼び出しは、必須入力の欠落を`missing_required`、`label`の形式違反を`type_mismatch`、それ以外を`other`に数える（この区分より前の版は全て`other`）ため、版をまたいで比べる時は種類の合計と入力エラー率で比べる。
呼び出しは開始週に数える。
所要は期間内の開始と終了を同じサーバー起動・呼び出しIDで照合できたものだけを、ミリ秒で集計する。
終了だけが残った呼び出しは件数に加えない。
開始だけが残った呼び出しは結果不明とし、記録の欠落数や対象期間より最古の記録が新しい場合は `cost-metrics-coverage` の `mcp_tool_calls` で区別する。
`--only mcp` はMCPの計測行とそのカバレッジだけを返し、セッションや作業項目の記録を開かない。
`--only ci` は暦週の `first_pass` のうち公開CIとその失敗の証拠、およびセッション記録のカバレッジだけを返す。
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
- `period --since <開始> --until <終了> --wi-dir <private-notes>`は、期間内に統合したレーンの全てを、レーンを起動した主体で3つの方式に分けて集計する。
  スーパーバイザー（`process-loop/supervisor/state.json`の`supervisor_id`）が起動したレーンを`llm-orchestrator`とする。
  常駐スケジューラー（`process-loop/state.json`の`scheduler_id`）が起動したレーンは`scheduler`、それ以外は`previous-orchestrator`とする。
  どちらかの記録が無い時は標準エラーと`warnings`に示し、JSONとして読めなければ終了2で止める。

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
報告もレビューも無いレーンは`レーン担当（区切り不明）`になる。
レーンを起動した主体が直接起動したレーン担当以外の担当（公開、WIの登録、回復・検収など）は、期間内の消費と所要・turnを、その役割の工程か`オーケストレーター配下のその他`と、役割別（`roles`）へ数える。
`llm-orchestrator`はスーパーバイザーの歴代のオーケストレーター、`previous-orchestrator`はレーンを起動したルートの会話の期間内の消費・所要・turnを、工程と役割の`オーケストレーター`へ数える。
オーケストレーターの`wakes`は起こされたturnの数で、交代後の最初のturnの消費は、後のturnの中央値を引いた下限と、turn全体の上限で示す。

レビューの指示（起動時の指示と継続の指示）は、その本文を`user`の発言に含むturnへ順に対応付ける。
turnで最初に見つかった指示がそのturnを始めた指示で、同じturnで後に見つかった指示は追送（`steered`）である。
起動時の指示と`round`を持つ指示が始めたturnをレビューの起動（`starts`）とする。
`round:`の行を持たない指示も、依頼の語（再レビュー、レビュー第N回、round Nとして・round Nの依頼など）を持つか、訂正・追記の語を持たずに新しい`対象HEAD`を渡せば起動とし、本文の回数をroundにする（`rounds_from_text`）。
回数を本文から読めない起動は直前のroundの次とし、`rounds_inferred`に数える。
それ以外の指示が始めたturnと指示の無いturnは直前のroundへ含める。
トークンはCodexの`task_started`とClaude Codeの`promptId`の変わり目で区切ったturnに分ける。
同じ担当が一度読んだ資料（ファイルの読取と`cat`・`sed -n`などの表示の対象のパス）を、範囲や書き方を変えても再び読んだ件数と結果のバイト数を、読み直しの指標（`rereads`）として工程ごとに示す。
担当をまたぐ読み直し（交代の後任、レビュー担当とその子）は含まないため、回数は読み直しの下限である。
バイト数は既読の資料を1つでも含む呼び出しの出力全体を数えるため、複合コマンドでは未読の資料の分も含む。
Codexは`exec_command`の呼び出しと、`exec`のセルの中の`tools.exec_command({cmd: ...})`の両方を読む。

`review_reruns`はレビューの起動を、レーン・役割・種類と系統・`対象HEAD`・評価前提の組で比べる。
各起動の消費は、その起動から次の起動までの同じ担当のturnの合計である。
同じ組の2回目以降を、同じ会話の継続（`repeated_same_owner`）と別の会話からの起動（`repeated_after_rotation`）に分ける。
同じ`対象HEAD`で種類や評価前提が異なる起動は`required_same_head`に入る。
`対象HEAD`が無い起動と継続で`対象HEAD`を省いた起動は`unmatched`に入り、0件と区別する。

`period`に`--private-notes <private-notesの作業ツリー>`を渡すと、実行レビューの管理表（`*.exec-review.tsv`）の指摘の区分を、レーンのroundの消費へ結ぶ。

- 対象はprivate-notesのGit履歴で最初に追加された時刻が、期間の開始の2日前から終了までの表である。
  処理対象WI一覧と同名の表は同名の一覧（`<stem>.md`）のfrontmatterの`related_wis`から、直接実装の表（`wi-<短縮OID>-<先頭WIのstem>.exec-review.tsv`）は名前の先頭WIから、表が扱うWIを得る。
- 表のWIを`wis`に持つレーンが1つなら、そのレーンへ結ぶ（`linked.wi`）。
  複数なら、表を保存した時刻（Git履歴で最初に追加した時刻）が稼働期間に入るレーンが1つの時に結ぶ。
  稼働期間は、レーンの起動から最後の統合の1時間後までである。
- WIで1つに決まらなければ、表のファイル名を会話に含み、保存した時刻が稼働期間に入るレーン（WIで候補が複数ならその中）が1つの時に結ぶ（`linked.mention`）。
  前例として他のレーンの表を読んだ会話を除くため、稼働期間の外のレーンには結ばない。
  同名の表が複数ある名前は会話では結ばない。
  1つの表が複数のWIを持っても、結ぶ先はレーンの1回分である。
  1つのレーンが複数の表を持つ時は、同じround番号の指摘を合算する。
- `exec_review_tables`は期間内に追加した表について、結んだ件数と、結べなかった件数を理由（`複数のレーンに該当`、`会話にあるレーンの稼働期間外`、`WIのレーンが母集団に無い`、`WIを読めずレーンの会話にも無い`）と命名（`plan`・`direct`）別に示す。
  直接実装の表（implement）と期間内に統合しなかったレーンの表は、母集団のレーンが無いため結べない。
- 指摘は`exec-review`の行のうち、担当の記録・実装時の判断の行と取り下げた行を除いて数える。
  round 1の指摘は`初回の指摘`、round 2以降は`区分:`の値（読めなければ`区分なし`）とする。
- round k（2以上）は、round k-1の指摘を直した後の再レビューとして生じたとみなす。
  round kの消費（実行レビューの担当とその配下のturn）をround k-1の指摘の区分へ件数の比で配り、round k-1に指摘が無ければ`前roundの指摘なし`へ入れる。
  レーン担当の修正の消費（`実行レビュー対応`）はroundに分かれないため、この配分に含めない。
- 方式ごとの`exec_review_findings`は区分ごとに、指摘数（`findings`）、生んだround数（`generated_rounds`）、配った消費を示す。
  配った消費が表を結べたレーンのround 2以降の消費に占める割合は`share_of_later_rounds`、キャッシュ読取を除いた割合は`share_of_later_rounds_non_cache`である。
  表を結べなかったレーンのround 2以降は`later_rounds_unlinked`に、表にだけあり消費の無いroundの数は`table_rounds_without_cost`に分ける。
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
別のホストの記録は`--state-dir`・`--codex-home`・`--claude-home`に読み取り専用の写しを渡して集計する。
