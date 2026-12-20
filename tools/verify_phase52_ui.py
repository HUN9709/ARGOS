"""Verify Windows capture and replay with isolated ledgers, synthetic data and no broker calls."""
from argparse import ArgumentParser
import hashlib
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import time
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright
from verify_phase1_ui import ROOT, command, isolated_app
from verify_phase2_ui import capture
from verify_phase452_ui import api
from verify_phase52_paste import SW_MINIMIZE, uncovered, windows_api
from verify_windows import HOST, launch, test_window


def enter(page):
    for name in ("feed.css", "feed.js"):
        with urlopen(page.url + name, timeout=4) as item:
            assert item.read() == (ROOT / "modules" / "argos-interface" / name).read_bytes()
    page.locator("#show-feed").click()
    expect(page.locator("#feed-sample")).to_be_enabled()
    expect(page.locator("#feed-error")).to_be_hidden()
    expect(page.locator("#feed-fetch")).to_be_disabled()
    expect(page.locator("#feed-stream")).to_be_disabled()
    return api(page, "/feed")


def request(page, button):
    with page.expect_response(lambda r: r.url.endswith("/feed") and r.request.method == "POST") as event:
        page.locator("#feed-" + button).click()
    assert event.value.ok
    expect(page.locator("#feed-sample")).to_be_enabled(timeout=9000)
    expect(page.locator("#feed-error")).to_be_hidden()
    state = api(page, "/feed")
    assert not state["busy"] and not state["error"] and not state["connected"]
    report = state["report"]
    expect(page.locator("#feed-result")).to_have_attribute("data-run-id", report["run_id"])
    if button == "replay":
        assert report["verified"]
        expect(page.locator("#feed-verified")).to_have_text(
            "재생 일치" if report.get("format") else "이전 형식 재생 일치")
    return report


def check_registration_help(page):
    # Use a fresh tab without the test harness's automatic confirmation handler.
    tab = page.context.browser.new_page()
    tab.set_default_timeout(6500)
    dialogs, posts = [], []

    def cancel(dialog):
        dialogs.append(dialog.message)
        dialog.dismiss()

    tab.on("dialog", cancel)
    tab.on("request", lambda req: posts.append(req.method) if req.method == "POST" else None)
    try:
        tab.goto((ROOT / "modules/argos-interface/dashboard.html").as_uri() + "#broker")
        expect(tab.locator("#content")).to_contain_text("키 붙여넣기")
        expect(tab.locator("a.feed-link")).to_have_count(0)
        tab.goto(page.url + "dashboard.html#broker")
        tab.locator("a.feed-link").click()
        expect(tab.locator("#show-feed")).to_have_attribute("aria-pressed", "true")
        tab.locator("#feed-settings").click()
        expect(tab.locator("#settings-view")).to_contain_text("계좌 APP KEY 관리")
        expect(tab.locator("#settings-view input[type=password]")).to_have_count(0)
        for name in ("paste", "register"):
            button = tab.locator("#feed-" + name)
            expect(button).to_be_enabled()
            button.click()
        assert len(dialogs) == 2 and all("모의투자 APP KEY 관리" in text for text in dialogs)
        assert all("계좌 APP KEY 관리" in text for text in dialogs)
        assert not api(tab, "/feed")["registered"] and not posts
        print("PASS dashboard, paste/file confirmations, cancellation without POST", flush=True)
    finally:
        tab.close()


