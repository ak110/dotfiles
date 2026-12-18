# 委譲の継続と復旧のモデル階層目安

代替起動やエンジン間の比較でモデル階層と得手不得手を見積もるための目安を示す（代替起動の可否や候補順位自体は`agent-toolkit:delegate/SKILL.md`「工程別モデル設定」が定める）。

## 代替時の組合せの目安

| レベル | `codex` | `claude` |
| --- | --- | --- |
| 上位 | `gpt-6-sol/medium` | `opus/medium` |
| 中位 | `sol/medium` | 用途に応じて`opus/medium`または`sonnet/medium` |
| 軽量 | `gpt-6-luna/medium` | `haiku/medium` |
