"""Exercise the installed loopback API and Edge UI in a new disposable profile only."""
from argparse import ArgumentParser
from contextlib import closing, contextmanager
import hashlib
from pathlib import Path
import secrets
import shutil
import sqlite3
import sys
import time
from tempfile import TemporaryDirectory

from verify_phase52_ui import ROOT, isolated_app, capture, api, expect, sync_playwright
sys.path.insert(0, str(ROOT))
from app.argos_keys import CredentialStore
from app.argos_scope import open_scope, policy


@contextmanager
def legacy_key(folder):
    # The old and new builds must look up the same Windows entry on the same profile path.
    assert folder.name.startswith("argos-54-")
    db = folder / "ARGOS" / "paper.sqlite3"
    scope = open_scope(db, readonly=True)
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        ledger_id, = conn.execute("SELECT account_id FROM account").fetchone()
    binding = policy.fingerprint("feed.v1", scope.context("feed").namespace("history"), ledger_id)
    vault = CredentialStore(binding, False)
    assert not vault.exists()
    pair = (secrets.token_hex(24), secrets.token_hex(24))
    try:
        vault.write(*pair)
        yield pair
    finally:
        if vault.exists() and tuple(vault.read()) == pair:
            vault.delete()
        assert not vault.exists()


def click(page, selector, path):
    with page.expect_response(lambda r: r.url.endswith(path) and r.request.method == "POST") as event:
        page.locator(selector).click()
    assert event.value.ok, (path, event.value.status)
    return event.value.json()


def observe(page, action):
    result = click(page, "#obs-" + action, "/observation")
    assert not result["order_enabled"]
    end = time.monotonic() + 18
    while (state := api(page, "/observation"))["busy"] and time.monotonic() < end:
        page.wait_for_timeout(100)
    assert not state["busy"] and state["report"] and not state["error"] and not state["order_enabled"], (
        result["active"], result["revision"], state["active"], state["revision"], state["message"], state["error"])
    r = state["report"]
    expect(page.locator("#obs-result")).to_have_attribute("data-run-id", r["run_id"])
    expect(page.locator("#obs-verify")).to_be_enabled()
    assert r["complete"] and not r["external_requests"] and not r["observation_passed"]
    if action == "verify":
        expect(page.locator("#obs-source")).to_contain_text("재생 일치")
        assert r["verified"]
    return r


def layout(page):
    for width in (320, 375, 768, 1024, 1380):
        page.set_viewport_size(dict(width=width, height=1024))
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width


