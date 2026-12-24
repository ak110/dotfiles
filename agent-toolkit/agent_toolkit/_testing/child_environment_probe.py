import os
import subprocess
import sys

from agent_toolkit._common.inherited_venv import strip_inherited_venv

if __name__ == "__main__":
    environment = dict(os.environ)
    strip_inherited_venv(environment)
    sys.exit(subprocess.run(sys.argv[1:], env=environment, check=False).returncode)
