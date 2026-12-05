# 常駐スケジューラーの状態機械と画面の設計記録

[設計記録の索引](design.md)

[常駐スケジューラーによるprocess-loop](design-process-loop-headless.md)の型を前提に、遷移・判断・画面・認可を定める。

## 作用とレーンの操作

レーンと公開に属さない作用は次の閉じた集合で、状態の`outbox`へ積んで実行する。
公開の操作（`StartPublication`で担当を起動、`StopSession`で検収を終えた担当を止めて終了を確かめる）はレーンと同じ照合型である。
outboxに積まず、周期ごとに`publication_rules.ops`が状態（`publications`と`stopping`）から決め、runnerが1周期に各1回だけ実行する。
公開の検収は操作でなく、周期ごとの観測`PublicationObserved`（担当の会話、公開先の先端とCI、反映の証拠）との照合で行う。

```python
Effect = (
    StartJudgment     # {judgment_id, kind, subject, payload}
    | WriteResponse     # {response}
    | PublishReport     # {report}
    | Notify            # {report_id, title}。web pushとprogress_report_argv
    | RenewLeases       # {}
)
```

公開後の配布物の反映（`update-dotfiles`）は、スケジューラーのコードが実行しない（2026年12月5日のユーザー指定）。
スケジューラーは反映の時機を決めて、作業する担当（判断のrun-skillではなく、`agents start`で起動する担当）を起動するだけにする。
担当が`update-dotfiles`を実行し、所要時間・警告・失敗を観測して、異常があればAWIを起票する。
CLIが反映を自動で実行していた時期に、反映の不具合と遅さにエージェントが気付けなかったためである。

実行の前に`EffectStarted`、後に`EffectFinished`を追記する。
再起動時に終了の記録が無い作用は、`reconcile`が実物（run-skillの実行記録）を照会して結果を決める。
それ以外の作用は実行し直し、実行し直しても同じ結果へ収束するように作る。

レーンの操作は`outbox`に積まない（照合型）。
各レーンは望む状態（リース・所有登録・担当・相の指示の配送・停止）を`Lane`の値として持ち、
周期ごとに`machine.lane_op(lane)`が状態から次の1操作を決め、runnerが実行して`LaneOpFinished`を追記する。

```python
LaneOp = (
    AcquireLease        # {lane, wis}。w3のリース（所有者 = scheduler_id）。保持済みのWIは取り直さない
    | CreateLane        # {lane, repo, wis}。atk lane create。同じ番号の所有登録が既にあれば採る
    | StartWorker       # {lane, handoff_from}。起動ごとに固定した要求IDのstart_submit（execロール）か引き継ぎ。同じ要求の記録から担当を特定する
    | SendToLane        # {lane, order}。order.delivery_idで送信先が重複を配送しない
    | StopWorker        # {lane}。担当の終了か消失を確かめて成功
    | FinishLane        # {lane, outcome}。lane deleteか、リースを持つWIだけの返却
)
```

`lane`は`{lane_id, lane_uid, generation}`で、操作を決めた時のレーンの実体と相を表す。
結果の取り込みは、`lane_uid`と`generation`が合い、今の`lane_op(lane)`が同じ種類の時だけ行い、それ以外は古い結果として捨てる。
積んだ作用が無いので、相が変わっても捨て忘れる作用は無く、再起動後も同じ状態から同じ操作を決め直す。

`lane_op`は次の順で決める。

1. ESCALATEDは何もしない。
   ただしユーザーの一時停止は、停止を確かめるまで停止（StopWorker）を出す。
   記録した担当が終了していても、記録前に起動された後任を起動の記録から探して止める。
   停止の成否が確定しないか、停止を求めた後も担当が動き続けて再試行が尽きたら、判断を経ずにユーザーへ上申し、ユーザーの再開か打ち切りを待つ。
   `pause_lane`の処置の応答は、停止を確かめた時（StopWorkerの成功）か上申した時に書く。
