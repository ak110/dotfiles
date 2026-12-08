# process-loopの設計コンセプト

[設計コンセプト集](concepts.md)

本節の条文は、process-loopを改修する担当が`.claude/skills/agent-toolkit-edit/SKILL.md`の作業表から読み、改修の前に照らす。

## 常駐するオーケストレーターの目的関数

- 常駐のオーケストレーターの判断の基準は、情報の目的関数（有益な入力と新しい知見を増やし、無益になった情報と参照されない情報を減らす）と、ユーザーの資源の制約（毎日割ける時間、毎月の費用、計算資源）である（2026年12月6日、ユーザーが外部の投稿を引いて採用）。
- ユーザーの役割と品質・費用の優先は`agent-toolkit:atk-mode`の原則（生成元`agent-basics/skills/quality-principles/SKILL.md`）に従う。
