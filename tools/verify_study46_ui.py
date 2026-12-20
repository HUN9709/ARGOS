"""Exercise the packaged 4.6 panel twice in one disposable Windows profile."""
from argparse import ArgumentParser
import hashlib
from itertools import product
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from urllib.parse import urlparse

from verify_phase54_ui import api, click, expect, isolated_app, layout, sync_playwright
from verify_study46 import verify


def enter(page):
    requests = []
    page.on("request", lambda req: requests.append((urlparse(req.url), req.method)))
    page.set_default_timeout(16000)
    find = page.locator
    find("#show-studio").click()
    expect(find("#studio-view")).to_be_visible()
    find("#study46-panel > summary").click()
    expect(find("#study46-register")).to_be_visible()
    return requests


def register(page):
    find = page.locator
    expect(find("#study46-register")).to_be_enabled()
    expect(find("#study46-run")).to_be_disabled()
    initial = api(page, "/study46")
    assert initial["registration"] is None and initial["report"] is None
    assert initial["order_enabled"] is False and not initial["busy"]
    state = click(page, "#study46-register", "/study46")
    assert not state["error"] and state["order_enabled"] is False
    registration = state["registration"]
    assert registration["config"] == dict(policy="liquidate", capacity=4, latency_ms=0,
                                           impact_bps=0, min_trades=1, min_days=20, min_edge_bps=0)
    plan = registration["plan"]
    assert plan["source"] == "synthetic" and sum(map(len, plan["days"].values())) == 6
    expect(find("#study46-registration")).to_contain_text(registration["id"])
    expect(find("#study46-run")).to_be_enabled()
    find("#study46-capacity").fill("5")
    expect(find("#study46-run")).to_be_disabled()
    expect(find("#study46-config")).to_contain_text("4종목")
    assert api(page, "/study46")["registration"] == registration
    find("#study46-capacity").fill("4")
    expect(find("#study46-run")).to_be_enabled()
    print("PASS 4.6 registration required, frozen settings preserved, edited draft blocked", flush=True)
    return registration


def result(page):
    find = page.locator
    page.wait_for_function("""() => !document.querySelector('#study46-report').hidden
        || !!document.querySelector('#study46-error').textContent""", timeout=250000)
    expect(find("#study46-error")).to_be_empty()
    expect(find("#study46-export")).to_be_enabled()
    expect(find("#study46-ledger tr")).to_have_count(12)
    expect(find("#study46-comparison tr")).to_have_count(72)
    expect(find("#study46-cohort dd")).to_have_count(4)
    state = api(page, "/study46")
    assert not state["busy"] and not state["error"] and state["order_enabled"] is False
    report = state["report"]
    assert report["external_requests"] == 0 and report["promoted"] is False
    assert report["decision"] == "판정 불가" and report["reason"]
    expect(find("#study46-decision")).to_have_text(report["decision"])
    expect(find("#study46-reason")).to_have_text(report["reason"])
    expect(find("#study46-version")).to_contain_text(report["run_id"])
    strategies = ("hold", "rule", "trade_q", "risk_q")
    seeds = (7, 19, 43)
    assert sorted((r["strategy"], r["seed"]) for r in report["ledger"]) == sorted(product(strategies, seeds))
    actual = [(r["strategy"], r["seed"], r["mode"], r["cost_multiplier"]) for r in report["comparison"]]
    assert sorted(actual) == sorted(product(strategies, seeds, ("fixed", "retrained"), (0, 1, 2)))
    return report


def check_isolation(page, requests, paper, posts):
    assert all(url.hostname in ("127.0.0.1", None) for url, _ in requests)
    assert [url.path for url, method in requests if method == "POST"] == ["/study46"] * posts
    state = api(page, "/state")
    assert state["mode"] == "off" and not state["live_enabled"]
    assert all(state[k] == paper[k] for k in ("cash", "assets", "reserved", "count"))
    assert not api(page, "/gateway")["enabled"] and not api(page, "/feed")["connected"]
    assert not api(page, "/studio")["history"]


def run(binary, edge, screenshot):
    # isolated_app redirects LOCALAPPDATA, TMP and TEMP to the copy's folder.
    # Its finally block closes the page and stops only this test's process tree on failure.
    with isolated_app(binary, edge, start_dashboard=True) as page:
        paper = api(page, "/state")
        requests = enter(page)
        registration = register(page)
        started = click(page, "#study46-run", "/study46")
        assert not started["error"] and started["order_enabled"] is False
        report = result(page)
        layout(page)
        if screenshot:
            screenshot.parent.mkdir(exist_ok=True, parents=True)
            page.locator("#study46-panel").screenshot(path=screenshot)
        print("PASS 4.6 12 ledgers, 72 comparisons, five widths,", report["decision"], report["reason"], flush=True)
        with page.expect_download() as download:
            page.locator("#study46-export").click()
        assert download.value.suggested_filename == "argos-study46-" + report["run_id"] + ".json"
        archive = json.loads(download.value.path().read_bytes())
        assert archive["order_enabled"] is False and archive["registration"] == registration
        assert archive["report"] == report
        assert set(archive["models"]) == set(archive["ledgers"]) == {"0", "1", "2"}
        assert verify(download.value.path()) == report
        check_isolation(page, requests, paper, 2)
        print("PASS 4.6 JSON download matches the complete displayed report, no orders", flush=True)

    with isolated_app(binary, edge, start_dashboard=True) as page:
        requests = enter(page)
        restored = result(page)
        assert restored == report and api(page, "/study46")["registration"] == registration
        expect(page.locator("#study46-registration")).to_contain_text(registration["id"])
        check_isolation(page, requests, paper, 0)
        print("PASS 4.6 full report recovered after restart, paper account and studio unchanged", flush=True)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path, required=True)
    parser.add_argument("--screenshot", type=Path, help="Save the expanded result panel as a PNG file")
    args = parser.parse_args()
    if args.screenshot and args.screenshot.suffix.lower() != ".png":
        parser.error("--screenshot requires a .png path")
    with TemporaryDirectory(prefix="argos-study46-") as tmp, sync_playwright() as pw:
        exe = Path(shutil.copyfile(args.exe, Path(tmp) / "Argos.exe"))
        print("Argos.exe SHA256", hashlib.sha256(exe.read_bytes()).hexdigest(), flush=True)
        edge = pw.chromium.launch(channel="msedge", headless=True)
        try:
            run(exe, edge, args.screenshot)
        finally:
            edge.close()
