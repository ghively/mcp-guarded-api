import subprocess
import sys


def test_demo_runs_end_to_end():
    """The one-command demo launches the server over stdio and checks every step itself."""
    proc = subprocess.run([sys.executable, "-m", "guarded_api.demo"], capture_output=True, text=True, timeout=120)  # noqa: S603
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Every guard rail behaved as described." in proc.stdout