2. LAUNCHINGはリースの取得、所有登録の作成、担当の起動の順。
3. CLOSINGは、停止を確かめていなければ停止（記録前に起動された担当も起動の記録から探して止める）、確かめていれば回収（FinishLane）。
4. その他は、今の担当へ未配送の指示（相の指示`order`、次に追い指示`nudge`）を探す。
   担当が働く相か未配送の指示があり、担当がいないか終了していれば後任を起動する（`handoff_from`は前任）。
   担当がいれば指示を送る。
   配送の結果が不明だった指示（`unconfirmed_to`）も同じ配送IDで送り、送信先の記録で受理を照会する。

指示（`Order`）は`delivery_id`・`verb`・`text`・`approved_head`・`delivered_to`・`unconfirmed_to`を持つ。
相の指示の配送IDは`<lane uid>-g<世代>-order`、追い指示は`<lane uid>-g<世代>-n<通し番号>`で、状態から決まる。
後任へは相の指示を同じ配送IDで送り、追い指示は後任の起動で捨てる。
送信先（agents_server）は配送IDを受理の前に予約として永続化し、受理で確定する。
確定済みのIDの再送は`reply_duplicate`（配送済みとして扱う）、予約のままか結果不明のIDは配送せず`reply_ambiguous`を返す。
既知のIDには、続行の可否や後任の要否より先に記録で答える。
結果不明は成功にも別IDの再送にもせず、直ちに上申する（詳細に配送IDを出す）。
上申の間（ESCALATED）は指示を凍結して再開の相へ持ち越し、再開の後の照会でも確定しなければ判断を繰り返さずユーザーへ上申する。
上申中も担当の報告は止まった相の報告として扱い、上申を解く。
担当の起動は、起動ごとに固定した要求IDの記録（`start_submit`・`start_status`）で特定し、起動の成否が確定しない時も同じく上申する。
担当の状態（`running`など）は配送の証拠にしない。
停止は担当の終了か消失、WIの返却はWIごとのキューの状態とリースの所有者（受付か別の担当の取得だけを処置済みとし、所有者不明は失敗）、資源の回収は作業ツリーの実パス・Gitの登録・branchの3つの消失を確かめて成功とする。

## 1周期の手順

1. `Store.take_requests()`で受付箱を読み、1件ごとに`RequestReceived`を追記する。
2. レーンの`reports/`の新しいファイルを`LaneReported`、w2の記録の読み位置より後の行を`LaneSessionEnded`として追記し、読み位置を進める。
3. 終了した判断を`judgments.collect`で`JudgmentFinished`にする。
4. `observe(now)`の結果が前回と変わっていれば`Observed`を、時計の契機があれば`ClockTick`を`due`の返すとおりに追記する。
   新着WIとマージ用AWIの契機は`Observed`を畳み込む同じ遷移で起こすので、観測の追記と契機の間で落ちても契機を失わない。
5. 追記した順に`step`で畳み込み、返った作用を実行して`EffectStarted`・`EffectFinished`を追記する。
   作用が尽きたら、各レーンの`lane_op`を実行して`LaneOpFinished`を追記し、操作が無くなるまで繰り返す。
6. `state.json`を書き、未処置のまま2周期を超えた要求があれば報告の`pending_requests`に出す。

読み位置はイベントを追記した後に進めるので、途中で落ちても次の起動で同じ行を読み直し、冪等キーで重複を捨てる。

## レーンの状態機械

相を進めるのは`LaneReported`（CLIが検証した報告）、判断の結果、レーンの操作の結果、時計だけである。
表の「作用」の列のうちレーンの操作は、遷移が置く望む状態（指示・停止など）を`lane_op`が実行するものを示す。
agents_serverの状態は周期を起こすきっかけで、完了の根拠にしない。

