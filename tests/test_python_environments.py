"""Check independently clonable environment declarations. No network or installs."""
from pathlib import Path
import re
import tomllib
import unittest

from app.argos_modules import REPOSITORIES
from tools.setup_rl import PACKAGES

ROOT = Path(__file__).resolve().parents[1]
MODULES = {"argos-" + name: ROOT / "modules" / ("argos-" + name) for name in REPOSITORIES}
LAB = ROOT / "argos-lab"
REPOS = {"argos": ROOT, **MODULES}
if (LAB / "argos_research_lab").is_dir():
    REPOS["argos-lab"] = LAB


def lines(path):
    return [s.strip() for s in path.read_text(encoding="utf-8").splitlines()
            if s.strip() and not s.lstrip().startswith("#")]


class PythonEnvironments(unittest.TestCase):
    def test_each_checkout_has_version_and_a_matching_base_manifest(self):
        for name, path in REPOS.items():
            with self.subTest(repository=name):
                pin = (path / ".python-version").read_text(encoding="utf-8").strip()
                self.assertRegex(pin, r"^3\.\d+\.\d+$")
                meta = tomllib.loads((path / "pyproject.toml").read_text(encoding="utf-8"))["project"]
                self.assertEqual(name, meta["name"])
                lo, hi = re.fullmatch(r">=3\.(\d+),<3\.(\d+)", meta["requires-python"]).groups()
                self.assertIn(int(pin.split(".")[1]), range(int(lo), int(hi)))
                self.assertEqual(meta["dependencies"], lines(path / "requirements.txt"))
                self.assertTrue((path / "setup.ps1").is_file())
                self.assertIn(".venv-*/", lines(path / ".gitignore"))

    def test_installer_and_pinned_base_packages_agree(self):
        bootstrap = (ROOT / "setup.ps1").read_text(encoding="utf-8")
        for name, path in REPOS.items():
            with self.subTest(repository=name):
                self.assertEqual(bootstrap, (path / "setup.ps1").read_text(encoding="utf-8"))
                for manifest in path.glob("requirements*.txt"):
                    for rule in lines(manifest):
                        if rule.startswith("-r "):
                            self.assertTrue((path / rule[3:]).is_file(), rule)
                        elif rule.startswith("--index-url "):
                            self.assertRegex(rule, r"^--index-url https://download\.pytorch\.org/whl/(cpu|cu128)$")
                        else:
                            self.assertRegex(rule, r"^[a-zA-Z0-9_.-]+==[a-zA-Z0-9_.+-]+$")
        self.assertEqual(lines(ROOT / "requirements.txt"), lines(MODULES["argos-data"] / "requirements.txt"))

    def test_rl_profiles_match_worker_pins_and_split_indices(self):
        ai = MODULES["argos-ai"]
        self.assertEqual(["-r modules/argos-ai/requirements-rl.txt"], lines(ROOT / "requirements-rl.txt"))
        for name in ("argos-ai", "argos-lab"):
            if name not in REPOS:
                continue
            with self.subTest(repository=name):
                pins = lines(REPOS[name] / "requirements-rl.txt")
                versions = {k.lower(): v for k, v in (line.split("==") for line in pins if not line.startswith("-r "))}
                expected = dict(PACKAGES)
                if name == "argos-lab":
                    expected.pop("safetensors")
                    expected.pop("packaging")
                self.assertEqual(expected, versions)
        for variant in ("cpu", "cu128"):
            expected = [f"--index-url https://download.pytorch.org/whl/{variant}", f"torch==2.11.0+{variant}"]
            for path in (ROOT, ai, LAB):
                if path == LAB and not (LAB / "argos_research_lab").is_dir():
                    continue
                self.assertEqual(expected, lines(path / f"requirements-rl-{variant}.txt"))
