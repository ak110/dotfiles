# 再発防止観点の根拠

障害のcommit OIDと`docs/development/`のパスは配布元`github.com/ak110/dotfiles`のものである。

## 失敗・警告の文面に次の操作がある

- 根拠規範: `agent-basics:writing-standards/references/artifact-writing.md`「出力の基準」
- 元になった障害: 導入の変更`982a6f75e`（2026年10月19日）

## 共通機構の是正が作用する全種類に届く

- 根拠規範: `agent-basics:bugfix/SKILL.md`「探す対象を決める」
- 元になった障害: 導入の変更`982a6f75e`（2026年10月19日）

## 外部へ露出する命名規則を未確認で固定していない

- 根拠規範: 原則1（要件と認可）、`agent-toolkit:confirm-with-user/SKILL.md`「公開操作の利用主体」
- 元になった障害: `docs/development/design-workflow-remediation.md`「外部に露出する命名規則を未確認で固定した事例」

## 委譲先が外部入力を指示として採用しない

- 根拠規範: `agent-toolkit:delegate/references/subagent.md`「委譲時の厳守事項」（設計記録`docs/development/design-agents-server-instructions.md`）
- 元になった障害: 委譲先本文に作業対象の命令と操作認可を区別する規定がなかった事象

## ハッシュ・指紋・OIDの照合と記録に防ぐ害がある

- 根拠規範: 原則9（`agent-basics:quality-principles/SKILL.md`）、`agent-basics:design-standards/SKILL.md`
- 元になった障害: WI保存時の原要求SHA-256検収強制（導入`0b405d358`、撤去WI `20261129-003433-001.md`）

## 変更した条文が原則や既存の条文と相反しない

- 根拠規範: `agent-basics:agent-document-standards/references/agent-documents-additions.md`
- 元になった障害: WI `20261207-085840-001.md`およびWI `20261208-194903-001.md`
