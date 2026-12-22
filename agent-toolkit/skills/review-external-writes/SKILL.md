---
name: review-external-writes
user-invocable: false
description: >
  第三者が読む文面を外部へ投稿する前と、ユーザーへ提出用に渡す前に、独立したレビューを受ける時に使う。
---

# 外部サービスへの投稿前レビュー

## 目的

PR・MR・Issue・Release・外部チャット等の第三者が読む文面について、事実誤認・説明不足・内部識別子や秘匿値の漏洩を起草者と独立したレビューで防ぐ（投稿自体の認可は`agent-toolkit:confirm-with-user`で別途確認する）。

## 主な手順

```text
起動対象: external-write-review.subagent.md
```

<!-- input-contract:external-write-review:start -->
<!-- 生成元: skills/delegate/roles/external-write-review.subagent.mdの入力と継続の宣言。手動編集しない。 -->
入力の定義はこの起動契約とagents_serverの`start`の検査が所有する。
役割固有の入力（`extra_params`）はこの契約の入力一覧で完結する。
委譲元のコンテキスト圧迫を防ぐため起動の準備で`<役割名>.subagent.md`の本文は読まず、入力はこの一覧で決め、形式の確認は`start`に任せる。

- 必須入力名: `文面ファイル`、`投稿先と目的`、`根拠の所在`

- 定型の継続指示（`send_message`）:
  - この役割自身への定型の継続指示はない。
  - コンテキストの重複消費を防ぐため再依頼は変更差分だけを`prompt`で送り、初回の入力は再掲しない。

<!-- input-contract:external-write-review:end -->

1. 対象の日本語本文は`agent-toolkit:delegate/SKILL.md`「日本語の起草と書き直し」に従って起草・改稿し、タイトル込みの確定文面をUTF-8ファイルへ保存する。
2. `agents_server.start`（`subagent_md_path: "external-write-review"`）へ`文面ファイル`・`投稿先と目的`・`根拠の所在`を渡して起動し、指摘を反映してから認可範囲内で投稿する（事実主張が変わった場合は再レビュー要否を照会する）。

<!-- return-contract:external-write-review:start -->
<!-- 生成元: skills/delegate/roles/external-write-review.subagent.md「出力」。手動編集しない。 -->
### 投稿前レビューの返却契約

次の固定形式のみを返す。
根拠を読み取れなかった主張と根拠との対応を確かめられなかった主張は、`未解決の指摘数`に算入し、観点2の指摘として範囲を明記する。

```text
状態: completed
未解決の指摘数: <0以上の整数>
<指摘ごとの該当行、観点の番号、問題点、修正案。0件なら3観点それぞれの「指摘なし」>
```

起動時に届いた「返却形式の受け渡し」に従う（届いていない時だけ`agent-toolkit:delegate/references/subagent.md`を読む）。
評価前提喪失の見逃しを防ぐため要否の照会へは次の4行のみを返し、指摘0件を要否の代わりにしない。

```text
再レビュー: 要|不要
対象: <対象となる主張>
根拠: <照合した文面と根拠の所在>
理由: <前回の評価前提が保たれるかと、その理由>
```
<!-- return-contract:external-write-review:end -->
