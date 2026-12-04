# 常駐スケジューラーの状態機械と画面の設計記録

[設計記録の索引](design.md)

[常駐スケジューラーによるprocess-loop](design-process-loop-headless.md)の型を前提に、遷移・判断・画面・認可を定める。

## 作用

作用は次の閉じた集合で、`effect_id`は状態から決まる値（例: `send:<lane_id>:integrate:<phase_since>`）にする。

```python
Effect = (
    AcquireLease        # {lane_id, wis}。w3のリース（所有者 = scheduler_id/lane_id）
    | CreateLane        # {lane_id, repo, wis}。atk lane create
    | StartWorker       # {lane_id, handoff_from: str | None}。agents start（execロール、label=lane_id）
    | SendToLane        # {lane_id, verb: "実装開始"|"統合許可"|"レビュー指摘の対応をせよ"|"続行", text}
    | StopWorker        # {lane_id}
    | FinishLane        # {lane_id, outcome: "adopted"|"returned"|"held"}。WIの確定、リース解放、lane delete
    | StartPublication  # {repo, slot}。w1の便。公開とその後の反映は作業を行う担当を起動して任せる（下記）
    | StartJudgment     # {judgment_id, kind, subject, payload}
    | WriteResponse     # {response}
    | PublishReport     # {report}
    | Notify            # {report_id, title}。web pushとprogress_report_argv
    | RenewLeases       # {}
)
```

公開後の配布物の反映（`update-dotfiles`）は、スケジューラーのコードが実行しない（2026年12月5日のユーザー指定）。
スケジューラーは反映の時機を決めて、作業を行う担当（判断のrun-skillではなく、`agents start`で起動する担当）を起動するだけにする。
担当が`update-dotfiles`を実行し、所要時間・警告・失敗を観測して、異常があればAWIを起票する。
CLIが反映を自動で実行していた時期に、反映の不具合と遅さにエージェントが気付けなかったためである。

実行の前に`EffectStarted`、後に`EffectFinished`を追記する。
再起動時に終了の記録が無い作用は、`reconcile`が実物（所有登録の有無、`label`が一致する担当、リースの所有者、run-skillの実行記録）を照会して結果を決める。
照会で決まらない作用だけを実行し直すので、同じ作用は実物の上で1回だけ起きる。

## 1周期の手順

1. `Store.take_requests()`で受付箱を読み、1件ごとに`RequestReceived`を追記する。
2. レーンの`reports/`の新しいファイルを`LaneReported`、w2の記録の読み位置より後の行を`LaneSessionEnded`として追記し、読み位置を進める。
3. 終了した判断を`judgments.collect`で`JudgmentFinished`にする。
4. `observe(now)`の結果が前回と変わっていれば`Observed`を、時計の契機があれば`ClockTick`を`due`の返すとおりに追記する。
   新着WIとマージ用AWIの契機は`Observed`を畳み込む同じ遷移で起こすので、観測の追記と契機の間で落ちても契機を失わない。
5. 追記した順に`step`で畳み込み、返った作用を実行して`EffectStarted`・`EffectFinished`を追記する。
6. `state.json`を書き、未処置のまま2周期を超えた要求があれば報告の`pending_requests`に出す。

読み位置はイベントを追記した後に進めるので、途中で落ちても次の起動で同じ行を読み直し、冪等キーで重複を捨てる。

## レーンの状態機械

相を進めるのは`LaneReported`（CLIが検証した報告）、判断の結果、作用の結果、時計だけである。
agents_serverの状態は周期を起こすきっかけで、完了の根拠にしない。

