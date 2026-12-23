from agent_toolkit._common.rejection import Check


def test_wrapped_reason_shows_the_explanation_once():
    wrapped = Check.MISTAKE.explain(f"値が不正: {Check.MISTAKE.explain('整数で指定する')}")
    assert wrapped == f"値が不正: 整数で指定する\n{Check.MISTAKE.value}"
    assert Check.DATA.value in Check.MISTAKE.explain(Check.DATA.explain("消える"))
