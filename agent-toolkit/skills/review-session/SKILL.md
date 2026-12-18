---
name: review-session
argument-hint: "[入力]"
description: >
  セッションの振り返り（介入・反復・手戻り・無駄の原因と対策）を実行する時と、振り返りのbatchか
  週次のmeta・research・architecture・ui-sweepを名指しされた時に使う。
---

# セッションの振り返り

守る結果: セッション記録から介入・反復・手戻り・無駄の原因と対策を証拠付きで特定し、AWIへ結び付けて同じ負担の再発を防ぐ。

引数の誤解釈を防ぐため、`/atk-mode review-session`の先頭語（空白・タブ・改行区切り）が`batch`・`meta`・`research`・`architecture`・`ui-sweep`に完全一致するときだけ該当モードを選ぶ。
残りは調査範囲を狭めない着眼点として扱う。
`batch auto`の`auto`も着眼点である。
記録・資料・キュー操作CLIが使えない環境で不完全な登録を残す害を防ぐため、利用不能時は提示ログ内の候補と必要証拠の整理にとどめ、正式な振り返り登録は機能を持つ最上位メインに任せる。

## モードと進め方

- `batch`: `agent-toolkit:review-session/references/batch.md`を全文読んで起動・分析・横断集計・保存を進める。
- `meta`・`research`・`architecture`・`ui-sweep`: `agent-toolkit:review-session/references/weekly.md`を全文読んで対応する節を進める。
- それ以外（引数なしを含む）: 本書「起動するエージェント」を確認して「工程」を順に進め、工程1が失敗したら「準備の失敗」へ進む。
- 途中で追加発話や指摘を受けたら`agent-toolkit:work-contract/SKILL.md`へ反映して影響工程を処置してから元の工程へ戻る。
  自身の誤りに気付いたら準備後の増分でも工程4へ戻って`agent-basics:bugfix/SKILL.md`で原因と処置を決める。
  稼働中process-loopへの連絡は`agent-toolkit:add-awi-by-user/SKILL.md`に従う。

各モードの該当場面では次の参照資料・スキルを読む。

| 場面 | 参照先 |
| --- | --- |
| 費用、所要時間、hook所要時間、CI履歴の比較（工程2・6） | `agent-toolkit:review-session/references/cost.md` |
| 振り返り結果報告、AWI投入結果報告、未実施・失敗報告、報告用UWIの記述（工程5・6、準備失敗） | `agent-toolkit:review-session/references/report.md`、`agent-toolkit:review-session/references/report-formats-retrospective.md` |
| セッション記録の所在・形式・照会・集計（「入力と照会」） | `agent-toolkit:query-session-records/SKILL.md` |

## 起動するエージェント

- 通常セッションの区切りではそのメインが単発振り返りを担い、process-loopでは目的関数に照らして`batch`を起動し、役割重複を防ぐため委譲先は自ら振り返りを起動せず観測と調査結果を委譲元へ返す。
- 非同期の`review-session batch`は非活動の待ちセッション（中断・利用上限・未再開を含む）を振り返って未解決問題を整理し、元の作業の完了報告・公開・停止は元のメインが独立に担う。

## 工程

### 工程1

1. `atk run-script session-review-prepare`を1回実行し、会話の流れ・候補・統計を生成する。
   Claude Codeは`--transcript`、Codexは`--codex-thread-id`、OpenCodeは`--opencode-session-id`と必要に応じ`--opencode-db`、対象確定時のみ`--target-repo`、全量再分析は`--full`、範囲指定は`--after`。
2. 成功した1行JSONをmanaged-tempへ保存し、`work_dir`・`host`・`session_id`・`generation`・`scope_path`と`unconfirmed_scope`を工程6まで保持する。
   `conversation.md`・`conversation-utterances.md`・`comparison-materials.md`・`candidates.md`・`stats.md`。

### 分析と投入の記録

二重調査を防ぐため、`improvement-intake`受付IDが証拠にある事象は確定済み処置を再利用する。
工程2〜5では問題ごとに1項目（候補IDまたは記録位置、証拠範囲、`agent-basics:bugfix/SKILL.md`の記録行、費用比較の採否、未確定の不足）を持つ1つの分析記録を引き継ぐ。

### 工程2

1. `reference_document`に値があれば通読前にそのリポジトリ固有参照文書を全文読む。
2. 候補一覧に視野が狭まる害を防ぐため、`candidates.md`より先にメイン自身が`conversation.md`を全期間1つの流れとして通読し、必要な記録位置は`--detail`で全文を取る。
   および収まらない発話の`conversation-utterances.md`。
   圧縮で材料が欠けたら生成物から補う。
