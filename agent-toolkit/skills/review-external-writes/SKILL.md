---
name: review-external-writes
user-invocable: false
description: >
  第三者が読む文面を外部へ投稿する前と、ユーザーへ提出用に渡す前に、投稿前レビューを受ける時に使う。
---

# 外部サービスへの投稿前レビュー

## 目的

PR・MR・Issue・Release・外部チャット等の第三者が読む文面について、事実誤認・説明不足・内部識別子や秘匿値の漏洩を別の担当の`投稿前レビュー`で防ぐ（投稿自体の認可は`agent-toolkit:confirm-with-user`で別途確認する）。

## 主な手順

```text
起動対象: external-write-review.subagent.md
```

<!-- input-contract:external-write-review:start -->
<!-- 生成元: skills/delegate/roles/external-write-review.subagent.mdの入力と継続の宣言。手動編集しない。 -->
- 必須入力名: `文面ファイル`、`投稿先と目的`、`根拠の所在`

- 定型の継続指示（`atk agents send-message`）:
  - この役割自身への定型の継続指示はない。

<!-- input-contract:external-write-review:end -->

### 起動と投稿

1. 対象の日本語本文は`agent-toolkit:delegate/SKILL.md`「日本語の起草と書き直し」に従って起草・改稿し、タイトル込みの確定文面をUTF-8ファイルへ保存する。
2. `atk agents start --role external-write-review`へ`文面ファイル`・`投稿先と目的`（想定する読み手を含める）・`根拠の所在`を渡して起動し、指摘を反映してから認可範囲内で投稿する。
   事実の主張が変わった時は、変えた主張と根拠を同じ担当へ`atk agents send-message`で送り、`再レビュー`の要否を尋ねる。
