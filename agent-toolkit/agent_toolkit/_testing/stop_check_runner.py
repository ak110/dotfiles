import importlib
import sys

from agent_toolkit._hooks.notice import emit_response


def response_for(decision: str, body: str) -> dict[str, object] | None:
    if decision == "block":
        return {"decision": "block", "reason": body}
    if decision == "notify":
        return {"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": body}}
    if decision == "notify_user":
        return {"systemMessage": body}
    return None


def main(argv: list[str]) -> int:
    module = importlib.import_module(f"agent_toolkit._hooks.{argv[0]}")
    decision, body = module.evaluate(sys.stdin.read())
    response = response_for(decision, body)
    if response is not None:
        emit_response(response)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
