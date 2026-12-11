# process-loopの監査役の起動と受領

```text
起動対象: process-loop-audit.subagent.md
```

監査役は、process-loopのオーケストレーターの直近の運転を独立した会話から点検し、遅れ・放置・方針からの逸脱を伝言・AWI・UWIにして処理を進めさせる。
起動と受領はスーパーバイザー（`agent_toolkit/_atk/loop/supervisor.py`）がコードで行い、オーケストレーターは起動・停止・回収しない。
設計は`docs/development/design-process-loop-llm-orchestrator.md`「監査役」にある。

## 起動

スーパーバイザー（`supervisor_audit.py`の`Audits`）は次の全てを満たす時に起動する。

- 前回の監査の起動（初回は最初のオーケストレーターの起動）から1時間が過ぎた。
- 現在のオーケストレーターがあり、利用上限の解除待ちと起動の待ちのどちらでもない。
- その間に`last_wake_at`が進んだ（伝言の配送か後任の起動）か、届けるべき項目（伝言の無い監査結果を除く）か単独で起こす期限を過ぎた定期の仕事（`periodic.due_jobs`）が残っている。

どれかを満たさなければ省く。
起動では`subagent_md_path`へ`process-loop-audit`を渡す。
同時には1つだけ起動し、turnの終了か1時間の打ち切りで会話を破棄する。

## 入力

<!-- input-contract:process-loop-audit:start -->
<!-- 生成元: skills/delegate/roles/process-loop-audit.subagent.mdの入力と継続の宣言。手動編集しない。 -->
入力の定義はこの起動契約とagents_serverの`start`の検査が所有する。
役割固有の入力（`extra_params`）はこの契約の入力一覧で完結する。
起動の準備で`<役割名>.subagent.md`の本文は読まず、入力はこの一覧で決め、形式の確認は`start`に任せる。
通常起動の前に`agent-toolkit:work-contract/SKILL.md`に従う全体作業契約を用意する。
`agents_server.start`に役割文書の`subagent_md_path`と、以下の役割固有の入力をまとめた`extra_params`を渡す。
`mode`は省略する（明示する場合は`mode: task`。役割文書のfrontmatterの`mode:`はサーバーが起動の種類を選ぶ値で、これとは別）。
全体作業契約の絶対パスは`extra_params`の外の`whole_contract_path`に渡す。

- 必須入力名: `スーパーバイザーの記録`、`前回の監査結果`

- 定型の継続指示（`send_message`）:
  - この役割自身への定型の継続指示はない。
  - 再依頼は`prompt`で送り、初回の入力を再掲しない。

- `スーパーバイザーの記録`: スーパーバイザーの状態ディレクトリ（`<atkの状態ディレクトリ>/process-loop/supervisor/`）の絶対パス。
- `前回の監査結果`: 前回の監査役の返却を写したファイルの絶対パスか`なし`。

<!-- input-contract:process-loop-audit:end -->

## 受領

スーパーバイザーは返却を`audit/last.md`へ上書きで残し、次の監査役の`前回の監査結果`に渡す。
返却の本文は`audit-<連番>`の項目として次の起こしでオーケストレーターへ渡す。
返却が`オーケストレーターへの伝言: なし`の行を持てば、それだけでは起こさず、他の契機の起こしに添える。
オーケストレーターは伝言の各項目を処置するか、処置しない理由をturnの出力に残す。
結果はオーケストレーターの会話の記録に残り、`atk serve`のprocess-loop画面の会話の表示に色分けして出る。
ユーザーへの通知は送らない。

<!-- return-contract:process-loop-audit:start -->
<!-- 生成元: skills/delegate/roles/process-loop-audit.subagent.md「出力」。手動編集しない。 -->
## 監査役の返却契約

次の形式のみを返す。
`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。
伝言が無い時は、伝言の欄を`オーケストレーターへの伝言: なし`の1行にし、他の欄は伝言がある時と同じく全て書く。
この行がある返却は、それだけではオーケストレーターを起こさず、次の起こしに添えて渡される。
処理量が目標に届かないか停滞している時は、今すぐ動かす伝言か原因を除くAWIの少なくとも一方を出し、`オーケストレーターへの伝言: なし`や次回の確認で終えない。

```text
状態: completed
点検した範囲: <前回の監査の時刻から今までなど、読んだ記録の期間>
オーケストレーターへの伝言:
- <事項、所在、求める処置。前回からの持ち越しはそう明記する>
処理量と前進: <直近3時間の採用件数（マージ用AWIを除く）と目標の比較、最も長く滞留するレーンと経過時間、起こしの途絶の有無（判定に使ったsnapshotの観測時刻`.at`、`oldest_pending_age_seconds`と`last_wake_at`の値、`overdue_periodic`の仕事名・経過秒・配送済み未実施の別、`periodic_in_flight`、または未確認の理由）、集計した工程ごとの内訳と律速>
判断の反証: <オーケストレーターの主な判断・待ち・止める仕掛けごとに、外す・迂回する・まとめて1回にする案と比べた結果（採った案、退けた案と理由）>
判断の誤り: <事象、原因、過去の発生、選んだ再発防止（AWIのファイル名）。無ければ「なし」>
保存したWI: <ファイル名と1行の要旨。無ければ「なし」>
前回の指摘の処置: <指摘ごとに処置済み・理由付きの見送り・未処置。前回が無ければ「なし」>
数えた値: <レーンの残り、worktree、状態ディレクトリの古い記録、交代の回数など、次の監査が比べる値と時刻>
点検できなかった範囲: <読めなかった記録と理由。無ければ「なし」>
```
<!-- return-contract:process-loop-audit:end -->
