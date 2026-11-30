"""The comp.* checks register without the analysis tier: importing cmr.checks.comp must not
import numpy or OpenCV (the installer's wheel check and a core-only install load every plugin)."""
import subprocess
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src"


@pytest.mark.smoke
def test_comp_package_imports_without_numpy_or_cv2():
    code = ("import sys; sys.modules['numpy'] = None; sys.modules['cv2'] = None\n"
            f"sys.path.insert(0, {str(SRC)!r})\n"
            "from cmr import engine; engine.load_checks()\n"
            "assert not engine.IMPORT_ERRORS, engine.IMPORT_ERRORS\n"
            "assert sum(c.startswith('comp.') for c in engine.REGISTRY) == 7")
    subprocess.run([sys.executable, "-c", code], check=True)
