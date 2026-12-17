"""Check the frozen comparison desk in Edge using an isolated local paper account."""
from argparse import ArgumentParser
import hashlib
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright

from verify_phase1_ui import ROOT, command, isolated_app
from verify_phase2_ui import capture


def samsung(report):
    return next(r for r in report["frames"][0]["rows"] if r["symbol"] == "005930")


def request(page, action="read", scenario="normal"):
    control = "#show-compare" if action == "read" else "#compare-" + action
    with page.expect_response(lambda r: r.url.endswith("/compare")) as event:
        page.locator(control).click()
    response = event.value
    body = response.json()
    assert response.ok, (action, response.status, body.get("error"))
    report = body["report"]
    assert report["external_calls"] == 0 and report["source"] == "fixture"
    assert report["scenario"] == scenario
    assert report["recipe"]["provider"] != report["shadow_recipe"]["provider"]
    result = page.locator("#compare-result")
    expect(result).to_have_attribute("data-run-id", report["run_id"])
    expect(result).to_have_attribute("data-version", str(body["version"]))
    expect(result).to_have_attribute("data-scenario", scenario)
    expect(result).to_be_visible()
    expect(page.locator("#compare-error")).to_be_hidden()
    expect(page.locator("#compare-download")).to_be_enabled()
    for frame in report["frames"]:
        for row in frame["rows"]:
            primary, shadow = row["primary"], row["shadow"]
            if shadow:
                assert not shadow.get("order_id")
                if primary:
                    assert primary["event_id"] == shadow["event_id"]
            if row["status"] == "filled" and row["side"] == "buy":
                assert row["symbol"] in frame["candidates"]
                assert row["review"]["passed"] and row["qty"] <= row["approved_qty"]
    return body


def verify_download(page, report, path):
    with page.expect_download() as event:
        page.locator("#compare-download").click()
    event.value.save_as(path)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["run_id"] == report["run_id"] and saved == report


def verify_paper(page, expected, restarted=False):
    page.locator("#show-paper").click()
    expect(page.locator("#paper-soi")).to_contain_text("삼성전자 (미체결)")
    # Read the server again. Checking only the last dashboard paint can miss side effects.
    actual = page.evaluate("""async () => {
        const token = document.querySelector('meta[name="argos-session"]').content;
        const r = await fetch('/state', {headers: {'X-Argos-Session':token}});
        return await r.json();
    }""")
    for key in ("cash", "count", "available", "reserved", "open_orders", "soi", "assets"):
        assert expected[key] == actual[key], key
    assert not actual["live_enabled"]
    if restarted:
        assert actual["mode"] == "off"
    else:
        assert expected["revision"] == actual["revision"] and expected["mode"] == actual["mode"]


