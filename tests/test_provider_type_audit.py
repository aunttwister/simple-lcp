"""Run scripts/audit_provider_types.py as a gate.

The script exists because reading the code did not catch a preset whose type the
form could not hold. Running it as a test keeps that class of hole closed.
"""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_no_provider_type_holes():
    proc = subprocess.run(  # noqa: S603 — fixed argv, our own script
        [sys.executable, str(ROOT / "scripts/audit_provider_types.py")],
        cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, (
        "provider-type audit found holes:\n" + proc.stdout[-3000:]
    )
