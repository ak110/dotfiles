import json
import pathlib
import typing


def read_object(path: pathlib.Path) -> dict[str, typing.Any] | None:
    """JSONオブジェクトを返す。不在・読取失敗・解析失敗・オブジェクト以外は、区別せず`None`にする。  pyfltr: allow-comment"""
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    return value if isinstance(value, dict) else None
