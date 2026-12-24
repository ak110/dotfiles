import dataclasses


@dataclasses.dataclass(frozen=True)
class Decision:
    block: str | None = None
    shell_context_in_block: bool = False
    context: str | None = None
    notices: tuple[str, ...] = ()
    allow: bool = False
    ask: str | None = None
    updated_input: dict | None = None
