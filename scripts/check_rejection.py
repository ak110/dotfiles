import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "agent-toolkit"))
try:
    from agent_toolkit._common.rejection import Check as Check
finally:
    sys.path.pop(0)