| 相 | 契機 | 条件 | 次の相 | 作用 |
| --- | --- | --- | --- | --- |
| （レーン無し） | 選定の結果 | 空き容量の範囲 | LAUNCHING | AcquireLease、CreateLane、StartWorkerを1つずつ成功で次へ |
| LAUNCHING | StartWorkerの成功 | なし | PLANNING | なし |
| 任意 | レーンの操作の失敗 | attempts < 2 | 同じ相 | 次の周期で同じ操作を決め直す（送信は同じ配送ID） |
| 任意 | レーンの操作の失敗 | attempts >= 2 | ESCALATED（resume_phaseは元の相） | StartJudgment(ESCALATE) |
| 任意 | 送信先が担当の消失・続行不可を返した | なし | 同じ相 | 担当の終了として持ち、後任を起動してから同じ指示を送る |
| 任意 | 送信先が配送の結果不明を返した | なし | 同じ相 | 保留（相の滞留でエスカレーション） |
| PLANNING | 報告 plan_ready | なし | PLAN_REVIEW | StartJudgment(ACCEPT) |
| PLAN_REVIEW | 判断 accept | なし | IMPLEMENTING | 相の指示(実装開始) |
| PLAN_REVIEW | 判断 revise | なし | PLANNING | 相の指示(判断の本文) |
| 審査の相 | 判断 abandon | なし | CLOSING（closing=returned） | StopWorker |
| 審査の相 | 判断 escalate | なし | ESCALATED | PublishReport(escalation)、Notify |
| IMPLEMENTING | 報告 integration_ready | 機械検査に合格 | INTEGRATION_REVIEW | StartJudgment(ACCEPT) |
| IMPLEMENTING | 報告 integration_ready | 機械検査に不合格 | IMPLEMENTING | 追い指示(不足の定型文) |
| INTEGRATION_REVIEW | 判断 accept | `mode`が`running`で同じ統合先にINTEGRATINGが無い | INTEGRATING | 相の指示(統合許可、承認HEAD) |
| INTEGRATION_REVIEW | 判断 accept | 統合先が使用中 | INTEGRATION_REVIEW（accepted） | なし。統合先が空いた周期で統合許可を送る |
| INTEGRATION_REVIEW | 判断 revise | なし | IMPLEMENTING | 相の指示(レビュー指摘の対応をせよ) |
| INTEGRATING | 報告 integrated | headが承認HEADと異なる | ESCALATED | StartJudgment(ESCALATE) |
| INTEGRATING | 報告 integrated | 統合先がintegrated_headを含む | CLOSING（closing=adopted） | StopWorker |
| CLOSING | StopWorkerの成功（記録前に起動された担当も止めた） | なし | CLOSING | FinishLane(closing) |
| CLOSING | FinishLaneの成功 | なし | （状態から外し`closed_lanes`へ記録。adopted以外は`retained`で番号を予約） | なし |
| 担当が働く相 | 報告 blocked | なし | ESCALATED | StartJudgment(ESCALATE) |
| 担当が働く相 | セッション終了で新しい報告が無い | attempts < 2、終了済みの担当でない | 同じ相 | 追い指示(続行)。terminalなら担当の終了として持ち、StartWorker(handoff_from) |
| 担当が働かない相 | terminalなセッション終了 | なし | 同じ相 | 担当の終了として持つ（数えない）。次に指示を送る時に後任を起動する |
| 担当が働く相 | 同上 | attempts >= 2 | ESCALATED | StartJudgment(ESCALATE) |
| 担当が働く相 | 相の滞留が上限を超えた | 期限ごとに1回（判断のretryで期限を数え直す） | 同じ相 | StartJudgment(ESCALATE) |
| 担当が働く相 | 配送か起動の成否が確定しない | 初回 | ESCALATED（指示を凍結） | StartJudgment(ESCALATE) |
| 担当が働く相 | 同上 | 再開の後の照会でも確定しない | ESCALATED | ユーザーへの上申（判断を起こさない） |
| ESCALATED | 報告 | resume_phaseの相の報告として畳み込む | 報告に応じた相 | 上申を解く |
| ESCALATED | 判断 retry、またはコメントの操作ResumeLane | なし | resume_phase | 検収の相は判断。担当が働く相は、まだ届けるべき指示があれば同じ配送IDで送り、無ければ相の指示（統合は統合許可、他は続行）。起動と回収は残りの操作 |

