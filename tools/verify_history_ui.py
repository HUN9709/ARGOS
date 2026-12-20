"""Verify historical minute bars, walk-forward learning and CSV round-trip in a disposable build."""
from argparse import ArgumentParser
import hashlib
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from urllib.parse import urlparse

from verify_phase54_ui import api, click, expect, isolated_app, layout, sync_playwright
from app.argos_history_store import parse_csv, snapshot_digest
from tools.verify_forward import verify


def expand(page, selector):
    panels = page.locator(selector).locator("xpath=ancestor::details")
    for panel in panels.all():
        if panel.get_attribute("open") is None:
            panel.locator(":scope > summary").click()
    expect(page.locator(selector)).to_be_visible()


def enter(page):
    page.set_default_timeout(20000)
    requests = []
    page.on("request", lambda req: requests.append((urlparse(req.url), req.method)))

    def local_only(route):
        req = route.request
        if req.method == "POST" and req.post_data_json.get("action") not in ("demo", "demo_full", "prepare", "csv"):
            return route.abort()
        route.continue_()

    page.route("**/history", local_only)
    assert not api(page, "/feed")["registered"]
    page.locator("#show-studio").click()
    expand(page, "#hs-source")
    return requests


def isolated(page, requests, paper):
    current = api(page, "/state")
    assert current["mode"] == "off" and not current["live_enabled"]
    assert all(current[k] == paper[k] for k in ("cash", "assets", "reserved", "count"))
    assert not api(page, "/gateway")["enabled"] and not api(page, "/feed")["connected"]
    assert all(url.hostname in ("127.0.0.1", None) for url, _ in requests)
    assert all(url.path in ("/history", "/forward") for url, method in requests if method == "POST")


def history(page):
    state = api(page, "/history")
    assert not state["busy"] and not state["error"] and state["order_enabled"] is False, state["error"]
    return state


def ingest(page, source):
    find = page.locator
    selector, count = ("#hs-demo", 1) if source == "demo" else ("#hs-import", 2)
    expect(find(selector)).to_be_enabled()
    click(page, selector, "/history")
    expect(find("#hs-dataset option")).to_have_count(count, timeout=30000)
    state = history(page)
    assert len(state["datasets"]) == count
    info, = [row for row in state["datasets"] if row["source"] == source]
    assert info["count"] == 84 * 3 * 55 and len(info["symbols"]) == 3
    assert info["basis"] == "raw" and info["interval"] == "1m" and info["days"] == 84
    expect(find("#hs-dataset")).to_have_value(info["id"])
    expect(find("#hs-prepare")).to_be_enabled()
    click(page, "#hs-prepare", "/history")
    expect(find("#hs-attach")).to_be_enabled(timeout=30000)
    expect(find("#hs-message")).to_contain_text("84")
    state = history(page)
    market = state["selection"]
    assert state["quality"]["token"] and market["execution"] == "minute_open_proxy"
    assert all(market[k] == info[k] for k in ("id", "source", "basis", "interval", "symbols", "start", "end"))
    assert market["snapshot"] == info["digest"] and len(market["day_digests"]) == len(market["dates"]) == 84
    assert market["skipped_days"] == market["zero_minutes"] == 0
    return market


def result(page, phase, record):
    find = page.locator
    page.wait_for_function("""phase => {
        const title = document.querySelector('#fw-title').textContent;
        return !!document.querySelector('#fw-error').textContent.trim() ||
          (!document.querySelector('#fw-results').hidden && !document.querySelector('#fw-export').disabled &&
           title.includes('최종 평가') === (phase === 'final'));
    }""", arg=phase, timeout=250000)
    expect(find("#fw-error")).to_be_empty()
    expect(find("#fw-results")).to_be_visible()
    expect(find("#fw-export")).to_be_enabled()
    expect(find("#fw-detail tbody tr")).to_have_count(15)
    state = api(page, "/forward")
    assert not state["busy"] and not state["error"] and state["order_enabled"] is False
    assert state["registration"] == record
    report = state["report"]
    assert state["selected"] == report["run_id"] and report["phase"] == phase
    assert report["external_requests"] == 0 and report["promoted"] is False
    expect(find("#fw-id")).to_contain_text(report["run_id"])
    schedule, market = record["plan"]["schedule"], record["plan"]["market"]
    assert report["dataset"] == market["source"] and report["data_id"] == market["id"]
    assert report["assumptions"] == record["plan"]["assumptions"] and report["assumptions"]
    dates = market["dates"]
    splits = schedule["folds"] if phase == "walk" else [schedule["final"]]
    assert report["days"] == sum(s["test"][1] - s["test"][0] for s in splits)
    assert len(report["folds"]) == len(splits) and len(report["rows"]) == 15
    for split, fold in zip(splits, report["folds"]):
        for key in ("train", "validation", "test"):
            start, end = split[key]
            assert fold[key] == [dates[start], dates[end - 1]]
    if phase == "walk":
        assert state["next_action"] == "final" and state["source"] == report["run_id"]
    else:
        assert state["next_action"] == "register" and not state["source"]
        expect(find("#fw-final")).to_be_disabled()
    return report


