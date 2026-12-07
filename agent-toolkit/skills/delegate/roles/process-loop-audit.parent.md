# process-loopの監査役の起動と受領

```text
起動対象: process-loop-audit.subagent.md
```

監査役は、process-loopのオーケストレーターの直近の運転を独立した会話から点検し、放置や方針からの逸脱を伝言・AWI・UWIにする。
起動と受領はスーパーバイザー（`agent_toolkit/_atk/loop/supervisor.py`）がコードで行い、オーケストレーターは起動・停止・回収しない。
設計は`docs/development/design-process-loop-llm-orchestrator.md`「監査役」にある。

## 起動

スーパーバイザーは、前回の監査の起動から1時間が過ぎ、その間にオーケストレーターを起こしていた時に、`subagent_md_path`へ`process-loop-audit`を渡して起動する。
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

```text
状態: completed
点検した範囲: <前回の監査の時刻から今までなど、読んだ記録の期間>
オーケストレーターへの伝言:
- <事項、所在、求める処置。前回からの持ち越しはそう明記する>
判断の誤り: <事象、原因、過去の発生、選んだ再発防止（AWIのファイル名）。無ければ「なし」>
保存したWI: <ファイル名と1行の要旨。無ければ「なし」>
前回の指摘の処置: <指摘ごとに処置済み・理由付きの見送り・未処置。前回が無ければ「なし」>
数えた値: <レーンの残り、worktree、状態ディレクトリの古い記録、交代の回数など、次の監査が比べる値と時刻>
点検できなかった範囲: <読めなかった記録と理由。無ければ「なし」>
```
<!-- return-contract:process-loop-audit:end -->
