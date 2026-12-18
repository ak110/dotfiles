# 巡回のレーン進行・処理量目標・判断基準

守る結果: 巡回の資源・利用枠制約の内側で、処理量目標の維持とレーンの着手・検収・不良処置を滞りなく回す。

## 処理量の目標と未達時の処置

守る結果: 直近3時間の採用実績と律速工程を数値で把握し、停滞要因に同じturn内で手を打つ。

- 目標は直近3時間にマージ用AWIを除く採用約60件とする。
  3時間前からの積み残しが0件なら60件未満でも未達とせず、品質は`agent-toolkit:review-session/references/process-loop-quality.md`、採用構成は`efficiency`指標3で別管理する。
- 「キューの再判定」の各turnで`atk wi process-loop status`の実績・積み残し・判定を出力し、目標達成時も未割当や停滞があれば配分を見直す。
- `status`が未達またはレーン遅れ（統合・develop停滞や`atk status`の「見込み超過」）があるときは、同じturnで次の順に処置する。
  1. 直近3時間の統合レーン（なければ最長稼働レーン）の工程別所要・待ち・回数を伝言または`atk wi process-loop snapshot`から集計し、最長工程を律速として出力する。
     `last_3h_exhaustion.seconds`が正なら枯渇と高額工程も併せて出力する。
     対象レーンなしなら実績と目標だけ残す。
  2. 数値で裏付けた律速原因まで記録を遡る（未記録段階は未確認と明記する）。
  3. 対案を1つ以上挙げて処理量・費用・品質で比較し、律速を処置する（権限外の不具合は重複確認後にAWI化し、修正待ちだけで回復見込みを示せない場合は待機中の回復処置を別に打つ）。
- 前回処置で処理量が戻らなければ`agent-basics:bugfix/SKILL.md`で比較条件・原因・処置効果を検証し直す。

## レーンの進め方

守る結果: AWIの性質に応じて軽快な`lane-run`と多段階の`exec`を適切に使い分け、統合・公開・早期回収を停滞させない。

- 作成前に`agent-toolkit:process-wi/references/selection.md`「レーンの準備」を確認する。
  `atk lane create`（`--repo`と`--base-branch`または`--integration-worktree`、`--lane`、`--wi`、必要な`--commands-file`）で準備検収後に起動する。
  既存レーンへの追加は現行割当も`--wi`へ並べ、処置完了まで`processed_wis`から外す。
- 次の条件を満たす割当は途中の往復費用を省くため`lane-run`（`mode: shell`、`atk run-script lane-run -- --record <所有登録>`、通常AWIは`--model <opus|sonnet>`）で起動する。
  それ以外は`exec`（`subagent_md_path: exec`、`担当種別: レーン担当`）で起動する。
  - 通常AWIの`lane-run`条件: 1件単独で、画面・通知変更、反映後観測のみの完成条件、別ホスト操作、未回答ユーザー判断、未終了の回答済みUWIのいずれも持たない。
    試運転中は同時2レーン上限とし、状態・順序・失敗時扱いを変えず原因と直し方が明記された作業だけ`sonnet`、他は標準`opus`を選ぶ。
  - マージ用AWIの`lane-run`条件: 全件マージ用で、画面・通知変更、別ホスト操作、採用延期、未回答判断、後発不具合がない（該当分は`exec`へ分け、残りは取り込み先ごとに1レーンへまとめ、同時2レーン枠には数えない）。
  - `lane-run`結果の扱い: 最終行`報告:`が`integrated`なら公開へ進め、除外項目は同turnで`exec`へ割り当て、`blocked`や`未起動`は理由処置後に再実行または`exec`へ引き継ぐ。
    最終行欠落は途中終了とみなして同コマンドを再実行する。
- `exec`担当には計画受領後に`instruction: 実装開始`、統合準備受領後に`agent-toolkit:process-wi/SKILL.md`「統合の許可（オーケストレーター）」と集約候補を確認して`instruction: 統合許可`を送る。
- 公開検収・CI修正・早期回収は`agent-toolkit:process-wi/SKILL.md`に従う。
  dotfilesの公開返却は`agent-toolkit:process-loop/references/dotfiles-publication.md`、漏れ資源回収は`agent-toolkit:process-loop/references/resource-recovery.md`で扱う。
