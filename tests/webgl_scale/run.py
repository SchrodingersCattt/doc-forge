"""Explicit, isolated Chrome visual regression. Not part of the default test run."""

from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

here = Path(__file__).resolve().parent
with TemporaryDirectory() as tmp:
    root = Path(tmp)
    subprocess.run([sys.executable, str(here / "fixture.py"), tmp], check=True)
    with subprocess.Popen(
        [
            sys.argv[1],
            "--headless=new",
            "--no-first-run",
            "--disable-background-networking",
            "--remote-debugging-port=0",
            "--user-data-dir=" + str(root / "profile"),
            "about:blank",
        ]
    ) as chrome:
        try:
            subprocess.run(
                ["node", str(here / "scale.cjs"), tmp, str(root / "profile")],
                check=True,
                timeout=60,
            )
            subprocess.run([sys.executable, str(here / "measure.py"), tmp], check=True)
        finally:
            chrome.terminate()
            chrome.wait(timeout=10)
