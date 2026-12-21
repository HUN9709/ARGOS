"""Re-import a 5.7.8 capture into a disposable packaged app. No broker or model connection."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from verify_phase1_ui import expect, isolated_app, sync_playwright
from verify_phase452_ui import api
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app.argos_modules import load


def verify(exe, capture, screens=None):
    codec = load("data.depth_codec")
    rows = [json.loads(line) for line in capture.read_text(encoding="utf8").splitlines()]
    symbol, day = codec.validate(rows)
    assert {row["kind"] for row in rows} == {"tick","book"}
    expected = load("investment.microstructure").run(rows,dict(context_s=0))
    print("SHA256",sha256(exe.read_bytes()).hexdigest(),flush=True)
    with TemporaryDirectory(prefix="argos-depth-replay-") as tmp, sync_playwright() as pw:
        binary = Path(shutil.copyfile(exe,Path(tmp)/"Argos.exe"))
        db = Path(tmp)/"check.sqlite3"
        browser = pw.chromium.launch(channel="msedge",headless=True)
        try:
            with isolated_app(binary,browser,profile_args=("--db",str(db)),start_dashboard=True) as page:
                origin = urlsplit(page.url)
                denied = []
                def limit(route):
                    request, target = route.request, urlsplit(route.request.url)
                    if (target.scheme,target.netloc)==(origin.scheme,origin.netloc):
                        if request.method=="GET":
                            return route.continue_()
                        if request.method=="POST" and target.path=="/depth":
                            body = request.post_data_json
                            if body["action"] in ("import","verify","backup") or (
                                    body["action"]=="analyze" and body["model"]=="rule" and not body["confirmed"]):
                                return route.continue_()
                    denied.append(target.path)
                    return route.abort()
                page.route("**/*",limit)
                page.locator("#show-depth").click()
                expect(page.locator("#dp-work")).to_be_enabled(timeout=12000)
                page.locator("#dp-tab-storage").click()
                expect(page.locator("#dp-max_gb")).to_have_value("30")
                expect(page.locator("#dp-free_gb")).to_have_value("5")
                if screens:
                    screens.mkdir(parents=True,exist_ok=True)
                    page.screenshot(path=screens/"storage-default.png",full_page=True)
                page.locator("#dp-tab-archive").click()
                page.locator("#dp-src-import").click()
                page.locator("#dp-file").set_input_files(str(capture.resolve()))
                page.locator("#dp-import").click()
                expect(page.locator("#dp-batches input")).to_have_count(1,timeout=20000)
                state = api(page,"/depth")
                batch, = state["batches"]
                assert batch["source"]=="import" and batch["symbol"]==symbol and batch["day"]==day
                root = Path(state["storage"]["path"])
                with codec.engine() as engine:
                    parts = {kind:codec.read(engine,next(root.rglob("*-"+kind+".parquet")),kind)
                             for kind in codec.FIELDS}
                    assert codec.restore(parts,symbol)==rows
                print("PASS exact",len(rows),"events",capture.stat().st_size,"->",state["storage"]["bytes"],flush=True)
                def command(action, **args):
                    body = dict(action=action,revision=api(page,"/depth")["revision"],**args)
                    status = page.evaluate("""async body => (await fetch('/depth',{
                      method:'POST',headers:{'Content-Type':'application/json',
                      'X-Argos-Session':document.querySelector('meta[name="argos-session"]').content},
                      body:JSON.stringify(body)})).status""",body)
                    assert status in (200,202),status
                    for _ in range(200):
                        s = api(page,"/depth")
                        if not s["busy"]:
                            assert not s["order_enabled"] and not s["error"], s["error"]
                            return s
                        page.wait_for_timeout(100)
                    raise TimeoutError(action)
                state = command("analyze",ids=[batch["id"]],model="rule",answers="",confirmed=False,
                                config=dict(context_s=0))
                r = state["result"]
                assert all(r[k]==v for k,v in expected.items()) and r["calls"]==0
                print("PASS replay",r["profile"],"decisions",r["summary"]["decisions"],
                      "fills",r["summary"]["fills"],"best",r["best"],flush=True)
                command("verify")
                command("backup")
                assert "0개 추가" in command("backup")["message"]
                assert not denied
                page.unroute("**/*",limit)
            with isolated_app(binary,browser,profile_args=("--db",str(db)),start_dashboard=True) as page:
                s = api(page,"/depth")
                assert s["result"] == r and s["batches"][0]["protected"] and not s["enabled"]
                print("PASS verified incremental backup, restart and protected inputs",flush=True)
        finally:
            browser.close()


if __name__=="__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exe",type=Path,required=True)
    parser.add_argument("--capture",type=Path,required=True)
    parser.add_argument("--screenshots",type=Path)
    args = parser.parse_args()
    verify(args.exe,args.capture,args.screenshots)