- オーケストレーターがブロックされる害を防ぐため、担当終了は`atk agents wait`で待たずにturnを終えてスーパーバイザーの次伝言で受け取る。
- `blocked`報告には条件観測の主体と契機を決め、待っても解けない判断はその場で決めるか事前承認UWIにする。
  案不成立や自動解放での戻りには、失敗仮説と異なる`次の一手: <案>。判定: <観測>。担当: <主体>。契機: <契機>`を決める。
  決めた手で着手するか`## 処理結果`へ残す。

## 判断基準

### 選定

- 選定前に対象プロジェクトの横断同期・依存更新判定（同HEAD・ロックファイルなら再利用）とGitHubリポジトリの監査起動要否判定（`agent-toolkit:process-wi/references/audit.md`）を済ませる。
- 優先順は通常時も空き枠待ち時も、(1)取り込み待ちのマージ用AWI（`agent-toolkit:implement/SKILL.md`）、(2)停止・遅延観測があり事象継続中の妨げ・効率低下不具合および削減根拠付きの枠消費削減WI、(3)最古の着手可能WIの順とする。
  マージ用AWIは未割当の件数・最古・初回観測からの経過を状態とキュー再判定で読み、30分超過の通知（30分超の点検で現在も未割当なら再送される）を受けたら割当を判断する。
  検証の重さを理由に冷却期限を付けず、最古WIを入れられない時は`atk wi process-loop judgment selection`へ理由を残し、先行着手理由は`judgment lane-reason`にも残す。
- 候補取得は一時スクリプトによる不整合を防ぐため`atk wi process-loop candidates --pull`を使い、取得失敗を候補0件と誤認しない。
  未確認分は`atk wi list --jsonl --state=processable --selection-candidates --target-repo=<絶対パス> --target-branch=auto --pull`を使う。
  関連検索は`atk wi grep --state=processable <語>`を使う。
- コンテキスト浪費を防ぐためWI本文を開くのは割当直前と表題で判断できない〔新〕〔変〕・条件成立項目だけに限定する。
  未割当の〔新〕〔変〕と判断変更分を`atk wi process-loop judgment selection --file <JSON>`で1回にまとめて記録する。
- 並行レーン数は上限の内側で`agent-toolkit:delegate/SKILL.md`「利用枠の配分」に従い、臨時回復予告時は直ちに配分を見直して`臨時回復:`の判断を`judgment directive`へ残す。
- 曖昧な完成条件は原要求から復元し、外部前提不足は代替を調べ、補えない項目だけを待ち手段（`agent-toolkit:manage-wi/references/wi-fields.md`）付きで見送る。
  再発待ちのみのAWIは確認時刻を付けるか根拠を残して閉じ、期限超過の再確認候補は割当直前に`## 再確認の手順`を確かめて未成立なら`atk wi edit <WI> --recheck`で待ち直す。

### 検収

- `lane-run`は内部レビューまたは記録済み合格を使うため計画と統合準備の個別検収を省く。
- `exec`の計画検収ではWI本文と照らして全完成条件への手段対応と範囲外変更なしを確かめる。
  統合準備検収では実物確認証拠・独立コンテキストレビュー指摘の全件処置・振る舞い試験・不具合単位の類似見直しと再発防止記録・外部待ち差し戻しの保存値一致を確かめる。
  差し戻しは1件1行の具体的不足で返す。

### 処理中に見つけた不良

- 不良振り分けと横断分析は`agent-toolkit:process-wi/references/intake-and-scope.md`「処理中の取り込みと追加」に従う。
- 改善点の採否はオーケストレーターが決め、`queue`または`efficiency`の契機で`atk run-script improvement-intake -- list --undecided`により未処置分を読む。
  同一事象の処置済み受付があり得る場面だけ`--undecided`を外して全件確認し、同一事象を束ねて`decide`で処置と根拠を記録する。
  見送り時は最小調査後の`--status discarded --reason`。
  保存失敗伝言時だけ`capture`を使う。

### 続行できない時

- 環境・権限不足は原因を診断して認可済み代替経路で継続し、ユーザー専用操作または追加認可が必要なときだけ1操作で回答できるUWIにする。
- WI前提崩壊時は復元と代替を調べ、チーム内で次証拠を作れるなら「次の一手」を残し、真の外部待ちだけをレーン回収後に待ち手段付きで戻す。
