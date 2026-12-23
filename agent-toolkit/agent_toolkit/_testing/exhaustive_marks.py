"""網羅検査の重いシナリオに付ける、試験全体の打ち切りとCPU上限の指定と、1件ずつ動かすための印。

網羅検査はすべての順序を列挙するため、所要はホストの負荷で大きく延び、試験1件の既定の打ち切り（10秒）と
CPU上限（gross 10秒）では負荷だけを理由に落ちる。ハングは`modelcheck.ThreadExplorer`の手順ごとの上限
（`step_timeout`）が検出するため、重いシナリオでは試験全体の打ち切りを外し、CPU上限も列挙の量に見合う値まで上げる。
起動のコマンドではなく試験ファイルで指定し、手順を写さずに既定の起動で実行しても同じ判定になるようにする。
`scripts/interleaving_checks.py`は、全範囲を動かす時に`heavy_scenario`の印のある試験を1件ずつ起動し、合間に別の検査を通す。

pyfltr: allow-comment
"""

import pytest

HEAVY_SCENARIO_MARKS = (
    pytest.mark.timeout(0),
    pytest.mark.cpu_limit(
        600.0,
        reason="網羅検査の重いシナリオは順序を全て列挙するため負荷で所要が延びる。ハングは手順ごとのstep_timeoutで検出する。",
    ),
    pytest.mark.heavy_scenario,
)
