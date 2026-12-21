"""Compose the independently runnable argos-* repositories, including frozen builds."""
from importlib import import_module
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1] / "modules"
REPOSITORIES = ("interface", "controller", "investment", "data", "trading", "ai")

# Only these local entry points are loadable. PyInstaller uses the same import list.
ENTRIES = {
    key: "modules.argos-" + key
    for key in (
        *(repo + ".run" for repo in REPOSITORIES),
        "controller.monitor", "controller.modes", "controller.scope", "data.market", "data.point_in_time",
        "investment.baseline", "trading.ledger", "trading.portfolio", "trading.execution", "trading.broker",
        "investment.selection", "data.sources", "ai.providers",
        "data.lab_data", "data.kiwoom", "data.quote_tape", "data.headlines", "ai.learning", "trading.performance",
        "investment.observation", "trading.rehearsal", "trading.kiwoom_orders", "trading.kiwoom_mock54",
        "controller.research_work", "ai.memory",
    )
}


def directory(name):
    if name not in REPOSITORIES:
        raise ValueError("Unknown ARGOS repository")
    return ROOT / ("argos-" + name)


def load(key):
    return import_module(ENTRIES[key])
