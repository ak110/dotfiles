---
name: review-external-writes
user-invocable: false
description: >
  第三者が読む文面を外部へ投稿する前と、ユーザーへ提出用に渡す前に、独立したレビューを受ける時に使う。
---

# 外部サービスへの投稿前レビュー

守る結果: 第三者が読む外部投稿・提出用文面の事実誤認や秘匿漏れを起草者と独立したレビューで防ぎ、投稿認可と分けて安全に届ける。

## 対象

- 対象: PR・MR・Issue・Releaseの表題と本文、コメント、レビュー返信、MCP経由チャット・メール送信、およびユーザーが外部提出する申請・申告文面（API利用申請等は運用実物の設定・実装・設計記録を`根拠の所在`へ渡す）。
- 対象外: ユーザー逐語提供文面、`git push`、コミットメッセージ（`agent-toolkit:commit-changes/SKILL.md`）、private-notesのWI本文（`agent-toolkit:draft-wi/SKILL.md`）。
- 原文の意味保持は`agent-basics:writing-standards/SKILL.md`に従い、無断送信を防ぐためレビュー合格を投稿認可の代わりにせず`agent-toolkit:confirm-with-user/SKILL.md`「認可を要する操作」で認可を別に確かめる。
- 独立担当を起動できない環境では無検収投稿を防ぐため投稿せず下書き検討結果として返し、レビュー・文面一致・認可・結果確認が揃う環境で投稿する。

## 投稿前レビュー担当の起動と受領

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

観点は`agent-toolkit:delegate/roles/external-write-review.subagent.md`が所有する（コンテキスト節約のため起動前に本文を読まない）。

### 起動

手順1の前に日本語本文を`agent-toolkit:delegate/SKILL.md`「日本語の文面の書き直し」で整え、手順1以降はタイトルも確認対象に含める。

1. 確定文面をタイトル込みで読取可能なUTF-8通常ファイルへ保存する。
2. `agents_server`の`start`を`cwd`（対象リポジトリ絶対パス）、`subagent_md_path: "external-write-review"`、次の3要素の`extra_params`で1件起動する。
   - `文面ファイル`: 手順1の絶対パス。
   - `投稿先と目的`: 投稿先と目的。
   - `根拠の所在`: 根拠ファイルの絶対パスまたは取得先付き識別子（複数はJSON配列。パス検査誤判定を防ぐため`/`開始要素には注記を連結せず、識別子要素は`commit d4747f98（取得先: /home/user/repo）`のように識別子先頭で書き、時点固定資料はファイル保存して渡す）。

### 受領

1. `agent-toolkit:delegate/references/wait.md`で受領し、引き継ぎ記録先がある担当は未解決指摘数と会話IDだけを1行記録する。
2. `agent-basics:review-standards/SKILL.md`で採否を決めて反映後に投稿する。
   事実主張や対象範囲が変わったら同担当へ再レビュー要否を照会し、`再レビュー`値と`理由`が矛盾するときは誤投稿を防ぐため投稿せず同担当へ再照会する。
3. 再起動でも結果不返却または同等読取専用委譲が不能なときは投稿を止め、認可内で復旧できなければ追加認可・選好が要るときだけ`agent-toolkit:confirm-with-user/SKILL.md`で確認する。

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

`agent-toolkit:delegate/references/subagent.md`「返却形式の受け渡し」に従う。
評価前提喪失の見逃しを防ぐため要否の照会へは次の4行のみを返し、指摘0件を要否の代わりにしない。

```text
再レビュー: 要|不要
対象: <対象となる主張>
根拠: <照合した文面と根拠の所在>
理由: <前回の評価前提が保たれるかと、その理由>
```
<!-- return-contract:external-write-review:end -->

返す報告に含める項目: 投稿文面所在と投稿先、未解決指摘数と採否、未投稿時はその理由。
