"""Check delayed lab decisions and saved runs in an isolated Windows installation."""
from argparse import ArgumentParser
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from verify_phase1_ui import ROOT, command, isolated_app
from verify_phase2_ui import capture
from verify_phase3_ui import verify_paper
from verify_phase4_ui import result, verify_download


TIMING = dict(wait_ms=2000, compute_ms=1000, submit_ms=1000, cutoff_seq=None)
TOTALS = dict(train=432, validation=144, test=288)


def verify_delay(path):
    """Independently check the clocks and source prints in the browser download."""
    archive = json.loads(path.read_bytes())
    report = archive["summary"]
    assert report["version"] == "argos-lab.v2" and report["scenario"] == "delay"
    assert report["run_id"] == report["execution_id"] and report["timing"] == TIMING
    assert report["observations"] == {k: dict(ready=n, total=n) for k, n in TOTALS.items()}
    parse = datetime.fromisoformat
    ticks = {}
    for session in archive["dataset"]["sessions"]:
        ticks.update((tick["id"], tick) for tick in session["ticks"])
        for name in ("bars1", "bars5"):
            for bars in session[name].values():
                for bar in bars:
                    assert parse(bar["available"]) - parse(bar["occurred"]) == timedelta(seconds=1)
    for at, frame in archive["inputs"].items():
        close = parse(at)
        assert not frame["missing"]
        for key, seconds in (("input_cutoff", 2), ("decision_at", 3), ("order_at", 4)):
            assert parse(frame[key]) == close + timedelta(seconds=seconds), (at, key)
    fills = 0
    for log in archive["logs"].values():
        for step in log:
            frame = archive["inputs"][step["at"]]
            for key in ("input_cutoff", "decision_at", "order_at"):
                assert step[key] == frame[key], (step["id"], key)
            order = parse(step["order_at"])
            end = parse(step["at"]) + timedelta(minutes=5)
            for row in step["rows"]:
                if row["status"] != "filled":
                    continue
                tick = ticks[row["tick_id"]]
                assert tick["symbol"] == row["symbol"] and tick["price"] == row["price"]
                assert tick["occurred"] == row["filled_at"] and tick["available"] == row["observed_at"]
                assert order < parse(row["filled_at"]) <= parse(row["observed_at"]) < end, row["tick_id"]
                fills += 1
    assert fills > 0, "No fills to check"
    print(f"PASS v2 delay download, 864 observations and {fills} fills strictly after submission")


def open_lab(page):
    page.locator("#show-lab").click()
    expect(page.locator("#lab-history")).to_be_visible()


def clock_controls(page):
    if not page.locator("#lab-clock").evaluate("details => details.open"):
        page.locator("#lab-clock summary").click()
    for field in ("wait", "compute", "submit"):
        control = page.locator(f"#lab-{field}")
        expect(control).to_be_visible()
        expect(control).to_have_attribute("type", "number")
        expect(control).to_have_value(str(TIMING[field + "_ms"]))


def run(exe, browser, previous=None, screenshot=None):
    folder = exe.parent
    original = folder/"normal.json"
    delayed = folder/"delay.json"
    first = Path(shutil.copyfile(previous, folder/"Phase4.exe")) if previous else exe
    with isolated_app(first, browser) as page:
        command(page, "#paper")
        page.locator("#staged").check()
        paper = command(page, "[data-action=buy]")
        assert paper["reserved"] > 0
        page.locator("#show-lab").click()
        normal = result(page, "normal")
        assert normal["version"] == ("argos-lab.v1" if previous else "argos-lab.v2")
        verify_download(page, normal, original)
        verify_paper(page, paper)
    print("PASS saved normal run", normal["version"], normal["run_id"], flush=True)

    with isolated_app(exe, browser) as page:
        open_lab(page)
        assert result(page, "normal") == normal
        find = page.locator
        expect(find("#lab-history")).to_have_value(normal["run_id"])
        if previous:
            expect(find("#lab-observations")).to_contain_text("읽기 전용")
        find("#lab-scenario").select_option("delay")
        clock_controls(page)
        find("#lab-wait").fill("299999")
        find("#lab-run").click()
        expect(find("#lab-error")).to_contain_text("300,000ms")
        find("#lab-wait").fill("0")
        find("#lab-run").click()
        expect(find("#lab-error")).to_contain_text("1,000ms", timeout=30000)
        expect(find("#lab-download")).to_be_disabled()
        find("#lab-wait").fill("2000")
        find("#lab-run").click()
        delay = result(page, "delay")
        assert delay["run_id"] != normal["run_id"] and delay["data_digest"] != normal["data_digest"]
        expect(find("#lab-history")).to_have_value(delay["run_id"])
        observations = find("#lab-observations")
        expect(observations).to_be_visible()
        for text in ("432/432", "144/144", "288/288", "10:00:02", "10:00:03", "10:00:04"):
            expect(observations).to_contain_text(text)
        clock_controls(page)
        if screenshot:
            capture(page, screenshot)
        for width in (375, 768):
            page.set_viewport_size(dict(width=width, height=900))
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), width
            for name in ("lab-history", "lab-wait", "lab-compute", "lab-submit"):
                expect(find("#" + name)).to_be_visible()
        page.set_viewport_size(dict(width=1380, height=1024))
        print("PASS invalid timing, late input recovery and narrow screens")
        verify_download(page, delay, delayed)
        verify_delay(delayed)
        verify_paper(page, paper, restarted=True)

    with isolated_app(exe, browser) as page:
        open_lab(page)
        assert result(page, "delay") == delay
        history = page.locator("#lab-history")
        expect(history).to_have_value(delay["run_id"])
        restored = folder/"restored.json"
        verify_download(page, delay, restored)
        assert delayed.read_bytes() == restored.read_bytes()
        history.select_option(normal["run_id"])
        # GET /lab still returns the most recent run. Check the selected view and its actual export.
        expect(page.locator("#lab-result")).to_have_attribute("data-run-id", normal["run_id"])
        expect(page.locator("#lab-scenario")).to_have_value("normal")
        expect(history).to_have_value(normal["run_id"])
        expect(page.locator("#lab-error")).to_be_hidden()
        verify_download(page, normal, restored)
        assert original.read_bytes() == restored.read_bytes()
        verify_paper(page, paper, restarted=True)
    print("PASS restart, history selection, byte-identical downloads and unchanged paper reservation")


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("--exe", type=Path, default=ROOT/"Argos.exe")
    parser.add_argument("--previous", type=Path, help="Optional phase 4 executable for the original run")
    parser.add_argument("--screenshot", type=Path, help="Save a desktop screenshot of the delayed run")
    args = parser.parse_args()
    with TemporaryDirectory(prefix="argos-p451-ui-") as tmp, sync_playwright() as pw:
        binary = Path(shutil.copyfile(args.exe, Path(tmp)/"Argos.exe"))
        print("Argos.exe SHA256", hashlib.sha256(binary.read_bytes()).hexdigest(), flush=True)
        edge = pw.chromium.launch(channel="msedge", headless=True)
        try:
            run(binary, edge, args.previous, args.screenshot)
        finally:
            edge.close()
