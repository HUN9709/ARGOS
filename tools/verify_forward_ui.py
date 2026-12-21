"""Exercise an isolated Windows build in headless Edge, including two restarts and two data seeds."""
from argparse import ArgumentParser
import hashlib
from itertools import product
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from urllib.parse import urlparse

from verify_phase54_ui import api, click, expect, isolated_app, layout, sync_playwright
from verify_forward import verify


def enter(page):
    page.set_default_timeout(20000)
    requests = []
    page.on("request", lambda req: requests.append((urlparse(req.url), req.method)))
    page.locator("#show-studio").click()
    panel = page.locator("#fw-panel")
    expect(panel).to_be_visible()
    if panel.get_attribute("open") is None:
        panel.locator(":scope > summary").click()
    expect(page.locator("#fw-register")).to_be_visible()
    return requests


def check_session(page, requests, paper):
    current = api(page, "/state")
    assert current["mode"] == "off" and not current["live_enabled"]
    assert all(current[k] == paper[k] for k in ("cash", "assets", "reserved", "count"))
    assert not api(page, "/gateway")["enabled"] and not api(page, "/feed")["connected"]
    assert not api(page, "/studio")["history"] and not api(page, "/study46")["report"]
    assert all(url.hostname in ("127.0.0.1", None) for url, _ in requests)
    assert all(url.path == "/forward" for url, method in requests if method == "POST")


def register(page, seed):
    find = page.locator
    expect(find("#fw-seed")).to_be_enabled()
    if seed != 46:
        find("#fw-label").fill("자료 시드 비교")
        find("#fw-seed").fill(str(seed))
    expect(find("#fw-walk")).to_be_disabled()
    response = click(page, "#fw-register", "/forward")
    assert response["next_action"] == "walk" and response["order_enabled"] is False
    record = response["registration"]
    assert record["config"] == dict(response["defaults"], seed=seed)
    assert record["config"]["days"] == 84
    expect(find("#fw-walk")).to_be_enabled()
    find("#fw-seed").fill(str(seed+1))
    expect(find("#fw-walk")).to_be_disabled()
    assert api(page, "/forward")["registration"] == record
    find("#fw-seed").fill(str(seed))
    expect(find("#fw-walk")).to_be_enabled()
    return record


def result(page, phase, registration):
    find = page.locator
    page.wait_for_function("""phase => {
        const results = document.querySelector('#fw-results');
        const title = document.querySelector('#fw-title').textContent;
        return !!document.querySelector('#fw-error').textContent.trim() ||
          (!results.hidden && !document.querySelector('#fw-export').disabled &&
           title.includes('최종 평가') === (phase === 'final'));
    }""", arg=phase, timeout=250000)
    expect(find("#fw-error")).to_be_empty()
    expect(find("#fw-results")).to_be_visible()
    expect(find("#fw-export")).to_be_enabled()
    expect(find("#fw-metrics")).not_to_be_empty()
    state = api(page, "/forward")
    assert not state["busy"] and not state["error"] and state["order_enabled"] is False
    assert state["registration"] == registration
    report = state["report"]
    assert state["selected"] == report["run_id"] and report["phase"] == phase
    assert report["external_requests"] == 0 and report["promoted"] is False
    expect(find("#fw-id")).to_contain_text(report["run_id"])
    expect(find("#fw-metrics b").first).to_have_text(f'{report["days"]}일')
    assert sorted((r["seed"], r["strategy"]) for r in report["rows"]) == sorted(
        product((7, 19, 43), ("hold", "rule", "trade_q", "scaled", "risk_q")))
    if phase == "walk":
        assert report["days"] == 30 and len(report["folds"]) == 2
        assert [(r["seed"], r["fills"]) for r in report["reference"]] == [(7,2),(19,0),(43,0)]
        assert state["next_action"] == "final" and state["source"] == state["selected"]
    else:
        assert report["days"] == 20 and len(report["folds"]) == 1
        assert state["next_action"] == "register" and not state["source"]
    return report


