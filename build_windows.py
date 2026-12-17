"""Package only the six modules and local UI. Run with a build-only environment."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from stock_app import BASE, FILES


def main():
    if sys.platform != "win32":
        raise SystemExit("The Windows executable must be built on Windows.")
    root = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory(prefix="stock-package-") as tmp:
        options = [sys.executable, "-B", "-m", "PyInstaller", "--onefile", "--windowed",
                   "--name", "Stock", "--noupx", "--log-level", "WARN",
                   "--specpath", tmp, "--workpath", tmp, "--distpath", str(root)]
        for name in FILES:
            options += ["--add-data", str(BASE / name) + ";modules/interface"]
        env = os.environ.copy()
        conda_bin = Path(sys.prefix) / "Library" / "bin"
        if conda_bin.is_dir():
            env["PATH"] = str(conda_bin) + os.pathsep + env["PATH"]
        subprocess.run(options + [str(root / "stock_app.py")], env=env, cwd=root, check=True)


if __name__ == "__main__":
    main()
