from __future__ import annotations

import dataclasses
import inspect
import math
from typing import Any, cast

from agent_toolkit._agents_server import service_types


def _json_value(value: Any) -> Any:
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    if type(value) is list:
        return [_json_value(item) for item in value]
    if type(value) is dict and all(type(key) is str for key in value):
        return {key: _json_value(item) for key, item in value.items()}
    raise TypeError(f"JSON互換値ではありません: {type(value).__name__}")


def _is_default(field: dataclasses.Field[Any], value: Any) -> bool:
    if field.default is not dataclasses.MISSING:
        default = field.default
    elif field.default_factory in (dict, list, frozenset):
        default = field.default_factory()
    else:
        return False
    return type(value) is type(default) and value == default


class DataclassCodec:
    def __init__(self, types: dict[str, type]) -> None:
        if any(not inspect.isclass(cls) or not dataclasses.is_dataclass(cls) for cls in types.values()):
            raise TypeError("対応表には公開dataclass型を指定してください")
        if len(set(types.values())) != len(types):
            raise ValueError("同じ型を複数の名前に登録できません")
        self._types = dict(types)
        self._names = {cls: name for name, cls in types.items()}

    def _field_names(self, cls: type) -> tuple[str, ...]:
        return tuple(field.name for field in dataclasses.fields(cast(Any, cls)))

    def _saved_names(self, value: Any) -> list[str]:
        """知らない項目を断るバージョンも同じDBを読むため、既定値の項目は書かない。 pyfltr: allow-comment(判断の理由)"""
        fields = {field.name: field for field in dataclasses.fields(value)}
        return [name for name in self._field_names(type(value)) if not _is_default(fields[name], getattr(value, name))]

    def encode(self, value: Any) -> service_types.Encoded:
        if type(value) in self._names:
            return {
                "kind": "dataclass",
                "type": self._names[type(value)],
                "fields": {name: self.encode(getattr(value, name)) for name in self._saved_names(value)},
            }
        if type(value) is dict:
            if not all(type(key) is str for key in value):
                raise TypeError("SDKの辞書キーには文字列が必要です")
            return {"kind": "dict", "items": {key: self.encode(item) for key, item in value.items()}}
        if type(value) is list:
            return {"kind": "list", "items": [self.encode(item) for item in value]}
        if type(value) is tuple:
            return {"kind": "tuple", "items": [self.encode(item) for item in value]}
        return {"kind": "value", "value": _json_value(value)}

    def decode(self, value: Any) -> Any:
        if not isinstance(value, dict):
            raise TypeError("codecの値にはオブジェクトが必要です")
        kind = value["kind"]
        if kind == "value":
            return _json_value(value["value"])
        if kind in ("list", "tuple"):
            items = [self.decode(item) for item in value["items"]]
            return tuple(items) if kind == "tuple" else items
        if kind == "dict":
            return {key: self.decode(item) for key, item in value["items"].items()}
        if kind == "dataclass":
            cls = self._types[value["type"]]
            fields = value["fields"]
            allowed = set(self._field_names(cls))
            declared = (field for field in dataclasses.fields(cast(Any, cls)) if field.name in allowed)
            required = {
                field.name
                for field in declared
                if field.default is dataclasses.MISSING and field.default_factory is dataclasses.MISSING
            }
            if missing := sorted(required - set(fields)):
                unknown = sorted(set(fields) - allowed)
                detail = f"。このバージョンにない項目: {', '.join(unknown)}" if unknown else ""
                raise ValueError(f"保存した{value['type']}に必要な項目がない: {', '.join(missing)}{detail}")
            # 更新の前後のバージョンが同じDBを読むため、知らない項目は使わず、ない項目は既定の値にする。
            # pyfltr: allow-comment(判断の理由)
            return cls(**{key: self.decode(item) for key, item in fields.items() if key in allowed})
        raise ValueError("未対応のcodec種別です")