| 相 | 契機 | 条件 | 次の相 | 作用 |
| --- | --- | --- | --- | --- |
| （レーン無し） | 選定の結果 | 空き容量の範囲 | LAUNCHING | AcquireLease、CreateLane、StartWorkerを1つずつ成功で次へ |
| LAUNCHING | StartWorkerの成功 | なし | PLANNING | なし |
| LAUNCHING | 作用の失敗 | attempts < 2 | LAUNCHING | 失敗した作用を再実行 |
| LAUNCHING | 作用の失敗 | attempts >= 2 | ESCALATED | StartJudgment(ESCALATE) |
| PLANNING | 報告 plan_ready | なし | PLAN_REVIEW | StartJudgment(ACCEPT) |
| PLAN_REVIEW | 判断 accept | なし | IMPLEMENTING | SendToLane(実装開始) |
| PLAN_REVIEW | 判断 revise | なし | PLANNING | SendToLane(判断の本文) |
| 審査の相 | 判断 abandon | なし | CLOSING | StopWorker、FinishLane(returned) |
| 審査の相 | 判断 escalate | なし | ESCALATED | PublishReport(escalation)、Notify |
| IMPLEMENTING | 報告 integration_ready | 機械検査に合格 | INTEGRATION_REVIEW | StartJudgment(ACCEPT) |
| IMPLEMENTING | 報告 integration_ready | 機械検査に不合格 | IMPLEMENTING | SendToLane(不足の定型文) |
| INTEGRATION_REVIEW | 判断 accept | `mode`が`running`で同じ統合先にINTEGRATINGが無い | INTEGRATING | SendToLane(統合許可) |
| INTEGRATION_REVIEW | 判断 accept | 統合先が使用中 | INTEGRATION_REVIEW（accepted） | なし。統合先が空いた周期で統合許可を送る |
| INTEGRATION_REVIEW | 判断 revise | なし | IMPLEMENTING | SendToLane(レビュー指摘の対応をせよ) |
| INTEGRATING | 報告 integrated | 統合先がintegrated_headを含む | CLOSING | StopWorker、FinishLane(adopted) |
| CLOSING | FinishLaneの成功 | なし | （状態から外し`closed_lanes`へ記録） | なし |
| 担当が働く相 | 報告 blocked | なし | ESCALATED | StartJudgment(ESCALATE) |
| 担当が働く相 | セッション終了で新しい報告が無い | attempts < 2 | 同じ相 | SendToLane(続行)。terminalならStartWorker(handoff_from) |
| 担当が働く相 | 同上 | attempts >= 2 | ESCALATED | StartJudgment(ESCALATE) |
| 担当が働く相 | 相の滞留が上限を超えた | 1相につき1回 | 同じ相 | StartJudgment(ESCALATE) |
| ESCALATED | 判断 retry、またはコメントの操作ResumeLane | なし | resume_phase | 相に応じた作用 |

審査の相はPLAN_REVIEWとINTEGRATION_REVIEW、担当が働く相はPLANNING・IMPLEMENTING・INTEGRATINGである。
レーンを対象にした判断（ACCEPT・ESCALATE）は、起動した時のレーンの相の世代（`generation`）に結び付く。
相が変わると世代が進み、前の世代の判断は失効して`recent_decisions`に`stale`として残る。
結果の取り込みでも世代を照合し、前の相への判断がレーンを動かすことはない。
機械検査は、報告の`head`がブランチの先端と一致すること、`review.verdict`が`pass`で`review.head`が`head`と一致すること、`verification.passed`が真であることを確かめる。
相の滞留の上限は、QCDの窓で観測した同じ相の所要の90パーセンタイルの2倍（観測が無い間は3時間）とする。
担当がturnを終えずに報告だけを書いた場合も、報告ファイルの作成で相が進み、StopWorkerで止める。

統括全体の遷移は次のとおりである。

- 選定: 空き容量があり、選定が止まっておらず、SELECTの判断が実行中でなく、処理可能なWIがある時にStartJudgment(SELECT)を出す。
  契機は新着の`new_work`、レーンの終了、60分ごとの時計である。
  `priority: urgent`のWIの新着は、選定の間隔を待たずに選定を起こす。
- 取り込み前のマージ用AWI（キューの`merge_branch`を持つinboxの行）は選定の判断を経ず、空き容量の外でLAUNCHINGのレーンを作る。
  選定が止まっている間に現れたものは、再開後の最初の遷移で作る。
