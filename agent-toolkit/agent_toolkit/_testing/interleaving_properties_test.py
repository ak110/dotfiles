import threading
import types

import pytest
from pytilpack import modelcheck

from agent_toolkit._testing import interleaving_properties
from agent_toolkit._testing.interleaving_properties import Property

_KEPT = Property("失わない", "更新を失わない", "更新が消える")
_STOPS = Property("止まらない", "主体が終わる", "後続が待ち続ける")


def test_violation_tells_the_property_the_detail_and_the_harm() -> None:
    violated = _KEPT.violated("Aの更新が無い")
    assert violated.startswith(_KEPT.broken("Aの更新"))
    assert all(text in violated for text in (_KEPT.name, "Aの更新が無い", _KEPT.harm))


def test_properties_are_found_beside_the_checks_that_judge_them() -> None:
    check = types.ModuleType("check")
    support = types.ModuleType("support")
    vars(check).update(first=_KEPT, other="文字列")
    vars(support).update(second=_STOPS, again=_KEPT)
    assert interleaving_properties.defined_in(check, support) == (_KEPT, _STOPS)


def test_actor_that_never_stops_is_reported_as_the_broken_property() -> None:
    released = threading.Event()
    explorer = modelcheck.ThreadExplorer({"A": lambda: released.wait(5)}, step_timeout=0.05)
    try:
        with pytest.raises(AssertionError) as raised:
            list(interleaving_properties.completed(explorer, _STOPS))
    finally:
        released.set()
    assert _STOPS.name in str(raised.value) and _STOPS.harm in str(raised.value)
