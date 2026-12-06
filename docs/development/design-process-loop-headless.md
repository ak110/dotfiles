# 常駐スケジューラーによるprocess-loopの設計記録

[設計記録の索引](design.md)

本書は案2（2026年12月4日にユーザーが採用）の設計で、データ形とモジュール構成を扱う。
状態機械・判断・画面・認可・観測した不具合への対応は[状態機械と画面](design-process-loop-headless-machine.md)、撤去・実装順・検証・スキルの骨子は[移行と検証](design-process-loop-headless-migration.md)にある。

## 目的

統括をユーザーとの会話から外し、ヘッドレスの常駐プロセスにする。
担当の起動・待機・統合許可・公開の指示・回収・交代は、atkの決定的なスケジューラーのコードが行う。
LLMは判断が要る3点（選定と優先、検収の合否、エスカレーション）だけを担う。
ユーザーの指示は、ユーザーが手動で起動する介入の会話（`agent-toolkit:intervene`）が受け取り、ユーザーと合意した操作だけを要求として受付箱へ書く。
各判断は短い`atk run-skill`の1回の起動で、結果を構造化ファイルで返す。
判断を回すエンジンは選ばない（Claude・Codex・Antigravityの工程別候補から選ぶ）。

ユーザーの要件（2026年12月4日、逐語）は次のとおりである。

```text
統括がユーザーとの会話をしなくても、今のように進捗報告とかは定期的にやって、それに対するコメントがあれば簡単に入力できるようにはしたい。セッション画面じゃなくatk serveに専用画面にして入力欄も付けた方がいいかも。
```

これを次の4つの約束として設計する。

- `atk serve`に統括の専用画面を設け、定期の進捗報告の一覧と、報告ごとのコメント入力欄を置く。
- コメントは統括が次の周期で必ず読み、処置を同じ画面へ返す。
- 急ぎのコメントは周期を待たずに処置し、急ぎのWI（`priority: urgent`）の新着は次の選定を即時に起こす。
- 並行レーン数とWIの大きさはユーザーに尋ねず、QCDの観測から決める。

