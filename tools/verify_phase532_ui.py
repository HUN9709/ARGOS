"""Read the existing default ARGOS tray app while Kiwoom mock observation runs.

Run once after the first tick, then repeat with --decision before stopping.
This probe never starts/stops ARGOS or subscribes to market data.
"""
from argparse import ArgumentParser
from contextlib import closing
import re
from urllib.parse import urlsplit


ORIGIN = "http://127.0.0.1:47831"
READS = {"/", "/scope", "/state", "/operations", "/feed", "/observation", "/favicon.ico"}
LOCK = "관찰 전용 · 외부 주문·정정·취소 차단"


def allowed(method, url):
    parts = urlsplit(url)
    return (method == "GET" and parts.scheme == "http" and parts.netloc == "127.0.0.1:47831"
            and not parts.query and (parts.path in READS or
                re.fullmatch(r"/(?:study46/)?[a-z0-9-]+\.(?:css|js)", parts.path) is not None))


def check(page, decision, expect, stage, *, partial=False):
    find = page.locator

    def metric(panel, title):
        return find("#" + panel).get_by_text(title, exact=True).locator("..").locator("dd")

    stage("dashboard")
    page.goto(ORIGIN + "/", wait_until="domcontentloaded")
    expect(find("#dashboard-view")).to_be_visible()
    expect(find("#dash-account")).to_contain_text("사용자 local · 계좌 default")
    expect(find("#dashboard-view").get_by_role("heading", name="키움 모의 시세", exact=True)).to_be_visible()
    expect(find("#dash-lock")).to_have_text(LOCK)
    expect(find("#dash-stop")).to_be_disabled()
    expect(find("#dash-guard")).to_have_text("감시 중")
    expect(metric("dash-workers", "관찰 상태")).to_have_text("수집 관찰 중")
    expect(metric("dash-workers", "미저장")).to_have_text(re.compile(r"[\d,]+건"))
    expect(find("#dash-storage")).to_contain_text("기록 저장소")

    stage("stream")
    for key, label in (("모의 키", "등록됨"), ("모의 인증", "성공"), ("실시간 구독", "승인")):
        expect(metric("dash-feed", key)).to_have_text(label)
    expect(find("#dash-pause")).to_be_empty()
    stamp = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}")
    tick = metric("dash-feed", "마지막 체결 수신")
    expect(tick).to_have_text(stamp)
    expect(metric("dash-feed", "마지막 저장")).to_have_text(stamp)
    expect(metric("dash-feed", "수신 지연")).to_contain_text(" ms")
    stage("tick-update")
    previous = tick.inner_text()
    expect(tick).not_to_have_text(previous, timeout=15000)
    expect(tick).to_have_text(stamp)
    if tick.inner_text() <= previous:
        raise ValueError
    if decision or partial:
        stage("dashboard-decision")
        expect(find("#dash-latest h3")).to_contain_text("005930")
        label = "보류" if partial else "유효 판단"
        expect(metric("dash-latest", label)).to_have_text(re.compile(r"[1-9][\d,]*건"), timeout=150000)

    stage("observation")
    find("#show-observation").click()
    expect(find("#observation-view")).to_be_visible()
    expect(find("#obs-health")).to_have_text("수집 관찰 중")
    expect(find("#obs-lock")).to_have_text(LOCK)
    expect(find("#obs-error")).to_be_empty()
    expect(find("#obs-stop")).to_be_enabled()
    for key in ("verify", "demo", "rehearse", "kiwoom_fixture"):
        expect(find("#obs-" + key)).to_be_disabled()
    if decision or partial:
        stage("decision-detail")
        expect(find("#obs-source")).to_contain_text("키움 모의 · 실수신 기록")
        expect(find("#obs-result")).to_be_visible()
        expect(metric("obs-metrics", label)).to_have_text(re.compile(r"[1-9][\d,]*건"))
        expect(metric("obs-metrics", "외부 요청")).to_have_text("0건")
        expect(find("#obs-symbol")).to_have_value("005930")
        selected = find("#obs-rows tr[data-selected=true]")
        expect(selected).to_be_visible()
        action = r"보류" if partial else r"(매수|매도|유지)"
        expect(metric("obs-detail", "판정")).to_have_text(re.compile(action + r" · .+"))
        expect(metric("obs-detail", "입력 마감")).to_contain_text("순번")
        expect(metric("obs-detail", "판단 ID")).to_have_text(selected.locator("button").get_attribute("data-row"))
    stage("return")
    find("#show-dashboard").click()
    expect(find("#dashboard-view")).to_be_visible()
    expect(metric("dash-feed", "실시간 구독")).to_have_text("승인")
    expect(find("#dash-lock")).to_have_text(LOCK)


def main():
    parser = ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--decision", action="store_true", help="Wait up to 150s for a valid 005930 decision.")
    mode.add_argument("--partial", action="store_true", help="Check the first deferred decision.")
    args = parser.parse_args()
    current = "playwright"
    errors = set()

    def stage(name):
        nonlocal current
        current = name

    def restrict(route):
        if allowed(route.request.method, route.request.url):
            route.continue_()
        else:
            errors.add("request-blocked")
            route.abort()

    def reject_socket(socket):
        errors.add("socket-blocked")
        socket.close()

    try:
        from playwright.sync_api import expect, sync_playwright

        with sync_playwright() as pw:
            stage("edge")
            with closing(pw.chromium.launch(channel="msedge", headless=True,
                                           args=["--disable-background-networking", "--no-proxy-server",
                                                 "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"])) as edge:
                with closing(edge.new_context(service_workers="block", accept_downloads=False)) as context:
                    context.route("**/*", restrict)
                    context.route_web_socket("**/*", reject_socket)
                    with closing(context.new_page()) as page:
                        page.set_default_timeout(10000)
                        page.on("pageerror", lambda _: errors.add("page-error"))
                        check(page, args.decision, expect, stage, partial=args.partial)
        if errors:
            raise ValueError
    except Exception:
        # Playwright diagnostics may contain profile identifiers or rendered account data.
        print("FAIL", current, *sorted(errors))
        return 1
    print("PASS", "decision" if args.decision else "partial" if args.partial else "stream",
          "dashboard observation tick-update GET-only")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
