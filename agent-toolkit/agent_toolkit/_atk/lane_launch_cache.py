import io
import pathlib
import re

_SIGNATURE = b"Signature: 8a477f597d28d172789f06886806bc55"
RELATIVE_PATH = pathlib.Path("agent-toolkit", ".launch-uv-cache")
_MARKERS = {".lock": b"", ".gitignore": b"*", "sdists-v11/.git": b"", "sdists-v11/.gitignore": b""}
_HEX = re.compile("[0-9a-f]{16}")
_RECORD_LIMIT = 32_768
_ENVIRONMENT_KEYS = frozenset(
    {
        "implementation_name",
        "implementation_version",
        "os_name",
        "platform_machine",
        "platform_python_implementation",
        "platform_release",
        "platform_system",
        "platform_version",
        "python_full_version",
        "python_version",
        "sys_platform",
    }
)
_INTERPRETER_FIELDS = (dict, list, list, bool, str, str, str, str, str, list, list, str, list, bool, str, bool, bool)


def recognized(root: pathlib.Path) -> bool:
    return (
        not root.is_symlink()
        and not root.is_junction()
        and root.is_dir()
        and _marker(root / "CACHEDIR.TAG", _SIGNATURE)
        and _valid_children(root, root)
    )


def _valid_children(root: pathlib.Path, directory: pathlib.Path) -> bool:
    for child in directory.iterdir():
        if child.is_symlink() or child.is_junction():
            return False
        relative = child.relative_to(root)
        parts = relative.parts
        if child.is_dir():
            if not (
                parts in {("sdists-v11",), ("interpreter-v6",)}
                or (len(parts) == 2 and parts[0] == "interpreter-v6" and _HEX.fullmatch(parts[1]))
            ):
                return False
            if not _valid_children(root, child):
                return False
        elif relative.as_posix() == "CACHEDIR.TAG":
            if not _marker(child, _SIGNATURE):
                return False
        elif relative.as_posix() in _MARKERS:
            if not _marker(child, _MARKERS[relative.as_posix()]):
                return False
        elif not (
            len(parts) == 3
            and parts[0] == "interpreter-v6"
            and _HEX.fullmatch(parts[1])
            and child.suffix == ".msgpack"
            and _HEX.fullmatch(child.stem)
            and _interpreter_record(child)
        ):
            return False
    return True


def _marker(path: pathlib.Path, expected: bytes) -> bool:
    if path.is_symlink() or not path.is_file() or path.stat().st_size != len(expected):
        return False
    with path.open("rb") as source:
        return source.read(len(expected) + 1) == expected


def _interpreter_record(path: pathlib.Path) -> bool:
    if not path.is_file() or not 0 < path.stat().st_size <= _RECORD_LIMIT:
        return False
    with path.open("rb") as source:
        data = io.BytesIO(source.read(_RECORD_LIMIT + 1))
    if data.getbuffer().nbytes > _RECORD_LIMIT:
        return False
    try:
        record = _value(data)
    except ValueError, TypeError:
        return False
    if data.read(1) or not isinstance(record, list) or len(record) != 3:
        return False
    platform, interpreter, timestamps = record
    if (
        not isinstance(platform, list)
        or len(platform) != 3
        or not isinstance(interpreter, list)
        or len(interpreter) != 17
        or not isinstance(timestamps, dict)
        or not timestamps
    ):
        return False
    environment = interpreter[0]
    return (
        all(isinstance(field, expected) for field, expected in zip(interpreter, _INTERPRETER_FIELDS, strict=True))
        and isinstance(platform[0], list)
        and isinstance(platform[1], str)
        and isinstance(platform[2], list)
        and isinstance(environment, dict)
        and environment.keys() == _ENVIRONMENT_KEYS
        and all(isinstance(value, str) for value in environment.values())
        and environment["implementation_name"] == "cpython"
        and environment["python_version"] == "3.15"
        and all(isinstance(key, str) and (value is None or isinstance(value, list)) for key, value in timestamps.items())
    )


def _value(source: io.BytesIO, depth: int = 0) -> object:
    """既知の interpreter-v6 が出す MessagePack の型だけを読み、未知の型は保持する。 pyfltr: allow-comment"""
    if depth >= 12:
        raise ValueError("interpreter-v6の記録が深すぎる")
    tag = _read(source, 1)[0]
    if tag <= 0x7F:
        return tag
    if tag >= 0xE0:
        return tag - 0x100
    if 0xA0 <= tag < 0xC0:
        return _read(source, tag - 0xA0).decode()
    if 0xD9 <= tag <= 0xDB:
        length = int.from_bytes(_read(source, 2 ** (tag - 0xD9)))
        return _read(source, length).decode()
    if tag in {0xC0, 0xC2, 0xC3}:
        return {0xC0: None, 0xC2: False, 0xC3: True}[tag]
    if 0xCC <= tag <= 0xD3:
        return int.from_bytes(_read(source, 2 ** ((tag - 0xCC) % 4)), signed=tag >= 0xD0)
    if 0x80 <= tag < 0x90 or tag in {0xDE, 0xDF}:
        size = tag - 0x80 if tag < 0x90 else int.from_bytes(_read(source, 2 ** (tag - 0xDD)))
        values: dict[object, object] = {}
        for _ in range(size):
            key = _value(source, depth + 1)
            if not isinstance(key, str) or key in values:
                raise ValueError("interpreter-v6の辞書に未知のキーがある")
            values[key] = _value(source, depth + 1)
        return values
    if 0x90 <= tag < 0xA0 or tag in {0xDC, 0xDD}:
        size = tag - 0x90 if tag < 0xA0 else int.from_bytes(_read(source, 2 ** (tag - 0xDB)))
        return [_value(source, depth + 1) for _ in range(size)]
    raise ValueError("interpreter-v6の未確認の型")


def _read(source: io.BytesIO, count: int) -> bytes:
    if count > _RECORD_LIMIT:
        raise ValueError("interpreter-v6の値が大きすぎる")
    chunk = source.read(count)
    if len(chunk) != count:
        raise ValueError("interpreter-v6の値が途中で終わった")
    return chunk
