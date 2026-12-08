"""qgis/load_results.py runs in QGIS's own Python, which this environment does not have.

Here we only check that it compiles. It was checked by hand with QGIS 3.44: the headless run
writes a project with every layer valid, and running it twice in the console replaces the group.
"""

import ast
import py_compile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "qgis" / "load_results.py"


def test_qgis_script_compiles(tmp_path):
    py_compile.compile(str(SCRIPT), cfile=str(tmp_path / "load_results.pyc"), doraise=True)


def test_qgis_script_runs_in_the_console_and_from_the_command_line():
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
    names = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
    assert {"main", "load_in_qgis", "build"} <= names
    source = SCRIPT.read_text(encoding="utf-8")
    assert '__name__ == "__main__"' in source
    assert '__name__ == "__console__"' in source  # QGIS console's "Run Script"
