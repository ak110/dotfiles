import os
import sys

import pyfltr.cli.main
import pyfltr_precommit
from pyfltr.config.model import DEFAULT_CONFIG


def _enable_whole_tree_mode() -> None:
    DEFAULT_CONFIG["ty-pass-filenames"] = False
    DEFAULT_CONFIG["arid-pass-filenames"] = False
    DEFAULT_CONFIG["arid-args"] = []


if __name__ == "__main__":
    sys.argv[0] = "pyfltr"
    if os.environ.get(pyfltr_precommit.WHOLE_TREE_ENV) == "1":
        _enable_whole_tree_mode()
    pyfltr.cli.main.main()
