"""Package only the six modules and local UI. Run with a build-only environment."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from argos_app import BASE, FILES, STUDY_BASE, STUDY_FILES
from app.argos_modules import ENTRIES


def main():
    if sys.platform != "win32":
        raise SystemExit("The Windows executable must be built on Windows.")
    from zoneinfo import ZoneInfo
    import tzdata
    import websockets
    import _duckdb
    if _duckdb.__version__ != "2.0.1":
        raise SystemExit("Install duckdb==2.0.1 in the Windows build environment.")
    for venue in ("Asia/Seoul","America/New_York"):
        ZoneInfo(venue)
    if websockets.__version__ != "15.0.1":
        raise SystemExit("Install websockets==15.0.1 in the Windows build environment.")
    root = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=root, help="Directory for Argos.exe")
    output = parser.parse_args().output.resolve()
    with tempfile.TemporaryDirectory(prefix="argos-package-") as tmp:
        options = [sys.executable, "-B", "-m", "PyInstaller", "--onefile", "--windowed",
                   "--name", "Argos", "--icon", str(root / "app" / "argos.ico"),
                   "--add-data", str(root / "app" / "argos.ico") + ";app",
                   "--noupx", "--log-level", "WARN", "--hidden-import", "websockets.sync.client",
                   "--hidden-import", "_duckdb", "--collect-data", "tzdata", "--specpath", tmp, "--workpath", tmp, "--distpath", str(output)]
        for worker in (root/"modules"/"argos-ai").glob("rl_*.py"):
            options += ["--add-data", str(worker) + ";modules/argos-ai"]
        for module in ENTRIES.values():
            options += ["--hidden-import", module]
        for name in FILES:
            options += ["--add-data", str(BASE / name) + ";modules/argos-interface"]
        for name in STUDY_FILES:
            options += ["--add-data", str(STUDY_BASE / name) + ";app/study46"]
        env = os.environ.copy()
        # A venv over Conda uses Python extensions from the base interpreter.
        for prefix in dict.fromkeys((sys.base_prefix, sys.prefix)):
            conda_bin = Path(prefix) / "Library" / "bin"
            if conda_bin.is_dir():
                env["PATH"] = str(conda_bin) + os.pathsep + env["PATH"]
        subprocess.run(options + [str(root / "argos_app.py")], env=env, cwd=root, check=True)


if __name__ == "__main__":
    main()