審査の相はPLAN_REVIEWとINTEGRATION_REVIEW、担当が働く相はPLANNING・IMPLEMENTING・INTEGRATINGである。
レーンを対象にした判断（ACCEPT・ESCALATE）は、起動した時のレーンの不変ID（`uid`）と相の世代（`generation`）に結び付く。
相が変わると世代が進み、前の世代の判断は失効して`recent_decisions`に`stale`として残る。
結果の取り込みでも`uid`と世代を照合し、前の相への判断や、同じ番号の別のレーンへの判断がレーンを動かすことはない。
COMMENTの判断は起動した時の全レーンの`uid`と世代を持ち、打ち切りは`uid`、再開は`uid`と世代が一致する時だけ適用する。
機械検査は、報告の`head`がブランチの先端と一致すること、`review.verdict`が`pass`で`review.head`が`head`と一致すること、`verification.passed`が真であることを確かめる。
相の滞留の上限は、QCDの窓で観測した同じ相の所要の90パーセンタイルの2倍（観測が無い間は3時間）とする。
担当がturnを終えずに報告だけを書いた場合も、報告ファイルの作成で相が進み、StopWorkerで止める。

統括全体の遷移は次のとおりである。

- 選定: 空き容量があり、選定が止まっておらず、SELECTの判断が実行中でなく、処理可能なWIがある時にStartJudgment(SELECT)を出す。
  契機は新着の`new_work`、レーンの終了、60分ごとの時計である。
  `priority: urgent`のWIの新着は、選定の間隔を待たずに選定を起こす。
- 取り込み前のマージ用AWI（キューの`merge_branch`を持つinboxの行）は選定の判断を経ず、空き容量の外でLAUNCHINGのレーンを作る。
  選定が止まっている間に現れたものは、再開後の最初の遷移で作る。
- 公開: w1の便の時刻か`publish`の項目で公開を始め、`StartPublication`で担当を起動する。
  `publish`は観測で決めた目標（統合先checkout・公開元OID・push先のremoteとref）を持ち、起動前の照合・担当への入力・検収で同じ値を使う。
  push先が公開元OIDを含むことと、push先ブランチへの`push`のCIの成功をコードで確かめ、どちらかが失敗したらStartJudgment(ESCALATE)を出す。
  期限前でも優先区分がurgentのWIが未公開に残る`publish`は、StartJudgment(ESCALATE、`publish_early`)で公開するかを判断へ渡す。
- `version_mismatch`: 自分の版の不一致は区切りでの起動し直しで解消し、それ以外の不一致は報告に出す。
- 要求: `comment`は同じ周期でStartJudgment(COMMENT)を出す。
  `abort`は`mode`を`draining`にして新しい選定と新しい統合許可を止め、INTEGRATING以降のレーンの終了と公開の結果を待ってから`stopped`にして終了する。
  統合枠を待つレーンは合格のまま残り、`abort_cancel`の後に統合許可を受ける。
  `abort_cancel`は`running`へ戻す。
- 報告: 設定`progress_report_minutes`の間隔でPublishReportとNotifyを出す。
  現行の既定値0（無効）は、常駐の統括では報告が唯一の窓口になるので60へ変える。
  ESCALATEDへの遷移はすぐにescalationの報告を出す。
- リース: 毎周期RenewLeasesを出す。
  スケジューラーが止まると更新が途絶え、w3のリースは期限の到達で解放され、WIは選定の対象へ戻る。

## 判断

判断は4種類で、どれも`atk run-skill --args "<kind> <judgment_id>" agent-toolkit:process-loop --result-file <judgments/<id>/result.json> --timeout 900`で起動する。
`--result-file`は新設する選択肢で、指定時は報告用UWIの保存を求めず、結果ファイルの存在と形の検証を成功の条件にする。
判断担当は`atk wi process-loop decision-submit --judgment <id> --file <JSON>`で結果を書き、CLIは形を検証して誤りをその場で返す。
スケジューラーは読み込み時に同じ型で検証し直す。

| 種類 | 入力 | 出力 |
| --- | --- | --- |
| SELECT | `queue`（`atk wi list`のJSONの行とリース）、`lanes`、`free`（空き容量）、`qcd`、直近の判断 | `allocations: [{repo, wis, reason}]`（`free`件以下）、`defer: [{file, reason}]`、`summary` |
| ACCEPT | `lane`、`report`、`diff_stat`、機械検査の結果、計画とレビュー記録のパス | `verdict: accept\|revise\|abandon\|escalate`、`message`（reviseの時は必須）、`reasons`、`question`（escalateの時） |
| COMMENT | `request`、宛先の`report`、状態の要約、適用できる操作の一覧 | `response`（1〜3文）、`actions: [Action]` |
| ESCALATE | `problem: {kind, lane_id, detail, attempts}`、状態の要約 | `action: retry\|abandon_lane\|ask_user`、`question`、`reason` |

