"""Test a copy of a Windows ARGOS build with Playwright and a disposable database."""
from argparse import ArgumentParser
from contextlib import contextmanager
from pathlib import Path
import hashlib
import os
import shutil
import socket
import subprocess
import tempfile
import time
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def isolated_app(binary, browser, *, profile_args=(), start_dashboard=False):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    folder = binary.parent
    env = dict(os.environ, LOCALAPPDATA=str(folder), TMP=str(folder), TEMP=str(folder))
    env.pop("PYTHONPATH", None)
    proc = subprocess.Popen([str(binary), "--headless", "--port", str(port), *profile_args],
                            env=env, cwd=folder, creationflags=subprocess.CREATE_NO_WINDOW)
    page = browser.new_page(viewport={"width": 1380, "height": 1024})
    page.set_default_timeout(6500)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("dialog", lambda dialog: dialog.accept())
    try:
        for _ in range(70):
            if proc.poll() is not None:
                raise RuntimeError(f"ARGOS startup failed: {proc.returncode}")
            try:
                with urlopen(url, timeout=.35) as response:
                    if b'content="offline"' not in response.read():
                        break
            except OSError:
                time.sleep(.1)
        page.goto(url)
        expect(page.locator("#link")).to_have_class("connected")
        if not start_dashboard and page.locator('#show-paper[aria-pressed="false"]').count():
            page.locator('#show-paper').click()
        yield page
        command(page, "[data-action=exit]")
        assert proc.wait(timeout=10) == 0
        assert not errors, errors
    finally:
        if proc.poll() is None:
            try:
                page.locator("[data-action=exit]").click(timeout=1800)
                proc.wait(timeout=6)
            except Exception:
                # This process and its PyInstaller child belong only to this test.
                if proc.poll() is None:
                    subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
        page.close()


def command(page, selector):
    with page.expect_response(lambda r: r.url.endswith("/command")) as event:
        page.locator(selector).click()
    response = event.value
    result = response.json()
    assert response.ok, (selector, result.get("error"))
    state = result["state"]
    if not state["exiting"]:
        page.wait_for_function("rev => state && state.revision === rev && !sending", arg=state["revision"])
    assert not state["live_enabled"]
    return state


def quote(page, price):
    page.locator("#repricing summary").click()
    page.locator("#quote-price").fill(str(price))
    return command(page, "[data-action=quote]")


def run(binary, browser, preview):
    with isolated_app(binary, browser) as page:
        assert command(page, "#paper")["paper_enabled"]
        page.locator("#scenarios summary").click()
        assert command(page, "[data-action=costs]")["fee_bps"] == 10
        page.locator("#staged").check()
        page.locator("#qty").fill("5")
        assert command(page, "[data-action=buy]")["reserved"] == 450450
        assert command(page, '[data-action=fill][data-qty="1"]')["fees"] == 90
        command(page, "[data-action=request_cancel]")
        quote(page, 80000)
        s = command(page, '[data-action=fill][data-qty="1"]')
        assert s["reserved"] == 270270 and s["assets"][0]["held"] == 2
        assert s["open_orders"][0]["status"] == "CANCELLING"
        print("PASS fee-inclusive reservation, partial and late fills", flush=True)

    with isolated_app(binary, browser) as page:
        expect(page.locator("#paper")).to_have_attribute("aria-checked", "false")
        s = command(page, "#paper")
        assert s["reserved"] == 270270 and s["assets"][0]["price"] == 80000
        assert command(page, "[data-action=confirm_cancel]")["reserved"] == 0
        quote(page, 100000)
        page.locator("#immediate").check()
        page.locator("#qty").fill("2")
        s = command(page, "[data-action=sell]")
        assert (s["day_profit"], s["fees"], s["taxes"]) == (29230, 370, 400)
        page.locator("[data-view=funding]").click()
        for sign in ("1", "-1"):
            page.locator("#cash-amount").fill("50000" if sign == "1" else "10000")
            s = command(page, f'[data-action=cash][data-sign="{sign}"]')
            assert s["day_profit"] == 29230
        assert s["daily_flow"] == 40000 and s["cash"] == 10069230
        expect(page.locator("#movements tr")).to_have_count(2)
        page.locator("[data-view=settling]").click()
        expect(page.locator("#settlements")).to_contain_text("199,400")
        page.locator("#scenarios summary").click()
        s = command(page, "[data-action=next_day]")
        assert not s["paper_enabled"] and s["day_profit"] == 0 and s["unsettled"] == 199400
        page.locator("[data-view=days]").click()
        expect(page.locator("#daily")).to_contain_text("29,230")
        s = command(page, "[data-action=next_day]")
        assert s["withdrawable"] == 10069230 and s["unsettled"] == 0
        print("PASS restart during cancel, funding, realized and daily P&L, settlement", flush=True)
        command(page, "#paper")
        page.locator("#test-symbol").select_option("000660")
        s = command(page, "[data-action=external]")
        assert s["open_orders"][0]["owner"] == "external"
        expect(page.locator("[data-action=request_cancel]")).to_have_count(0)
        command(page, "[data-action=fill]")
        page.locator("#test-symbol").select_option("005930")
        page.locator("#test-qty").fill("3")
        s = command(page, "[data-action=unknown]")
        assert s["locked"] and s["mode"] == "off"
        expect(page.locator("#stop")).to_be_visible()

    with isolated_app(binary, browser) as page:
        expect(page.locator("#paper")).to_be_disabled()
        s = command(page, "#stop [data-action=reconcile]")
        assert not s["locked"] and s["mode"] == "off" and s["count"] == 4
        assert len(s["open_orders"]) == 1 and s["open_orders"][0]["status"] == "OPEN"
        command(page, "#paper")
        s = command(page, '[data-action=fill][data-qty="1"]')
        assert s["count"] == 5
        quote(page, 105000)
        page.evaluate("window.scrollTo(0,0)")
        if preview:
            page.screenshot(path=str(preview), full_page=True)
        page.set_viewport_size({"width": 375, "height": 820})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        if preview:
            page.screenshot(path=str(preview.with_name("mobile-phase1.png")), full_page=True)
        print("PASS external and lost ACK, second restart, explicit approval, mobile", flush=True)


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("--exe", type=Path, default=ROOT / "Argos.exe")
    parser.add_argument("--preview", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="argos-ui-") as tmp, sync_playwright() as pw:
        exe = Path(shutil.copyfile(args.exe, Path(tmp) / "Argos.exe"))
        print("Argos.exe SHA256", hashlib.sha256(exe.read_bytes()).hexdigest(), flush=True)
        edge = pw.chromium.launch(channel="msedge", headless=True)
        try:
            run(exe, edge, args.preview)
        finally:
            edge.close()
