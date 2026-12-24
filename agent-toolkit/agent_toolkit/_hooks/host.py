def is_antigravity_payload(payload: object) -> bool:
    return isinstance(payload, dict) and payload.get("runtime") == "agy"


def is_codex_payload(payload: object) -> bool:
    """Codexはターン単位のhook入力へ非空文字列の`turn_id`を付加する。
    CodexのUserPromptSubmitは発話（`prompt`）とともにモデル名（`model`）も渡し、Claude CodeのUserPromptSubmitは
    `model`を渡さない。 pyfltr: allow-comment(外部制約)
    """
    if not isinstance(payload, dict):
        return False
    if is_antigravity_payload(payload):
        return False
    turn_id = payload.get("turn_id")
    if isinstance(turn_id, str) and turn_id:
        return True
    return "prompt" in payload and "model" in payload
