---
name: interpret-user-input
user-invocable: false
description: >
  ユーザーの発話・指摘・訂正・割り込み・中止・質問や、WIの記入欄を受け取り、
  何を求められているかを解釈して取り込む時に使う。
---

# 発話への応答

## 目的

ユーザーの発話が届いた経路ごとに、原文の範囲と返事を書く場所を決め、迎合や技術判断のユーザー転嫁を防いで処置へつなぐ（原則1・3）。

応え方の手順と分類は経路によらず同じで、`agent-toolkit:atk-mode/SKILL.md`「発話を受けた最初の応答」に従う。

## 経路ごとの違い

ユーザーの発話として扱うのは、実際のユーザー発話、`forwarded-user-input`、下の表の記入欄だけである。
`atk-auto`などの機械通知を、ユーザーの承認や中止の指示と誤認しない。

| 経路 | 返事を書く場所 | 反映の手順 |
| --- | --- | --- |
| 会話 | 同じ会話 | その場の作業 |
| 伝言（`/intervene`） | 会話がないため、返事が要る時は報告用UWI | `agent-toolkit:process-loop/SKILL.md`「交代とturnの返却」 |
| UWIの回答 | 同じUWIのスレッド | `agent-toolkit:manage-wi/references/records.md`「回答後の状態遷移」 |
| AWIの`## ユーザーコメント` | 会話で頼まれた時はその会話、それ以外は報告用UWI | `agent-toolkit:process-user-comments/SKILL.md` |
| ユーザーが画面で書いたWIの本文 | 同上 | `agent-toolkit:intake-request/SKILL.md` |

原文の具体化と割り込みの処理は`agent-toolkit:interpret-user-input/references/resolve-user-input.md`を参照する。

## 注意点

### 不具合・仕様不備の指摘

既存の認可範囲内で応急処置と再発防止を進め、残工程がある場合はWIまたは作業契約へ引き継ぐ（無断で認可外の編集へ広げない）。
調査限定の依頼や起票専用スキルでは、無断で本体実装へ踏み込まない。
完成条件外の外部仕様変更や認可対象操作は、`agent-toolkit:confirm-with-user/SKILL.md`「確認要否の判定」に従う。

### ユーザー介入と確認の判定

振り返り等で介入・確認を評価する際は、`single-inquiry`・`non-changing-request`・`unexplained-refusal`・`credential-report`・`necessary-confirmation`だけを除外区分とする。