def details(page, report):
    contents = set()
    rows = dict(benchmark=[6], diagnosis=[6,3], risk=[6,18], folds=[2], trace=[len(report["trace"])], returns=[15])
    expect(page.locator("#fw-tabs button")).to_have_count(len(rows))
    for name in rows:
        tab = page.locator(f'#fw-tabs button[data-fw-view="{name}"]')
        tab.click()
        expect(tab).to_have_attribute("aria-pressed", "true")
        detail = page.locator("#fw-detail")
        expect(detail).not_to_be_empty()
        contents.add(detail.inner_text().strip())
        tables = detail.locator("table")
        expect(tables).to_have_count(len(rows[name]))
        for i, length in enumerate(rows[name]):
            expect(tables.nth(i).locator("tbody tr")).to_have_count(length)
        if name == "benchmark":
            expect(detail).to_contain_text("합성 시세")
            expect(detail).to_contain_text("현금 (무이자)")
            expect(detail).not_to_contain_text("키움 모의")
        if name == "diagnosis":
            expect(tables.last.locator("tbody td:nth-child(2)")).to_have_text(["2", "0", "0"])
        layout(page)
    assert len(contents) == len(rows) and "" not in contents


def export(page, report):
    with page.expect_download() as file:
        page.locator("#fw-export").click()
    assert file.value.suggested_filename == f'argos-forward-{report["run_id"]}.json'
    replay = verify(file.value.path())
    assert replay == report
    print("PASS", report["phase"], report["days"], "days, 15 accounts, downloaded JSON replay matched", flush=True)


def sealed(page, walk, record):
    # Use the current revision: a stale revision would mask a broken one-time gate.
    state = api(page, "/forward")
    assert state["next_action"] == "register"
    assert not page.locator("#fw-final:visible:enabled").count()
    body = dict(action="final", revision=state["revision"], registration_id=record["id"],
                source=walk["run_id"], selection_id=walk["selection_id"])
    status = page.evaluate("""async body => {
        const token = document.querySelector('meta[name="argos-session"]').content;
        const response = await fetch('/forward', {method:'POST', body:JSON.stringify(body),
            headers:{'Content-Type':'application/json', 'X-Argos-Session':token}});
        return response.status;
    }""", body)
    assert status == 409 and api(page, "/forward") == state