3. エラーに現れない遠回り・手戻り・再読・解釈迷い・指示不足・後加工反復・転記、および手順書作業をmanaged-tempの一時スクリプトで代行した箇所（委譲先は`--grep`で照会）を洗い出す。
4. 従った規範と手順自体をQCDで懐疑的に見直し、成果に比して費用・待機が大きい規定や前提喪失規定の縮小・撤去・簡素化を「規範の未適用と目的逸脱」で判定する。
5. `気付いた改善点:`と`振り返り候補:`（書式は`agent-toolkit:review-session/references/reflection-candidates.md`）を列挙へ加え、仮説と確認済み事実を分ける。
6. `agent-toolkit:review-session/references/cost.md`の「コストの無駄の確認」「所要時間の分析と改善」「hookの所要時間」「CI履歴からの継続改善」と本書「通読で使う比較」を適用し、結論を工程3・4と報告欄へ渡す。

### 工程3

1. 全候補を通読で得た問題・証拠へ対応付け、揃った根拠は再利用して新規・未確認・不一致分だけを補い、`candidates.md`で複数セッション反復失敗・hook通知件数・`adhoc-processing`・委譲先内部処理を補う。
2. 本書「一次選別」（定義本文読込は「定義本文の読込の判定」）で原因分析対象と除外を分け、「採用済みAWIの効果の確認」で既採用AWIを判定し、不足材料は「入力と照会」や事象単位調査の委譲で補う（公開成否に左右される問題は結果確定後に調べる）。

### 工程4

選別した問題ごとに、WI投入担当任せで原因を取り違える害を防ぐためメイン自身が`agent-basics:bugfix/SKILL.md`を適用する。

1. 「規範に従った結果の失敗」で上位規範や目的から導けるかを確かめ、書き出す場面では7つの問いを証拠と照合する。
   ユーザー介入や確認過不足・品質毀損・目標超過は2回目を待たず1回目で検討し、認可内で再取得可能な質問はCLI・参照先へ置き換え、ユーザー固有事項だけをユーザー確認に残す。
   `agent-basics:bugfix/references/prevention-and-ci.md`「案を比べる」と本書「原因と対策」で既存AWIとの関係を整理する。
2. 欠陥判定と実施採否を分け、今認可内で処置・引き継ぎできるものは登録せず実施・検収へ回し（分析専用割当では直接編集しない）、未確定事項は次に確かめる問いを調査要求とする。
   見送り時は`agent-basics:bugfix/references/prevention-and-ci.md`「再発防止を採用しない場合」に従う。
3. 成功手順の効率化・誤記訂正・重複整理も`agent-basics:evidence-standards/SKILL.md`「性能測定・仮説検証・経験保存・技術条文・コード不一致」で比較し、恒久変更分を工程5へ渡す。

### 工程5

1. 工程4の結果を`agent-toolkit:review-session/references/report.md`および`agent-toolkit:review-session/references/report-formats-retrospective.md`の書式へ引き継ぐ。
   見送りは分類名だけで済ませず観測と費用比較の根拠を書く。
2. 通常振り返りでは確定対策を役割文書`add-wi`で投入担当へ渡して`agent-toolkit:delegate/SKILL.md`で検収し、調査要求はメインが起草・意味検収・保存する。
   登録が1件以上あれば先に`## 振り返り結果の予告`を`agent-toolkit:confirm-with-user/SKILL.md`で選んだ手段で送って同ターンで進む。
3. batchではメインが`agent-toolkit:draft-wi/SKILL.md`と役割文書`wi-draft-review`の独立投入前レビューを経て直接起草・統合し、全対象完了と横断整理の直前に予告を送ってから保存する。
   `agent-toolkit:review-session/references/batch.md`参照。
4. 登録するAWIは`source: session-review`とし、依存理由・逐語引用の記録絶対パス・問題別の原因と処置対応を明記する（batch登録AWIも出所に基づき採否検討を進める）。

### 工程6

1. 全候補と未確認範囲の判定を終え、`scope_path`と準備後増分（次回待ち）を分ける。
2. 最終報告前に毎回、振り返り自体の手順・判定・抽出・書式・所要時間・圧縮時機を点検し、問題や未処置の超過があれば工程4・5で処置して「振り返り自体の改善」へ1行でまとめる。
   `agent-toolkit:review-session/references/cost.md`。
3. `unconfirmed_scope`がないことを確認して`atk run-script session-review-state -- complete --prepared <準備結果JSONの絶対パス>`で範囲を確定する。
   `unconfirmed_scope`がある場合は誤確定を防ぐため実行せず待ちに残して未確定範囲へ記す。
