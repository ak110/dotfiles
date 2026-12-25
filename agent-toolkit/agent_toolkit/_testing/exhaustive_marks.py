"""総当たり試験はすべての順序を列挙するため、所要はホストの負荷で大きく延び、試験1件の既定の打ち切り（10秒）とCPU上限（gross
10秒）では負荷だけを理由に落ちる。
ハングは`modelcheck.ThreadExplorer`の手順ごとの上限（`step_timeout`）が検出するため、重いシナリオでは試験全体の打ち切
りを外し、CPU上限も列挙の量に見合う値まで上げる。 pyfltr: allow-comment(判断の理由)
"""

import pytest

HEAVY_SCENARIO_MARKS = (
    pytest.mark.timeout(0),
    pytest.mark.cpu_limit(
        600.0,
        reason="総当たり試験の重いシナリオは順序を全て列挙するため負荷で所要が延びる。ハングは手順ごとのstep_timeoutで検出する。",
    ),
    pytest.mark.heavy_scenario,
)
