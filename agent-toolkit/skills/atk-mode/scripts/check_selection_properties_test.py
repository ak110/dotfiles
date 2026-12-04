import copy
from collections import defaultdict
from unittest.mock import patch

import pytest
import selection_compact
from hypothesis import example, given, settings
from hypothesis import strategies as st
from selection_check_inputs import CHECK_INPUTS, CheckRun, Result

_PRIOR = "20261204-045938-001.md"
_OUTSIDE = "outside.md"
_LANE = "lane-01"
_MAX = 30
_SIZES = st.integers(min_value=2, max_value=_MAX)
_ORDERLESS_FAULTS = (
    "outside-wait",
    "outside-selection",
    "empty-healthy",
    "empty-malformed",
    "same-candidates",
    "conflicting-candidates",
    "partial-wait",
    "malformed-wait",
    "duplicate-order",
)
_INDEPENDENT_FAULTS = _ORDERLESS_FAULTS[:5] + ("partial-wait",)
_UNRESOLVED_CASES = (
    ("conflicting-candidates", "候補原本と公開待ち", "wi-bound", {"候補原本の依存", "候補原本と公開待ち"}),
    ("malformed-wait", "候補原本と公開待ち", "wi-bound", {"公開待ちの依存列", "候補原本と公開待ち"}),
    ("conflicting-prerequisites", "候補の先行依存", "wi-prerequisites", {"候補の先行依存", "候補の優先順"}),
    ("conflicting-priority", "候補の優先根拠", "urgent-facts", {"候補の優先根拠", "候補の優先順"}),
    ("malformed-assignment", "WI名と割当", "wi-bound", {"割当レーン", "WI名と割当", "レーンの割当と状態・移管元"}),
    ("malformed-start", "開始依存の文字列列", "order-missing", {"開始依存の文字列列", "開始依存の列と順序行のレーン"}),
)


