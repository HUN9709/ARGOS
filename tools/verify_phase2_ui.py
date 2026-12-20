"""Exercise a frozen ARGOS release in Edge with no access to the default account."""
from argparse import ArgumentParser
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright

from verify_phase1_ui import ROOT, command, isolated_app


def capture(page, target):
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(path=str(target), full_page=True)


def compare_assets(base):
    interface = ROOT/"modules"/"argos-interface"
    for name in ("app.css", "app.js", "replay.css", "replay.js"):
        with urlopen(base+name, timeout=3) as r:
            assert r.read() == (interface/name).read_bytes(), name


def run(exe, browser, preview):
    with isolated_app(exe, browser) as page:
        compare_assets(page.url)
        find = page.locator
        command(page, "#paper")
        find("#staged").check()
        initial = command(page, "[data-action=buy]")
        expect(find("#paper-soi")).to_contain_text("삼성전자 (미체결)")

        def request(scenario, first=False):
            find = page.locator
            if not first:
                find("#replay-scenario").select_option(scenario)
            with page.expect_response(lambda r: "/replay?" in r.url) as event:
                find("#show-replay" if first else "#replay-run").click()
            response = event.value
            assert response.ok, response.status
            report = response.json()
            expect(find("#replay-result")).to_be_visible()
            expect(find("#replay-result")).to_have_attribute("data-scenario", scenario)
            expect(find("#replay-result")).to_have_attribute("data-run-id", report["run_id"])
            expect(find("#replay-orders tr")).to_have_count(6)
            return report

        normal = request("normal", True)
        assert normal["final"]["profit"] == -93114
        expect(find("#replay-initial")).to_contain_text("93,114")
        find("[data-symbol='005930'][aria-controls=replay-inputs]").click()
        expect(find("#replay-evidence")).to_contain_text("90,100")
        expect(find("#replay-news")).not_to_contain_text("생산 계획")
        expect(find("#replay-bars tr")).to_have_count(2)
        expect(find("#replay-bars")).not_to_contain_text("95,000")
        find("#replay-next").click()
        expect(find("#replay-news")).to_contain_text("10:01")
        expect(find("#replay-evidence")).to_contain_text("유지")
        expect(find("#replay-soi")).to_contain_text("삼성전자")
        find("[data-frame='2']").click()
        expect(find("#replay-evidence")).to_contain_text("목표 0%")
        expect(find("#replay-evidence")).to_contain_text("매도 10주")
        find("[data-frame='4']").click()
        expect(find("#replay-orders")).to_contain_text("미체결")
        expect(find("#replay-account")).to_contain_text("9,906,886")
        print("PASS paper SOI, closed bars, news time, held asset, exit, unavailable print and P&L")
        with page.expect_download() as event:
            find("#replay-download").click()
        file = exe.parent/"report.json"
        event.value.save_as(file)
        assert json.loads(file.read_text(encoding="utf-8")) == normal
        subprocess.run([sys.executable, "-B", str(ROOT/"argos_replay.py"), "--verify", file],
                       check=True, timeout=10)

        gap = request("gap")
        find("#replay-play").click()
        expect(find("[data-frame='1']")).to_have_attribute("aria-pressed", "true", timeout=5000)
        find("#replay-play").click()
        expect(find("#replay-issues")).to_contain_text("현대차")
        find("[data-symbol='005380'][aria-controls=replay-inputs]").click()
        expect(find("#replay-quality")).to_contain_text("누락 번호 3")
        assert not gap["frames"][1]["blocked"]
        if preview:
            capture(page, preview)
        find("#replay-next").click()
        expect(find("#replay-issues")).to_contain_text("자료 복구")
        risk = request("risk")
        find("[data-frame='1']").click()
        expect(find("#replay-issues")).to_contain_text("전체 신규 주문 차단")
        assert risk["frames"][1]["before"] == risk["frames"][1]["after"]
        find("#replay-next").click()
        expect(find("#replay-issues")).to_contain_text("자료 복구")
        print("PASS JSON export, automatic stepping, gap quarantine, account stop and recovery")

        find("#replay-interests").fill("999999")
        find("#replay-run").click()
        expect(find("#replay-error")).to_be_visible()
        find("#replay-interests").fill("035720")
        find("#replay-capacity").select_option("1")
        narrow = request("normal")
        assert narrow["frames"][0]["active"] == ["000660"] and narrow["interests"] == ["035720"]
        expect(find("#replay-soi")).to_contain_text("대기")
        for width in (1024, 768, 375):
            page.set_viewport_size({"width": width, "height": 820})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
        if preview:
            capture(page, preview.with_name("mobile-phase2.png"))
        find("#show-paper").click()
        expect(find("#paper-soi")).to_contain_text("삼성전자 (미체결)")
        preserved = page.evaluate("state")
        for key in ("revision", "cash", "count", "mode", "reserved", "open_orders", "soi"):
            assert initial[key] == preserved[key], key
        print("PASS invalid interests, SOI capacity, narrow views and original paper state")

    with isolated_app(exe, browser) as page:
        expect(page.locator("#paper-soi")).to_contain_text("삼성전자 (미체결)")
        repeated = request("normal", True)
        assert repeated["execution_id"] != normal["execution_id"]
        assert dict(repeated, execution_id=normal["execution_id"]) == normal
        expect(page.locator("#replay-run-id")).to_contain_text(repeated["execution_id"])
    history = exe.parent/"ARGOS"/"paper.sqlite3.replay.sqlite3"
    with closing(sqlite3.connect(history.as_uri()+"?mode=ro", uri=True)) as conn:
        assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 4
        assert conn.execute("SELECT count(*) FROM executions").fetchone()[0] == 5
    print("PASS identical results after restart, five executions and four distinct inputs")


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("--exe", type=Path, default=ROOT/"Argos.exe")
    parser.add_argument("--preview", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="argos-p2-ui-") as tmp, sync_playwright() as pw:
        exe = Path(shutil.copyfile(args.exe, Path(tmp)/"Argos.exe"))
        print("Argos.exe SHA256", hashlib.sha256(exe.read_bytes()).hexdigest(), flush=True)
        edge = pw.chromium.launch(channel="msedge", headless=True)
        try:
            run(exe, edge, args.preview)
        finally:
            edge.close()
