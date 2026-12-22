"""この環境の利用枠の配分の保存先と、材料の照合値。  pyfltr: allow-comment"""

import hashlib
import json
import time

from agent_toolkit._common import usage_allocation as allocation
from agent_toolkit._common import usage_observation, usage_settings


def local_store() -> allocation.Store:
    return allocation.Store(usage_observation.state_dir(), f"local:{usage_settings.context_id()}", clock=time.time)


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()
