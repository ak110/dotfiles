import typing


@typing.overload
def split_lines(text: str) -> list[str]: ...


@typing.overload
def split_lines(text: bytes) -> list[bytes]: ...


def split_lines(text: str | bytes) -> list[str] | list[bytes]:
    if not text:
        return []
    if isinstance(text, bytes):
        byte_lines = text.split(b"\n")
        if byte_lines[-1] == b"":
            byte_lines.pop()
        return [line.removesuffix(b"\r") for line in byte_lines]
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return [line.removesuffix("\r") for line in lines]
