"""Compose the independently runnable argos-* repositories, including frozen builds."""
from importlib import import_module
from pathlib import Path


ROOT = Path(__file__).resolve().parent / "modules"
REPOSITORIES = ("interface", "controller", "investment", "data", "trading", "ai")

# Only these local entry points are loadable. PyInstaller uses the same import list.
ENTRIES = {
    key: "modules.argos-" + key
    for key in (
        *(repo + ".run" for repo in REPOSITORIES),
        "controller.monitor", "controller.modes", "data.market",
        "trading.ledger", "trading.portfolio",
    )
}


def directory(name):
    if name not in REPOSITORIES:
        raise ValueError("Unknown ARGOS repository")
    return ROOT / ("argos-" + name)


def load(key):
    return import_module(ENTRIES[key])