4. 登録1件以上なら「AWI投入結果報告のフォーマット」、0件なら「振り返り結果報告のフォーマット」で本文を書き、選んだ手段で送達結果を確かめて終える。

## 準備の失敗

1. 別ホストにだけ記録がある場合は到達・認可があればそちらで分析し、不能なら再実行依頼の事前承認UWIを保存して未完了とし、所在不明・未対応スキーマ・破損は取得失敗（未確認範囲）とする。
2. 無駄な失敗反復を防ぐため同一入力での再実行は診断が一過性原因を示すときだけに限定し、再失敗や恒久原因では`agent-toolkit:draft-wi/SKILL.md`で原因修正のみの欠陥AWIを登録する。
   コンテキスト枯渇を防ぐためtranscriptパスの記載や記録全体のメイン読込代替は行わない。
3. 偽装完了を防ぐため空文書作成や他セッション結果の流用は行わず、手動起動時は「未実施と失敗の報告」書式で未完了と欠陥AWI・残る待ちを報告する。

## 入力と照会

準備結果の欄は`agent-toolkit:review-session/references/review-session-analysis.md`にある。
候補詳細と必須性は`bundle/review-index.jsonl`・`bundle/candidates.jsonl`、委譲入力比較は必要なときだけ`comparison-materials.md`・`bundle/comparison-materials.jsonl`から取る。
トークン・料金定義と検索指定は`agent-toolkit:query-session-records/SKILL.md`に従う。
照会詳細は`agent-toolkit:query-session-records/references/session-records.md`による。
圧縮区間（`compact_boundary`・`compacted`）もログに残るため未確定扱いせず分析し、記録に理由がない事象は再現かコード読解で確定する。
削除や`unresolved-delegation`で確定不能な場合だけ経過を残して`未確定`か調査要求へ回し、ユーザー固有事項だけを`agent-toolkit:confirm-with-user/SKILL.md`で確認する。

## 候補の抽出

- 操作主体は要約表現から推測せず`record-provenance`で決め、ユーザー介入・`wi-user-response`・エスカレーション・hook前後応答は保存証拠の全文を読む。
- `post_delivery_response`等は正当な最終回答も含むためそれだけで再掲と決めつけず、`agent-toolkit:confirm-with-user/SKILL.md`に従い送達本文と最終回答を照合する。
- `mandatory_candidates`は全件評価し、`excluded_counts`に欠陥兆候があれば抽出の偽陰性として調べる。

## 原因と対策

再発や局所修正の反復があれば個別採否より前に`agent-basics:bugfix/SKILL.md`「再発していた時」で共通前提と利用結果の欠落を洗い出し、用語追加ではなく既存工程の改善を優先する。
記録は`agent-toolkit:draft-wi/SKILL.md`と`agent-basics:bugfix/references/prevention-and-ci.md`に従う。
`similar_records`と`atk wi grep`・`atk wi show`で過去項目を未反映・未適用・範囲不足・適用後の同原因・別原因・効果未確認に分類する。

### 採用済みAWIの効果の確認

守る結果: 登録や読み込みだけで効果ありと誤認せず、配布・適用機会・実測結果の連鎖から効果不足を見つけて是正AWIへつなぐ。

1. 前回報告の確認待ち項目、`atk wi grep --state=adopted`（監視中は`-F '監視: source='`を含む）、一部効果不足の関連項目から、継続・悪化中の問題を扱う項目を優先して選ぶ。
2. 対応commitの変更ファイルと対象セッションの実操作（`session-review-evidence`）を確認し、提供側変更・配布反映・利用側適用を同じ根拠でつなぐ（未配布や適用機会なしは確認待ちとし、機会があったのに使われなかった効果不足と区別する）。
3. 目的指標の前後変化、監視警告の2期間発火と誤検出、副作用（所要時間・複雑さ・派生不具合の増加）を比べる。
   判定は「効果を確認」「効果不足（同原因の再発・未適用・範囲不足）」「適用機会なし・観測不能（確認待ちで日数では閉じない）」「後日の確認不要」から選ぶ。
   未達または負担超過の項目は撤去・単純化も含めて是正AWIを登録して`効果確認`行へ記す。

### 情報探索の問題

`agent-basics:bugfix/SKILL.md`で探していた情報・探索区間・参照順・定義元・「続行できない理由」を根拠パスと記録位置に対応付けて起草する。

## 規範の未適用と目的逸脱