2026年12月6日、ユーザーは「process-loopとの対話をatk serveから手動起動の別セッションへ移す」と決めた。
画面は報告・状態・要求と処置の履歴の閲覧とWeb Pushの通知だけにし、1〜3つ目の約束のコメントの入力と処置は、介入の会話と操作のサブコマンド（[状態機械と画面](design-process-loop-headless-machine.md#操作の要求)）に置き換えた。
コメントの文面を解釈する判断（COMMENT）と、その文面がユーザーの発言かを確かめる仕組み（serveの送信、CLIの`--comment`と端末の判定、受付箱への書き込みを拒むhook）は撤去した。

## 解く問題

2026年12月4日の統括の観測（`/home/eco/handoff-refactor-2026-12.md`の3節）は、次の3つの型に分かれる。

| 観測 | 型 | 生んだ構造 |
| --- | --- | --- |
| 取りこぼし。lane-08の実装完了とlane-03の統合準備完了を最大74分止めた | 配送 | 統括のLLMが待機を自分で起動し直し、古い終了の再出力から新しい終了を読み分けていた |
| 圧縮後の状態喪失。会話要約が終わらず、作業契約も失った | 記憶 | 担当・選定・約束の状態が会話の文脈と作業契約ファイルにだけあった |
| 完了判定のずれ。完了記録を書いた担当がrunningのまま残り、unknown sessionの担当を統合待ちと認識した | 所有 | 「完了」をagents_serverの状態、担当の記録、統括の推測の3か所で別々に持ち、突き合わせる担当がいなかった |

各型が新設計で起きない理由は[状態機械と画面](design-process-loop-headless-machine.md)の「観測した不具合への対応」に示す。

## 前提とする並行ユニット

- w1: リリースはreleaseブランチ型の定時便（8:00・12:00・17:00）になり、`release_check`は時刻枠になる。
- w2: `atk agents wait`の結果は宛先ごとの読み位置を持つ追記型の記録になる。
- w3: WIのprocessingは所有sessionと期限を持つリースになり、期限切れで自動解放される。

本設計は、w2の記録を担当のturn終了の入力、w3のリースをWIの所有の唯一の記録として使う。
w1の便の時刻は、公開の作用を起こす契機の1つとして読む。

## 構造の選択

2つの形を比べた。

| 観点 | 案A 独立した常駐プロセス（採用） | 案B `atk serve`内のタスク |
| --- | --- | --- |
| 状態の所有 | スケジューラーだけが状態を書く。CLIは受付箱へ書く | serveが画面と状態を両方持つ |
| 更新の反映 | 自分の版が変わったら区切りで自分を起動し直す | serveの再起動が統括を止める |
| 配置 | 巡回するホストだけで動く | 画面だけを使うホストでも統括が動きうる |
| 障害の局所化 | 画面の障害が統括を止めない | 1つのプロセスに混在する |

案Aを採用する。
状態の書き手を1つにし、CLIは1件1ファイルの受付箱にだけ書く。
共有するファイルを無くすので、受付箱と状態の間に排他は要らない。

## プロセスモデル

- 起動は`atk wi process-loop run`の前景実行である。
  端末を持たない起動（systemdのユーザーサービス、tmux）でも同じに動く。
- 状態ディレクトリの`process-loop/run.lock`をプロセスの寿命の間保持する。
  2つ目の起動は稼働中のPIDを示して終了0で戻るので、起動を何度実行してもよい。
- 1周期は、受付箱・レーンの報告・w2の記録の変化（watchdog）か60秒の時計で始まる。
  観測、受付、遷移、作用の実行、報告の順に行う。
- 判断は子プロセスの`atk run-skill`を非同期に起動し、終了と結果ファイルを周期ごとに回収する。
  スケジューラーは判断の完了を待って止まらない。
- 外部（atkの子、agents_server、Git、GitHub、通知）を呼ぶレーン・公開の操作、作用、観測は、周期が鍵ごとに1つずつ仕事（`jobs.Jobs`）として受け付けるだけで、完了は次の周期で畳み込む。
  1レーンの長い待ち（担当の終了を待つ`atk agents kill`など）が、他のレーンへの配送や打ち切りの取り込みを止めない。
  鍵は仕事が終わった後も、周期が結果を畳み込むまで予約する（同じ通知や操作を結果の反映前に受け付け直さない）。
  準備を終えた資源（所有登録）を記録していないレーンの操作の結果には、その時点の所有登録を相・世代の判定と別に添える。
  作成中に打ち切ったレーンでも、回収が番号を予約する。
  登録があれば回収の対象だが、担当の起動は登録の準備の完了（`LaneResources.ready`）を待ち、未完了なら同じ番号の`atk lane create`で準備を再開する。
  周期のスレッドに残す外部の呼び出しは、受付だけの起動と上限`jobs.CYCLE_CALL_SECONDS`以下の待ちに限り、`cycle_calls_test.py`が源の全呼び出し点から確かめる。
- 中断の要求で止まる時は、積まれた作用（停止の応答・報告・通知）を全て終えてから`run.lock`を放す。
  停止の信号と終了の後始末では仕事の受付を閉じ、仕事の中の子を中止の合図（仕事を囲む`process_tree.cancel_scope`）で子孫ごと止め、上限`runner.STOP_JOBS_SECONDS`まで回収を待つ。
  合図はGitラッパーのgit（公開観測の`fetch`・`ls-remote`など）にも届く。
  中止できる子はPOSIXでは新しいプロセスグループ、WindowsではJobで起動し、中止ではグループ全体（`killpg`）かJob全体を止めて、空になるまで上限付きで待つ。
  PIDの走査で所属を判定しないので、起点が先に終わった孫、走査中に入れ替わる孫、リーダースレッドだけが終わった孫も止まる。
  `setsid`などでグループやJobを離れた子孫は対象外である。
- 公開後に配布物が更新され、読み込み済みの版と配布物の版が異なったら、新しい仕事と作用の受付を閉じ、受け付けた仕事が全て終わった区切りで`os.execv`により自分を起動し直す。
  待つ間に中断が成立したら中断を優先し、停止の報告と通知の作用だけを実行して止まる。
  停止の信号で抜けた時も起動し直さない。
  観測と担当の照会は世代の確認と同じ周期に毎回受け付けられるので、受付を閉じずに空きを待つと区切りが来ない（euryaleの試走で、担当が動く間は起動し直さなかった）。
  担当のturn終了の待機（`atk agents wait`の子）は仕事に含めず、終了時に止めても次の起動が待機記録を読み位置から読み直す。
  状態はファイルにあるので、どの区切りで起動し直しても同じ状態から続く。

## データ形

すべて状態ディレクトリの`process-loop/`の下に置く。

| パス | 書き手 | 読み手 | 形 |
| --- | --- | --- | --- |
| `events.jsonl` | スケジューラー | スケジューラー、serve | 追記だけの記録。1行1イベント |
| `state.json` | スケジューラー | serve、`status` | イベントを畳み込んだ写し（`last_seq`付き） |
| `inbox/<request_id>.json` | CLI | スケジューラー | 操作と中断の要求。排他作成で書く |
| `responses/<request_id>.json` | スケジューラー | serve、CLI | 要求への処置 |
| `reports/<report_id>.json` | スケジューラー | serve、通知 | 進捗報告 |
| `judgments/<judgment_id>/input.json`、`result.json` | スケジューラー、判断担当 | スケジューラー | 判断の入出力 |
| `cursor.json` | スケジューラー | スケジューラー | w2の記録の読み位置 |

正は`events.jsonl`で、`state.json`は再計算できる写しである（S2で決めた形と差分は[移行と検証](design-process-loop-headless-migration.md#s2で決めたこと)にある）。
再起動では`state.json`の`last_seq`より後のイベントを畳み込み、写しが壊れていれば全イベントを畳み込む。
各イベントの`key`は冪等キーで、同じキーの2件目は追記しない。

```python
@dataclass(frozen=True)
class Event:
    seq: int            # 1からの連番
    at: float           # UNIX秒
    key: str            # 冪等キー。例: "lane_report:<lane_id>:<報告ファイル名>"
    body: EventBody     # kindで判別する下の和型

EventBody = (
    Observed            # kind="observed" {queue, notices}。前回から変わった時だけ。新着とマージ用AWIの契機は同じ畳み込みで起こす
    | RequestReceived   # kind="request" {request: Request}
    | LaneReported      # kind="lane_report" {lane_id, report: LaneReport}
    | LaneSessionEnded  # kind="lane_session" {lane_id（起動の記録前の担当はNone）, session_id, turn_seq, terminal: bool}
    | JudgmentFinished  # kind="judgment" {judgment_id, outcome: "ok"|"invalid"|"failed"|"timeout", result}
    | EffectStarted     # kind="effect_started" {effect: Effect}
    | EffectFinished    # kind="effect_finished" {effect_id, ok: bool, detail: str}
)
```

```python
class LanePhase(StrEnum):
    LAUNCHING = "launching"                    # リース取得・lane create・担当の起動中
    PLANNING = "planning"
    PLAN_REVIEW = "plan_review"                # 計画の検収判断中
    IMPLEMENTING = "implementing"
    INTEGRATION_REVIEW = "integration_review"  # 統合準備の検収判断中、または統合枠待ち
    INTEGRATING = "integrating"                # 統合許可を送った
    CLOSING = "closing"                        # 担当の停止・WIの確定・lane delete中。終えたら状態から外す
    ESCALATED = "escalated"                    # ユーザーの処置待ち

@dataclass(frozen=True)
class Lane:
    lane_id: str                    # 表示と所有登録の番号。回収後に再利用する
    uid: str                        # 作成ごとに一意な不変ID。判断・作用・冪等キーの照合に使う
    repo: str
    wis: tuple[str, ...]
    phase: LanePhase
    phase_since: float
    resume_phase: LanePhase | None  # ESCALATEDから戻る先
    session_id: str | None
    session_ended: bool             # 担当の会話が終了した事実。同じ終了の2回目を数えない。後任はlane_opが起動する
    leased: bool                    # WIのリースを取得した
    order: Order | None             # 今の相の担当への指示。配送IDは状態から決まり、後任へも同じIDで送る
    nudge: Order | None             # 今の担当だけへの追い指示（続行・報告の不足）
    stopped: bool                   # 回収の相で担当の停止を確かめた
    resources: LaneResources | None # atk lane createの所有登録・worktree・branch。登録を消した後の照合に使う
    attempts: int                   # 同じ相での担当の起動し直しの回数
    last_report: LaneReport | None
    accepted: bool                  # INTEGRATION_REVIEWで検収に合格し統合枠を待つ
    approved_head: str | None       # 統合の検収で承認したHEAD。統合許可に添え、integratedの報告と照合する
    closing: Outcome | None         # 回収を始めた時の結果種別。回収の再開でも変えない
    generation: int                 # 相に入るたびに1増える。レーンへの判断と作用はuidとこの値に結び付き、相が進むと失効する

@dataclass(frozen=True)
class LoopState:
    version: Literal[1]
    scheduler_id: str               # 初回に生成して保持。agents_serverの所有者とWIリースの所有者に使う
    mode: Literal["running", "draining", "stopped"]
    selection_paused: bool
    last_seq: int
    lanes: Mapping[str, Lane]
    judgments: Mapping[str, PendingJudgment]   # {judgment_id, kind, subject, attempt, started_at, lane, lanes}
    requests: Mapping[str, Request]            # 処置を返していない要求
    publications: Mapping[str, PublicationState]  # リポジトリごとの公開の相
    capacity: Capacity
    launched_merges: tuple[str, ...]           # レーンを作ったマージ用AWI。キューから消えたら外す
    retained: Mapping[str, RetainedLane]       # 資源を残したレーン。所有登録が消えるまで番号を予約する
    inflight: Mapping[str, Effect]             # 開始して終了を記録していない作用
    last_report_at: float
```

担当は相の区切りごとに`atk lane report --record <所有登録> --file <JSON>`で次の報告を保存する。
CLIは形と、Gitの事実（`head`が担当のブランチの先端であること、`integrated_head`を統合先が含むこと）を確かめ、所有登録と同じディレクトリの`reports/`へ置く。
スケジューラーは読み込み時に同じ事実を確かめ直す。

```python
class LaneReport(BaseModel, extra="forbid"):
    lane_id: str
    phase: Literal["plan_ready", "integration_ready", "integrated", "blocked"]
    head: GitOid
    summary: str = Field(max_length=800)
    plan_files: tuple[AbsPath, ...] = ()
    review: ReviewEvidence | None = None              # {verdict: "pass"|"fail", record: AbsPath, head: GitOid}
    verification: VerificationEvidence | None = None  # {commands: list[list[str]], passed: bool, record: AbsPath}
    integrated_head: GitOid | None = None
    blocker: Blocker | None = None                    # {kind: "conflict"|"environment"|"question"|"other", detail: str}
```

要求・処置・報告の形は次のとおりである。

```python
class InboxRequest(BaseModel, extra="forbid"):
    request_id: str        # ファイル名と同じ
    at: float
    kind: Literal["action", "abort", "abort_cancel"]
    action: Action | None  # kindがactionの時だけ持つ
    lane: LaneRef | None   # レーンへの操作の時だけ持つ。CLIが書いた時のレーンのuidと世代

class Response(BaseModel, extra="forbid"):
    request_id: str
    at: float
    status: Literal["handled", "rejected", "failed"]
    text: str                            # 画面に出す処置の説明
    actions: tuple[AppliedAction, ...]   # 適用した操作と結果

class Report(BaseModel, extra="forbid"):
    report_id: str                       # "r-<YYYYmmdd-HHMM>"
    at: float
    kind: Literal["periodic", "escalation"]
    since: float
    headline: str                        # 1行。コードが組む
    counts: Counts                       # {integrated, published, closed_wis, in_lanes, ready_in_queue, overdue}
    lanes: tuple[LaneLine, ...]          # {lane_id, repo, phase, since, wis}
    decisions: tuple[DecisionLine, ...]  # 期間内の判断 {judgment_id, kind, summary}
    escalations: tuple[EscalationLine, ...]  # {escalation_id, lane_id, question}
    qcd: QcdSnapshot
    pending_requests: tuple[str, ...]    # 処置を返していない要求。正常なら空
```

報告の本文はコードが状態とイベントから組み、LLMを呼ばない。
文章の部分は、期間内の判断が返した`summary`と`reasons`を並べたものである。

## モジュール構成

新しいパッケージ`agent-toolkit/agent_toolkit/_atk/loop/`に置く。
外部（Git、agents_server、WIキュー、run-skill）に触れるのは`effects.py`と`observe.py`だけで、`machine.py`は時計も外部も引数で受け取る純関数にする。

| モジュール | 公開する関数と型 |
| --- | --- |
| `model.py` | 上の型、`Effect`、`Action`、判断の入出力の型 |
| `machine.py` | `step(state: LoopState, event: Event) -> Transition`、`due(state: LoopState, now: float, observed: Observation) -> list[EventBody]` |
| `work.py` | `Work`（遷移が状態を更新し作用を積む文脈）、`summary`など状態から求める値 |
| `lane_rules.py` | `lane_op(lane: Lane) -> LaneOp \| None`、レーンの操作の結果の遷移 |
| `store.py` | `Store.append(body: EventBody, key: str) -> Event \| None`、`Store.load() -> LoopState`、`Store.snapshot(state: LoopState) -> None`、`Store.take_requests() -> list[Request]`、`Store.write_response(r: Response) -> None`、`Store.write_report(r: Report) -> None` |
| `observe.py` | `observe(now: float) -> Observation`。現行の`evaluate`・`observe_repository`・`observe_service_versions`を移す |
| `effects.py` | `prepare(effect: Effect, store: Store) -> Outcome \| Callable[[], Outcome]`（外部を呼ぶ作用は仕事にする関数を返す）、`reconcile(effect: Effect, store: Store) -> Outcome \| None` |
| `jobs.py` | `Jobs.submit(key, work, then)`、`Jobs.harvest()`、`Jobs.close(timeout)`。周期の外で外部を呼ぶ仕事の受付、結果の周期での取り込み、停止での中止 |
| `judgments.py` | `start(kind: JudgmentKind, subject: str, payload: BaseModel, rt: Runtime) -> PendingJudgment`、`collect(p: PendingJudgment) -> JudgmentFinished \| None`。S1で入出力ファイルの`write_input`・`read_input`・`submit`・`read_result`を置いた |
| `capacity.py` | `next_capacity(prev: Capacity, window: QcdWindow) -> Capacity` |
| `reports.py` | `build_report(state: LoopState, events: Sequence[Event], now: float, kind: str) -> Report` |
| `runner.py` | `run() -> int`。ロック、周期、作用の実行、自分の起動し直し |
| `cli.py` | `run`、`status`、操作の要求（`lane`、`selection`、`capacity-cap`、`set-priority`）、`abort`、`abort-cancel`、`decision-submit` |

`Transition`は`(state: LoopState, effects: tuple[Effect, ...])`である。
作用の集合と冪等性は[状態機械と画面](design-process-loop-headless-machine.md)の「作用」にある。
