"""E–G release checks in a disposable profile. No broker, paid model or external credentials."""
from argparse import ArgumentParser
import hashlib
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from urllib.parse import urlparse

from verify_phase54_ui import api, expect, isolated_app, layout, sync_playwright
from app.argos_backup import profile, catalog, verify as verify_backup


def submit(page, button, route):
    with page.expect_response(lambda r: r.url.endswith(route) and r.request.method == "POST") as response:
        page.locator(button).click()
    assert response.value.ok, (button, response.value.status, response.value.json().get("error"))


def shot(page, name, folder):
    layout(page)
    if folder:
        page.evaluate("window.scrollTo(0,0)")
        page.screenshot(path=folder/(name + ".png"), full_page=True)


def run(binary, edge, folder, public=False, dialogs=False):
    scope = profile(binary.parent / "ARGOS" / "paper.sqlite3")
    with isolated_app(binary, edge, profile_args=["--watchdog"], start_dashboard=True) as page:
        page.set_default_timeout(16000)
        find = page.locator
        requests = []
        page.on("request", lambda req: requests.append((urlparse(req.url).hostname, req.method, urlparse(req.url).path)))
        expect(find("#dashboard-view")).to_be_visible()
        expect(find(".screens [role=group]")).to_have_count(6)
        expect(find("#dash-guard")).to_have_text("감시 중")
        initial = api(page, "/state")
        shot(page, "dashboard", folder)
        tabs = find(".screens [aria-controls]").evaluate_all("buttons=>buttons.map(b=>b.id)")
        assert len(tabs) == 17
        for tab in tabs:
            find("#"+tab).click()
            expect(find("#"+tab)).to_have_attribute("aria-pressed","true")
            expect(find("main:visible")).to_have_count(1)
            expect(find("main:visible h1")).to_be_visible()
        find("#show-system").click()
        shot(page, "system", folder)
        find("#show-feed").click()
        find("#feed-symbols").fill("000660")
        print("PASS E 6 sections, 17 destinations, dashboard and system at five widths",flush=True)
        find("#show-newsroom").click()
        expect(find("#nr-collect")).to_be_enabled()
        assert api(page,"/newsroom")["stories"] == []
        submit(page,"#nr-collect","/newsroom")
        expect(find("#nr-inbox .rp-item")).to_have_count(4)
        expect(find("#nr-analyze")).to_be_enabled()
        assert find("#nr-provider").input_value()=="mock"
        submit(page,"#nr-analyze","/newsroom")
        expect(find("#nr-results .rp-candidate")).to_have_count(1)
        story = api(page,"/newsroom")["results"][0]
        assert story["eligible"] and story["provider"]=="mock"
        shot(page,"newsroom",folder)
        find("#nr-provider").select_option("openai")
        expect(find("#nr-paid")).to_be_visible()
        expect(find("#nr-analyze")).to_be_disabled()
        if dialogs:
            for provider in ("openai", "anthropic"):
                find("#nr-provider").select_option(provider)
                submit(page, "#nr-paste", "/newsroom")
                expect(find("#nr-dialog")).to_be_visible()
                expect(find("#nr-analyze")).to_be_disabled()
                submit(page, "#nr-show_paste", "/newsroom")
                submit(page, "#nr-cancel_paste", "/newsroom")
                expect(find("#nr-dialog")).to_be_hidden()
                current = api(page, "/newsroom")
                assert not current["busy"] and not current["budget"]["used"]
                assert not any(p["registered"] for p in current["providers"] if p["paid"])
            print("PASS F Windows API key dialogs requested, shown again and cancelled without saving", flush=True)
        find("#nr-provider").select_option("codex")
        expect(find("#nr-prompt")).not_to_have_value("")
        find("#nr-answer").fill(json.dumps(dict(story_id=story["story_id"],eligible=False,
                                            score=-.35,reason="합성 응답으로 확인한 보류")))
        submit(page,"#nr-analyze","/newsroom")
        expect(find("#nr-results .rp-candidate")).to_have_count(2)
        assert api(page,"/newsroom")["budget"]["used"] == 0
        find("#nr-results button").first.click()
        expect(find("#feed-view")).to_be_visible()
        assert story["symbol"] != "000660"
        expect(find("#feed-symbols")).to_have_value("000660, "+story["symbol"])
        assert not api(page,"/feed")["busy"]
        assert not any(method=="POST" and url in {"/feed","/gateway","/command"} for _,method,url in requests)
        print("PASS F synthetic collection, paid call blocked, manual JSON, draft interest only",flush=True)
        if public:
            find("#show-newsroom").click()
            for source in ("news","disclosure"):
                find("#nr-source").select_option(source)
                submit(page,"#nr-collect","/newsroom")
                expect(find("#nr-collect")).to_be_enabled(timeout=25000)
                state = api(page,"/newsroom")
                assert not state["error"] and state["budget"]["used"] == 0, state["error"]
                print("PASS public RSS",source,len(state["stories"]),"matched",
                      sum(bool(row["symbol"]) for row in state["stories"]),flush=True)
        find("#show-studio").click()
        expect(find("#rl-train")).to_be_enabled()
        find("#rl-source").select_option("archive")
        expect(find("#rl-train")).to_be_disabled()
        find("#rl-source").select_option("synthetic")
        submit(page, "#rl-train", "/studio")
        expect(find("#rl-verify")).to_be_enabled(timeout=35000)
        first = api(page,"/studio")["report"]
        assert first and not first["promoted"] and len(first["results"]) == 24
        expect(find("#rl-results tr")).to_have_count(4)
        find("#rl-period").select_option("validation")
        find("#rl-seed").select_option(str(first["seeds"][-1]))
        expect(find("#rl-results tr")).to_have_count(4)
        find("#rl-period").select_option("test")
        expect(find("#rl-no-trades")).to_contain_text("체결이 없었습니다")
        find("#rl-seed").select_option("7")
        expect(find("#rl-no-trades")).to_be_hidden()
        submit(page, "#rl-verify", "/studio")
        expect(find("#rl-status")).to_have_text("재생 일치",timeout=30000)
        shot(page,"studio",folder)
        with page.expect_download() as file:
            find("#rl-export").click()
        archive = json.loads(file.value.path().read_bytes())
        assert archive["report"]["verified"] and archive["report"]["run_id"]==first["run_id"]
        assert len(archive["diagnostics"]) == 216
        find("#rl-slip").fill("11")
        submit(page, "#rl-train", "/studio")
        expect(find("#rl-history option")).to_have_count(2,timeout=30000)
        find("#rl-history").select_option(first["run_id"])
        expect(find("#rl-rollback")).to_be_enabled()
        expect(find("#rl-decision")).to_contain_text("기준 대비")
        submit(page,"#rl-rollback","/studio")
        expect(find("#rl-rollback")).to_be_disabled()
        assert api(page,"/studio")["selected"]==first["run_id"]
        assert all(host in ("127.0.0.1",None) for host,_,_ in requests)
        assert all(api(page,"/state")[key]==initial[key] for key in ("cash","reserved","assets","mode","count"))
        print("PASS G 2 versions, 4 policies x 3 seeds x 2 periods, replay, export, compare, restore",flush=True)
    sets = catalog(scope)
    assert sets
    verify_backup(scope, sets[0]["id"])
    with isolated_app(binary,edge,profile_args=["--watchdog"],start_dashboard=True) as page:
        assert api(page,"/state")["mode"]=="off"
        assert not api(page,"/newsroom")["results"]
        restored = api(page,"/studio")
        assert restored["selected"]==first["run_id"] and restored["report"]["verified"]
        assert not api(page,"/gateway")["enabled"] and not api(page,"/feed")["connected"]
        print("PASS verified backup, restart, research selection kept, private session cleared, orders off",flush=True)


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("--exe",type=Path,required=True)
    parser.add_argument("--screenshots",type=Path)
    parser.add_argument("--public-rss",action="store_true",help="Only two explicit public RSS requests")
    parser.add_argument("--dialogs",action="store_true",help="Open and cancel the two native Windows dialogs")
    opts = parser.parse_args()
    if opts.screenshots:
        opts.screenshots.mkdir(parents=True,exist_ok=True)
    with TemporaryDirectory(prefix="argos-efg-") as tmp, sync_playwright() as pw:
        exe = Path(shutil.copyfile(opts.exe,Path(tmp)/"Argos.exe"))
        print("Argos.exe SHA256",hashlib.sha256(exe.read_bytes()).hexdigest(),flush=True)
        edge = pw.chromium.launch(channel="msedge",headless=True)
        try:
            run(exe,edge,opts.screenshots,opts.public_rss,opts.dialogs)
        finally:
            edge.close()
