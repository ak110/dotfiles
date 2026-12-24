import json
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


def split_joined_line(line: bytes) -> tuple[int, dict[str, typing.Any]] | None:
    """Claude Codeのセッション記録で、書き込みの途中で途切れた断片に完全な記録が連結された行を観測した。
    行の途中の`{"`から行末までが単独でJSONのobjectとして成立し、`type`キーを持つ最も早い位置を境界とし、境界のバイト
    位置と後半の記録を返す。
    `type`を要件にするのは、途切れた文字列の中のJSONらしい文字列を記録と誤認しないためである。
    行全体の構文エラーが行末で起きる行は、末尾が欠けただけの1記録と、断片が`:`や`[`の直後で途切れて次の記録が続いた連
    結行の両方でありうる。
    前者では入れ子の`type`付きobject（content blockなど）が行末まで成立するため、この形では後半が記録の最上位にだけ現
    れる`sessionId`も持つ場合に限り連結とする。 pyfltr: allow-comment(外部制約)
    """

    text = line.decode("utf-8", "surrogateescape")
    content_end = len(text.rstrip(_JSON_WHITESPACE))
    try:
        json.loads(text)
    except json.JSONDecodeError as e:
        required_keys = ("type", "sessionId") if e.pos >= content_end else ("type",)
    except RecursionError:
        return None
    else:
        return None
    budget = _SCAN_BUDGET_FACTOR * len(text)
    start = text.find('{"', 1)
    while start >= 0:
        try:
            tail, end = _DECODER.raw_decode(text, start)
        except json.JSONDecodeError as e:
            tail, end = None, e.pos
        except RecursionError:
            tail, end = None, len(text)
        budget -= end - start
        if budget < 0:
            return None
        if isinstance(tail, dict) and end >= content_end and all(key in tail for key in required_keys):
            byte_start = len(text[:start].encode("utf-8", "surrogateescape"))
            if _is_json(line[byte_start:]):
                return None if _is_json(line[:byte_start]) else (byte_start, tail)
        start = text.find('{"', start + 1)
    return None


_DECODER = json.JSONDecoder()

_SCAN_BUDGET_FACTOR = 64
_JSON_WHITESPACE = " \t\n\r"


def _is_json(data: bytes) -> bool:
    try:
        json.loads(data)
    except ValueError, RecursionError:
        return False
    return True
