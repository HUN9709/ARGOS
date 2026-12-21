"""Run all offline suites from any directory. Requires Node.js and Python."""
import argparse
from pathlib import Path
import subprocess
import sys

from app.argos_modules import REPOSITORIES, directory


def main():
    root = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--with-rl",action="store_true",help="Run the AI module in the local PyTorch environment.")
    args = parser.parse_args()
    ai = root/"local"/"rl-env"/("Scripts/python.exe" if sys.platform=="win32" else "bin/python")
    if args.with_rl:
        if not ai.is_file():
            sys.exit("Prepare the dedicated RL environment first. See modules/argos-ai/RL_INSTALL.md.")
        subprocess.run([str(ai),"-I","-B","-c","import torch,numpy,safetensors,psutil"],check=True)
    commands = []
    for name in REPOSITORIES:
        folder = directory(name)
        required = ("run.py", "README.md", "DEVELOPMENT.md", "SCENARIOS.md")
        if not all((folder / f).is_file() for f in required):
            sys.exit(f"Incomplete submodule: {name}. Check git submodule status.")
        if name == "interface":
            tests = sorted(str(path.relative_to(folder)) for path in (folder / "tests").glob("*.test.js"))
            if not tests:
                sys.exit("No interface tests")
            commands.append((folder, ["node", "--test", *tests]))
        else:
            if not list(folder.glob("test_*.py")):
                sys.exit(f"No tests: {name}")
            python = str(ai) if args.with_rl and name=="ai" else sys.executable
            commands.append((folder, [python, "-B", "-m", "unittest", "discover"]))
    commands.append((root, [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tests"]))
    failures = []
    for folder, command in commands:
        print("\n>", folder.name, *command, flush=True)
        try:
            if subprocess.run(command, cwd=folder).returncode:
                failures.append(folder.name)
        except OSError as exc:
            print(exc, file=sys.stderr)
            failures.append(command[0])
    if failures:
        sys.exit("Failed: " + ", ".join(failures))
    print("\nAll offline suites passed.")


if __name__ == "__main__":
    main()