def check_tray_dialog(binary, browser):
    """Only minimize the dialog of the newly copied test exe. Never read any edits."""
    user = windows_api()
    with launch(binary.parent / "tray", binary.read_bytes(), True) as (_, exe, _, client, _):
        page = browser.new_page(viewport={"width": 1100, "height": 950})
        page.set_default_timeout(6500)
        page.on("dialog", lambda dialog: dialog.accept())

        def window():
            return test_window(exe, "#32770", "ARGOS · 키움 모의투자 키 등록")

        def wait_for(check, message):
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                if check():
                    return
                page.wait_for_timeout(75)
            raise AssertionError(message)

        def send(button, action):
            revision = api(page, "/feed")["revision"]
            with page.expect_response(lambda r: r.url.endswith("/feed") and r.request.method == "POST") as reply:
                button.click()
            response = reply.value
            assert response.status == 202
            assert response.request.post_data_json == {"action": action, "revision": revision}

        try:
            page.goto(f"http://{HOST}:{client.port}/#settings")
            paste, cancel = page.locator("#feed-paste"), page.locator("#feed-cancel-paste")
            expect(paste).to_be_enabled()
            expect(cancel).to_be_hidden()
            send(paste, "paste")
            expect(paste).to_have_text("입력 창 다시 보기")
            expect(cancel).to_be_enabled()
            expect(page.locator("#feed-key-info")).to_contain_text("Alt+Tab")
            wait_for(window, "native dialog not created")
            hwnd = window()
            page.wait_for_timeout(1100)
            assert uncovered(user, hwnd), "new dialog was behind another window"
            assert user.ShowWindowAsync(hwnd, SW_MINIMIZE)
            wait_for(lambda: user.IsIconic(hwnd), "test dialog did not minimize")
            send(paste, "show_paste")
            wait_for(lambda: uncovered(user, hwnd), "restore failed")
            page.wait_for_timeout(1100)
            assert window() == hwnd and uncovered(user, hwnd), "restored dialog disappeared"
            send(cancel, "cancel_paste")
            expect(paste).to_have_text("키 붙여넣기")
            expect(cancel).to_be_hidden()
            status = api(page, "/feed")
            assert not window() and not status["busy"] and not status["registered"] and not status["connected"]
            assert api(page, "/state")["mode"] == "off"
            print("PASS tray: native dialog visible, minimized, restored by UI and cancelled without saving", flush=True)
        finally:
            page.close()


