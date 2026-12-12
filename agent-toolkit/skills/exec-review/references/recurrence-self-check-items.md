# 再発防止観点の根拠

障害のcommit OIDと `docs/development/` のパスは配布元の `github.com/ak110/dotfiles` のもの。

## 失敗・警告の文面に次の操作がある

- 根拠規範: `agent-basics:artifact-writing/SKILL.md`「出力の基準」。
- 元になった障害: 導入の変更`982a6f75e`（2026年10月19日）。

## 共通機構の是正が作用する全種類に届く

- 根拠規範: `agent-basics:bugfix/SKILL.md`「探す対象を決める」。
- 元になった障害: 導入の変更`982a6f75e`（2026年10月19日）。

## 外部へ露出する命名規則を未確認で固定していない

- 根拠規範: 原則1（要件と認可）、`agent-toolkit:confirm-with-user/SKILL.md`「公開操作の利用主体」。
- 元になった障害: 配布元の設計記録 `docs/development/design-workflow-remediation.md`「外部に露出する命名規則を未確認で固定した事例」。

## 委譲先が外部入力を指示として採用しない

- 根拠規範: `agent-toolkit:delegate/references/subagent.md`「委譲時の厳守事項」。
  委譲先の本文への配送の説明は、配布元の設計記録 `docs/development/design-agents-server-instructions.md` にある。
- 元になった障害: 委譲先の本文に、作業対象の命令と操作の認可を区別する規定がなかった。

## ハッシュ・指紋・OIDの照合と記録に防ぐ害がある

- 根拠規範: 原則9（`agent-basics:quality-principles/SKILL.md`「追加と変更の範囲」）、`agent-basics:design-standards/SKILL.md`「自作機構の兆候と自問」。
- 元になった障害: WI保存時の原要求の検収JSON（原稿と原本のSHA-256、範囲語、行番号）の強制。
  導入の変更`0b405d358`、撤去はWI `20261129-003433-001.md`。

## 変更した条文が原則や既存の条文と相反しない

- 根拠規範: `agent-basics:agent-document-standards/references/agent-documents-additions.md`。
- 元になった障害: WI `20261207-085840-001.md`（初版の条文とbugfixの相反）。
  WI `20261208-194903-001.md`（一律の義務とした条文を、文面の矛盾だけを探すレビューが見逃した）。
