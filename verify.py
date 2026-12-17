"""Run all offline suites from any directory. Requires Node.js and Python."""
from pathlib import Path
import subprocess
import sys


def main():
    root = Path(__file__).resolve().parent
    folders = [p.parent for p in sorted(root.glob("examples/*/test_*.py"))]
    commands = [[sys.executable, "-B", "-m", "unittest", "discover", "-s",
                 str(folder.relative_to(root))] for folder in dict.fromkeys(folders + [root / "tests"])]
    commands.append(["node", "--test"] + [str(p.relative_to(root))
                                         for p in sorted(root.glob("tests/*.test.js"))])
    failures = []
    for command in commands:
        print("\n>", *command, flush=True)
        try:
            if subprocess.run(command, cwd=root).returncode:
                failures.append(command[-1])
        except OSError as exc:
            print(exc, file=sys.stderr)
            failures.append(command[0])
    if failures:
        sys.exit("Failed: " + ", ".join(failures))
    print("\nAll offline suites passed.")


if __name__ == "__main__":
    main()
