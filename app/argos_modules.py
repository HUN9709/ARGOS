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
        "data.sessions", "data.kiwoom_us", "data.alpaca_us", "trading.us_book", "trading.us_fees",
        "data.market_context", "data.kr_indices", "data.global_indices",
        "controller.recipes", "ai.theme_suggest", "ai.theme_intent", "investment.theme_candidates", "data.theme_catalog",
        "ai.policy_artifact", "investment.policy_signal", "trading.policy_book",
        "data.book_feed", "investment.microstructure", "ai.jev", "data.depth_codec",
    )
}


def directory(name):
    if name not in REPOSITORIES:
        raise ValueError("Unknown ARGOS repository")
    return ROOT / ("argos-" + name)


def load(key):
    return import_module(ENTRIES[key])