- 公開: w1の便の時刻か`publish`の項目でStartPublicationを出す。
  push先の到達とCIの成功をコードで確かめ、どちらかが失敗したらStartJudgment(ESCALATE)を出す。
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
    | SubmitWi         # {text}。atk wi submitで起票し、本文にコメントの原文を引用する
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
    cpu_pressure: float          # 1分の負荷平均 / コア数
    usage_headroom: float        # atk config usageの残りの比率の最小
    ready_in_queue: int

@dataclass(frozen=True)
class Capacity:
    lanes: int
    cap: int | None   # コメントの操作SetCapacityCapで決まる上限
    changed_at: float
    reason: str       # 報告に出す
```

- 減らす: `cpu_pressure > 0.9`、`usage_headroom < 0.15`、`integration_wait_p50 > 1800`、`conflicts >= 2`のどれかで1減らす（最小1）。
- 増やす: どれにも当たらない窓が2回続き、`ready_in_queue`が稼働中のレーン数を超えれば1増やす（最大6、`cap`があればそれ以下）。
- WIの大きさはSELECTの判断が、`qcd`の`lead_time_p50`と`rework_rate`を見て決める（基準はスキルに置く）。
- 閾値は初期値で、変えた理由と前後の値は毎回の報告の`qcd`に出る。

## serveの画面とルート

画面`process-loop`を既存の画面と同じ形（`static/index.html`の`section`、`static/process_loop.js`、`registerScreen`）で加える。

| ルート | 働き |
| --- | --- |
| `GET /process-loop` | 画面を初期画面にした`index.html` |
| `GET /api/process-loop/state` | `state.json`の要約と稼働状態（ロック保持者のPID、最後の周期の時刻） |
| `GET /api/process-loop/reports?before=<report_id>&limit=20` | 報告と、その報告への要求と処置の組 |
| `POST /api/process-loop/requests` | `{kind, report_id, body, urgent}`を受付箱へ排他作成し、`{request_id}`を201で返す |
| SSE `/api/events`の話題`process-loop` | `reports/`・`responses/`・`state.json`の変化を画面へ送る |

- 上部に稼働状態（最後の周期から5分を超えたら停止の表示）、容量と理由、中断の操作を置く。
- 報告を新しい順に並べ、各報告にレーンの表、判断の要約、エスカレーションの問いを示す。
- 各報告の下に、その報告へのコメントと処置（未処置の間は経過時間）を並べ、入力欄と「急ぎ」の選択と送信を置く。
- `web_push.py`に汎用の`WebPush.notify(title: str, url: str)`を加え、escalationの報告と統括の停止を通知する。
  題名に報告の中身を入れない（ロック画面に出るため、既存の判断と同じ）。

## コメントをユーザーの入力と認める扱い

現行の`atk wi process-loop instruct --from-user`は、エージェント環境でない対話端末でだけ通る（`process_loop_control.py`の220行）。
防ぐ相手はエージェントの取り違えや注入による「ユーザーを名乗る」入力である。
AGENTS.mdの脅威モデルは同じユーザーの悪意あるプロセスを含まない。

- `origin: "user"`の要求を作れる経路は、serveの`POST /api/process-loop/requests`と、人間の端末判定を通ったCLIの`comment`の2つだけにする。
  CLIの判定は現行の関数を移して使う。
- serveの書き込みは、ブラウザーが付ける`Sec-Fetch-Site: same-origin`を要求し、無いか異なれば403を返す。
  `web_push.py`の261行はcross-siteとsame-siteを拒否するだけでヘッダーの無い要求を通すが、本画面はヘッダーの無い要求も拒否する。
- エージェントがHTTPでこのパスへ書き込むシェル操作は、PreToolUseのhookが拒否する。
  既存のAWIのユーザーコメント（`serve/wi_routes.py`の394行）も、serveの入力をユーザーの入力として扱っている。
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
