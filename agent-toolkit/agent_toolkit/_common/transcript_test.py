import pytest

from agent_toolkit._common.transcript import queued_prompt_text


@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        (" そのまま\n", " そのまま\n"),
        ("", ""),
        (None, None),
        ([{"type": "image", "text": "本文ではない"}, {"type": "text", "text": 1}], None),
        (
            [
                {"type": "text", "text": "画面の"},
                None,
                {"type": "image", "text": "本文ではない"},
                {"text": "本文ではない"},
                {"type": "text", "text": "説明"},
            ],
            "画面の説明",
        ),
    ],
)
def test_queued_prompt_text_preserves_only_typed_text(prompt: object, expected: str | None) -> None:
    assert queued_prompt_text(prompt) == expected