def _case(size: int) -> tuple[dict, list[dict]]:
    names = [f"20261204-045937-{index:03d}.md" for index in range(size)]
    lanes = [f"lane-{index:02d}" for index in range(1, (size + 9) // 10 + 2)]
    candidates = [{"filename": name, "staleness": {}, "prerequisites": [], "priority": "normal"} for name in names]
    rows = [{"WI": name, "レーン": lanes[index % len(lanes)]} for index, name in enumerate(names)]
    orders = [{"レーン": lane} for lane in lanes]
    return {"選定": rows, "レーン順序": orders, "公開待ち": {}}, candidates


def _add_fault(document: dict, candidates: list[dict], fault: str) -> None:
    first = candidates[0]
    name = first["filename"]
    match fault:
        case "outside-wait":
            document["公開待ち"][_OUTSIDE] = [_PRIOR]
        case "outside-selection":
            document["選定"].append({"WI": _OUTSIDE, "レーン": _LANE})
        case "empty-healthy" | "empty-malformed":
            document["公開待ち"][name] = []
            first["depends_on"] = 42 if fault == "empty-malformed" else [_PRIOR]
        case "same-candidates":
            candidates.append(dict(first))
        case "conflicting-candidates":
            document["公開待ち"][name] = [_PRIOR]
            candidates.append({**first, "depends_on": [_PRIOR]})
        case "partial-wait":
            name = "20261204-045937-100.md"
            document["公開待ち"][name] = [_PRIOR, _OUTSIDE]
            candidates.append({"filename": name, "staleness": {}, "depends_on": [_PRIOR]})
        case "malformed-wait":
            first["depends_on"] = [_PRIOR]
            document["公開待ち"][name] = {"依存": _PRIOR}
        case "conflicting-prerequisites":
            candidates.append({**first, "prerequisites": [_PRIOR]})
        case "conflicting-priority":
            candidates.append({**first, "priority": "urgent"})
        case "duplicate-order":
            document["レーン順序"][1]["着手前に必要なレーン"] = [_LANE]
            document["レーン順序"].append({"レーン": _LANE, "着手前に必要なレーン": ["lane-02"], "未知欄": True})
        case "malformed-assignment":
            document["選定"][0]["レーン"] = []
        case "malformed-start":
            document["レーン順序"][0]["着手前に必要なレーン"] = {"依存": _LANE}
        case _:
            raise AssertionError(fault)


def _observe(document: dict, candidates: list[dict]) -> tuple[set[str], dict[str, list[Result]]]:
    snapshot = copy.deepcopy((document, candidates))
    run = CheckRun()
    with patch.object(selection_compact, "CheckRun", return_value=run), pytest.raises(ValueError) as error:
        selection_compact.compact_selection(document, candidates)
    assert snapshot == (document, candidates)
    results: dict[str, list[Result]] = defaultdict(list)
    for result in run.results:
        results[result.key].append(result)
    assert results.keys() == {check.key for check in CHECK_INPUTS}
    return set(str(error.value).splitlines()), results


@pytest.mark.parametrize("fault", _ORDERLESS_FAULTS)
@settings(max_examples=20)
@given(size=_SIZES, data=st.data())
def test_diagnostics_do_not_depend_on_orderless_input_rows(fault, size, data):
    document, candidates = _case(size)
    _add_fault(document, candidates, fault)
    before, _ = _observe(document, candidates)
    order = data.draw(st.permutations(tuple(range(len(candidates)))))
    wait = document["公開待ち"]
    modified = {
        **document,
        "レーン順序": list(reversed(document["レーン順序"])),
        "公開待ち": dict(reversed(tuple(wait.items()))),
    }
    for permutation in (order, tuple(reversed(range(len(candidates))))):
        diagnostic, _ = _observe(modified, [candidates[index] for index in permutation])
        assert before == diagnostic


@pytest.mark.parametrize("fault", _INDEPENDENT_FAULTS)
@settings(max_examples=25)
@example(size=2)
@example(size=10)
@given(size=_SIZES)
def test_adding_an_unrelated_fault_preserves_an_established_lane_limit_diagnostic(fault, size):
    document, candidates = _case(size)
    _, before = _observe(document, candidates)
    _add_fault(document, candidates, fault)
    _, after = _observe(document, candidates)
    (bound,) = before["wi-bound"]
    assert bound.executed and bound.diagnostics
    assert after["wi-bound"] == [bound]


@pytest.mark.parametrize(("fault", "projection", "affected", "unresolved"), _UNRESOLVED_CASES)
@settings(max_examples=20)
@example(size=2)
@example(size=10)
@given(size=_SIZES)
def test_an_unresolved_projection_never_skips_checks_without_that_input(fault, projection, affected, unresolved, size):
    document, candidates = _case(size)
    _add_fault(document, candidates, fault)
    _, outcomes = _observe(document, candidates)
    assert any(not result.executed and projection in result.missing for result in outcomes[affected])
    dependencies = {check.key: set(check.reads) for check in CHECK_INPUTS}
    for key, results in outcomes.items():
        if dependencies[key].isdisjoint(unresolved):
            assert all(result.executed for result in results), key
        assert all(
            result.executed or (set(result.missing) <= dependencies[key] & unresolved and result.diagnostics)
            for result in results
        ), key
    if fault in {"conflicting-prerequisites", "conflicting-priority"}:
        assert all(result.executed for result in outcomes["wi-bound"])
    assert all(result.executed for result in outcomes["candidate-uniqueness"])


_SCOPE_CHECKS = ("wi-scope", "urgent-facts", "wi-prerequisites", "wi-urgent", "wi-bound", "wi-coverage")
_VALUES = (_PRIOR, "disjoint-a.md", "disjoint-b.md")
_SOURCES = st.lists(st.sets(st.sampled_from(_VALUES)), min_size=1, max_size=4)


@settings(max_examples=70)
@given(size=_SIZES, sources=_SOURCES, supplied=st.one_of(st.integers(), st.sets(st.sampled_from(_VALUES))))
@example(size=2, sources=[set()], supplied=42)
@example(size=2, sources=[{"disjoint-a.md"}, {"disjoint-b.md"}], supplied={_PRIOR})
@example(size=2, sources=[{"disjoint-b.md"}, {"disjoint-a.md"}], supplied={_PRIOR})
@example(size=2, sources=[{_PRIOR, "disjoint-a.md"}, {_PRIOR, "disjoint-b.md"}], supplied={_PRIOR})
def test_scope_checks_project_the_possible_contribution_instead_of_the_raw_wait(size, sources, supplied):
    document, candidates = _case(size)
    base = candidates.pop()
    name = base["filename"]
    baseline_document = copy.deepcopy(document)
    baseline_candidates = [*candidates, base]
    if isinstance(supplied, set):
        outcomes = {bool(source & supplied) for source in sources}
        document["公開待ち"][name] = sorted(supplied)
    else:
        outcomes = {False, True} if any(sources) else {False}
        document["公開待ち"][name] = supplied
    variants = [{**base, "depends_on": sorted(source)} for source in sources]
    all_diagnostics, observed = _observe(document, candidates + variants)
    permuted, _ = _observe(document, candidates + list(reversed(variants)))
    assert all_diagnostics == permuted

    if len(outcomes) == 1:
        if True in outcomes:
            assert isinstance(supplied, set)
            prior = min(sources[0] & supplied)
            baseline_candidates[-1] = {**base, "depends_on": [prior]}
            baseline_document["公開待ち"][name] = [prior]
        _, expected = _observe(baseline_document, baseline_candidates)
        for key in _SCOPE_CHECKS:
            assert all(result.executed for result in observed[key]), key
            assert {message for result in observed[key] for message in result.diagnostics} == {
                message for result in expected[key] for message in result.diagnostics
            }, key
    else:
        assert any(not result.executed and "候補原本と公開待ち" in result.missing for result in observed["wi-bound"])
        for key in set(observed) - set(_SCOPE_CHECKS) - {"waiting-second"}:
            assert all(result.executed for result in observed[key]), key
