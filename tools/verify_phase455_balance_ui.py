"""Offline release UI check. Serve a synthetic refresh at the browser boundary."""
from argparse import ArgumentParser
from contextlib import closing
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright
from verify_phase1_ui import isolated_app


def verify(page):
    origin = page.url.rstrip("/")
    posts, denied = [], []
    values = dict(deposit=2_000_000, cash=1_997_000, available=1_991_000, held=7, sellable=4,
                  balance_at="2026-12-21T10:00:30+09:00")
    saved = {}

    def control(route):
        item = route.request
        if item.method == "GET" and item.url.startswith(origin + "/"):
            if item.url != origin + "/mock54":
                return route.continue_()
            if not saved:
                saved.update(route.fetch().json())
            return route.fulfill(json={**saved, **(values if posts else {})})
        if (item.method == "POST" and item.url == origin + "/mock54/balance"
                and item.post_data_json == {"action": "refresh"} and not posts and saved):
            posts.append(True)
            return route.fulfill(status=202, json={**saved, "balance_busy": True})
        denied.append(True)
        return route.abort()

    page.route("**/*", control)
    try:
        find = page.locator
        find("#dash-mock54").click()
        expect(find("#mock54")).to_have_attribute("open", "")
        button = find("#mock54-refresh")
        expect(button).to_be_enabled()
        expect(find("#mock54-balance")).to_be_hidden()
        assert not posts and not saved["orders"] and saved["locked"]
        button.click()
        panel = find("#mock54-balance")
        expect(panel).to_be_visible(timeout=15000)
        for label, key in (("현재 예수금", "deposit"), ("D+2 추정예수금", "cash"),
                           ("주문 가능액", "available"), ("005930 보유", "held"),
                           ("005930 매도 가능", "sellable")):
            field = panel.get_by_text(label, exact=True).locator("..").locator("dd")
            expect(field).to_contain_text(format(values[key], ","))
        expect(button).to_be_enabled()
        expect(find("#session-lock")).to_have_text("외부 주문 잠금")
        assert posts == [True] and not denied
        print("PASS five synthetic values, one intercepted refresh, no broker requests", flush=True)
    finally:
        page.unroute("**/*", control)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Assertions must be enabled.")
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path, required=True)
    data = parser.parse_args().exe.read_bytes()
    print("Argos.exe SHA256", hashlib.sha256(data).hexdigest(), flush=True)
    with TemporaryDirectory(prefix="argos-455-balance-") as temp, sync_playwright() as pw:
        exe = Path(temp) / "Argos.exe"
        exe.write_bytes(data)
        with closing(pw.chromium.launch(channel="msedge", headless=True,
                     args=["--disable-background-networking", "--no-proxy-server",
                           "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"])) as edge:
            with isolated_app(exe, edge, start_dashboard=True) as page:
                verify(page)