def check(binary, previous, edge, screenshot):
    with isolated_app(previous, edge) as page:
        assert not api(page, "/feed")["registered"]
        paper = api(page, "/state")
    with legacy_key(binary.parent) as pair:
        with isolated_app(previous, edge) as page:
            assert api(page, "/feed")["registered"]
        with isolated_app(binary, edge) as page:
            find = page.locator
            find("#show-settings").click()
            expect(find("#feed-key")).to_have_text("등록됨")
            expect(find("#feed-fetch")).to_be_enabled()
            expect(find("#settings-view input[type=password]")).to_have_count(0)
            assert not api(page, "/feed")["connected"]
            assert not any(part in page.content() for part in pair)
            layout(page)
            find("#show-dashboard").click()
            expect(find("#dash-feed")).to_contain_text("등록됨")
            expect(find("#dash-lock")).to_contain_text("외부 주문·정정·취소 차단")
            print("PASS existing synthetic Windows credential restored with no browser disclosure or connection", flush=True)

            find("#show-observation").click()
            normal = observe(page, "demo")
            e = normal["evaluation"]
            assert (e["scheduled"],e["valid"],e["approved"]) == (6,4,2)
            expect(find("#obs-rows tr")).to_have_count(3)
            same = observe(page, "verify")
            assert same["evaluation"] == e and same["counterfactuals"]
            find("#obs-sample").select_option("gap")
            assert observe(page, "demo")["evaluation"]["deferred"] == 6
            for scenario, sent, filled in (("blocked",0,0),("reject",1,0),("unknown",1,1),("normal",3,2)):
                find("#obs-scenario").select_option(scenario)
                record = observe(page, "rehearse")
                receipt = record["rehearsal"]
                assert (receipt["scenario"], receipt["local_requests"], receipt["filled"]) == (scenario,sent,filled)
                assert not receipt["external_requests"] and receipt["locked"]
                expect(find("#obs-outcome")).to_contain_text("외부 요청 0건")
            assert (receipt["cancelled"],receipt["fees"],receipt["cash"],receipt["reserved"]) == (8,182,9816518,0)
            expect(find("#obs-balance")).to_contain_text("9,816,518원")
            layout(page)
            if screenshot:
                capture(page, screenshot)
            find("#show-dashboard").click()
            expect(find("#dash-latest")).to_contain_text("유효 판단")
            layout(page)
            print("PASS normal, gap, replay, four independent order scenarios and account dashboard", flush=True)

            find("#show-memory").click()
            expect(find("#mem-mode")).to_have_value("auto")
            find("#mem-text").fill("invalid-fixture-12345")
            expect(find("#mem-send")).to_be_disabled()
            find("#mem-text").fill("반도체에 관심 있어")
            first = click(page, "#mem-send", "/memory")
            assert len(first["memories"]) == 1 and first["orders"] == first["external_calls"] == 0
            expect(find("#mem-memories")).to_contain_text("반도체")
            find("#mem-text").fill("양자컴퓨터 관련주도 찾아보자")
            click(page, "#mem-send", "/memory")
            expect(find("#mem-draft")).to_contain_text("양자컴퓨터")
            job = click(page, "#mem-research", "/memory")["job"]
            assert job["completed"] == 10 and job["status"] == "paused"
            expect(find("#mem-count")).to_contain_text("10 / 15")
            layout(page)
            print("PASS local memory, research paused at 10/15 and four pages at five widths", flush=True)

        with isolated_app(binary, edge, profile_args=("--account","other")) as page:
            assert not api(page, "/feed")["registered"] and not api(page, "/observation")["recent"]
            assert not api(page, "/memory")["messages"]
        with isolated_app(binary, edge) as page:
            find = page.locator
            find("#show-memory").click()
            expect(find("#mem-count")).to_contain_text("10 / 15")
            find("#mem-handoff").check()
            find("#mem-recent").fill("0")
            click(page, "#mem-apply", "/memory")
            last = click(page, "#mem-resume", "/memory")["job"]
            assert last["completed"] == 15 and last["handoffs"] == 1 and last["results"][:10] == job["results"]
            expect(find("#mem-results span")).to_have_count(15)
            click(page, "#mem-summarize", "/memory")
            expect(find("#mem-summaries li").first).to_be_attached()
            for mode in ("turn","off"):
                find("#mem-mode").select_option(mode)
                assert click(page, "#mem-apply", "/memory")["settings"]["mode"] == mode
            click(page, "#mem-memories button", "/memory")
            assert not api(page, "/memory")["memories"]
            cleared = click(page, "#mem-clear", "/memory")
            assert not cleared["messages"] and not cleared["summaries"] and not cleared["orders"]
            find("#show-observation").click()
            expect(find("#obs-result")).to_have_attribute("data-run-id", record["run_id"])
            assert observe(page,"verify")["rehearsal"] == receipt
            state = api(page, "/state")
            assert state["mode"] == "off" and all(state[k] == paper[k] for k in ("cash","assets","reserved","count"))
            find("#show-settings").click()
            assert not click(page, "#feed-remove", "/feed")["registered"]
            print("PASS account isolation, resume 5/15, summary and erasure, restart replay, cash unchanged, test key deleted", flush=True)


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("--exe", type=Path, required=True)
    parser.add_argument("--previous", type=Path, required=True)
    parser.add_argument("--screenshot", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="argos-54-") as tmp, sync_playwright() as pw:
        binary = Path(shutil.copyfile(args.exe, Path(tmp)/"Argos.exe"))
        previous = Path(shutil.copyfile(args.previous, Path(tmp)/"Previous.exe"))
        print("Argos.exe SHA256", hashlib.sha256(binary.read_bytes()).hexdigest(), flush=True)
        edge = pw.chromium.launch(channel="msedge", headless=True)
        try:
            check(binary, previous, edge, args.screenshot)
        finally:
            edge.close()
