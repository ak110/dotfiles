# hookの発火・通知の生成例

## 起動通知と発火の仕様

- `SessionStart`は`agents_server`の委譲先でも発火し、`SubagentStart`は`Agent`ツールのサブエージェントの起動時だけ発火する。
- `agent-toolkit/agent_toolkit/_hooks/rules_context.py`は、`SessionStart`で委譲先を判別してメイン向けの案内を除く。
  `SubagentStart`では、委譲先の入口`agent-toolkit/skills/delegate/references/subagent.md`を読む指示と`atk`の所在を足す。
  両通知の内容は上記の案内と警告に限る。
  委譲先の判別には環境変数`AGENT_TOOLKIT_DELEGATED_SESSION`と`AGENT_TOOLKIT_OWNER_SESSION`を使う。
- `Stop`と`SubagentStop`の判別は`agent-toolkit:host-claude-code/SKILL.md`「委譲先での発火」に従う。

## 通知本文の整形例

```python
from agent_toolkit._hooks.notice import formatter

_llm_notice = formatter("myplugin/myhook")
```
