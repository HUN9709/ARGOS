"""Run all offline suites from any directory. Requires Node.js and Python."""
from pathlib import Path
import subprocess
import sys

from app.argos_modules import REPOSITORIES, directory


def main():
    root = Path(__file__).resolve().parent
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
            commands.append((folder, [sys.executable, "-B", "-m", "unittest", "discover"]))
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
