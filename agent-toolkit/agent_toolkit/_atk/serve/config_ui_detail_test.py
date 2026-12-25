import re

from agent_toolkit._atk.serve import assets
from agent_toolkit._atk.wi import constants as _wi_constants


def test_assets_are_self_contained() -> None:
    # test-copy-contract: WI資産内への絶対HTTP/HTTPS URLの混入を検出し、外部配信元の追加を防ぐ。
    combined = (
        assets.HTML
        + assets.CSS
        + "".join(content for name, content in assets.SCRIPTS.items() if name == "wi.js" or name.startswith("wi_"))
    )
    assert "https://" not in combined
    assert "http://" not in combined.replace("http://www.w3.org/2000/svg", "")


def test_assets_state_sets_match_python_states() -> None:
    labels = re.search(r"const STATE_LABELS = \{(.*?)\n\};", assets.SCRIPTS["wi_state.js"], re.DOTALL)
    assert labels is not None
    assert set(_wi_constants.WI_STATES) <= set(re.findall(r"(\w+):", labels.group(1)))

    deletable = re.search(r"const DELETABLE_STATES = new Set\(\[(.*?)\]\);", assets.SCRIPTS["wi_state.js"])
    assert deletable is not None
    assert set(re.findall(r"'(\w+)'", deletable.group(1))) == set(_wi_constants.WI_STATES)

    processable = re.search(r"const PROCESSABLE_STATES = new Set\(\[(.*?)\]\);", assets.SCRIPTS["wi_state.js"])
    assert processable is not None
    assert set(re.findall(r"'(\w+)'", processable.group(1))) == set(_wi_constants.WI_PROCESSABLE_STATES)
