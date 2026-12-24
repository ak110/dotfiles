from __future__ import annotations

lazy from agent_toolkit._hooks import rules_context


def main(payload_text: str) -> int:
    return rules_context.main(payload_text, host="codex")
