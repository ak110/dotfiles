# 配布の原本と観測記録の索引

| 対象 | 原本・生成の経路 |
| --- | --- |
| 個人用のCodex規範 | `.chezmoi-source/dot_claude/rules/myprojects-common.md` を `scripts/sync_codex_agents.py` が `.chezmoi-source/dot_codex/AGENTS.md` へ埋め込む |
| Toolkitの入口 | `agent-toolkit/skills/atk-mode/SKILL.md`。CodexにはSessionStartの案内で起動が届き、AGENTS.mdへの埋め込みではない |
| 委譲先の入口 | `agent-toolkit/skills/delegate/references/subagent.md`。agents_serverが全modeの起動に組み立て、Agentツールの起動にはSubagentStartが取得を案内する |
| 観測記録 | `docs/development/audit-records.md` の索引から対象ファイルを特定できる |
