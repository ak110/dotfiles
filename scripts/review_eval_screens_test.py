import json

import pytest
import review_eval_screens


def test_cases_have_answers_and_unique_ids() -> None:
    cases = review_eval_screens.load_cases()
    assert len({case.id for case in cases.cases}) == len(cases.cases)
    assert all(case.points and case.responses and case.origin for case in cases.cases)
    entries = [entry for case in cases.cases for entry in case.responses.get("/api/entries", {}).get("entries", [])]
    assert entries
    assert all(entry["filename"] and entry["state"] for entry in entries)


def test_image_names_do_not_tell_the_side_or_the_case() -> None:
    cases = review_eval_screens.load_cases().cases
    labels = review_eval_screens.neutral_labels(cases, seed=1)
    assert len(set(labels.values())) == 2 * len(cases)
    for (case, side), label in labels.items():
        assert case not in label
        assert side not in label
    # pyfltr: allow-comment 前後が常に同じ順に並ぶと、名前の番号から前後が分かる。
    assert len({labels[case.id, "before"] < labels[case.id, "after"] for case in cases}) == 2


@pytest.mark.parametrize(
    ("before", "after", "seen"),
    [(True, False, True), (True, True, False), (False, False, False), (False, True, False)],
)
def test_score_counts_only_points_raised_before_and_gone_after(tmp_path, capsys, before, after, seen) -> None:
    key, hits = tmp_path / "key.json", tmp_path / "hits.json"
    key.write_text(
        json.dumps({"image-01": {"case": "x", "side": "after"}, "image-02": {"case": "x", "side": "before"}}), encoding="utf-8"
    )
    hits.write_text(json.dumps({"image-01": after, "image-02": before}), encoding="utf-8")
    assert review_eval_screens.main(["score", "--key", str(key), "--hits", str(hits)]) == 0
    assert json.loads(capsys.readouterr().out) == {"seen": int(seen), "total": 1, "cases": {"x": seen}}


def test_score_rejects_images_without_a_verdict() -> None:
    with pytest.raises(ValueError, match="image-01"):
        review_eval_screens.seen_through({"image-01": {"case": "x", "side": "before"}}, {})
