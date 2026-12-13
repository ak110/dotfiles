import subprocess
import sys

import pytest

from agent_toolkit._common import effort, windows_job


@pytest.mark.parametrize(
    ("current", "direction", "expected"),
    [("low", "up", "high"), ("high", "down", "low"), ("low", "down", "low"), ("max", "up", "max")],
)
def test_relative_skips_unsupported_levels_and_preserves_boundaries(current, direction, expected):
    assert effort.relative(current, direction, ("low", "high", "max")) == expected


@pytest.mark.parametrize("levels", [(), ("high", "max")])
def test_unknown_current_is_not_a_boundary(levels):
    with pytest.raises(ValueError, match="受理段を確認できない"):
        effort.relative("medium", "up", levels)


def test_catalog_selects_exact_model_and_actual_supported_values():
    catalog = [
        {"model": "other", "supportedReasoningEfforts": [{"reasoningEffort": "medium"}]},
        {"model": "chosen", "supportedReasoningEfforts": [{"reasoningEffort": value} for value in ("max", "low", "high")]},
    ]
    assert effort.catalog_levels("chosen", catalog) == ("low", "high", "max")
    with pytest.raises(ValueError, match="モデルmissingが無い"):
        effort.catalog_levels("missing", catalog)


@pytest.mark.parametrize(
    ("engine", "model", "output", "expected"),
    [
        (
            "agy",
            "gemini",
            "Fetching available models...\ngemini-low\tGemini Low\ngemini-high\tGemini High\nother-medium\tOther",
            ("low", "high"),
        ),
        ("agy", "only", "only-medium\tOnly Medium", ("medium",)),
        (
            "opencode",
            "provider/model",
            'provider/model\n{\n"id":"model","variants":{"high":{},"low":{},"custom":{}}\n}',
            ("low", "high"),
        ),
    ],
)
def test_cli_catalogs_keep_model_specific_variants(monkeypatch, tmp_path, engine, model, output, expected):
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, stdout=output)

    monkeypatch.setattr(effort.process_tree, "run_with_timeout", run)
    monkeypatch.setattr(effort.antigravity_cli, "binary", lambda _env: "agy")
    assert effort.cli_levels(engine, model) == expected
    if engine == "opencode":
        assert "custom" in effort.opencode_variants(model)
    command, options = calls.pop()
    assert command[:2] == [engine, "models"]
    assert options["timeout"] == 20
    if engine == "agy":
        windows = sys.platform == "win32"
        assert options["env"].get("AGY_CLI_DISABLE_AUTO_UPDATE") == ("true" if windows else None)
        assert options["creationflags"] == (windows_job.CREATE_NO_WINDOW if windows else 0)


def test_claude_skips_xhigh_when_it_would_fall_back_to_high():
    assert effort.relative("high", "up", effort.cli_levels("claude", "claude-opus-5-5")) == "max"
    assert effort.relative("high", "up", effort.cli_levels("claude", "claude-opus-4-7")) == "xhigh"
    for name in ("fable", "claude-fable-5-2"):
        assert effort.cli_levels("claude", name) == ("low", "medium", "high", "xhigh", "max")
    with pytest.raises(ValueError, match="未定義"):
        effort.cli_levels("claude", "unmapped")