```python
Action = (
    SetPriority        # {file, level: "urgent"|"normal", reason}
    | PauseLane | ResumeLane   # {lane_id}
    | AbandonLane      # {lane_id, reason}
    | MessageLane      # {lane_id, text}
    | PauseSelection | ResumeSelection
    | SetCapacityCap   # {max: int | None}
    | SubmitWi         # {repo, title, text, done}。atk wi addで起票し、本文にコメントの原文を引用する
    | Abort
)
```

- 失敗（`invalid`・`failed`・`timeout`）は、次のエンジン候補で1回だけ起動し直す。
  2回目も失敗したら、ACCEPT・SELECT・ESCALATEはescalationの報告を出し、COMMENTは`status: failed`の処置を返して報告に出す。
- スケジューラーが同時に実行する判断は、レーンごとに1つ、SELECTは全体で1つ、COMMENTは2つまでとする。
- 判断担当の起動環境には印`AGENT_TOOLKIT_LOOP_JUDGMENT=<judgment_id>`を渡す（値を識別子にし、`decision-submit`が別の判断の結果を拒否できるようにした）。
  PreToolUseのhookはこの印のある会話で、登録リポジトリとworktreeへの編集・Gitの書き込みと、`decision-submit`以外の状態を変えるatkの操作を拒否する。
  atkの操作は`outcome.READ_ONLY_COMMANDS`の照会、`decision-submit`、ヘルプの表示だけを通す。
  agents_serverのMCPツールは照会（`list`・`show`・`start_status`）だけを通し、起動・送信・停止・ユーザーへの送信を拒否する。
  シェルの判定は、hookの入口でホストごとの入力（Codexの`exec_command`の`cmd`・`workdir`など）を`Bash`・`PowerShell`の形へそろえてから行う。
  Stopのhookは報告用UWIの代わりに、この実行が書いた正しい結果の有無を確かめる。
- `result.json`は判断担当の出力に`run_id`（書いた`atk run-skill`の実行識別子）と`submitted_at`を添えた形で保存する。
- スケジューラーは起動ごとに起動の識別を作り、`launch.json`と環境変数`AGENT_TOOLKIT_LOOP_LAUNCH`で`atk run-skill`へ渡す。
  run-skillは自分の`run_id`で書かれた正しい`result.json`を確かめた時だけ、起動の識別と`result.json`の中身を組にした完了記録`confirmed.json`を書く。
  回収は起動の識別が一致する完了記録だけを成功にし、完了記録の無い終了は`result.json`があっても失敗にする。
  `decision-submit`は環境変数の無い呼び出しでも書けるが、別の実行やrun-skillが失敗と判定した結果は完了記録にならないので適用されない。
  `--result-file`は自分の`run_id`で書かれた結果だけを成功と認めるので、前の試行の結果が残っていても取り違えない。
  `--result-file`は`judgments/<judgment_id>/result.json`だけを受け付け、起動前に`input.json`の有無と種類の一致を確かめる。
  ロックは結果ファイルと同じ単位（状態ディレクトリと判断の識別子）で取る。
  同じ判断は対象リポジトリが違っても同時に起動できず、別の判断は同じ種類でも並行して起動できる。
- エンジンとモデルは工程別モデル設定の`orchestrate`の候補列から選ぶ。

## 容量（QCD）

並行レーン数はユーザーに尋ねず、`capacity.next_capacity`が直近2時間の窓から決める。

```python
@dataclass(frozen=True)
class QcdWindow:
    integration_wait_p50: float  # 検収合格から統合許可までの待ち
    lead_time_p50: float         # 選定からレーンの片付けまで
    rework_rate: float           # revise / ACCEPTの判断の数
    conflicts: int               # blocker.kind == "conflict"の報告の数
    cpu_pressure: float | None   # 1分の負荷平均 / コア数（Windowsは1秒間のCPU使用率）。Noneは観測できない
    usage_headroom: float | None # atk config usageの残りの比率の最小。Noneは利用枠を観測していない
    ready_in_queue: int          # どのレーンにも割り当てていない処理可能なWI

@dataclass(frozen=True)
class Capacity:
    lanes: int
    cap: int | None   # コメントの操作SetCapacityCapで決まる上限
    changed_at: float
    reason: str       # 報告に出す
```

