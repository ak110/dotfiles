# process-loopの設計コンセプト

[設計コンセプト集](concepts.md)

本節は、process-loopでユーザーが決めた目的と制約を持つ。
process-loopを改修する担当は`.claude/skills/agent-toolkit-edit/SKILL.md`の作業表から読み、判断とコードの分担は[LLMのオーケストレーターへの作り直し](design-process-loop-llm-orchestrator.md#判断とコードの分担)に従う。

## 常駐するオーケストレーターの目的関数

- 常駐のオーケストレーターの判断の基準は、情報の目的関数（有益な入力と新しい知見を増やし、無益になった情報と参照されない情報を減らす）と、ユーザーの資源の制約（毎日割ける時間、毎月の費用、計算資源）である（2026年12月6日、ユーザーが外部の投稿を引いて採用）。
  定義は`agent-toolkit:process-loop`スキルの「目的関数」節の1か所に置き、本書は写さない。
- ユーザーの役割と品質・費用の優先は`agent-toolkit:atk-mode`の原則（生成元`agent-basics/skills/quality-principles/SKILL.md`）に従う。
- 解除まで続けるユーザーの指示はオーケストレーターの交代で失わせない（2026年12月8日のユーザー是正「その場で対処しただけだといずれ再発するでしょ」）。