- 未適用と目的逸脱（規範順守による停止・差し戻し・空転・過大負担）を分け、警告未対応から検査強化・誤検出へ連なる連鎖では遮断や毎回警告の追加を避けて行動規則改訂・統合簡素化・hook縮小撤去を比較する。
- 本文に欠陥があれば即是正へ進み、未適用区分で対策が変わるときだけ当時の文面で`session-review-evidence -- --context-at <位置> --phrase=<文字列>`を実行する。
  結果は`absent`（起動契機・参照時点）、`dropped-by-compaction`（圧縮）、`present`（判定条件・責務・想起性）に分け、上位モデルでは性能不足を原因にせず条文整理を比較する。
- 目的逸脱は1回発生でも反復負担として必読範囲縮小・準備の被呼出側移管・探索不要化を比べ、認可内はその場改訂、残りはAWI化、現状維持は`### 対策を見送った問題`へ根拠を残す。

## 通読で使う比較

文字数・回数・トークン量だけで欠陥を決めつけず、`agent-toolkit:review-session/references/review-session-analysis-judgment.md`の例に沿って目的・契約・利用結果・QCDで比較する。
割込・圧縮後の要求整合、検証時点と最終変更の対応、原因分析の対案・類似見直し、レビュー不採用の内訳と初回根拠からの後出し、正常区間の未利用オプションや抽出偽陰性を点検する。

## 既存キュー項目との重複確認

`agent-toolkit:draft-wi/SKILL.md`「重複判定」に従い作用機構が事象・根本原因・完了条件をすべて覆うかを確かめ、完全被覆は見送り（「確定した問題と対策」へ記載）、部分被覆や新証拠ありは不足分を起草する。

## 通知の前提が成立しない場合

担当外対象・実行不能処置・非実在前提を示す通知は個別対応と分け、通知機構自体の欠陥として同セッション是正・AWI起草・既存未完了WI参照のいずれかで処置する。

## 一次選別

欠陥（契約不成立）とQCD改善機会を分け、単発や回復済みの欠陥も処置・被覆・対策または調査へ送り、非欠陥の見送りは「対策を見送った問題」へ根拠を書く。
深さは`agent-basics:bugfix/references/prevention-and-ci.md`、過剰工程は「規範の未適用と目的逸脱」、資格情報所在報告は`credential-report`、既不採用案は新観測・要件変更時のみ再評価。

- 失敗したコマンドとツール: 正常な入力検査や意図的試行を除き終了コードと診断から原因を調べ、同一検査の別呼び出しで同じ違反が2回以上出た場合は記載要求見直しへ渡し（必要時のみ`--failure-fixed-string`で照会）、自動導出・既定値と検査追加を比較する。
- 成功した操作: 保存済み値の長大な再入力があれば実引数位置と規模を確認し、参照・自動導出・差分更新・入力削除と比べる。
- 委譲の返却: 正常完了は費用比較へ送り、`escalation`等は担当内で補える不足での安易な返却有無と原因を評価する。
- hook通知: 元記録と事後結果を対応付けて誤判定・未適用・案内不一致を分け、`agent-basics:agent-hook-design/SKILL.md`の事前防止型と遮断後対処型で対策を比較する。
  誤判定とコンテキスト浪費が大きかった読込案内のhook拒否化や必読引数追加は採らない。
- 権限拒否: `agent-toolkit:handle-permission-denial/SKILL.md`の偽陽性対応の適用有無を委譲先分も含めて判定し、未適用は原因と対策へ、許可ルール追加は同スキル手順へ送る。
- 再実行手順と`adhoc-processing`: 1回限りや是正済みを除き、2回以上の同目的加工・毎回求める工程の加工・出力制約起因の加工は加工不要化案（`agent-basics:bugfix/SKILL.md`）と比較する。
- `気付いた改善点:`・ユーザー介入: 既存調査を再利用して未調査分を補う。
  介入と反復承認は`agent-toolkit:interpret-user-input/SKILL.md`と`agent-toolkit:confirm-with-user/SKILL.md`「繰り返す操作の認可」で判定する。

## 定義本文の読込の判定

`definition-body-read`と`definition-read-unresolved`のうち`launch_check.status == "suspected"`の位置について、取得有無・目的・成否を元の記録と前後文脈から個別に判定する。
`cleared`は理由確認のみで十分とし、Codex外側`exec`セルと内側`CommandExecution`の帰属未確定や定義名の文字列出現だけでは取得と決めつけない。
編集作業・自身が受領した定義・返却後検収は根拠付きで`definition-read-context`判定済みとし、起動準備での`<役割名>.subagent.md`本文読込は契約違反として原因と対策を選定する。
