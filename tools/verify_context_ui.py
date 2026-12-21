"""Check the market context panel in isolated Edge with local sample data only."""
from argparse import ArgumentParser
from csv import DictReader
from hashlib import sha256
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from verify_phase1_ui import expect, isolated_app, sync_playwright
from verify_phase452_ui import api


HEADER = "code,day,price,available_at"
SAMPLE = HEADER + "\nCOMP,2025-01-06,21000.5,2025-01-07T08:00:00+09:00\n"


def layout(page, selector):
    for width in (320, 375, 768, 1024, 1380):
        page.set_viewport_size(dict(width=width, height=1024))
        assert page.locator(selector).evaluate("""box =>
            document.documentElement.scrollWidth <= innerWidth &&
            box.scrollWidth <= box.clientWidth + 1 &&
            [...box.querySelectorAll('button,input,select')].every(el =>
              !el.offsetWidth || el.closest('.scroll') ||
              (el.getBoundingClientRect().left >= 0 && el.getBoundingClientRect().right <= innerWidth))"""), width


def check(page, saved, screenshot):
    origin = urlsplit(page.url)
    posts, blocked = [], []
    find = page.locator

    def restrict(route):
        request = route.request
        url = urlsplit(request.url)
        if (url.scheme, url.netloc) == (origin.scheme, origin.netloc):
            if request.method == "GET":
                route.continue_()
                return
            if not saved and request.method == "POST" and url.path == "/context":
                data = request.post_data_json
                if data.get("action") in ("demo", "import"):
                    posts.append(data)
                    route.continue_()
                    return
        blocked.append((request.method, url.path))
        route.abort()

    def local_action(name):
        with page.expect_response(lambda r: r.url.endswith("/context") and r.request.method == "POST") as event:
            find("#context-" + name).click()
        assert event.value.ok, (name, event.value.status)
        status = event.value.json()
        assert not status["order_enabled"] and not status["busy"] and not status["error"]
        return status

    def upload(text):
        find("#context-file").set_input_files(dict(name="example.csv", mimeType="text/csv", buffer=text.encode()))

    page.route("**/*", restrict)
    try:
        paper = api(page, "/state")
        first = api(page, "/context")
        assert not first["order_enabled"] and not first["busy"]
        assert {r["id"] for r in first["rows"]} == saved
        if saved:
            expect(find("#dash-context-rows > div")).to_have_count(1)
            expect(find("#dash-context-rows")).to_contain_text("CSV")
            expect(find("#dash-context-rows")).not_to_contain_text("합성")
            layout(page, "#dash-context")
        find("#context-open").click()
        expect(find("#context-panel")).to_be_visible()
        expect(find("#context-demo")).to_be_enabled()
        expect(find("#context-consent")).not_to_be_checked()
        expect(find("#context-error")).to_be_hidden()
        if not saved:
            find("#context-source").select_option("kiwoom-kr")
            find("#context-custom").fill("000")
            expect(find("#context-hint")).to_contain_text("코드")
            find("#context-custom").fill("021")
            expect(find("#context-limit")).to_contain_text("1 / 3")
            find("#context-source").select_option("ecb")
            expect(find("#context-guide")).to_contain_text("참고용")
            find("#context-items input").first.check()
            expect(find("#context-daily")).to_be_disabled()
            assert not posts
            demo = local_action("demo")
            assert {r["code"] for r in demo["rows"]} == {"001", "QQQ", "USDKRW"}
            assert len(demo["rows"]) == 3 and all(r["source"] == "demo" for r in demo["rows"])
            expect(find("#context-rows tr[data-demo=true]")).to_have_count(3)
            with page.expect_download() as event:
                find("#context-rows tr").filter(has_text="QQQ").locator("button").click()
            with event.value.path().open(encoding="utf-8-sig", newline="") as output:
                exported = list(DictReader(output))
            expected = next(r for r in demo["rows"] if r["code"] == "QQQ")
            assert len(exported) == expected["count"] > 0
            assert all(r["source"] == "demo" and r["code"] == "QQQ" and r["available_at"] for r in exported)
            find("#context-local summary").click()
            upload(HEADER + "\nCOMP,2025-01-06,21000.5,\n")
            expect(find("#context-file-note")).to_contain_text("공개 시각")
            expect(find("#context-rights")).to_be_disabled()
            upload(SAMPLE)
            expect(find("#context-file-note")).to_contain_text("1행")
            expect(find("#context-import")).to_be_disabled()
            find("#context-rights").check()
            imported = local_action("import")
            assert len(imported["rows"]) == 4
            assert [r["code"] for r in imported["rows"] if r["source"] == "csv"] == ["COMP"]
            assert posts == [dict(action="demo", revision=first["revision"]),
                             dict(action="import", revision=demo["revision"], csv=SAMPLE, confirmed=True)]
            expect(find("#context-rights")).not_to_be_checked()
            expect(find("#context-rows tr")).to_have_count(4)
            layout(page, "#context-panel")
            if screenshot:
                screenshot.parent.mkdir(parents=True, exist_ok=True)
                find("#context-panel").screenshot(path=screenshot)
            saved = {r["id"] for r in imported["rows"]}
            print("PASS demo 3, QQQ CSV, rejected missing publication time, local CSV import, five widths", flush=True)
        else:
            expect(find("#context-rows tr")).to_have_count(4)
            expect(find("#context-rows tr[data-demo=true]")).to_have_count(3)
            assert not posts
            print("PASS 4 saved series restored, 1 non-demo dashboard item, five widths, zero provider requests", flush=True)
        after = api(page, "/state")
        assert after["mode"] == "off" and all(after[k] == paper[k] for k in ("cash", "assets", "reserved", "count"))
        assert not blocked, blocked
        return saved
    finally:
        page.unroute("**/*", restrict)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path, required=True)
    parser.add_argument("--screenshot", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="argos-context-ui-") as tmp, sync_playwright() as pw:
        binary = Path(shutil.copyfile(args.exe, Path(tmp) / "Argos.exe"))
        print("Argos.exe SHA256", sha256(binary.read_bytes()).hexdigest(), flush=True)
        db = Path(tmp) / "context-test.sqlite3"
        edge = pw.chromium.launch(channel="msedge", headless=True)
        try:
            ids = set()
            for _ in range(2):
                with isolated_app(binary, edge, profile_args=("--db", str(db)), start_dashboard=True) as page:
                    ids = check(page, ids, args.screenshot)
        finally:
            edge.close()
