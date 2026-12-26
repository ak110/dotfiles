import dataclasses

import pytest
from claude_agent_sdk import AssistantMessage, TextBlock

from agent_toolkit._agents_server.dataclass_codec import DataclassCodec

_TYPES: dict[str, type] = {cls.__name__: cls for cls in (AssistantMessage, TextBlock)}


def test_codec_preserves_types_and_all_fields() -> None:
    codec = DataclassCodec(_TYPES)
    original = AssistantMessage(content=[TextBlock(text="生の内容")], model="model", parent_tool_use_id=None)
    restored = codec.decode(codec.encode(original))
    assert type(restored) is type(original)
    assert restored == original
    assert type(restored.content[0]) is TextBlock
    record = codec.encode(original)
    assert record["kind"] == "dataclass"
    assert set(record["fields"]) == {"content", "model"}, "既定値の項目を保存した"
    with pytest.raises(TypeError):
        codec.encode(object())
    with pytest.raises(KeyError):
        codec.decode({"kind": "dataclass", "type": "untrusted", "fields": {}})


def test_codec_reads_values_saved_by_another_version() -> None:
    codec = DataclassCodec(_TYPES)
    original = AssistantMessage(content=[TextBlock(text="旧バージョン")], model="model", parent_tool_use_id=None)
    encoded = codec.encode(original)
    assert encoded["kind"] == "dataclass"
    defaulted = next(
        field.name
        for field in dataclasses.fields(original)
        if field.default is not dataclasses.MISSING or field.default_factory is not dataclasses.MISSING
    )
    assert defaulted not in encoded["fields"]
    assert codec.decode(encoded) == original
    unknown = codec.encode(original)
    assert unknown["kind"] == "dataclass"
    unknown["fields"]["unknown_field"] = {"kind": "value", "value": None}
    assert codec.decode(unknown) == original
    missing_required = codec.encode(original)
    assert missing_required["kind"] == "dataclass"
    del missing_required["fields"]["model"]
    missing_required["fields"]["renamed"] = {"kind": "value", "value": "秘密の値"}
    with pytest.raises(ValueError, match="AssistantMessageに必要な項目がない: model。このバージョンにない項目: renamed$"):
        codec.decode(missing_required)
