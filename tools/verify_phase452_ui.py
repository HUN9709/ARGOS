"""Exercise profile isolation, new diagnostics, old account upgrade and archive audit in Edge."""
from argparse import ArgumentParser
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

from verify_phase1_ui import ROOT, command, isolated_app
from verify_phase2_ui import capture
from verify_phase3_ui import verify_paper


def api(page, route):
    return page.evaluate("""async route => {
        const token = document.querySelector('meta[name="argos-session"]').content;
        const reply = await fetch(route, {headers: {'X-Argos-Session':token}});
        return reply.ok ? await reply.json() : reply.status;
    }""", route)


def report(page, previous=""):
    page.wait_for_function("""prev => {
        const el = document.querySelector('#shadow-result');
        return (!el.hidden && el.dataset.runId && el.dataset.runId !== prev)
            || !document.querySelector('#shadow-error').hidden;
    }""", arg=previous, timeout=45000)
    find = page.locator
    expect(find("#shadow-error")).to_be_hidden()
    expect(find("#shadow-download")).to_be_enabled()
    current = find("#shadow-result").get_attribute("data-run-id")
    state = api(page,"/shadow?run_id="+current)
    data = state["report"]
    assert data["run_id"] == current and data["external_calls"] == 0 and not data["promoted"]
    expect(find("#shadow-history")).to_have_value(current)
    expect(find("#shadow-accounts button[data-account]")).to_have_count(6)
    for account in data["accounts"]:
        key = account["id"]
        selector = find(f'#shadow-accounts button[data-account="{key}"]')
        selector.click()
        expect(selector).to_have_attribute("aria-pressed","true")
        expect(find("#shadow-reasons li")).to_have_count(len(account["reasons"]))
        for name, count in account["funnel"].items():
            expect(find(f'#shadow-funnel li[data-stage="{name}"] b')).to_have_text(f"{count}건")
        rows = account["opportunities"]
        assert len(rows) == account["funnel"]["candidates"] - account["funnel"]["filled"]
        expect(find("#shadow-rows tr")).to_have_count(len(rows))
        if rows:
            find("#shadow-rows tr button").last.click()
            expect(find("#shadow-detail")).to_contain_text(rows[-1]["decision_id"])
        else:
            expect(find("#shadow-empty")).to_be_visible()
    return data


def download(page, data, path):
    with page.expect_download(timeout=25000) as event:
        page.locator("#shadow-download").click()
    event.value.save_as(path)
    saved = json.loads(path.read_bytes())
    assert saved["report"] == data and len(saved["logs"]) == 6
    return path.read_bytes()


def check(page, data, screenshot):
    find = page.locator
    find('#shadow-accounts button[data-account="C"]').click()
    records = data["accounts"][2]["opportunities"]
    expect(find("#shadow-funnel li[data-stage=filled] b")).to_have_text("0건")
    expect(find("#shadow-reasons")).to_contain_text("학습하지 않은 상태")
    if screenshot:
        capture(page,screenshot)
    find("#shadow-outcome").select_option("gain")
    expect(find("#shadow-rows tr")).to_have_count(39)
    selected = next(row for row in records if row["net"] > 0)
    find("#shadow-symbol").select_option(selected["symbol"])
    find("#shadow-stage").select_option(selected["stage"])
    subset = [r for r in records if r["symbol"] == selected["symbol"]
              and r["stage"] == selected["stage"] and r["net"] > 0]
    expect(find("#shadow-rows tr")).to_have_count(len(subset))
    expect(find("#shadow-detail")).to_contain_text(selected["decision_id"])
    find("#shadow-outcome").select_option("unavailable")
    expect(find("#shadow-empty")).to_be_visible()
    find("#shadow-reset").click()
    expect(find("#shadow-rows tr")).to_have_count(87)
    for width in (375,768,1024,1380):
        page.set_viewport_size(dict(width=width,height=970))
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"),width
        expect(find("#shadow-funnel")).to_be_visible()
    print("PASS six accounts, seven buy stages, declined-candidate filters, reasons, widths",flush=True)


