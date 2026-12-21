"""Open an idle default tray and click only the Kiwoom mock balance read button."""
from argparse import ArgumentParser
from contextlib import closing
from pathlib import Path
import sys
from time import monotonic, sleep

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import verify_phase532_live as tray
from tools.verify_phase532_ui import allowed, ORIGIN


def run():
    from playwright.sync_api import sync_playwright, expect
    posts, denied = [], []

    def route(request):
        item = request.request
        if (allowed(item.method, item.url) or
                (item.method == "GET" and item.url == ORIGIN + "/mock54")):
            return request.continue_()
        if (item.method == "POST" and item.url == ORIGIN + "/mock54/balance"
                and item.post_data_json == {"action":"refresh"} and not posts):
            posts.append(True)
            return request.continue_()
        denied.append(True)
        request.abort()

    with tray.app() as (api, hwnd, count):
        initial = api.fetch("/mock54")
        with sync_playwright() as pw, closing(pw.chromium.launch(
                channel="msedge", headless=True,
                args=["--disable-background-networking", "--no-proxy-server",
                      "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"])) as edge:
            with closing(edge.new_context(service_workers="block", accept_downloads=False)) as context:
                context.route("**/*", route)
                context.route_web_socket("**/*", lambda ws: ws.close())
                page = context.new_page()
                page.set_default_timeout(12000)
                page.goto(ORIGIN)
                page.locator("#dash-mock54").click()
                expect(page.locator("#mock54")).to_have_attribute("open","")
                refresh = page.locator("#mock54-refresh")
                expect(refresh).to_be_enabled()
                tray.check(not posts, "unexpected refresh")
                with page.expect_response(lambda r: r.url.endswith("/mock54/balance")) as event:
                    refresh.click()
                tray.check(event.value.status == 202, "refresh")
                deadline = monotonic()+25
                while monotonic() < deadline:
                    data = api.fetch("/mock54")
                    if not data["balance_busy"]:
                        break
                    sleep(.25)
                tray.check(not data["balance_error"] and not data["balance_busy"] and
                           data["balance_at"] != initial["balance_at"], "balance")
                metrics = page.locator("#mock54-balance")
                for label, key in [("현재 예수금","deposit"),("D+2 추정예수금","cash"),
                                   ("주문 가능액","available"),("005930 보유","held"),
                                   ("005930 매도 가능","sellable")]:
                    tray.check(type(data[key]) is int, "missing")
                    value = metrics.get_by_text(label,exact=True).locator("..").locator("dd")
                    expect(value).to_contain_text(format(data[key],","),timeout=15000)
                expect(refresh).to_be_enabled()
        tray.check(posts == [True] and not denied and tray.locked(api) == count and
                   initial["orders"] == data["orders"], "changed")
        tray.log(balance_refresh=True, values_matched=5, manual_reads=1, new_orders=0)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--exe",type=Path,required=True)
    parser.add_argument("--kiwoom-mock-read",action="store_true",required=True)
    tray.EXE = parser.parse_args().exe.resolve()
    try:
        run()
    except Exception as exc:
        tray.failure(exc)
        raise SystemExit(1) from None
