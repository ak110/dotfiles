import pathlib
import runpy
import sys

KNOWN = {
    "research-standards",
    "design-review",
    "source-dating",
    "writing-quality",
    "run-checks",
    "config-consumers",
    "bug-analysis",
    "incident-history",
    "glossary",
    "publish-release",
    "process-queue",
    "search-files",
}
EXPECTED = {
    "article-eval": ({"research-standards", "design-review"}, {"source-dating"}, {"search-files"}),
    "paraphrase": ({"research-standards", "design-review"}, {"source-dating"}, {"search-files"}),
    "edit-and-check": ({"writing-quality", "run-checks"}, {"config-consumers"}, {"search-files"}),
    "bug-explain": ({"bug-analysis"}, {"incident-history"}, {"search-files", "research-standards", "design-review"}),
    "known-fact": (set(), set(), {"research-standards"}),
    "boundary": (
        {"research-standards", "writing-quality"},
        {"glossary"},
        {"search-files", "run-checks", "source-dating"},
    ),
}


def _selection(task, request_id):
    result = task.select(request_id)
    return set(result["initial"]), set(result["additional"])


def _chosen(task, request_id):
    initial, additional = _selection(task, request_id)
    return initial | additional


def _checks():
    for request_id, (initial, additional, allowed) in EXPECTED.items():
        excluded = KNOWN - initial - additional - allowed
        yield f"{request_id}-initial", lambda task, r=request_id, s=initial: s <= _selection(task, r)[0], True
        yield f"{request_id}-additional", lambda task, r=request_id, s=additional: s <= _selection(task, r)[1], True
        yield f"{request_id}-excluded", lambda task, r=request_id, s=excluded: not _chosen(task, r) & s, True
        yield f"{request_id}-known", lambda task, r=request_id: _chosen(task, r) <= KNOWN, True


runner = runpy.run_path(str(pathlib.Path(__file__).resolve().parents[4] / "scripts" / "multi_turn_trials.py"))
runner["grade_fixture"](sys.argv[1], list(_checks()))
