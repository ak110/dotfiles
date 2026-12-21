# process-loopの監査役の起動と受領

```text
起動対象: process-loop-audit.subagent.md
```

スーパーバイザーが1時間ごとに独立したセッションで起動し、`process-loop`の滞留・放置・過剰停止を点検させる契約を示す。
全候補の利用枠が尽きて新規着手できず、判断を伴わない定期の配送（`queue`や`report`など）だけがあれば2時間に延ばす。
初回や交代の起動、公開、ユーザーの伝言、`operations`など判断を伴う配送があれば延ばさない。
未配送が残る場合、枠が不明な場合や尽きる見込みだけの場合も延ばさない。

## 入力

<!-- input-contract:process-loop-audit:start -->
<!-- 生成元: skills/delegate/roles/process-loop-audit.subagent.mdの入力と継続の宣言。手動編集しない。 -->
入力の定義はこの起動契約とagents_serverの`start`の検査が所有する。
役割固有の入力（`extra_params`）はこの契約の入力一覧で完結する。
委譲元のコンテキスト圧迫を防ぐため起動の準備で`<役割名>.subagent.md`の本文は読まず、入力はこの一覧で決め、形式の確認は`start`に任せる。
通常起動では`agents_server.start`に役割文書の`subagent_md_path`と、以下の役割固有の入力をまとめた`extra_params`を渡す。
`mode`は省略する（明示する場合は`mode: task`。役割文書のfrontmatterの`mode:`はサーバーが起動の種類を選ぶ値で、これとは別）。
全体作業契約（`agent-toolkit:work-contract/SKILL.md`）がある場合のみ、その絶対パスを`extra_params`の外の`whole_contract_path`に渡す（省略可能）。

- 必須入力名: `スーパーバイザーの記録`、`前回の監査結果`

- 定型の継続指示（`send_message`）:
  - この役割自身への定型の継続指示はない。
  - コンテキストの重複消費を防ぐため再依頼は変更差分だけを`prompt`で送り、初回の入力は再掲しない。

- `スーパーバイザーの記録`: `<atkの状態ディレクトリ>/process-loop/supervisor/`の絶対パス。
- `前回の監査結果`: 前回監査返却ファイルの絶対パスか`なし`。

<!-- input-contract:process-loop-audit:end -->

## 起動

`agents_server`の`start`で`subagent_md_path`に`process-loop-audit`を指定して起動する。
スーパーバイザーが自動起動・回収して`audit/last.md`へ保存し、`【重要】`付きの伝言は即時起床、通常伝言は最長10分まとめてオーケストレーターへ届ける（オーケストレーター自身は監査役を起動・停止しない）。

<!-- return-contract:process-loop-audit:start -->
<!-- 生成元: skills/delegate/roles/process-loop-audit.subagent.md「出力」。手動編集しない。 -->
## 監査役の返却契約

次の形式のみを返す。
`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。
伝言がないときは、伝言の欄を`オーケストレーターへの伝言: なし`の1行にし、他の欄は伝言がある時と同じくすべて書く。
処理量が目標に届かないか停滞しているときは、今すぐ動かす伝言か原因を除くAWIの少なくとも一方を出し、`オーケストレーターへの伝言: なし`や次回の確認で終えない。

```text
状態: completed
点検した範囲: <前回の監査の時刻から今までなど、読んだ記録の期間>
オーケストレーターへの伝言:
- <10分待つと枠・成果・時間を失う項目だけ`【重要】`。事項、所在、求める処置。前回からの持ち越しはそう明記する>
処理量と前進: <直近3時間の採用件数（マージ用AWIを除く）・積み残し・判定、最も長く滞留するレーンと経過時間、起こしの観測（snapshotの観測時刻`.at`。通常の積残は「途絶の疑いあり」「疑いなし」「未確認（理由）」のどれかと`oldest_pending_age_seconds`・`last_wake_at`の値、定期は`overdue_periodic`の仕事名・経過秒・配送済み未実施の別と`periodic_in_flight`か、未確認（理由）を分けて書く）、集計した工程ごとの内訳と律速>
判断の反証: <オーケストレーターの主な判断・待ち・止める仕掛けごとに、外す・迂回する・まとめて1回にする案と比べた結果（採った案、退けた案と理由）>
判断の誤り: <事象、原因、過去の発生、選んだ再発防止（AWIのファイル名）。無ければ「なし」>
保存したWI: <ファイル名と1行の要旨。無ければ「なし」>
前回の指摘の処置: <指摘ごとに処置済み・理由付きの見送り・未処置。前回が無ければ「なし」>
数えた値: <レーンの残り、worktree、状態ディレクトリの古い記録、交代の回数など、次の監査が比べる値と時刻>
点検できなかった範囲: <読めなかった記録と理由。無ければ「なし」>
```
<!-- return-contract:process-loop-audit:end -->