def run(binary, browser, previous, screenshot, previous_feed=None):
    old = Path(shutil.copyfile(previous, binary.parent/"Phase51.exe")) if previous else binary
    with isolated_app(old, browser) as page:
        command(page, "#paper")
        page.locator("#staged").check()
        paper = command(page, "[data-action=buy]")
        assert paper["reserved"] == 90000
    if previous_feed:
        old_feed = Path(shutil.copyfile(previous_feed, binary.parent/"Phase52.exe"))
        with isolated_app(old_feed, browser) as page:
            page.locator("#show-feed").click()
            legacy = request(page, "sample")
            assert "format" not in legacy
    with isolated_app(binary, browser) as page:
        check_registration_help(page)
        s = enter(page)
        assert not s["registered"] and s["required"] == ["005930"]
        find = page.locator
        assert not s["live"]["order_enabled"] and not s["live"]["subscribed"]
        expect(find("#feed-auth")).to_have_text("미확인")
        expect(find("#feed-delay")).to_have_text("미측정")
        expect(find("#feed-order")).to_contain_text("차단")
        if previous_feed:
            assert s["report"] == legacy
            expect(find("#feed-checkpoint")).to_contain_text("이전 형식")
            expect(find("#feed-filter")).to_be_disabled()
            expect(find("#feed-apply")).to_be_disabled()
            assert request(page, "replay") == dict(legacy, verified=True)
            print("PASS actual 5.2 archive verified, strict use and wait suggestion disabled", flush=True)
        else:
            assert not s["recent"]
        find("#feed-capacity").fill("1")
        find("#feed-risk").fill("000660")
        expect(find("#feed-sample")).to_be_disabled()
        find("#feed-capacity").fill("2")
        normal = request(page, "sample")
        assert normal["source"] == "normal" and normal["stats"]["bars"] == 6
        assert all(b["eligible"] for b in normal["bars"])
        assert "pending" in normal["plan"]["reasons"]["005930"]
        assert request(page, "replay") == dict(normal, verified=True)
        print("PASS 5.1 upgrade, required coverage, normal session and replay", flush=True)
        find("#feed-scenario").select_option("gap")
        gap = request(page, "sample")
        stats = gap["stats"]
        assert [stats[k] for k in ("gaps", "missing", "duplicates", "corrections")] == [1,2,1,1]
        assert stats["p95_ms"] == 350 and stats["suggested_wait_ms"] is None
        assert gap["format"] == "feed.v2" and gap["last_seq"] == 31
        assert sum(d["eligible"] for d in gap["decisions"]) == 4
        expect(find("#feed-quality tr")).to_have_count(2)
        expect(find("#feed-decisions tr")).to_have_count(3)
        expect(find("#feed-checkpoint")).to_contain_text("마지막 순번 31")
        assert sum(b["historical"] and not b["eligible"] for b in gap["bars"]) == 2
        assert request(page, "replay") == dict(gap, verified=True)
        expect(find("#feed-rows tr")).to_have_count(3)
        find("#feed-gaps summary").click()
        expect(find("#feed-intervals li")).to_have_count(1)
        if screenshot:
            capture(page, screenshot)
        find("#feed-filter").select_option("excluded")
        expect(find("#feed-rows tr")).to_have_count(1)
        # Both instruments are mandatory. The demo corrects the last code in subscription order.
        corrected, = [b for b in gap["bars"] if b["version"] == 2]
        assert corrected["symbol"] == gap["plan"]["active"][-1]
        find("#feed-symbol").select_option(corrected["symbol"])
        expect(find("#feed-rows")).to_contain_text("v2")
        find("#feed-filter").select_option("eligible")
        expect(find("#feed-rows tr")).to_have_count(2)
        expect(find("#feed-apply")).to_be_disabled()
        expect(find("#feed-wait")).to_have_value("2000")
        assert api(page, "/feed")["report"]["wait_ms"] == 2000
        for width in (320, 375, 768, 1024, 1380):
            page.set_viewport_size(dict(width=width, height=970))
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
        assert api(page, "/state")["reserved"] == 90000
        print("PASS late chart isolation, corrections, gap replay, timing and five widths", flush=True)
    with isolated_app(binary, browser, profile_args=("--account", "second")) as page:
        assert not enter(page)["recent"]
    with isolated_app(binary, browser) as page:
        assert enter(page)["report"] == gap
        page.locator("#feed-history").select_option(normal["run_id"])
        expect(page.locator("#feed-result")).to_have_attribute("data-run-id", normal["run_id"])
        assert request(page, "replay") == dict(normal, verified=True)
        state = api(page, "/state")
        assert state["reserved"] == 90000 and not state["live_enabled"] and not state["paper_enabled"]
        print("PASS restart, independent profile, archived replay, no automatic connection", flush=True)
        # Launch the native dialog from this isolated binary. Never populate the controls
        # or touch the clipboard. The harness exits the app with the dialog still open.
        page.locator("#show-settings").click()
        with page.expect_response(lambda r: r.url.endswith("/feed") and r.request.method == "POST") as pending:
            page.locator("#feed-paste").click()
        response = pending.value
        assert response.status == 202
        assert response.request.post_data_json == {"action": "paste", "revision": api(page, "/feed")["revision"] - 1}
        expect(page.locator("#settings-status")).to_contain_text("Windows")
        expect(page.locator("#feed-register")).to_be_disabled()
        page.wait_for_timeout(450)
        status = api(page, "/feed")
        assert status["active"] == "paste" and not status["registered"] and not status["connected"]
    print("PASS packaged paste dialog request, busy lock and shutdown without saving", flush=True)
    check_tray_dialog(binary, browser)


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("--exe", type=Path, default=ROOT/"Argos.exe")
    parser.add_argument("--previous", type=Path)
    parser.add_argument("--previous-feed", type=Path)
    parser.add_argument("--screenshot", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="argos-p52-") as tmp, sync_playwright() as pw:
        binary = Path(shutil.copyfile(args.exe, Path(tmp)/"Argos.exe"))
        print("Argos.exe SHA256", hashlib.sha256(binary.read_bytes()).hexdigest(), flush=True)
        edge = pw.chromium.launch(channel="msedge", headless=True)
        try:
            run(binary, edge, args.previous, args.screenshot, args.previous_feed)
        finally:
            edge.close()
