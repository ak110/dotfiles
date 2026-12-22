# 利用枠を定期点検する担当の起動と受領

`agents_server`が定期起動する2役の入力と返却形式を示す。
配分の判断は`agent-toolkit:delegate/SKILL.md`「利用枠の配分」に従う。

## 期間配分の見直しの契約

```text
起動対象: allocation-review.subagent.md
```

### 入力

<!-- input-contract:allocation-review:start -->
<!-- 生成元: skills/delegate/roles/allocation-review.subagent.mdの入力と継続の宣言。手動編集しない。 -->
入力の定義はこの起動契約とagents_serverの`start`の検査が所有する。
役割固有の入力（`extra_params`）はこの契約の入力一覧で完結する。
委譲元のコンテキスト圧迫を防ぐため起動の準備で`<役割名>.subagent.md`の本文は読まず、入力はこの一覧で決め、形式の確認は`start`に任せる。
通常起動では`agents_server.start`に役割文書の`subagent_md_path`と、以下の役割固有の入力をまとめた`extra_params`を渡す。
`mode`は省略する（明示する場合は`mode: task`。役割文書のfrontmatterの`mode:`はサーバーが起動の種類を選ぶ値で、これとは別）。
全体作業契約（`agent-toolkit:work-contract/SKILL.md`）がある場合のみ、その絶対パスを`extra_params`の外の`whole_contract_path`に渡す（省略可能）。

- 必須入力名: なし

- 定型の継続指示（`send_message`）:
  - この役割自身への定型の継続指示はない。
  - コンテキストの重複消費を防ぐため再依頼は変更差分だけを`prompt`で送り、初回の入力は再掲しない。

<!-- input-contract:allocation-review:end -->

<!-- return-contract:allocation-review:start -->
<!-- 生成元: skills/delegate/roles/allocation-review.subagent.md「出力」。手動編集しない。 -->
### 期間配分の見直し担当の返却契約

役割固有の結果は次の形式のみを返し、共通返却契約で求める行は同契約に従って返す（起動時に届いた「返却形式の受け渡し」。届いていない時だけ`agent-toolkit:delegate/references/subagent.md`を読む）。

```text
状態: completed
結果: <保存した判断の版、または所有を得なかったこと>
根拠: <保存か所有の応答で確認した内容>
```
<!-- return-contract:allocation-review:end -->

## リセット権確認の契約

```text
起動対象: allocation-reset-check.subagent.md
```

### リセット権確認の入力

<!-- input-contract:allocation-reset-check:start -->
<!-- 生成元: skills/delegate/roles/allocation-reset-check.subagent.mdの入力と継続の宣言。手動編集しない。 -->
入力の定義はこの起動契約とagents_serverの`start`の検査が所有する。
役割固有の入力（`extra_params`）はこの契約の入力一覧で完結する。
委譲元のコンテキスト圧迫を防ぐため起動の準備で`<役割名>.subagent.md`の本文は読まず、入力はこの一覧で決め、形式の確認は`start`に任せる。
通常起動では`agents_server.start`に役割文書の`subagent_md_path`と、以下の役割固有の入力をまとめた`extra_params`を渡す。
`mode`は省略する（明示する場合は`mode: task`。役割文書のfrontmatterの`mode:`はサーバーが起動の種類を選ぶ値で、これとは別）。
全体作業契約（`agent-toolkit:work-contract/SKILL.md`）がある場合のみ、その絶対パスを`extra_params`の外の`whole_contract_path`に渡す（省略可能）。

- 必須入力名: なし

- 定型の継続指示（`send_message`）:
  - この役割自身への定型の継続指示はない。
  - コンテキストの重複消費を防ぐため再依頼は変更差分だけを`prompt`で送り、初回の入力は再掲しない。

<!-- input-contract:allocation-reset-check:end -->

<!-- return-contract:allocation-reset-check:start -->
<!-- 生成元: skills/delegate/roles/allocation-reset-check.subagent.md「出力」。手動編集しない。 -->
### リセット権の判断の確認担当の返却契約

役割固有の結果は次の形式のみを返し、共通返却契約で求める行は同契約に従って返す（起動時に届いた「返却形式の受け渡し」。届いていない時だけ`agent-toolkit:delegate/references/subagent.md`を読む）。

```text
状態: completed
結果: <保ったか訂正したかと保存した判断の版、所有を得なかったこと、判断が無かったこと、または保存を拒否されたこと>
根拠: <照らした観測と前提、保存か所有の応答で確認した内容>
```
<!-- return-contract:allocation-reset-check:end -->