def run(binary, browser, previous, screenshot):
    root = binary.parent
    old = Path(shutil.copyfile(previous,root/"Phase451.exe")) if previous else binary
    with isolated_app(old,browser) as page:
        command(page,"#paper")
        page.locator("#staged").check()
        paper = command(page,"[data-action=buy]")
        assert paper["reserved"] == 90000
        last_replay = api(page,"/replay")
        last_compare = api(page,"/compare")
    with isolated_app(binary,browser) as page:
        find = page.locator
        expect(find("#paper-profile")).to_contain_text("default")
        verify_paper(page,paper,restarted=True)
        assert api(page,"/compare") == last_compare
        assert api(page,"/replay")["input_fingerprint"] == last_replay["input_fingerprint"]
        find("#show-shadow").click()
        normal = report(page)
        check(page,normal,screenshot)
        original = download(page,normal,root/"normal.json")
        find("#shadow-scenario").select_option("delay")
        find("#shadow-run").click()
        delay = report(page,normal["run_id"])
        assert delay["scenario"] == "delay"
        find('#shadow-accounts button[data-account="A"]').click()
        find("#shadow-outcome").select_option("unavailable")
        expect(find("#shadow-rows tr")).to_have_count(61)
        expect(find("#shadow-detail")).to_contain_text("평가 불가")
        find("#shadow-scenario").select_option("gap")
        find("#shadow-period").select_option("validation")
        find("#shadow-seed").select_option("19")
        find("#shadow-run").click()
        gap = report(page,delay["run_id"])
        assert (gap["scenario"],gap["period"],gap["seed"]) == ("gap","validation",19)
        assert len(api(page,"/shadow")["recent"]) == 3
        verify_paper(page,paper,restarted=True)
        print("PASS delayed and missing data, unavailable prices, three histories, unchanged reservations",flush=True)

    with isolated_app(binary,browser,profile_args=("--owner","operator","--account","second")) as page:
        expect(page.locator("#paper-profile")).to_contain_text("operator")
        expect(page.locator("#paper-profile")).to_contain_text("second")
        assert api(page,"/shadow")["status"]=="idle"
        assert api(page,"/shadow/export?run_id="+normal["run_id"]) == 404
        assert api(page,"/state")["reserved"] == 0
        page.locator("#show-shadow").click()
        other = report(page)
        assert other["input_fingerprint"] == normal["input_fingerprint"]
        assert other["run_id"] != normal["run_id"]
        assert api(page,"/state")["reserved"] == 0
    with isolated_app(binary,browser) as page:
        page.locator("#show-shadow").click()
        assert report(page) == gap
        page.locator("#shadow-history").select_option(normal["run_id"])
        assert report(page,gap["run_id"]) == normal
        assert download(page,normal,root/"restored.json") == original
        assert api(page,"/shadow/export?run_id="+other["run_id"]) == 404
        verify_paper(page,paper,restarted=True)
    subprocess.run([sys.executable,"-B",str(ROOT/"argos_diagnostics.py"),"--verify",str(root/"normal.json")],
                   check=True,timeout=45)
    print("PASS independent named profile, restart, byte-identical export and offline reproduction",flush=True)


if __name__=="__main__":
    parser = ArgumentParser()
    parser.add_argument("--exe",type=Path,default=ROOT/"Argos.exe")
    parser.add_argument("--previous",type=Path,help="Optional 4.5.1 executable for the upgrade test")
    parser.add_argument("--screenshot",type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="argos-p452-") as tmp, sync_playwright() as pw:
        binary = Path(shutil.copyfile(args.exe,Path(tmp)/"Argos.exe"))
        print("Argos.exe SHA256",hashlib.sha256(binary.read_bytes()).hexdigest(),flush=True)
        edge = pw.chromium.launch(channel="msedge",headless=True)
        try:
            run(binary,edge,args.previous,args.screenshot)
        finally:
            edge.close()
