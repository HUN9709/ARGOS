"""Windows acceptance of A–D on synthetic inputs under a new, isolated temp directory."""
from argparse import ArgumentParser
import hashlib
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from urllib.parse import urlparse

from verify_phase54_ui import api, expect, isolated_app, layout, observe, sync_playwright
from app.argos_backup import catalog, profile, recover, verify_stage


def check(binary, browser, screenshots):
    folder = binary.parent
    scope = profile(folder / "ARGOS" / "paper.sqlite3")
    with isolated_app(binary, browser, profile_args=["--watchdog"]) as page:
        requests = []
        page.on("request", lambda request: requests.append(urlparse(request.url).hostname))
        find = page.locator
        find("#show-dashboard").click()
        expect(find("#dash-guard")).to_have_text("감시 중")
        expect(find("#dash-snapshot")).to_have_text("정상 종료 시 자동 저장")
        health = api(page, "/operations")
        assert health["watch"]["healthy"] and health["watch"]["rss"] > 0 and health["watch"]["free"]
        assert health["watch"]["recorded"] and health["backup"]["count"] == 0
        layout(page)
        if screenshots:
            find("#dash-guard").scroll_into_view_if_needed()
            page.screenshot(path=screenshots / "dashboard.png", full_page=True)
        print("PASS independent runtime, CPU/RSS/disk view, backup panel and 5 widths", flush=True)
        starting = api(page, "/state")
        find("#show-observation").click()
        run = observe(page, "kiwoom_fixture")
        x = run["rehearsal"]
        assert x["transport"] == "loopback" and x["reconciled"] and x["local_requests"] == 3
        assert not x["external_requests"] and x["filled"] == 2 and x["duplicates"] == 1
        expect(find("#obs-alias")).to_contain_text("127.0.0.1")
        expect(find("#obs-settled")).to_have_text("원장 일치")
        assert observe(page, "verify")["rehearsal"] == x
        print("PASS local HTTP order, amendment and cancellation, fills", x["filled"],
              "cancelled", x["cancelled"], "reserve", x["reserved"], "duplicates", x["duplicates"], flush=True)
        find("#obs-dataset").click()
        expect(find("#obs-download")).to_be_enabled(timeout=20000)
        with page.expect_download() as downloaded:
            find("#obs-download").click()
        data = json.loads(downloaded.value.path().read_bytes())
        assert data["run_id"] == run["run_id"] and data["external_requests"] == 0
        assert data["summary"]["local_fills"] == 2 and data["summary"]["trainable"] == 0
        assert data["summary"]["counts"]["5m"] == 4 and len(data["rows"]) == 6
        assert data["broker_orders"] is None
        layout(page)
        if screenshots:
            page.screenshot(path=screenshots / "observation.png", full_page=True)
        print("PASS worker export and JSON download, six decisions and four marks, synthetic training excluded", flush=True)
        for scenario in ("reject", "unknown", "blocked"):
            find("#obs-scenario").select_option(scenario)
            report = observe(page, "kiwoom_fixture")
            assert report["run_id"] != run["run_id"] and report["rehearsal"]["scenario"] == scenario
            assert report["rehearsal"]["local_requests"] == int(scenario != "blocked")
            expect(find("#obs-download")).to_be_disabled()
        final = api(page, "/state")
        assert final["mode"] == "off" and all(starting[k] == final[k] for k in ("cash","assets","reserved","count"))
        assert set(requests) <= {"127.0.0.1", None}
        print("PASS rejection, lost response, blocked, same paper balance, no browser egress", flush=True)
    backups = catalog(scope)
    assert len(backups) == 1
    name = backups[0]["id"]
    staged = folder / "recovered"
    recover(scope, name, staged)
    assert verify_stage(scope, name, staged)["staged"]
    with isolated_app(binary, browser, profile_args=["--watchdog"]) as page:
        page.locator("#show-dashboard").click()
        expect(page.locator("#dash-guard")).to_have_text("감시 중")
        health = api(page, "/operations")
        assert health["backup"]["latest"] == name and health["backup"]["count"] == 1
        assert any(e["code"] == "exit" for e in health["watch"]["events"])
        assert api(page, "/state")["mode"] == "off" and not api(page, "/gateway")["enabled"]
        page.locator("#show-observation").click()
        history = page.locator("#obs-history")
        expect(history).to_be_enabled()
        history.select_option(run["run_id"])
        expect(page.locator("#obs-result")).to_have_attribute("data-run-id", run["run_id"])
        assert observe(page, "verify")["rehearsal"] == x
        print("PASS shutdown snapshot verified in separate recovery folder, restart, old replay without submission", flush=True)


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("--exe", type=Path, required=True)
    parser.add_argument("--screenshots", type=Path)
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="argos-abcd-") as temp, sync_playwright() as pw:
        exe = Path(shutil.copyfile(args.exe, Path(temp)/"Argos.exe"))
        print("Argos.exe SHA256", hashlib.sha256(exe.read_bytes()).hexdigest(), flush=True)
        edge = pw.chromium.launch(channel="msedge", headless=True)
        try:
            check(exe, edge, args.screenshots)
        finally:
            edge.close()
