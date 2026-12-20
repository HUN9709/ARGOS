"""Exercise the staged Windows binary in Edge, isolated from all real user accounts."""
from argparse import ArgumentParser
import hashlib
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright
from verify_phase1_ui import ROOT, command, isolated_app
from verify_phase2_ui import capture
from verify_phase452_ui import api


def enter(page):
    for name in ("broker.js", "broker.css"):
        with urlopen(page.url + name, timeout=3) as source:
            assert source.read() == (ROOT / "modules" / "argos-interface" / name).read_bytes()
    page.locator("#show-broker").click()
    expect(page.locator("#broker-content")).to_be_visible()
    return api(page, "/gateway")


def click(page, control):
    selector = "#broker-" + control if not control.startswith("[") else control
    with page.expect_response(lambda r: r.url.endswith("/gateway") and r.request.method == "POST") as event:
        page.locator(selector).click()
    response = event.value
    state = response.json()
    assert response.ok, (selector, state.get("error"))
    expect(page.locator("#broker-clock")).to_have_text(f'T+{state["now"]}초')
    expect(page.locator("#broker-refresh")).to_be_enabled()
    expect(page.locator("#broker-status")).to_be_empty()
    assert state["environment"] == "local-mock"
    return state


def run(binary, browser, previous, screenshot):
    old = Path(shutil.copyfile(previous, binary.parent/"Phase452.exe")) if previous else binary
    with isolated_app(old, browser) as page:
        command(page, "#paper")
        page.locator("#staged").check()
        paper = command(page, "[data-action=buy]")
        assert paper["reserved"] == 90000
    with isolated_app(binary, browser) as page:
        find = page.locator
        assert api(page, "/state")["reserved"] == 90000
        s = enter(page)
        assert not s["enabled"] and not s["orders"] and s["cash"] == 10_000_000
        expect(find("#broker-buy")).to_be_disabled()
        click(page, "send")
        find("#broker-qty").fill("6")
        assert click(page, "buy")["reserved"] == 540540
        expect(find("#broker-buy")).to_be_disabled()
        s = click(page, "advance")
        original = s["orders"][0]["request_id"]
        click(page, "[data-broker=fill]")
        find("[data-broker=price]").fill("89000")
        click(page, "[data-broker=amend]")
        assert click(page, "[data-broker=fill]")["reserved"] == 360360
        s = click(page, "advance")
        assert s["orders"][0]["parent_id"] == original and s["reserved"] == 356356
        click(page, "[data-broker=cancel]")
        find("[data-broker=qty]").fill("2")
        assert click(page, "[data-broker=fill]")["reserved"] == 178178
        assert click(page, "advance")["reserved"] == 0
        print("PASS 4.5.2 upgrade, partial matches before amendment and cancellation", flush=True)
        find("#broker-symbol").select_option("000660")
        find("#broker-qty").fill("3")
        find("#broker-ack").select_option("lost_partial")
        click(page, "buy")
        s = click(page, "advance")
        assert s["orders"][0]["status"] == "UNKNOWN" and s["reserved"] == 600600
        expect(find("#broker-send")).to_be_disabled()
        find("#broker-fault").select_option("incomplete")
        click(page, "inject")
        click(page, "reconcile")
        assert click(page, "advance")["reserved"] == 600600
        click(page, "recover")
        click(page, "reconcile")
        s = click(page, "advance")
        assert s["can_enable"] and s["reserved"] == 400400 and s["positions"]["000660"] == 1
        click(page, "send")
        find("#broker-ack").select_option("normal")
        find("#broker-qty").fill("1")
        if screenshot:
            capture(page, screenshot)
        for width in (375, 768, 1024, 1380):
            page.set_viewport_size(dict(width=width, height=970))
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
            expect(find("#broker-log")).to_be_visible()
        print("PASS lost partial, incomplete query retains 600600, recovery, four widths", flush=True)
        for symbol in ("005930", "000660"):
            find("#broker-watch-" + symbol).uncheck()
        find("#broker-capacity").select_option("1")
        s = click(page, "apply")
        assert len(s["watch"]["missing"]) == 1 and not s["can_send"]
        find("#broker-capacity").select_option("2")
        click(page, "apply")
        click(page, "reconcile")
        click(page, "advance")
        click(page, "send")
        click(page, "send")
        expect(find("#broker-buy")).to_be_disabled()
        late = click(page, "[data-broker=fill]")
        duplicate = click(page, "duplicate")
        assert duplicate["positions"] == late["positions"] == {"005930":4, "000660":2}
        assert duplicate["counts"]["fills"] == 5
        assert duplicate["cash"] == 9241242 and duplicate["reserved"] == 200200
        assert duplicate["counts"]["sent"] == 4
        assert api(page, "/state")["reserved"] == 90000
        print("PASS mandatory coverage, pause and duplicate late fill, paper account isolated", flush=True)
    with isolated_app(binary, browser, profile_args=("--account", "separate")) as page:
        assert not enter(page)["orders"]
    with isolated_app(binary, browser) as page:
        assert enter(page)["needs_reconcile"]
        expect(page.locator("#broker-send")).to_be_disabled()
        for _ in range(2):
            click(page, "reconcile")
            restored = click(page, "advance")
            for key in ("cash", "available", "reserved", "positions", "fees", "taxes", "orders"):
                assert restored[key] == duplicate[key], key
            assert not restored["enabled"] and restored["counts"]["sent"] == 4
            assert restored["counts"]["fills"] == 5
        assert not api(page, "/state")["live_enabled"]
        print("PASS profile isolation, restart, two matching queries, no resend", flush=True)


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("--exe", type=Path, default=ROOT/"Argos.exe")
    parser.add_argument("--previous", type=Path)
    parser.add_argument("--screenshot", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="argos-p51-") as tmp, sync_playwright() as pw:
        binary = Path(shutil.copyfile(args.exe, Path(tmp)/"Argos.exe"))
        print("Argos.exe SHA256", hashlib.sha256(binary.read_bytes()).hexdigest(), flush=True)
        edge = pw.chromium.launch(channel="msedge", headless=True)
        try:
            run(binary, edge, args.previous, args.screenshot)
        finally:
            edge.close()
