"""スーパーバイザーが伝言と状態を確かめる間隔だけを短くして`atk`を動かす。 pyfltr: allow-comment(判断の理由)"""

from agent_toolkit import atk
from agent_toolkit._atk.loop import runner, supervisor_inbox

if __name__ == "__main__":
    runner._CHECK_SECONDS = supervisor_inbox.MESSAGE_POLL_SECONDS = 0.5
    atk._run_cli()