- 減らす: `cpu_pressure > 0.9`、`usage_headroom < 0.15`、`integration_wait_p50 > 1800`、`conflicts >= 2`のどれかで1減らす（最小1）。
  観測できない値（None）は減らす理由にしない。
- 増やす: どれにも当たらない窓が2回続き、`ready_in_queue`が1件以上で、稼働中のレーンが今の枠を埋めていれば1増やす（最大6、`cap`があればそれ以下）。
  CPUの負荷を観測できない窓では増やさない（負荷0と見なさない）。
- 評価は30分ごとで、2回続く窓はこの評価の2回を指す。
- WIの大きさはSELECTの判断が、`qcd`の`lead_time_p50`と`rework_rate`を見て決める（基準はスキルに置く）。
- 閾値は初期値で、変えた理由と前後の値は毎回の報告の`qcd`に出る。

## serveの画面とルート

画面`process-loop`を既存の画面と同じ形（`static/index.html`の`section`、`static/process_loop.js`、`registerScreen`）で加える。
画面は状態、報告の先頭ページ、コメントを、前面にある間は2秒、裏にある間は30秒ごとに取り直す（`agents`の画面と同じ）。
報告の本文は書いた後に変わらないので、「前の報告を表示」で`next_before`から古い側のページを読み足し、読んだ報告は画面に保持する。
送信は応答までフォームごとに止め、同じ内容の再送には同じ`client_key`（`request_id`は`u-<client_key>`）を使うので、連打と再試行は1件の要求に畳まれる。

| ルート | 働き |
| --- | --- |
| `GET /process-loop` | 画面を初期画面にした`index.html` |
| `GET /api/process-loop/state` | `state.json`の要約と稼働状態（`runner.json`のプロセス識別の生存と、最後の周期の時刻） |
| `GET /api/process-loop/reports?before=<report_id>&limit=20` | 報告の1ページと、次に古い側を読む`next_before` |
| `GET /api/process-loop/comments` | 要求と処置の組の全件（報告ごとと全体） |
| `POST /api/process-loop/requests` | `{kind, report_id, body, urgent, client_key}`を受付箱へ排他作成し、`{request_id, created}`を返す（新規は201、同じ`client_key`の再送は200） |

- 上部に稼働状態（最後の周期から5分を超えたら停止の表示）、容量と理由、中断の操作を置く。
- 報告を新しい順に並べ、各報告にレーンの表、判断の要約、エスカレーションの問いを示す。
- 各報告の下に、その報告へのコメントと処置（未処置の間は経過時間）を並べ、入力欄と「急ぎ」の選択と送信を置く。
- `web_push.py`に汎用の`WebPush.notify(title: str, url: str)`を加え、escalationの報告と統括の停止を通知する。
  題名に報告の中身を入れない（ロック画面に出るため、既存の判断と同じ）。

## コメントをユーザーの入力と認める扱い

旧統括の`atk wi process-loop instruct --from-user`は、エージェント環境でない対話端末でだけ通った（S7で`process_loop_control.py`ごと撤去した）。
防ぐ相手はエージェントの取り違えや注入による「ユーザーを名乗る」入力である。
AGENTS.mdの脅威モデルは同じユーザーの悪意あるプロセスを含まない。

- `origin: "user"`の要求を作れる経路は、serveの`POST /api/process-loop/requests`と、人間の端末判定を通ったCLIの`comment`（S4）の2つだけにする。
  CLIの判定は現行の関数を移して使う。
- 出所はファイルの中身でなく、書いた経路で決める。
  受付箱のファイル（`InboxRequest`）は`origin`と`channel`を持たず、`origin`を書いたファイルは形の誤りとして取り込まない。
  スケジューラーが取り込む時に、`inbox/`（serveの受付箱）から`origin: user`・`channel: serve`を決める。
  CLIの経路を足す段では、CLI用の受付箱を分け、その受付箱から出所を決める。
