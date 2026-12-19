import dataclasses
import datetime
import json
import pathlib

import pytest

from agent_toolkit import atk
from agent_toolkit._atk import config_repositories, config_settings
from agent_toolkit._atk.wi import alerts, model_price_alerts
from agent_toolkit._atk.wi.alerts_test import _prepare_alert_submission, _saved_awis_by_heading
from agent_toolkit._common import model_pricing

_NOW = datetime.datetime(2026, 12, 12)
_ALLOW: config_repositories.Repositories = {model_price_alerts.DOTFILES_REPO: {"edit": "allow", "process_loop": False}}


def _write_costs(
    path: pathlib.Path, *families: dict[str, int], price_table: str = model_pricing.PRICE_TABLE_ID
) -> pathlib.Path:
    payload = {
        "version": 1,
        "price_table": price_table,
        "families": {f"/r/{i}": {"stamps": [], "cost": {"unknown_models": models}} for i, models in enumerate(families)},
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


@pytest.fixture
def notes(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> pathlib.Path:
    monkeypatch.setenv("AI_AGENT", "1")
    path = tmp_path / "private-notes"
    _prepare_alert_submission(monkeypatch, path)
    return path


def test_submits_one_awi_per_model_missing_from_the_price_table(notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    costs = _write_costs(tmp_path / "costs.json", {"future-sol": 2, "gpt-6.2-sol": 5}, {"future-sol": 1, "": 4})
    result = model_price_alerts.check_and_submit(notes, now=_NOW, settings=_ALLOW, path=costs)
    assert result == model_price_alerts.ModelPriceResult(2)
    saved = _saved_awis_by_heading(notes)
    assert sorted(saved) == [
        "# 単価表に無いモデル`future-sol`の推定費用を出す",
        "# 単価表に無い名前を読めないモデルの推定費用を出す",
    ]
    named = saved["# 単価表に無いモデル`future-sol`の推定費用を出す"]
    assert "alert_keys: model-price:future-sol" in named
    assert "source: alert-monitor" in named
    assert "kind: bug" in named
    assert f"target_repo: {model_price_alerts.DOTFILES_REPO}" in named
    assert "応答3件" in named
    assert "alert_keys: model-price-unnamed" in saved["# 単価表に無い名前を読めないモデルの推定費用を出す"]


def test_does_not_submit_the_same_model_twice(notes: pathlib.Path, tmp_path: pathlib.Path) -> None:
    costs = _write_costs(tmp_path / "costs.json", {"future-sol": 1})
    assert model_price_alerts.check_and_submit(notes, now=_NOW, settings=_ALLOW, path=costs).submitted == 1
    assert model_price_alerts.check_and_submit(notes, now=_NOW, settings=_ALLOW, path=costs).submitted == 0
    assert alerts.existing_alert_keys(notes, model_price_alerts.DOTFILES_REPO) == {"model-price:future-sol"}


@pytest.mark.parametrize("settings", [{}, {model_price_alerts.DOTFILES_REPO: {"edit": "awi"}}])
def test_skips_unless_dotfiles_is_editable(
    notes: pathlib.Path, tmp_path: pathlib.Path, settings: config_repositories.Repositories
) -> None:
    costs = _write_costs(tmp_path / "costs.json", {"future-sol": 1})
    result = model_price_alerts.check_and_submit(notes, now=_NOW, settings=settings, path=costs)
    assert result.submitted == 0
    assert result.skipped is not None and "edit=allow" in result.skipped
    assert _saved_awis_by_heading(notes) == {}


@pytest.mark.parametrize("stale", [True, False])
def test_skips_without_costs_computed_with_the_current_table(notes: pathlib.Path, tmp_path: pathlib.Path, stale: bool) -> None:
    path = tmp_path / "costs.json"
    if stale:
        _write_costs(path, {"future-sol": 1}, price_table="2000-01-01:old")
    result = model_price_alerts.check_and_submit(notes, now=_NOW, settings=_ALLOW, path=path)
    assert result.submitted == 0 and result.skipped is not None
    assert _saved_awis_by_heading(notes) == {}


def test_configured_check_reports_the_model_price_result(
    notes: pathlib.Path, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    costs = _write_costs(tmp_path / "costs.json", {"future-sol": 1})
    monkeypatch.setattr(config_settings, "repository_settings", lambda **_kwargs: _ALLOW)
    monkeypatch.setattr(model_price_alerts, "session_costs_path", lambda: costs)
    with pytest.raises(SystemExit) as result:
        atk.main(["wi", "check-alerts", "--configured-repos"], now=_NOW)
    assert result.value.code == 0
    assert "単価表に無いモデルの監視: AWI投入=1件" in capsys.readouterr().out
    assert len(_saved_awis_by_heading(notes)) == 1


def test_price_table_id_changes_with_the_table_rows() -> None:
    sol = model_pricing.MODEL_PRICES["gpt-6.2-sol"]
    assert model_pricing.price_table_id(dict(model_pricing.MODEL_PRICES)) == model_pricing.PRICE_TABLE_ID
    assert model_pricing.price_table_id({**model_pricing.MODEL_PRICES, "future-sol": sol}) != model_pricing.PRICE_TABLE_ID
    changed = {**model_pricing.MODEL_PRICES, "gpt-6.2-sol": dataclasses.replace(sol, rates=(3, 3.75, 0.10, 10))}
    assert model_pricing.price_table_id(changed) != model_pricing.PRICE_TABLE_ID