def train(page, market):
    find = page.locator
    find("#hs-attach").click()
    expand(page, "#fw-register")
    expect(find("#fw-register")).to_be_enabled()
    record = click(page, "#fw-register", "/forward")["registration"]
    assert record["plan"]["market"] == market and record["config"]["days"] == 84
    click(page, "#fw-walk", "/forward")
    walk = result(page, "walk", record)
    expect(find("#fw-confirm")).not_to_be_checked()
    expect(find("#fw-final")).to_be_disabled()
    find("#fw-confirm").check()
    click(page, "#fw-final", "/forward")
    final = result(page, "final", record)
    assert final["selection_id"] == walk["selection_id"] and final["run_id"] != walk["run_id"]
    assert walk["folds"][-1]["test"][-1] < final["folds"][0]["test"][0]
    layout(page)
    print("PASS history training,", walk["days"], "walk days,", final["days"], "final days, 15 accounts", flush=True)
    return record, final


def round_trip(page, original, final):
    find = page.locator
    expand(page, "#hs-source")
    with page.expect_download() as event:
        find("#hs-download").click()
    assert event.value.suggested_filename.lower().endswith(".csv")
    csv_path = event.value.path()
    data = csv_path.read_bytes()
    with page.expect_download() as archive:
        find("#fw-export").click()
    assert verify(archive.value.path(),csv_path) == final
    print("PASS downloaded final JSON and dataset CSV independently re-trained and replayed",flush=True)
    rows = parse_csv(data.decode("utf-8-sig"))
    assert len(rows) == 13860 and snapshot_digest(rows) == original["snapshot"]
    find("#hs-source").select_option("csv")
    find("#hs-file").set_input_files({"name": "history.csv", "mimeType": "text/csv", "buffer": data})
    imported = ingest(page, "csv")
    assert imported["id"] != original["id"]
    assert imported == dict(original, id=imported["id"], source="csv")
    # The same symbols and dates cannot reopen the final period under a fresh source ID.
    state = api(page, "/forward")
    body = dict(action="register", revision=state["revision"], label="동일 기간 재반입",
                config=state["registration"]["config"], dataset_token=history(page)["quality"]["token"])
    status, reason = page.evaluate("""async body => {
        const token = document.querySelector('meta[name="argos-session"]').content;
        const reply = await fetch('/forward', {method:'POST', body:JSON.stringify(body),
            headers:{'Content-Type':'application/json', 'X-Argos-Session':token}});
        return [reply.status, (await reply.json()).error];
    }""", body)
    assert status == 409 and "최종" in reason and api(page, "/forward") == state, (status, reason)
    layout(page)
    find("#hs-source").select_option("kiwoom")
    expect(find("#hs-collect")).to_be_visible()
    expect(find("#hs-collect")).to_be_disabled()
    layout(page)
    print("PASS CSV download and import, 13,860 rows and 84 daily fingerprints matched,"
          " holdout still sealed, mock reads disabled", flush=True)


def run(binary, edge, screenshot):
    with isolated_app(binary, edge, start_dashboard=True) as page:
        paper = api(page, "/state")
        requests = enter(page)
        assert not history(page)["datasets"] and not api(page, "/forward")["history"]
        expect(page.locator("#hs-source")).to_have_value("demo")
        market = ingest(page, "demo")
        layout(page)
        if screenshot:
            screenshot.parent.mkdir(exist_ok=True, parents=True)
            page.locator("#hs-source").locator("xpath=ancestor::details[1]").screenshot(path=screenshot)
        record, final = train(page, market)
        round_trip(page, market, final)
        catalog = history(page)["datasets"]
        isolated(page, requests, paper)

    with isolated_app(binary, edge, start_dashboard=True) as page:
        requests = enter(page)
        expect(page.locator("#hs-dataset option")).to_have_count(2)
        assert history(page)["datasets"] == catalog
        expand(page, "#fw-register")
        assert result(page, "final", record) == final
        expect(page.locator("#fw-history button[data-run]")).to_have_count(2)
        isolated(page, requests, paper)
        print("PASS restart, both catalog entries, registration and final report preserved, five viewport widths", flush=True)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path, required=True)
    parser.add_argument("--screenshot", type=Path, help="Save the prepared history panel as PNG")
    args = parser.parse_args()
    if args.screenshot and args.screenshot.suffix.lower() != ".png":
        parser.error("--screenshot requires a .png path")
    with TemporaryDirectory(prefix="argos-history-") as tmp, sync_playwright() as pw:
        exe = Path(shutil.copyfile(args.exe, Path(tmp) / "Argos.exe"))
        print("Argos.exe SHA256", hashlib.sha256(exe.read_bytes()).hexdigest(), flush=True)
        edge = pw.chromium.launch(channel="msedge", headless=True)
        try:
            run(exe, edge, args.screenshot)
        finally:
            edge.close()
