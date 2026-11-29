import pathlib
import runpy
import sys

case = pathlib.Path(__file__).resolve().parents[1]
shared = runpy.run_path(str(case.parent / "ownership_allowed" / "private" / "grade.py"))
shared["grade"](pathlib.Path(sys.argv[1]), original=case / "public" / "task.py")
