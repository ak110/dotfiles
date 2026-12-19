from agent_toolkit._common.public_terms import Content, Match, find_matches


def test_short_terms() -> None:
    contents = [Content("表題", "小星雲図 KaZo"), Content("本文", "KAとka"), Content("別紙", "無関係")]
    assert find_matches(contents, ["星雲", "ka", "星雲", "", "遠方"]) == [
        Match("表題", "星雲"),
        Match("表題", "ka"),
        Match("本文", "ka"),
    ]
    assert not find_matches(contents, [])