def run(exe, browser, preview):
    with isolated_app(exe, browser) as page:
        for asset in ("compare.js", "compare.css"):
            with urlopen(page.url + asset, timeout=3) as response:
                assert response.read() == (ROOT/"modules"/"argos-interface"/asset).read_bytes(), asset
        find = page.locator
        command(page, "#paper")
        find("#staged").check()
        paper = command(page, "[data-action=buy]")
        assert paper["reserved"] > 0
        initial = request(page)
        assert initial["active"]["provider"] == "openai" and initial["active"]["mode"] == "sequential"
        assert not initial["can_rollback"]
        expect(find("#compare-primary")).to_contain_text("GPT")
        expect(find("#compare-shadow")).to_contain_text("Claude")
        expect(find("#compare-shadow")).to_contain_text("주문 권한 없음")
        expect(find("#compare-picks [data-pick='005930']")).to_have_attribute("aria-pressed", "true")
        expect(find("#compare-evidence li")).to_have_count(3)
        expect(find("#compare-stage")).to_contain_text("순차 판단")
        expect(find("#compare-rollback")).to_be_disabled()
        expect(find("#compare-rows tr")).to_have_count(6)
        assert samsung(initial["report"])["review"]["passed"]
        find("#compare-picks [data-pick='035420']").click()
        expect(find("#compare-evidence li")).to_have_count(0)
        find("#compare-timeline [data-step='1']").click()
        expect(find("#compare-evidence")).to_contain_text("10:01")
        print("PASS isolated sequential comparison, shadow access, event grouping and delayed input")

        find("#compare-mode").select_option("weighted")
        find("#compare-weight").fill("30")
        blocked = request(page, "preview")
        row = samsung(blocked["report"])
        assert row["primary"]["score"] == -.8 and row["trade_score"] == .6
        assert row["review"]["score"] == .18 and not row["review"]["passed"]
        assert row["order_id"] is None and row["qty"] == 0
        expect(find("#compare-score")).to_have_text("+0.18")
        expect(find("#compare-pass")).to_have_text("보류")
        expect(find("#compare-selection-share")).to_have_text("30%")
        verify_download(page, blocked["report"], exe.parent/"preview.json")
        if preview:
            capture(page, preview)
        for width in (1024, 768, 375):
            page.set_viewport_size({"width": width, "height": 820})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
        if preview:
            capture(page, preview.with_name("mobile-phase3.png"))
        page.set_viewport_size({"width": 1380, "height": 1024})
        find("#compare-weight").fill("20")
        passed = request(page, "preview")
        row = samsung(passed["report"])
        assert row["review"]["score"] == .32 and row["review"]["passed"]
        assert row["qty"] == 10 and row["price"] == 90100
        expect(find("#compare-score")).to_have_text("+0.32")
        expect(find("#compare-pass")).to_have_text("다음 심사")
        print("PASS 30% => 0.18 hold, 20% => 0.32 review with cap, JSON and narrow screens")

        for scenario in ("timeout", "invalid", "expired", "mismatch"):
            find("#compare-scenario").select_option(scenario)
            expect(find("#compare-apply")).to_be_disabled()
            trial = request(page, "preview", scenario)
            assert trial["version"] == initial["version"] and trial["active"] == initial["active"]
            row = samsung(trial["report"])
            assert not row["review"]["passed"] and row["order_id"] is None
            assert row["shadow"]["status"] == "ok"
            expect(find("#compare-pass")).to_have_text("보류")
            expect(find("#compare-review")).to_have_text(row["review"]["reason"])
        find("#compare-scenario").select_option("normal")
        find("#compare-provider").select_option("anthropic")
        find("#compare-mode").select_option("sequential")
        applied = request(page, "apply")
        assert applied["version"] == initial["version"] + 1
        assert applied["active"]["provider"] == "anthropic" and applied["can_rollback"]
        expect(find("#compare-primary")).to_contain_text("Claude")
        expect(find("#compare-shadow")).to_contain_text("GPT")
        verify_paper(page, paper)
        print("PASS four quarantined scenarios, provider change and independent paper reservations")

    with isolated_app(exe, browser) as page:
        persisted = request(page)
        assert persisted == applied
        restored = request(page, "rollback")
        assert restored["version"] == applied["version"] + 1
        assert restored["active"] == initial["active"]
        assert restored["history"][:-1] == applied["history"]
        assert restored["report"]["final"] == initial["report"]["final"]
        expect(page.locator("#compare-primary")).to_contain_text("GPT")
        expect(page.locator("#compare-history tr")).to_have_count(len(restored["history"]))
        verify_download(page, restored["report"], exe.parent/"restored.json")
        verify_paper(page, paper, restarted=True)
    print("PASS restart, verified rollback as new version, retained history and unchanged paper state")


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("--exe", type=Path, default=ROOT/"Argos.exe")
    parser.add_argument("--preview", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="argos-p3-ui-") as tmp, sync_playwright() as pw:
        exe = Path(shutil.copyfile(args.exe, Path(tmp)/"Argos.exe"))
        print("Argos.exe SHA256", hashlib.sha256(exe.read_bytes()).hexdigest(), flush=True)
        edge = pw.chromium.launch(channel="msedge", headless=True)
        try:
            run(exe, edge, args.preview)
        finally:
            edge.close()