- serveの書き込みは、ブラウザーが付ける`Sec-Fetch-Site: same-origin`を要求し、無いか異なれば403を返す。
  `web_push.py`の261行はcross-siteとsame-siteを拒否するだけでヘッダーの無い要求を通すが、本画面はヘッダーの無い要求も拒否する。
- エージェントの操作で受付へ届く経路は、PreToolUseのhook（`_check_bash_process_loop_request`と`_decide_edit_tool`）が拒否する。
  シェルでは、`/api/process-loop/requests`とHTTPのクライアントの語を共に含むコマンドと、`process-loop/inbox`と書き込みの手段（リダイレクト、`cp`・`mv`・`tee`、スクリプトの処理系など）を共に含むコマンドを拒否する。
  編集ツール（Write・Edit・`apply_patch`）では、`process-loop/inbox/`の下への書き込みを拒否する。
  検索と一覧（`rg`・`ls`・`cat`）は通す。
- この水準は、既存のserveでユーザーの入力として保存するAWIのユーザーコメント（`serve/wi_routes.py`の`/api/entries/user-comment`）より強い。
  既存のその経路は`Sec-Fetch-Site`もhookも持たず、serveへ届いたHTTPの入力をそのままユーザーの入力として保存する。
  防ぐ相手はエージェントの誤操作でユーザーを装うことで、同じユーザーの悪意あるプロセス（hookを通らない直接の書き込みやヘッダーを偽るクライアント）は脅威モデルの外である（AGENTS.md）。
  そのため、送信者の認証（鍵やトークン）は足さず、ブラウザーのヘッダーと、エージェントの操作の経路を塞ぐhookで十分とした（2026年12月5日、S3のレビュー指摘への判断）。
- 判断担当へ渡す時、ユーザー由来の本文は既存の`FORWARDED_USER_INPUT_ELEMENT`で、エージェント由来の本文は`auto_message`で包む。
- COMMENTの判断が出せる操作は上の閉じた集合で、公開の範囲や規範の変更を含まない。
  それらを求めるコメントは`SubmitWi`でAWIにし、ユーザーの原文を本文に引用する。
- 画面の処置には適用した操作を並べ、ユーザーが取り違えをその場で見つけられるようにする。

## 観測した不具合への対応

### 取りこぼし

担当のturn終了はw2の記録を読み位置つきで読み、報告はファイルの作成で検知し、どちらも周期内にイベントへ変える。
LLMは待機に関わらないので、古い終了の再出力から新しい終了を読み分ける工程が無い。
読み位置はイベントの追記後に進め、冪等キーで重複を捨てるので、落ちても取りこぼさず二重にも処理しない。
統合準備の完了から統合許可までは、判断1回（上限15分）と周期（最大60秒）で決まる。
滞留の上限を超えた相は報告とESCALATEに出るので、停滞をユーザーが画面で確認できる。

### 圧縮後の状態喪失

長く続く会話が無く、圧縮も起きない。
判断担当は毎回新しい会話で、必要な事実を全部`input.json`で受け取り、結果をファイルで返す。
スケジューラーの状態はイベントの記録で、`kill -9`の後も同じ状態に戻る。
作業契約ファイル、引き継ぎメモ、会話の交代は要らなくなる。

### 完了判定のずれ

レーンの相を持つのはスケジューラーの状態だけである。
相を進める根拠は、CLIが検証した担当の報告と、スケジューラーが確かめるGitの事実だけである。
turnを終えない担当も報告ファイルの作成で相が進み、unknown sessionの担当は`terminal`で報告の無い終了として扱い、`handoff_from`で起動し直す。
WIの所有はw3のリースが持ち、スケジューラーが更新をやめれば期限の到達で解放される。

### そのほかの観測

- 担当不在のprocessing（3節の5）: 所有はスケジューラーが更新するリースだけになり、レーンが閉じるかスケジューラーが止まれば解放される。
- 統括による統合先の直接編集（3節の12）: 編集する統括の会話が無く、判断担当は印とhookで書き込みを拒否される。
- CLIの入力形式の試行錯誤（3節の15）: `lane create`と`agents start`の引数はコードが組む。
- CronCreateによる再確認の装着（3節の1）と、圧縮後の作業復元のための会話要約（3節の6）は、統括の会話が無くなり要らなくなる。
