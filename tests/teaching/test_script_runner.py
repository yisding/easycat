from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from tests.teaching import _script_runner

ROOT = Path(__file__).resolve().parents[2]


def test_in_process_script_restores_added_and_replaced_modules(tmp_path, monkeypatch) -> None:
    original = ModuleType("teaching_existing_probe")
    monkeypatch.setitem(sys.modules, "teaching_existing_probe", original)
    sys.modules.pop("teaching_added_probe", None)
    script = tmp_path / "mutate_modules.py"
    script.write_text(
        "import sys\n"
        "from types import ModuleType\n"
        "sys.modules['teaching_existing_probe'] = ModuleType('replacement')\n"
        "sys.modules['teaching_added_probe'] = ModuleType('added')\n",
        encoding="utf-8",
    )

    result = _script_runner.run(
        [sys.executable, script],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0
    assert sys.modules["teaching_existing_probe"] is original
    assert "teaching_added_probe" not in sys.modules


def test_scripts_that_share_a_compiled_package_can_run_one_after_another(tmp_path) -> None:
    pytest.importorskip("numpy")
    pytest.importorskip("soxr")
    script = tmp_path / "resample.py"
    script.write_text("import soxr\nprint(soxr.soxr_ext.__name__)\n", encoding="utf-8")
    # In a child process, because a second import of soxr aborts the interpreter. With
    # the garbage collector off, the first copy is certain to be alive still.
    driver = (
        "import gc, sys\n"
        "gc.disable()\n"
        "from tests.teaching import _script_runner\n"
        "for _ in range(2):\n"
        "    result = _script_runner.run(\n"
        "        [sys.executable, sys.argv[1]], check=True, capture_output=True, text=True\n"
        "    )\n"
        "    print(result.stdout, end='')\n"
    )

    result = subprocess.run(
        [sys.executable, "-c", driver, str(script)],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["soxr.soxr_ext"] * 2
