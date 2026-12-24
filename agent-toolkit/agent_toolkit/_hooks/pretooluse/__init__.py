def main(payload_text: str) -> int:
    from agent_toolkit._hooks.pretooluse import dispatch  # noqa: PLC0415

    return dispatch.main(payload_text)


__all__ = ["main"]