def run(binary, edge, screenshot, long_test=False):
    # Keep the same sandbox across launches. isolated_app closes the copied process tree on failure.
    with isolated_app(binary, edge, start_dashboard=True) as page:
        paper = api(page, "/state")
        requests = enter(page)
        initial = api(page, "/forward")
        assert initial["next_action"] == "register" and not initial["history"]
        record = register(page, 46)
        click(page, "#fw-walk", "/forward")
        walk = result(page, "walk", record)
        details(page, walk)
        if screenshot:
            screenshot.parent.mkdir(exist_ok=True, parents=True)
            page.locator("#fw-panel").screenshot(path=screenshot)
        export(page, walk)
        check_session(page, requests, paper)
        print("PASS preregistration, edit lock, six tabs at five widths and G diagnosis", flush=True)

    with isolated_app(binary, edge, start_dashboard=True) as page:
        requests = enter(page)
        restored = result(page, "walk", record)
        assert restored == walk
        confirm, final = page.locator("#fw-confirm"), page.locator("#fw-final")
        expect(confirm).to_be_visible()
        expect(confirm).not_to_be_checked()
        expect(final).to_be_disabled()
        confirm.check()
        expect(final).to_be_enabled()
        click(page, "#fw-final", "/forward")
        holdout = result(page, "final", record)
        assert holdout["selection_id"] == walk["selection_id"] and holdout["run_id"] != walk["run_id"]
        sealed(page, walk, record)
        export(page, holdout)
        check_session(page, requests, paper)
        print("PASS restart, explicit holdout confirmation, unchanged selection and 409 on reopening", flush=True)

    with isolated_app(binary, edge, start_dashboard=True) as page:
        requests = enter(page)
        restored = result(page, "final", record)
        assert restored == holdout
        sealed(page, walk, record)
        second = register(page, 47)
        click(page, "#fw-walk", "/forward")
        other = result(page, "walk", second)
        assert other["folds"][0]["test_id"] != walk["folds"][0]["test_id"]
        expect(page.locator("#fw-history button[data-run]")).to_have_count(3)
        page.locator("#fw-against").select_option(walk["run_id"])
        expect(page.locator("#fw-delta")).to_be_visible()
        expect(page.locator("#fw-delta")).to_contain_text("차이를 계산하지 않습니다")
        expect(page.locator("#fw-delta tbody td:last-child")).to_have_text(["—"]*15)
        for previous in (walk, holdout):
            selector = '#fw-history button[data-run="' + previous["run_id"] + '"]'
            selected = click(page, selector, "/forward")
            assert selected["report"] == previous and selected["registration"] == second
            assert selected["next_action"] == "final" and selected["source"] == other["run_id"]
            expect(page.locator("#fw-id")).to_contain_text(previous["run_id"])
        page.locator("#fw-copy").click()
        expect(page.locator("#fw-seed")).to_have_value("46")
        expect(page.locator("#fw-confirm")).to_be_disabled()
        assert api(page, "/forward")["registration"] == second
        check_session(page, requests, paper)
        print("PASS final history restored, second data seed, comparison and original reports preserved", flush=True)

        # Test matched periods and a deliberately unrealistic zero-cost scenario.
        page.locator("#fw-seed").fill("47")
        page.locator("#fw-label").fill("거래 비용 감도 시험")
        page.locator("#fw-fields .fw-more > summary").click()
        for key in ("fee_bps","tax_bps","slippage_bps"):
            page.locator("#fw-"+key).fill("0")
        registered = click(page, "#fw-register", "/forward")["registration"]
        expect(page.locator("#fw-results")).to_be_hidden()
        click(page, "#fw-walk", "/forward")
        stress = result(page, "walk", registered)
        assert stress["folds"][0]["test_id"] == other["folds"][0]["test_id"]
        page.locator("#fw-against").select_option(other["run_id"])
        expect(page.locator("#fw-delta")).to_contain_text("같은 평가 구간")
        assert "—" not in page.locator("#fw-delta tbody td:last-child").all_text_contents()
        check_session(page, requests, paper)
        print("PASS matched-period comparison after changing costs, no automatic final", flush=True)
        if long_test:
            page.locator("#fw-seed").fill("46")
            page.locator("#fw-label").fill("장기 검증")
            for key,value in (("fee_bps","10"),("tax_bps","20"),("slippage_bps","5")):
                page.locator("#fw-"+key).fill(value)
            page.locator("#fw-preset").select_option("1260")
            record = click(page, "#fw-register", "/forward")["registration"]
            assert record["config"]["days"] == 1260
            expect(page.locator("#fw-results")).to_be_hidden()
            click(page, "#fw-walk", "/forward")
            page.wait_for_function("() => !document.querySelector('#fw-results').hidden || document.querySelector('#fw-error').textContent", timeout=360000)
            expect(page.locator("#fw-error")).to_be_empty()
            long_run = api(page, "/forward")["report"]
            assert long_run["days"] == 838 and len(long_run["folds"]) == 7
            assert [x["fills"] for x in long_run["rows"] if x["strategy"]=="trade_q"] == [80,0,0]
            page.locator("#fw-confirm").check()
            click(page, "#fw-final", "/forward")
            page.wait_for_function("() => document.querySelector('#fw-title').textContent.includes('최종 평가') || document.querySelector('#fw-error').textContent",timeout=180000)
            expect(page.locator("#fw-error")).to_be_empty()
            final_run = api(page, "/forward")["report"]
            assert final_run["days"] == 126 and final_run["selection_id"] == long_run["selection_id"]
            assert final_run["metrics"]["zero_trade_seeds"] == [7,19,43]
            check_session(page, requests, paper)
            print("PASS 1,260-day preset, 7 forward windows, 838 evaluation days and 126 final days", flush=True)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--exe", type=Path, required=True)
    parser.add_argument("--screenshot", type=Path, help="Save the first walk-forward panel as a PNG file")
    parser.add_argument("--long", action="store_true", help="Also exercise the 1,260-session preset")
    args = parser.parse_args()
    if args.screenshot and args.screenshot.suffix.lower() != ".png":
        parser.error("--screenshot requires a .png path")
    with TemporaryDirectory(prefix="argos-forward-") as tmp, sync_playwright() as pw:
        exe = Path(shutil.copyfile(args.exe, Path(tmp) / "Argos.exe"))
        print("Argos.exe SHA256", hashlib.sha256(exe.read_bytes()).hexdigest(), flush=True)
        edge = pw.chromium.launch(channel="msedge", headless=True)
        try:
            run(exe, edge, args.screenshot, args.long)
        finally:
            edge.close()
