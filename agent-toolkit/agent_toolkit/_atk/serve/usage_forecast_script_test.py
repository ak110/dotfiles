"""画面とサーバーが、同じ利用枠の値から同じ見込みを出すことを確かめる。  pyfltr: allow-comment"""

from __future__ import annotations

import dataclasses
import json
import subprocess
from typing import Any

from agent_toolkit._atk.serve import assets
from agent_toolkit._common import usage_forecast
from agent_toolkit._testing import isolation
from agent_toolkit._testing.serve_support import _module_body

_NOW = 1_800_000_000.0
_WEEK = usage_forecast.WEEK_SECONDS


def _window(**changes: object) -> dict[str, Any]:
    base = {"used_percent": 50, "resets_at": _NOW + _WEEK / 2, "duration_seconds": _WEEK, "observed_at": _NOW}
    return {**base, **changes}


_WINDOWS: dict[str, dict[str, Any]] = {
    "expired-at-limit": _window(used_percent=100, resets_at=_NOW - 1),
    "expired-rejected": _window(rejected=True, resets_at=_NOW),
    "expired": _window(resets_at=_NOW - 1),
    "reached": _window(used_percent=100),
    "rejected": _window(used_percent=None, rejected=True),
    "reached-without-reset": _window(used_percent=100, resets_at=None),
    "exhausted": _window(used_percent=80),
    "exactly-at-reset": _window(),
    "sufficient": _window(used_percent=10),
    "sufficient-half": _window(used_percent=20.25),
    "zero": _window(used_percent=0),
    "early": _window(resets_at=_NOW + _WEEK * 0.995),
    "observed-before-start": _window(resets_at=_NOW + _WEEK * 1.1),
    "usage-observed-at": _window(used_percent=30, usage_observed_at=_NOW - 3600),
    "missing-sample": _window(observed_at=None),
    "missing-percent": _window(used_percent=None),
    "missing-reset": _window(resets_at=None),
    "missing-duration": _window(duration_seconds=None, window_id="weekly_all"),
}


def test_screen_and_server_forecast_the_same_result() -> None:
    script = (
        _module_body(assets.SCRIPTS["usage_display.js"])
        + f"\nconst windows = {json.dumps(_WINDOWS)};\n"
        + f"const entries = Object.entries(windows).map(([name, window]) => [name, forecast(window, {_NOW})]);\n"
        + "process.stdout.write(JSON.stringify(Object.fromEntries(entries)));\n"
    )
    completed = subprocess.run(
        ["node", "--input-type=commonjs"],
        input=script,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
        env=isolation.build_host_environ(),
    )
    assert completed.returncode == 0, completed.stderr
    server = {name: dataclasses.asdict(usage_forecast.forecast(window, _NOW)) for name, window in _WINDOWS.items()}
    assert json.loads(completed.stdout) == server
    assert {name: result["kind"] for name, result in server.items() if name.startswith("expired")} == {
        "expired-at-limit": "expired",
        "expired-rejected": "expired",
        "expired": "expired",
    }
    assert {result["kind"] for result in server.values()} == {
        "reached",
        "exhausted",
        "sufficient",
        "early",
        "expired",
        "missing",
        "zero",
    }
