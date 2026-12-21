"""Check the active mock acceptance window or a restarted local app, without sending a command."""
from argparse import ArgumentParser
from contextlib import closing
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.verify_phase532_ui import ORIGIN, allowed


def run(mode):
    from playwright.sync_api import expect, sync_playwright
    denied = []
    def only_local(route):
        req = route.request
        if allowed(req.method, req.url) or (req.method == "GET" and req.url == ORIGIN + "/mock54"):
            route.continue_()
        else:
            denied.append(True)
            route.abort()

    with sync_playwright() as pw, closing(pw.chromium.launch(
            channel="msedge", headless=True,
            args=["--disable-background-networking", "--no-proxy-server",
                  "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"])) as browser:
        with closing(browser.new_context(service_workers="block", accept_downloads=False)) as context:
            context.route("**/*", only_local)
            context.route_web_socket("**/*", lambda socket: socket.close())
            page = context.new_page()
            page.set_default_timeout(8000)
            page.goto(ORIGIN + "/")
            find = page.locator
            if mode == "watch":
                expect(find("#mock54-banner")).to_be_visible()
                expect(find("#session-lock")).to_have_text("브라우저 주문 잠금")
                expect(find("#dash-feed")).to_contain_text("승인")
            else:
                expect(find("#mock54-banner")).to_be_hidden()
                expect(find("#session-lock")).to_have_text("외부 주문 잠금")
            find("#show-observation").click()
            find("#mock54 > summary").click()
            expect(find("#mock54-result")).to_be_visible()
            expect(find("#mock54-info")).to_contain_text("키움 모의")
            expect(find("#mock54-info")).to_contain_text("005930")
            expect(find("#mock54-limits")).to_contain_text("400,000")
            expect(find("#mock54-limits")).to_contain_text("잠금")
            if mode == "watch":
                expect(find("#mock54-status")).to_contain_text("새 장중 판단 대기")
                expect(find("#obs-stop")).to_be_enabled()
            if mode == "matched":
                expect(find("#mock54-status")).to_contain_text("대조 일치")
                expect(find("#mock54-orders tr")).to_have_count(4)
                for label in ("체결", "정정", "취소"):
                    expect(find("#mock54-orders")).to_contain_text(label)
                expect(find("#mock54-orders")).to_contain_text(re.compile(r"\*{4}\d{3}"))
                expect(find("#obs-stop")).to_be_disabled()
    if denied:
        raise ValueError


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("watch", "matched", "review"))
    mode = parser.parse_args().mode
    try:
        run(mode)
    except Exception as exc:
        print("FAIL", mode, type(exc).__name__, exc.__traceback__.tb_next.tb_lineno)
        raise SystemExit(1) from None
    print("PASS", mode, "GET-only")
